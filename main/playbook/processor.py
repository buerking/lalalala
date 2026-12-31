# -*- coding: utf-8 -*-
"""
按接口流程下单。接口是里程碑，页面可以有多页：

1. 商品页：价格 / 库存 —— 不过直接飞书
2. 加入购物车（或无车直接买）→ addedCartCallbackSimple
3. checkCartGoodsSimple：进入后可走多页确认，金额在哪一页出现就收下
4. 确认支付：多页跳转，点完最后一页后校验成功页
5. 注文番号（同样每页都试）→ addNoCallbackSimple → 截图 → updateGoodsNoCallback
"""

from __future__ import annotations

import logging
import os
import random
import re
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from src.browser.browser_manager import BrowserManager
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.ticket_creator import TicketCreator
from src.order.add_no_callback import send_add_no_callback
from src.order.added_cart_callback import send_added_cart_callback
from src.order.update_goods_no_callback import send_update_goods_no_callback
from src.payment.confirm_page_verifier import (
    check_cart_goods_simple,
    take_full_page_screenshot,
    upload_screenshot_get_url,
)
from src.utils.logger import LoggerMixin

from playbook.extract import parse_int, scrape_int, scrape_text, scrape_yen
from playbook.locator import (
    accept_browser_alert,
    click_first,
    ensure_checked,
    fill_first,
    find_all,
    find_first,
    page_has_any_text,
)
from playbook.verify import has_configured_arrived, wait_arrived
from playbook.walk import (
    collect_specs_of,
    harvest,
    has_action,
    missing_required,
    need_arrived,
    normalize_pages,
    page_label,
    purchase_page_index,
)


class PlaybookOrderProcessor(LoggerMixin):
    def __init__(self, config: Dict[str, Any], browser_manager: BrowserManager):
        self.config = config
        self.browser_manager = browser_manager
        self.pb: Dict[str, Any] = config.get("_playbook") if isinstance(config.get("_playbook"), dict) else {}
        site_id = str(((config.get("_site") or {}) if isinstance(config.get("_site"), dict) else {}).get("id") or "").strip()
        if site_id:
            try:
                from playbook.loader import load_site_yaml

                pb, err = load_site_yaml(site_id)
                if not err and isinstance(pb, dict) and pb:
                    self.pb = pb
            except Exception:
                pass
        self.ticket_creator = TicketCreator(config)
        self.feishu_notifier = FeishuNotifier(config)
        self._attach_site_log()

    def _site_id(self) -> str:
        site = self.config.get("_site") if isinstance(self.config.get("_site"), dict) else {}
        return str(site.get("id") or self.config.get("_log_namespace") or "").strip()

    def _attach_site_log(self) -> None:
        site_id = self._site_id()
        if not site_id:
            return
        try:
            from src.utils.site_logging import attach_site_file_logger, site_log_path

            attach_site_file_logger(site_id, self.config)
            self.logger.setLevel(logging.INFO)
            self.logger.info("playbook：站点日志已接入 file=%s", site_log_path(site_id, self.config))
        except Exception as e:
            self.logger.warning("playbook：接入站点日志失败: %s", e)

    def _page_state(self, driver) -> str:
        try:
            return "url=%s title=%s" % ((driver.current_url or "").strip(), (driver.title or "").strip())
        except Exception:
            return "url=- title=-"

    def _stage(self, name: str) -> Dict[str, Any]:
        raw = self.pb.get(name)
        return raw if isinstance(raw, dict) else {}

    def _is_dry_run(self) -> bool:
        if self.config.get("_playbook_dry_run"):
            return True
        from src.utils.dev_test import stop_before_purchase

        return bool(stop_before_purchase(self.config))

    def process_order(self, order: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        self._clear_cart_on_exit = False
        purchased = False
        try:
            ok, summary = self._process_order_body(order)
            purchased = bool(ok) and not self._is_dry_run()
            return ok, summary
        finally:
            if self._clear_cart_on_exit and not purchased:
                self._clear_cart_quietly(order)

    def _process_order_body(self, order: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        order_id = order.get("order_id", "未知")
        if self.config.get("_playbook_error"):
            msg = "站点 YAML 未加载: %s" % self.config.get("_playbook_error")
            self._fail(order, [msg], "配置")
            return False, self._summary(order, failure_reason=msg)

        products: List[Dict[str, Any]] = list(order.get("products") or [])
        self.logger.info(
            "playbook：开始订单 %s，商品数 %s dry_run=%s",
            order_id,
            len(products),
            self._is_dry_run(),
        )
        if not products:
            return False, self._summary(order, failure_reason="订单无商品")

        flow = str(self.pb.get("flow") or "no_cart").strip() or "no_cart"
        use_cart = flow == "cart" or bool(self._stage("cart").get("enabled"))
        if not use_cart:
            products = products[:1]

        try:
            self.logger.info("playbook：步骤 登录检查")
            self._maybe_login()
        except Exception as e:
            self._fail(order, ["登录失败: %s" % e], "登录")
            return False, self._summary(order, failure_reason="登录失败: %s" % e)

        if use_cart:
            cart_cfg = self._stage("cart")
            self._clear_cart_on_exit = bool(cart_cfg.get("enabled")) and cart_cfg.get("clear_on_skip", True) is not False
            try:
                self._maybe_clear_cart()
            except Exception as e:
                self._fail(order, ["清空购物车失败: %s" % e], "清车")
                return False, self._summary(order, failure_reason="清空购物车失败: %s" % e)

        driver = self.browser_manager.get_driver()
        ident = self._stage("identity")
        store_name = self._store_name(ident)
        use_curl = bool((self.config.get("order_api") or {}).get("use_curl_for_order_api", True))
        inspect = self._stage("inspect")
        add_cart = self._stage("add_cart")
        check_cfg = self._stage("check_cart")
        confirm_cfg = self._stage("confirm_pay")
        complete_cfg = self._stage("complete")

        scraped: List[Dict[str, Any]] = []
        first_item_id = ""

        # ① 价格库存 → ② 加购 → addedCart
        for product in products:
            product_url = str(product.get("url") or "").strip()
            if not product_url:
                self._fail(order, ["商品 URL 为空"], "价格库存")
                return False, self._summary(order, failure_reason="商品 URL 为空")
            item_id = self._extract_item_id(product_url)
            first_item_id = first_item_id or item_id
            if not item_id:
                msg = "无法解析 item_id: %s" % product_url
                self._fail(order, [msg], "价格库存")
                return False, self._summary(order, failure_reason=msg)
            mismatch = self._goods_no_mismatch(ident, product, item_id)
            if mismatch:
                self._fail(order, [mismatch], "商品核对")
                return False, self._summary(order, failure_reason=mismatch)

            self.logger.info("playbook：步骤 打开商品页 item=%s url=%s", item_id, product_url)
            sold = self._detect_sold_via_api(item_id, product_url)
            if sold:
                self.logger.warning("playbook：商品接口判定不可买 item=%s reason=%s", item_id, sold)
                self._fail(order, [sold], "价格库存")
                return False, self._summary(order, failure_reason=sold)

            open_err = self._open_product_page(driver, product_url, item_id, inspect)
            if open_err:
                self._fail(order, [open_err], "价格库存")
                return False, self._summary(order, failure_reason=open_err)

            info, err = self._inspect_price_stock(driver, inspect, product, item_id, product_url)
            if err:
                self._fail(order, [err], "价格库存")
                return False, self._summary(order, failure_reason=err)

            spec_cfg = self._stage("spec_check")
            if spec_cfg.get("enabled"):
                ok_spec, spec_msg = self._check_spec(driver, product, spec_cfg)
                if not ok_spec:
                    self._fail(order, [spec_msg], "规格")
                    return False, self._summary(order, failure_reason=spec_msg)

            qty = max(1, int(product.get("quantity") or 1))
            repeat_open = bool(add_cart.get("repeat_open_by_quantity"))
            add_times = qty if repeat_open else 1
            if inspect.get("quantity_input") and qty > 1 and not repeat_open:
                if not fill_first(driver, inspect.get("quantity_input"), str(qty), timeout=4, logger=self.logger):
                    msg = "无法填写数量 qty=%s item=%s" % (qty, item_id)
                    self._fail(order, [msg], "价格库存")
                    return False, self._summary(order, failure_reason=msg)

            btn = add_cart.get("button") or inspect.get("buy_button") or inspect.get("add_to_cart_button")
            wait_btn = float(add_cart.get("button_wait_seconds") or 20)
            for add_i in range(add_times):
                if add_i > 0:
                    self.logger.info(
                        "playbook：数量加购 第%s/%s 次 重新打开商品页 item=%s",
                        add_i + 1,
                        add_times,
                        item_id,
                    )
                    open_err = self._open_product_page(driver, product_url, item_id, inspect)
                    if open_err:
                        self._fail(order, [open_err], "加购")
                        return False, self._summary(order, failure_reason=open_err)
                self.logger.info(
                    "playbook：步骤 查找加购/购买按钮 item=%s 第%s/%s 次 wait=%s %s",
                    item_id,
                    add_i + 1,
                    add_times,
                    wait_btn,
                    self._page_state(driver),
                )
                if find_first(driver, btn, timeout=wait_btn, logger=self.logger, what="加购/购买按钮") is None:
                    msg = "未找到加购/购买按钮 item=%s 第%s/%s 次" % (item_id, add_i + 1, add_times)
                    self.logger.error("playbook：%s %s", msg, self._page_state(driver))
                    self._fail(order, [msg], "加购")
                    return False, self._summary(order, failure_reason=msg)
                self._pre_click_wait("加入购物车")
                self.logger.info(
                    "playbook：步骤 点击加购/购买 item=%s 第%s/%s 次 %s",
                    item_id,
                    add_i + 1,
                    add_times,
                    self._page_state(driver),
                )
                if not click_first(driver, btn, timeout=5, logger=self.logger, what="加购/购买按钮"):
                    msg = "点击加购/购买失败 item=%s 第%s/%s 次" % (item_id, add_i + 1, add_times)
                    self.logger.error("playbook：%s %s", msg, self._page_state(driver))
                    self._fail(order, [msg, self._page_state(driver)], "加购")
                    return False, self._summary(order, failure_reason=msg)
                time.sleep(float(add_cart.get("wait_after_click_seconds") or 2))
                self._dismiss_modals(driver, add_cart)
                self.logger.info("playbook：加购/购买已点击 %s", self._page_state(driver))

                ok_arr, arr_msg = wait_arrived(
                    driver,
                    add_cart.get("arrived"),
                    timeout=float((add_cart.get("arrived") or {}).get("wait_seconds") or 20),
                    item_id=item_id,
                    logger=self.logger,
                    step_name="加购成功",
                )
                if not ok_arr:
                    self._fail(order, [arr_msg, "当前 URL: %s" % (driver.current_url or "")], "加购")
                    return False, self._summary(order, failure_reason=arr_msg)

            row = {
                "item_id": item_id,
                "goods_no": self._goods_no(ident, product, item_id),
                "name": info.get("name") or product.get("name") or item_id,
                "price": info.get("price"),
                "quantity": qty,
                "url": product_url,
                "product": product,
            }
            scraped.append(row)
            self.logger.info(
                "playbook：步骤 调用 addedCartCallbackSimple item=%s goods_no=%s price=%s",
                item_id,
                row.get("goods_no") or "",
                row.get("price"),
            )
            ok_cb, cb_msg = self._added_cart(order, row, store_name, use_curl)
            self.logger.info("playbook：addedCartCallbackSimple 结果 ok=%s msg=%s", ok_cb, cb_msg or "-")
            if not ok_cb:
                msgs = ["addedCartCallbackSimple 未成功（Message=%s）" % (cb_msg or "-")]
                self._fail(order, msgs, "addedCart")
                return False, self._summary(order, failure_reason="addedCart 失败: %s" % (cb_msg or "-"))

        if use_cart:
            shop_err = self._reject_multi_shop_cart()
            if shop_err:
                self._fail(order, [shop_err], "多店铺")
                return False, self._summary(order, failure_reason=shop_err)

        # ③ checkCart：可走多页；金额选择器对每一页都试，后出现的覆盖先出现的
        if len(products) <= 1:
            from_page = str(check_cfg.get("single_from") or "next_page")
        else:
            from_page = str(check_cfg.get("multi_from") or "cart")
        self.logger.info("playbook：步骤 进入 checkCart from=%s %s", from_page, self._page_state(driver))
        err_nav = self._goto_check_cart_page(driver, from_page, check_cfg, use_cart)
        if err_nav:
            self._fail(order, [err_nav], "checkCart")
            return False, self._summary(order, failure_reason=err_nav)
        chk_skip = list(check_cfg.get("skip_order_texts") or []) + list(
            (self._stage("threeds").get("detect_texts") or [])
        )
        walk_err, chk_bag = self._walk_pages(
            driver,
            check_cfg,
            item_id=first_item_id,
            collect_specs=collect_specs_of(check_cfg),
            skip_texts=chk_skip,
            stage_name="checkCart",
            click_last_next=False,
            order=order,
            shot_keys=("price", "total", "rows"),
            shot_reason="checkCart 截图",
        )
        if walk_err:
            self._fail(order, [walk_err], "checkCart")
            return False, self._summary(order, failure_reason=walk_err)
        last_price = chk_bag.get("total") or chk_bag.get("price") or next(
            (int(g["price"]) for g in scraped if g.get("price")), None
        )
        if last_price:
            chk_bag["price"] = chk_bag.get("price") or last_price
            chk_bag["total"] = chk_bag.get("total") or last_price
        miss = missing_required(chk_bag, list(check_cfg.get("required") or ["price"]))
        if miss:
            msg = "走完 checkCart 所有确认页仍缺字段 %s（选择器会对每一页都试，不必事先指定在哪一页）" % ",".join(miss)
            self._fail(order, [msg], "checkCart")
            return False, self._summary(order, failure_reason=msg)
        rows = chk_bag.get("rows") or []
        if rows:
            row_price = {}
            for r in rows:
                iid = str(r.get("item_id") or "").strip()
                price = parse_int(r.get("price") or "")
                if iid and price:
                    row_price[iid] = price
            for g in scraped:
                price = row_price.get(str(g.get("item_id") or "").strip())
                if price:
                    g["price"] = price
        elif chk_bag.get("price") and len(scraped) <= 1 and int(scraped[0].get("quantity") or 1) <= 1:
            for g in scraped:
                g["price"] = int(chk_bag.get("price") or g.get("price") or 0)
        if rows and check_cfg.get("verify_quantity", True):
            want = sum(int(p.get("quantity") or 1) for p in products)
            got = sum(parse_int(r.get("quantity") or "") or 1 for r in rows)
            if got != want:
                msg = "购物车/结算行数量与订单不符 订单=%s 页面=%s" % (want, got)
                self._fail(order, [msg], "checkCart")
                return False, self._summary(order, failure_reason=msg)
        if rows and check_cfg.get("verify_item_ids"):
            want_ids = sorted(
                self._extract_item_id(str(p.get("url") or "")) or str(p.get("goods_no") or "").strip()
                for p in products
            )
            got_ids = sorted(str(r.get("item_id") or "").strip() for r in rows)
            if not all(got_ids) or want_ids != got_ids:
                msg = "购物车商品与订单不符 订单=%s 页面=%s" % (",".join(want_ids), ",".join(got_ids) or "-")
                self._fail(order, [msg], "checkCart")
                return False, self._summary(order, failure_reason=msg)
        if rows and check_cfg.get("verify_quantity", True) and check_cfg.get("verify_item_ids"):
            want_qty: Dict[str, int] = {}
            for p in products:
                iid = self._extract_item_id(str(p.get("url") or "")) or str(p.get("goods_no") or "").strip()
                want_qty[iid] = want_qty.get(iid, 0) + max(1, int(p.get("quantity") or 1))
            got_qty: Dict[str, int] = {}
            for r in rows:
                iid = str(r.get("item_id") or "").strip()
                got_qty[iid] = got_qty.get(iid, 0) + (parse_int(r.get("quantity") or "") or 1)
            if want_qty != got_qty:
                msg = "购物车各商品数量与订单不符 订单=%s 页面=%s" % (want_qty, got_qty)
                self._fail(order, [msg], "checkCart")
                return False, self._summary(order, failure_reason=msg)
        shot_url = chk_bag.get("_shot_url") or self._take_shot_upload(driver, order, "checkCart 截图")
        if not shot_url:
            if self._is_dry_run():
                shot_url = "https://example.local/playbook/dryrun.png"
            else:
                return False, self._summary(order, failure_reason="checkCart 截图上传失败")
        goods_list = [
            {
                "No": g.get("goods_no"),
                "Num": int(g.get("quantity") or 1),
                "StoreName": store_name,
                "Price": int(g.get("price") or last_price),
            }
            for g in scraped
        ]
        total = int(chk_bag.get("total") or last_price)
        self.logger.info(
            "playbook：步骤 调用 checkCartGoodsSimple total=%s goods_fee=%s dry_run=%s",
            total,
            int(chk_bag.get("goods_fee") or last_price),
            self._is_dry_run(),
        )
        ok_chk, chk_err, chk_raw = check_cart_goods_simple(
            order,
            total=total,
            goods_fee=int(chk_bag.get("goods_fee") or last_price),
            operate_fee=int(chk_bag.get("operate_fee") or 0),
            screenshot_url=shot_url,
            config=self.config,
            goods_list_override=goods_list,
            use_curl=use_curl,
        )
        self.logger.info(
            "playbook：checkCartGoodsSimple 返回 ok=%s err=%s raw=%s",
            ok_chk,
            chk_err or "-",
            (chk_raw or "")[:200],
        )
        if not ok_chk:
            self._fail(order, ["checkCartGoodsSimple 失败: %s" % chk_err], "checkCart")
            return False, self._summary(
                order,
                failure_reason=chk_err or "checkCart 失败",
                check_cart_requested=True,
                check_cart_response=(chk_raw or "")[:500],
            )
        self.logger.info(
            "playbook：checkCartGoodsSimple 成功 total=%s（数据页=%s）",
            total,
            chk_bag.get("_harvest_page") or "-",
        )

        # ④⑤ 确认支付多页 + 注文号（可能在其中任一页，或点完后的成功页）
        pay_collect = collect_specs_of(
            confirm_cfg,
            complete_cfg.get("extract") if isinstance(complete_cfg.get("extract"), dict) else {},
        )
        after_ok = confirm_cfg.get("success_arrived") or complete_cfg.get("arrived")
        if not confirm_cfg.get("pages"):
            after_ok = after_ok or confirm_cfg.get("arrived")
        dry = self._is_dry_run()
        pay_pages = normalize_pages(
            confirm_cfg, treat_top_arrived_as_success=not bool(confirm_cfg.get("pages"))
        )
        stop_idx = purchase_page_index(pay_pages, confirm_cfg) if dry else None
        self.logger.info("playbook：步骤 进入确认支付 %s", self._page_state(driver))
        walk_err, pay_bag = self._walk_pages(
            driver,
            confirm_cfg,
            item_id=first_item_id,
            collect_specs=pay_collect,
            skip_texts=[],
            stage_name="确认支付",
            click_last_next=not dry,
            after_last_arrived=after_ok,
            treat_top_arrived_as_success=not bool(confirm_cfg.get("pages")),
            order=order,
            shot_keys=("purchase_no",),
            shot_reason="成功页截图",
            stop_before_click_index=stop_idx,
        )
        if dry:
            if walk_err:
                self._fail(order, [walk_err, "当前 URL: %s" % (driver.current_url or "")], "确认支付")
                return False, self._summary(
                    order,
                    failure_reason=walk_err,
                    check_cart_requested=True,
                    check_cart_response="ok",
                )
            msg = (
                "dry-run：已停在付款按钮前 page=%s found=%s URL=%s"
                % (
                    pay_bag.get("_dry_run_stop_page") or "-",
                    pay_bag.get("_dry_run_button_found"),
                    pay_bag.get("_dry_run_stop_url") or (driver.current_url or ""),
                )
            )
            self.logger.info("playbook：%s", msg)
            return True, self._summary(
                order,
                success=True,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )
        if walk_err:
            self._fail(order, [walk_err, "当前 URL: %s" % (driver.current_url or "")], "确认支付")
            return False, self._summary(
                order,
                failure_reason=walk_err,
                check_cart_requested=True,
                check_cart_response="ok",
            )
        purchase_no = str(pay_bag.get("purchase_no") or "").strip()
        if not purchase_no:
            src = str(ident.get("purchase_no_source") or complete_cfg.get("purchase_no_source") or "page")
            if src == "item_id" or complete_cfg.get("allow_item_id_fallback"):
                purchase_no = first_item_id
                self.logger.warning("playbook：未抓到注文番号，按配置回退 item_id=%s", purchase_no)
            elif src == "url":
                purchase_no = self._extract_item_id(driver.current_url or "") or first_item_id
        if not purchase_no:
            msg = "走完确认页仍未抓到注文番号，不能当作下单成功"
            self._fail(order, [msg, "当前 URL: %s" % (driver.current_url or "")], "下单成功")
            return False, self._summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )
        self.logger.info(
            "playbook：注文番号=%s（数据页=%s），确认下单成功",
            purchase_no,
            pay_bag.get("_harvest_page") or "-",
        )

        purchase_url = str(pay_bag.get("purchase_url") or driver.current_url or "").strip()
        url_tpl = str(
            ident.get("purchase_url_template")
            or (self.config.get("order_api") or {}).get("purchase_url_template")
            or "{url}"
        )
        purchase_url = (
            url_tpl.replace("{purchase_no}", purchase_no)
            .replace("{item_id}", first_item_id)
            .replace("{url}", purchase_url)
        )
        credit = str(
            (self.config.get("payment") or {}).get("add_no_credit_card") or ident.get("credit_card") or ""
        ).strip()
        self.logger.info("playbook：步骤 调用 addNoCallbackSimple purchase_no=%s", purchase_no)
        ok_add, add_err, add_raw = send_add_no_callback(
            order,
            [{"no": purchase_no, "url": purchase_url}],
            credit_card=credit,
            config=self.config,
            use_curl=use_curl,
        )
        self.logger.info("playbook：addNoCallbackSimple 返回 ok=%s err=%s", ok_add, add_err or "-")
        if not ok_add:
            self._fail(order, ["addNoCallbackSimple 失败: %s" % add_err], "addNo")
            return False, self._summary(
                order,
                failure_reason=add_err or "addNo 失败",
                check_cart_requested=True,
                check_cart_response="ok",
                add_no_requested=True,
                add_no_response=(add_raw or "")[:500],
            )

        success_shot = pay_bag.get("_shot_url") or self._take_shot_upload(driver, order, "成功页截图") or ""
        goods_no_list = [
            {"no": g.get("goods_no"), "price": int(g.get("price") or last_price or 0), "num": int(g.get("quantity") or 1)}
            for g in scraped
        ]
        self.logger.info("playbook：步骤 调用 updateGoodsNoCallback purchase_no=%s", purchase_no)
        ok_u, uerr = send_update_goods_no_callback(
            order,
            purchase_no,
            goods_no_list,
            success_shot,
            store_name,
            config=self.config,
            use_curl=use_curl,
        )
        if not ok_u:
            self.logger.warning("updateGoodsNoCallback 失败: %s", uerr)

        self.logger.info("playbook：订单 %s 完成 purchase_no=%s", order_id, purchase_no)
        return True, self._summary(
            order,
            success=True,
            check_cart_requested=True,
            check_cart_response="ok",
            add_no_requested=True,
            add_no_response="ok",
        )

    def _current_url(self, driver) -> str:
        try:
            return (driver.current_url or "").strip()
        except Exception:
            return ""

    def _goto(
        self,
        driver,
        url: str,
        *,
        expect: str = "",
        attempts: int = 3,
        wait_s: float = 600,
    ) -> str:
        """用地址跳转打开页面，等到 URL 命中后再继续。最多重试 3 次。"""
        target = str(url or "").strip()
        if not target:
            return "打开页面失败: URL 为空"
        want = str(expect or "").strip()
        last = ""
        tries = max(1, min(3, int(attempts or 3)))
        limit = max(1.0, float(wait_s or 600))
        for attempt in range(1, tries + 1):
            accept_browser_alert(driver, self.logger)
            last = self._current_url(driver)
            if want and want in last:
                return ""
            self.logger.info(
                "playbook：打开页面 attempt=%s/%s url=%s 当前=%s",
                attempt,
                tries,
                target,
                last or "-",
            )
            try:
                driver.execute_script("window.location.assign(arguments[0]);", target)
            except Exception as e:
                self.logger.warning("playbook：地址跳转失败，改用浏览器打开: %s", e)
                try:
                    self.browser_manager.navigate(target)
                except Exception as e2:
                    self.logger.warning("playbook：浏览器打开失败: %s", e2)
            deadline = time.time() + limit
            while time.time() < deadline:
                last = self._current_url(driver)
                if want:
                    if want in last:
                        self.logger.info("playbook：页面已打开 %s", self._page_state(driver))
                        return ""
                elif last and last not in ("about:blank", "data:,"):
                    if target.split("#")[0].rstrip("/") in last.rstrip("/") or last.rstrip("/") in target:
                        self.logger.info("playbook：页面已打开 %s", self._page_state(driver))
                        return ""
                time.sleep(0.4)
            self.logger.warning(
                "playbook：打开页面未到达 attempt=%s/%s 当前=%s 目标=%s",
                attempt,
                tries,
                last or "-",
                target,
            )
        return "打开页面后仍未到达 当前=%s 目标=%s" % (last or "-", target)

    def _open_product_page(self, driver, product_url: str, item_id: str, inspect: Dict[str, Any]) -> str:
        arrived = inspect.get("arrived") if isinstance(inspect.get("arrived"), dict) else {}
        wait_s = float(arrived.get("wait_seconds") or 600)
        expect = "/products/detail/%s" % item_id if item_id else "/products/detail/"
        err = self._goto(driver, product_url, expect=expect, attempts=3, wait_s=wait_s)
        if err:
            return err
        time.sleep(float(inspect.get("wait_after_load_seconds") or 2))
        last_url = self._current_url(driver)
        if item_id and item_id in last_url and "/products/detail/" in last_url:
            return ""
        return "打开商品页后仍停在其他页面 当前=%s 目标=%s" % (last_url or "-", product_url)

    def _inspect_price_stock(
        self, driver, inspect: Dict[str, Any], product: Dict[str, Any], item_id: str, product_url: str
    ) -> Tuple[Dict[str, Any], str]:
        scrape = inspect.get("scrape") if isinstance(inspect.get("scrape"), dict) else {}
        self.logger.info("playbook：步骤 检查商品页价格库存 item=%s %s", item_id, self._page_state(driver))
        sold_texts = list(inspect.get("sold_texts") or [])
        if sold_texts:
            self.logger.info("playbook：检查售罄文案 %s", sold_texts)
        if page_has_any_text(driver, sold_texts):
            self.logger.error("playbook：商品页出现售罄文案 item=%s %s", item_id, self._page_state(driver))
            return {}, "商品不可购/已售出 item=%s url=%s" % (item_id, product_url)
        self.logger.info("playbook：开始抓取商品名和价格")
        name = scrape_text(driver, scrape.get("name"), timeout=3, logger=self.logger) if scrape.get("name") else ""
        price = scrape_yen(driver, scrape.get("price"), timeout=3, logger=self.logger)
        if not price:
            price = self._yen_from_product(product)
        if inspect.get("require_price", True) and not price:
            return {}, "商品页未抓到价格 item=%s（请配 inspect.scrape.price）" % item_id
        stock = None
        if scrape.get("stock"):
            stock = scrape_int(driver, scrape.get("stock"), timeout=3, logger=self.logger)
        want = int(product.get("quantity") or 1)
        if stock is not None and stock <= 0:
            return {}, "库存为 0 item=%s" % item_id
        if stock is not None and stock < want:
            return {}, "库存不足 item=%s 需要=%s 页面=%s" % (item_id, want, stock)
        ok_arr, arr_msg = True, ""
        if inspect.get("arrived"):
            ok_arr, arr_msg = wait_arrived(
                driver, inspect.get("arrived"), timeout=8, item_id=item_id, logger=self.logger, step_name="商品页"
            )
            if not ok_arr:
                return {}, arr_msg
        self.logger.info("playbook：价格库存通过 item=%s price=%s stock=%s name=%s", item_id, price, stock, name or "-")
        return {"name": name, "price": price, "stock": stock}, ""

    def _goto_check_cart_page(self, driver, from_page: str, check_cfg: Dict[str, Any], use_cart: bool) -> str:
        from_page = (from_page or "next_page").strip()
        if from_page in ("next_page", "next", "after_add"):
            self.logger.info("playbook：单品 checkCart 使用加购后当前页")
            return ""
        if from_page == "cart":
            url = str(check_cfg.get("cart_url") or self._stage("cart").get("url") or "").strip()
            if url:
                err = self._goto(driver, url, expect="/cart", attempts=3, wait_s=600)
                if err:
                    return err
            return ""
        if from_page == "checkout":
            cart_url = str(check_cfg.get("cart_url") or self._stage("cart").get("url") or "").strip()
            checkout_url = str(check_cfg.get("checkout_url") or "").strip()
            if checkout_url:
                err = self._goto(driver, checkout_url, expect="/shopping", attempts=3, wait_s=600)
                if err:
                    return err
                return ""
            if cart_url:
                err = self._goto(driver, cart_url, expect="/cart", attempts=3, wait_s=600)
                if err:
                    return err
                time.sleep(float(check_cfg.get("wait_after_load_seconds") or 1.5))
            go = check_cfg.get("go_checkout_button") or self._stage("cart").get("checkout_button")
            if go:
                self._pre_click_wait("去结算")
                if not click_first(driver, go, timeout=8, logger=self.logger, what="去结算按钮"):
                    return "多品：未能从购物车点到结算页"
            return ""
        return "未知的 check_cart 来源: %s（single_from/multi_from 用 next_page / cart / checkout）" % from_page

    def _walk_pages(
        self,
        driver,
        stage: Dict[str, Any],
        *,
        item_id: str,
        collect_specs: Dict[str, Any],
        skip_texts: List[str],
        stage_name: str,
        click_last_next: bool = True,
        after_last_arrived: Any = None,
        treat_top_arrived_as_success: bool = False,
        order: Optional[Dict[str, Any]] = None,
        shot_keys: Tuple[str, ...] = (),
        shot_reason: str = "",
        stop_before_click_index: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """走完一个接口下的全部确认页。字段在每一页都试抓，后非空覆盖先前。"""
        pages = normalize_pages(stage, treat_top_arrived_as_success=treat_top_arrived_as_success)
        bag: Dict[str, Any] = {}
        if not pages:
            return "「%s」未配置 pages，也没有可兼容的单页 button/arrived" % stage_name, bag

        def _merge_specs(page: Dict[str, Any]) -> Dict[str, Any]:
            specs = dict(collect_specs or {})
            for blob in (page.get("collect"), page.get("extract")):
                if isinstance(blob, dict):
                    specs.update(blob)
            return specs

        def _shot_if_needed(updated: List[str]) -> str:
            if not order or not shot_keys:
                return ""
            if not any(k in updated for k in shot_keys):
                return ""
            url = self._take_shot_upload(driver, order, shot_reason or (stage_name + " 截图"), notify=False)
            if not url:
                return "%s：截图上传失败（数据页=%s）" % (shot_reason or stage_name, bag.get("_harvest_page") or "-")
            bag["_shot_url"] = url
            return ""

        for i, page in enumerate(pages):
            name = page_label(page, i)
            is_last = i == len(pages) - 1
            self.logger.info("playbook：步骤 %s/%s %s", stage_name, name, self._page_state(driver))
            wait_load = page.get("wait_after_load_seconds")
            if wait_load in (None, ""):
                wait_load = stage.get("wait_after_load_seconds")
            time.sleep(float(wait_load or 1.2))
            self._dismiss_modals(driver, page if page.get("modal_ok") else stage)
            if need_arrived(page):
                arrived = dict(page.get("arrived") or {})
                page_title = str(page.get("title") or "").strip()
                raw_titles = arrived.get("title_contains") or []
                if isinstance(raw_titles, str):
                    raw_titles = [raw_titles]
                titles = [str(x).strip() for x in raw_titles if str(x).strip()]
                if page_title:
                    kept = [x for x in titles if x != page_title]
                    if kept != titles:
                        self.logger.warning(
                            "playbook：%s/%s 忽略与页标题相同的到达标题 %s",
                            stage_name,
                            name,
                            page_title,
                        )
                        arrived["title_contains"] = kept
                ok_arr, arr_msg = wait_arrived(
                    driver,
                    arrived,
                    timeout=float(arrived.get("wait_seconds") or 20),
                    item_id=item_id,
                    logger=self.logger,
                    step_name="%s/%s" % (stage_name, name),
                )
                if not ok_arr:
                    return arr_msg, bag
            page_skip = list(page.get("skip_order_texts") or []) + list(skip_texts or [])
            if page_has_any_text(driver, page_skip):
                return "「%s/%s」出现需人工处理文案 URL=%s" % (stage_name, name, driver.current_url or ""), bag
            for box in list(page.get("checkboxes") or []):
                loc = box.get("locators") if isinstance(box, dict) and "locators" in box else box
                required = True if not isinstance(box, dict) else box.get("must_check", True)
                ok_box = ensure_checked(driver, loc, timeout=4, logger=self.logger)
                if required and not ok_box:
                    return "「%s/%s」未能勾选确认项" % (stage_name, name), bag
            updated = harvest(driver, _merge_specs(page), bag, logger=self.logger, page_name="%s/%s" % (stage_name, name))
            if updated:
                bag["_harvest_page"] = name
            shot_err = _shot_if_needed(updated)
            if shot_err:
                return shot_err, bag
            nxt = page.get("next_button") or page.get("button")
            if stop_before_click_index is not None and i == int(stop_before_click_index):
                bag["_dry_run_stop_page"] = name
                bag["_dry_run_stop_url"] = getattr(driver, "current_url", "") or ""
                if not has_action(nxt):
                    return "dry-run：付款页「%s」未配置下一步按钮" % name, bag
                el = find_first(driver, nxt, timeout=8, logger=self.logger, what="%s/%s 付款按钮" % (stage_name, name))
                bag["_dry_run_button_found"] = el is not None
                if el is None:
                    return (
                        "dry-run：已到付款页「%s」但未找到下单按钮 URL=%s"
                        % (name, bag["_dry_run_stop_url"]),
                        bag,
                    )
                self.logger.info(
                    "playbook：dry-run 已探测到付款按钮（未点击）page=%s URL=%s",
                    name,
                    bag["_dry_run_stop_url"],
                )
                bag["_dry_run_stopped"] = True
                return "", bag
            should_click = has_action(nxt) and (not is_last or click_last_next)
            if not is_last and not has_action(nxt):
                return "「%s/%s」没有下一步按钮，无法进入后续页" % (stage_name, name), bag
            if is_last and click_last_next and not has_action(nxt):
                return "「%s」最后一页没有确定/下一步按钮" % stage_name, bag
            if not should_click:
                continue
            self._pre_click_wait("%s/%s" % (stage_name, name))
            self.logger.info("playbook：点击下一步 %s/%s %s", stage_name, name, self._page_state(driver))
            if not click_first(driver, nxt, timeout=8, logger=self.logger, what="%s/%s 下一步按钮" % (stage_name, name)):
                self.logger.error("playbook：%s/%s 点击下一步失败 %s", stage_name, name, self._page_state(driver))
                return "「%s/%s」点击下一步失败" % (stage_name, name), bag
            self.logger.info("playbook：已点击下一步 %s/%s", stage_name, name)
            wait_click = page.get("wait_after_click_seconds")
            if wait_click in (None, ""):
                wait_click = stage.get("wait_after_click_seconds")
            time.sleep(float(wait_click or 2))
            self._dismiss_modals(driver, page if page.get("modal_ok") else stage)

        if click_last_next:
            wait_err = self._wait_after_purchase(
                driver,
                order,
                after_last_arrived,
                item_id=item_id,
                stage_name=stage_name,
            )
            if wait_err:
                return wait_err, bag
            updated = harvest(
                driver,
                collect_specs or {},
                bag,
                logger=self.logger,
                page_name=stage_name + "/成功页",
            )
            if updated:
                bag["_harvest_page"] = "成功页"
            shot_err = _shot_if_needed(updated)
            if shot_err:
                return shot_err, bag
        return "", bag

    def _threeds_cfg(self) -> Dict[str, Any]:
        return self._stage("threeds")

    def _threeds_poll_seconds(self) -> float:
        try:
            sec = float(self._threeds_cfg().get("poll_seconds") or 10)
        except (TypeError, ValueError):
            sec = 10.0
        return max(3.0, sec)

    def _threeds_url_hints(self) -> List[str]:
        raw = self._threeds_cfg().get("detect_urls")
        hints = [str(x).strip().lower() for x in (raw or []) if str(x).strip()]
        if hints:
            return hints
        return ["3ds", "3dsmethod", "acs-jcn.dnp-cdms.jp", "idpassword_receive"]

    def _threeds_texts(self) -> List[str]:
        raw = self._threeds_cfg().get("detect_texts") or []
        return [str(x).strip() for x in raw if str(x).strip()]

    def _current_url(self, driver) -> str:
        try:
            return (driver.current_url or "").strip()
        except Exception:
            return ""

    def _is_threeds_page(self, driver) -> bool:
        url = self._current_url(driver).lower()
        if any(x in url for x in self._threeds_url_hints()):
            return True
        texts = self._threeds_texts()
        return bool(texts) and page_has_any_text(driver, texts)

    def _purchase_fail_now(self, driver) -> str:
        cfg = self._stage("confirm_pay")
        urls = [str(x).strip() for x in (cfg.get("fail_urls") or []) if str(x).strip()]
        texts = [str(x).strip() for x in (cfg.get("fail_texts") or []) if str(x).strip()]
        cur = self._current_url(driver)
        if urls and any(x in cur for x in urls):
            self.logger.error("playbook：确认支付进入失败页 %s", self._page_state(driver))
            return "确认支付进入失败页 %s" % self._page_state(driver)
        if texts and page_has_any_text(driver, texts):
            self.logger.error("playbook：确认支付出现失败文案 %s", self._page_state(driver))
            return "确认支付出现失败文案 %s" % self._page_state(driver)
        return ""

    def _success_arrived_now(self, driver, arrived: Any, item_id: str) -> bool:
        if not has_configured_arrived(arrived):
            return False
        ok, _msg = wait_arrived(
            driver,
            arrived,
            timeout=1.0,
            item_id=item_id,
            logger=None,
            step_name="",
        )
        return bool(ok)

    def _focus_pay_window(self, driver, arrived: Any, item_id: str) -> None:
        try:
            handles = list(driver.window_handles or [])
            current = driver.current_window_handle
        except Exception:
            return
        success_handle = ""
        threeds_handle = ""
        for handle in handles:
            try:
                driver.switch_to.window(handle)
            except Exception:
                continue
            if self._success_arrived_now(driver, arrived, item_id):
                success_handle = handle
                break
            if self._is_threeds_page(driver):
                threeds_handle = handle
        target = success_handle or threeds_handle or current
        try:
            driver.switch_to.window(target)
        except Exception:
            pass

    def _notify_threeds(self, order: Optional[Dict[str, Any]]) -> None:
        from src.utils.dev_test import skip_feishu

        if not order:
            return
        if skip_feishu(self.config):
            self.logger.info("playbook：测试模式，跳过 3DS 飞书提醒")
            return
        try:
            self.feishu_notifier.notify_order_issue(
                order.get("order_id", "未知"),
                [
                    "浏览器已进入银行卡 3DS。",
                    "如页面要求验证码，请把飞书群里这一单的验证码填进当前页面。",
                    "程序已停止其它操作，每 %s 秒检查一次，直到出现成功页。这一步先不建工单。"
                    % int(self._threeds_poll_seconds()),
                ],
                user_id=order.get("user_id"),
                extra="3DS 等待中，不跳过本单",
            )
        except Exception as e:
            self.logger.warning("playbook：3DS 飞书提醒失败: %s", e)

    def _wait_after_purchase(
        self,
        driver,
        order: Optional[Dict[str, Any]],
        arrived: Any,
        *,
        item_id: str,
        stage_name: str,
    ) -> str:
        """点完支付后继续等成功页。进入 3DS 后不跳过，每 10 秒检查一次。"""
        timeout = 90.0
        if isinstance(arrived, dict) and arrived.get("wait_seconds") not in (None, ""):
            try:
                timeout = float(arrived.get("wait_seconds") or 90)
            except (TypeError, ValueError):
                timeout = 90.0
        timeout = max(15.0, timeout)
        poll = self._threeds_poll_seconds()
        end = time.time() + timeout
        waiting_3ds = False
        notified = False
        configured = has_configured_arrived(arrived)
        self.logger.info(
            "playbook：点完支付后继续等待成功页 timeout=%.0fs 3ds_poll=%.0fs configured=%s %s",
            timeout,
            poll,
            configured,
            self._page_state(driver),
        )
        while True:
            self._focus_pay_window(driver, arrived, item_id)
            if configured and self._success_arrived_now(driver, arrived, item_id):
                self.logger.info("playbook：已到达成功页 %s", self._page_state(driver))
                return ""
            fail_msg = self._purchase_fail_now(driver)
            if fail_msg:
                return fail_msg
            if self._is_threeds_page(driver):
                if not waiting_3ds:
                    waiting_3ds = True
                    self.logger.warning(
                        "playbook：进入 3DS，停止其它操作并待机，每 %.0f 秒检查成功页 %s",
                        poll,
                        self._page_state(driver),
                    )
                if not notified:
                    notified = True
                    self._notify_threeds(order)
                time.sleep(poll)
                continue
            if waiting_3ds:
                self.logger.info(
                    "playbook：3DS 待机中，尚未看到成功页，%.0f 秒后再检查 %s",
                    poll,
                    self._page_state(driver),
                )
                time.sleep(poll)
                self._focus_pay_window(driver, arrived, item_id)
                if self._is_threeds_page(driver):
                    continue
                if configured and self._success_arrived_now(driver, arrived, item_id):
                    self.logger.info("playbook：已到达成功页 %s", self._page_state(driver))
                    return ""
                fail_msg = self._purchase_fail_now(driver)
                if fail_msg:
                    return fail_msg
                if not configured:
                    return "未配置「%s成功页」到达校验，3DS 结束后仍无法确认成功 %s" % (
                        stage_name,
                        self._page_state(driver),
                    )
                continue
            if time.time() >= end:
                if not configured:
                    return "未配置「%s成功页」到达校验，已继续等待 %.0f 秒 %s" % (
                        stage_name,
                        timeout,
                        self._page_state(driver),
                    )
                return "「%s成功页」到达校验失败 %s" % (stage_name, self._page_state(driver))
            time.sleep(1.0)

    def _added_cart(self, order: Dict[str, Any], row: Dict[str, Any], store_name: str, use_curl: bool) -> Tuple[bool, str]:
        product = dict(row.get("product") or {})
        product["goods_no"] = row.get("goods_no")
        product["shop_id"] = store_name
        product["quantity"] = int(row.get("quantity") or 1)
        product["price"] = row.get("price")
        product["name"] = row.get("name")
        try:
            return send_added_cart_callback(
                order, product, config=self.config, is_lack=0, is_limit=0, use_curl=use_curl
            )
        except Exception as e:
            return False, str(e)

    def _fail(self, order: Dict[str, Any], messages: List[str], reason: str, *, attach_page: bool = True) -> None:
        msgs = list(messages or [])
        if attach_page:
            msgs.extend(self._page_evidence(order, reason or "异常页"))
        self._handle_order_issue(order, msgs, reason=reason)

    def _page_evidence(self, order: Dict[str, Any], reason: str) -> List[str]:
        """未到预期页时上传截图和 HTML，飞书只放链接，避免正文超长。"""
        out: List[str] = []
        try:
            driver = self.browser_manager.get_driver()
        except Exception:
            driver = None
        if driver is None:
            return out
        try:
            out.append("当前URL: %s" % ((driver.current_url or "").strip() or "-"))
        except Exception:
            pass
        shot = self._take_shot_upload(driver, order, reason, notify=False)
        if shot:
            out.append("页面截图: %s" % shot)
        else:
            out.append("页面截图: 上传失败")
        html_url = self._upload_page_html(driver, order)
        if html_url:
            out.append("页面HTML: %s" % html_url)
        else:
            out.append("页面HTML: 上传失败")
        return out

    def _upload_page_html(self, driver, order: Dict[str, Any]) -> Optional[str]:
        if self._is_dry_run():
            return "https://example.local/playbook/dryrun.html"
        path = None
        try:
            html = driver.page_source or ""
            fd, path = tempfile.mkstemp(suffix=".html")
            os.close(fd)
            with open(path, "w", encoding="utf-8", errors="replace") as f:
                f.write(html)
            return upload_screenshot_get_url(path, self.config)
        except Exception as e:
            self.logger.warning("playbook：上传页面 HTML 失败 order=%s err=%s", order.get("order_id", "未知"), e)
            return None
        finally:
            if path:
                try:
                    os.remove(path)
                except Exception:
                    pass

    def _take_shot_upload(self, driver, order: Dict[str, Any], reason: str, *, notify: bool = True) -> Optional[str]:
        if self._is_dry_run():
            return "https://example.local/playbook/dryrun.png"
        path = None
        try:
            path = take_full_page_screenshot(driver)
            url = upload_screenshot_get_url(path, self.config)
            if not url:
                if notify:
                    self._fail(order, ["%s：截图上传失败" % reason], "截图", attach_page=False)
                return None
            return url
        except Exception as e:
            if notify:
                self._fail(order, ["%s：截图异常 %s" % (reason, e)], "截图", attach_page=False)
            return None
        finally:
            if path:
                try:
                    os.remove(path)
                except Exception:
                    pass

    def _store_name(self, ident: Dict[str, Any]) -> str:
        return str(
            self.config.get("_playbook_store_name")
            or ident.get("store_name")
            or self.pb.get("store_name")
            or (self.config.get("_site") or {}).get("id")
            or "playbook"
        ).strip()

    def _goods_no_mismatch(self, ident: Dict[str, Any], product: Dict[str, Any], item_id: str) -> str:
        if not ident.get("match_goods_no_to_item_id"):
            return ""
        goods_no = str(product.get("goods_no") or product.get("no") or "").strip()
        if goods_no and goods_no != item_id:
            return "订单 GoodsNo 与商品链接 ID 不一致。GoodsNo=%s item=%s" % (goods_no, item_id)
        return ""

    def _goods_no(self, ident: Dict[str, Any], product: Dict[str, Any], item_id: str) -> str:
        mode = str(ident.get("goods_no_source") or "item_id")
        if mode == "item_id":
            return item_id
        return str(product.get("goods_no") or product.get("no") or item_id).strip()

    def _maybe_login(self) -> None:
        login_pb = self._stage("login")
        if login_pb.get("enabled") is False:
            return
        cfg_login = self.config.get("login") if isinstance(self.config.get("login"), dict) else {}
        email = str(cfg_login.get("email") or "").strip()
        password = str(cfg_login.get("password") or "").strip()
        driver = self.browser_manager.get_driver()
        url = str(login_pb.get("url") or (self.config.get("_site") or {}).get("manual_login_url") or "").strip()
        hints = [str(x) for x in (login_pb.get("login_url_contains") or []) if x]
        logged_hints = [str(x) for x in (login_pb.get("logged_in_url_contains") or []) if x]
        logged_sel = login_pb.get("logged_in_indicator")
        cur = (driver.current_url or "") if driver else ""
        if logged_sel and find_first(driver, logged_sel, timeout=1.5, logger=self.logger) is not None:
            self.logger.info("playbook：已登录，跳过自动登录")
            return
        if logged_hints and any(h in cur for h in logged_hints):
            return
        if url:
            self._goto(driver, url, expect="", attempts=3, wait_s=600)
            time.sleep(float(login_pb.get("wait_after_open_seconds") or 2))
            cur = driver.current_url or ""
            if logged_sel and find_first(driver, logged_sel, timeout=2, logger=self.logger) is not None:
                self.logger.info("playbook：打开站点后已登录")
                return
            if hints and not any(h in cur for h in hints):
                if find_first(driver, login_pb.get("username"), timeout=2, logger=self.logger) is None:
                    if login_pb.get("require_logged_in"):
                        raise RuntimeError("未看到已登录标记，请先在该站点浏览器手动登录")
                    self.logger.info("playbook：未出现登录表单，假定会话仍有效")
                    return
        if not email or not password:
            if login_pb.get("require_logged_in"):
                raise RuntimeError("未登录，请先在该站点浏览器手动登录")
            self.logger.warning("playbook：config.yaml 未填 login.email/password，请手动登录")
            return
        if login_pb.get("username") and not fill_first(
            driver, login_pb.get("username"), email, timeout=8, logger=self.logger
        ):
            raise RuntimeError("找不到用户名输入框")
        if login_pb.get("submit_after_username") and login_pb.get("submit"):
            click_first(driver, login_pb.get("submit"), timeout=5, logger=self.logger)
            time.sleep(1.2)
        if login_pb.get("password") and not fill_first(
            driver, login_pb.get("password"), password, timeout=8, logger=self.logger
        ):
            raise RuntimeError("找不到密码输入框")
        if login_pb.get("submit"):
            click_first(driver, login_pb.get("submit"), timeout=5, logger=self.logger)
        time.sleep(float(login_pb.get("wait_after_submit_seconds") or 3))

    def _maybe_clear_cart(self) -> None:
        cart = self._stage("cart")
        if not cart.get("enabled"):
            return
        url = str(cart.get("url") or "").strip()
        if url:
            err = self._goto(self.browser_manager.get_driver(), url, expect="/cart", attempts=3, wait_s=600)
            if err:
                raise RuntimeError(err)
            time.sleep(float(cart.get("wait_after_load_seconds") or 2))
        driver = self.browser_manager.get_driver()
        empty_texts = [str(x) for x in (cart.get("empty_texts") or []) if x]
        accept_confirm = cart.get("accept_browser_confirm") is True
        if accept_confirm:
            accept_browser_alert(driver, self.logger)
        if page_has_any_text(driver, empty_texts):
            return
        if cart.get("clear_all") and click_first(
            driver,
            cart.get("clear_all"),
            timeout=6,
            logger=self.logger,
            accept_browser_confirm=accept_confirm,
        ):
            if accept_confirm:
                accept_browser_alert(driver, self.logger)
            time.sleep(float(cart.get("wait_after_clear_seconds") or 1.5))
            return
        remove = cart.get("clear_item")
        if not remove:
            raise RuntimeError("已开启清车但未配置 clear_all / clear_item")
        for _ in range(int(cart.get("max_item_removes") or 30)):
            if accept_confirm:
                accept_browser_alert(driver, self.logger)
            if page_has_any_text(driver, empty_texts):
                return
            clicked = click_first(
                driver,
                remove,
                timeout=2,
                logger=self.logger,
                accept_browser_confirm=accept_confirm,
            )
            if accept_confirm:
                accept_browser_alert(driver, self.logger)
            if not clicked:
                break
            time.sleep(float(cart.get("wait_after_clear_seconds") or 1.0))
            driver = self.browser_manager.get_driver()
        if accept_confirm:
            accept_browser_alert(driver, self.logger)
        if url:
            err = self._goto(driver, url, expect="/cart", attempts=3, wait_s=600)
            if err:
                raise RuntimeError(err)
            time.sleep(float(cart.get("wait_after_load_seconds") or 2))
            driver = self.browser_manager.get_driver()
        if empty_texts and page_has_any_text(driver, empty_texts):
            return
        raise RuntimeError("清空购物车后仍有商品")

    def _clear_cart_quietly(self, order: Dict[str, Any]) -> None:
        try:
            self._maybe_clear_cart()
            self.logger.info("playbook：订单结束已清空购物车 order=%s", order.get("order_id", "未知"))
        except Exception as e:
            self.logger.warning("playbook：订单结束清空购物车失败 order=%s err=%s", order.get("order_id", "未知"), e)

    def _reject_multi_shop_cart(self) -> str:
        cart = self._stage("cart")
        cfg = cart.get("multi_shop") if isinstance(cart.get("multi_shop"), dict) else {}
        if not cfg.get("enabled"):
            return ""
        url = str(cart.get("url") or "").strip()
        if url:
            err = self._goto(self.browser_manager.get_driver(), url, expect="/cart", attempts=3, wait_s=600)
            if err:
                return err
            time.sleep(float(cart.get("wait_after_load_seconds") or 2))
        driver = self.browser_manager.get_driver()
        loc = cfg.get("shop_cart") or cart.get("checkout_button")
        shops = find_all(driver, loc, timeout=4, logger=self.logger) if loc else []
        limit = int(cfg.get("max_shops") or 1)
        if len(shops) > limit:
            return "购物车出现多个店铺，整单跳过 店铺数=%s" % len(shops)
        self.logger.info("playbook：购物车店铺数=%s", len(shops))
        return ""

    def _check_spec(self, driver, product: Dict[str, Any], spec_cfg: Dict[str, Any]) -> Tuple[bool, str]:
        want = str(product.get("variant_id") or product.get("spec") or product.get("sku") or "").strip()
        if not want:
            return True, ""
        el = find_first(driver, spec_cfg.get("option"), timeout=float(spec_cfg.get("wait_seconds") or 5), logger=self.logger)
        if el is None:
            return False, "规格校验开启但未找到规格控件"
        shown = " ".join((el.text or "").split())
        if want and shown and want not in shown:
            return False, "规格不一致 期望=%s 页面=%s" % (want, shown)
        return True, ""

    def _detect_sold_via_api(self, item_id: str, product_url: str) -> str:
        api = self._stage("item_api")
        if not api.get("enabled"):
            return ""
        tpl = str(api.get("url_template") or "").strip()
        if not tpl:
            return ""
        url = tpl.replace("{item_id}", item_id)
        sold_status = [str(x).upper() for x in (api.get("sold_status_values") or ["SOLD"])]
        try:
            import requests

            r = requests.get(url, timeout=float(api.get("timeout_seconds") or 12))
            data = r.json() if r.ok else {}
        except Exception as e:
            self.logger.warning("playbook：商品 API 失败，改走页面判断: %s", e)
            return ""
        st = str((data or {}).get(str(api.get("status_field") or "status")) or "").upper()
        if st in sold_status:
            return "商品已售出（API status=%s） item=%s url=%s" % (st, item_id, product_url)
        return ""

    def _extract_item_id(self, url: str) -> str:
        ident = self._stage("identity")
        pattern = str(ident.get("item_id_regex") or "").strip()
        if pattern:
            try:
                m = re.search(pattern, url or "")
                if m:
                    if m.lastindex:
                        return str(m.group(1) or m.group(0))
                    return str(m.group(0))
            except Exception:
                pass
        path = urlparse(url or "").path.rstrip("/")
        parts = [p for p in path.split("/") if p]
        if "item" in parts:
            i = parts.index("item")
            if i + 1 < len(parts):
                return parts[i + 1]
        qs = urlparse(url or "").query
        for kv in qs.split("&"):
            if kv.startswith("item_id="):
                return kv.split("=", 1)[-1]
        return parts[-1] if parts else ""

    def _yen_from_product(self, product: Dict[str, Any]) -> Optional[int]:
        for k in ("price", "unit_price", "amount"):
            n = parse_int(str(product.get(k) if product.get(k) is not None else ""))
            if n and n > 0:
                return n
        return None

    def _dismiss_modals(self, driver, cfg: Dict[str, Any]) -> None:
        modal = cfg.get("modal_ok") if isinstance(cfg, dict) else None
        if not modal:
            return
        for _ in range(3):
            if click_first(driver, modal, timeout=2.0, logger=self.logger, what="弹窗确认按钮"):
                time.sleep(0.5)
            else:
                break

    def _pre_click_wait(self, action: str) -> None:
        pay = self.config.get("payment") or {}
        rng = pay.get("pre_click_wait_seconds_range") or [0.7, 1.8]
        try:
            mn, mx = float(rng[0]), float(rng[1])
        except Exception:
            mn, mx = 0.7, 1.8
        if mx <= 0:
            return
        sec = random.uniform(max(0.0, mn), max(0.0, mx))
        self.logger.info("关键点击前随机等待 %.2f 秒（%s）", sec, action)
        time.sleep(sec)

    def _handle_order_issue(self, order: Dict[str, Any], messages: List[str], reason: str = "") -> None:
        order_id = order.get("order_id", "未知")
        user_id = order.get("user_id")
        if not messages:
            return
        if reason:
            self.logger.warning("订单 %s %s:", order_id, reason)
        for msg in messages:
            self.logger.warning("  - %s", msg)
        try:
            self.ticket_creator.create_ticket(order_id, messages, user_id=user_id)
        except Exception as e:
            self.logger.error("创建工单失败: %s", e)
        try:
            extra = (reason + "，已创建工单。") if reason else "已创建工单。"
            self.feishu_notifier.notify_order_issue(order_id, messages, user_id=user_id, extra=extra)
        except Exception as e:
            self.logger.warning("飞书提醒失败: %s", e)

    def _summary(
        self,
        order: Dict[str, Any],
        *,
        success: bool = False,
        failure_reason: str = "",
        check_cart_requested: bool = False,
        check_cart_response: str = "未请求",
        add_no_requested: bool = False,
        add_no_response: str = "未请求",
        update_errors: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "order_no": str(order.get("order_no") or order.get("order_id") or ""),
            "success": success,
            "payment_method": "playbook",
            "failure_reason": failure_reason,
            "check_cart_requested": check_cart_requested,
            "check_cart_response": check_cart_response,
            "add_no_requested": add_no_requested,
            "add_no_response": add_no_response,
            "update_errors": update_errors or [],
        }
