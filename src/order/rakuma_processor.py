# -*- coding: utf-8 -*-
"""
rakuma（fril.jp）写死下单：
- 商品页有 div.item__icon.request-required（すぐに購入可）→ 直购
- 没有该标记 → 先購入申請，入等待队列，之后回看；通过后再买
选择器按已跑通的直购页和申请页 HTML 固定，不读 playbook YAML。
"""

from __future__ import annotations

import html
import logging
import re
import time
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from selenium.webdriver.common.by import By

from src.browser.browser_manager import BrowserManager
from src.notification.feishu_notifier import FeishuNotifier
from src.order.add_no_callback import send_add_no_callback
from src.order.add_order_log import send_add_order_log_simple
from src.order.added_cart_callback import send_added_cart_callback
from src.order.cancel_order import send_cancel_order_simple
from src.order.create_work_order import send_create_work_order, work_order_title
from src.order.rakuma_request_store import RakumaRequestStore
from src.order.update_goods_no_callback import send_update_goods_no_callback
from src.payment.confirm_page_verifier import (
    check_cart_goods_simple,
    screenshot_url_or_placeholder,
    take_full_page_screenshot,
    upload_screenshot_get_url,
)
from src.utils.logger import LoggerMixin

_ITEM_ID_RE = re.compile(
    r"(?:item\.fril\.jp/|/item/|item_id=)([A-Za-z0-9_-]+)", re.IGNORECASE
)
_YEN_RE = re.compile(r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)")
_NUMERIC_ITEM_RE = re.compile(r"img\.fril\.jp/img/(\d+)/", re.IGNORECASE)
GREETING_TEXT = (
    "このたびは商品を購入させていただきました、ラクマ公認　購入代行サービスJPGOODBUYでございます。\n"
    "JPGOODBUYでは、ラクマを利用できない海外在住のお客さまのために、商品を代理で購入し発送するサービスを運営しております。\n"
    " お取引の手順は普段と変わりません。よろしくお願いいたします。 \n"
    "ラクマ公認　購入代行サービスJPGOODBUY詳細につきましては、プロフィール文をご確認いただけますと幸いです。\n"
    "お取引にご不明点等ございましたらお気軽にお知らせくださいませ。"
)
GREETING_RETRY = 3
_TITLE_PUNCT_RE = re.compile(
    r"[\s　\-_/~～・･·.,，。、:：;；'\"“”‘’【】\[\]()（）「」『』!！?？＋+]+"
)
_GENERIC_TITLE_RE = re.compile(
    r"^(ラクマ|楽天ラクマ|rakuten rakuma|商品の購入|このサイトにアクセスできません)$",
    re.IGNORECASE,
)

STORE_NAME = "rakuma"
CREDIT_CARD = "GMO2167"
LOGIN_URL = "https://fril.jp/"
REQUEST_TIMEOUT_HOURS = 48
THREEDS_POLL_SECONDS = 10
_CARD_LAST4_RE = re.compile(
    r"(?:Master|Visa|JCB|AMEX|Diners|American Express)?\s*\*{2,}\s*(\d{4})",
    re.IGNORECASE,
)
SOLD_TEXTS = ("売り切れました", "コピーして出品する")
DELETED_PAGE_TEXTS = (
    "お探しのページは見つかりませんでした",
    "アドレスが間違っているか、ページが移動した可能性があります",
)
DELETED_CANCEL_REASON = "商品页已删除或不存在"
DELETED_USER_LOG = (
    "该商品页面已不存在，卖家可能已下架或删除商品。"
)
DELETED_TICKET_TITLE = "您的rakuma订单商品已下架，无法购买"
TIMEOUT_TICKET_TITLE = "您的rakuma订单购买申请超时，无法购买"
TIMEOUT_USER_TEXT = "该订单的购买申请已超过48小时，卖家未同意申请。"
TICKET_REFUND_OK = "已为您删单退款。"
TICKET_REFUND_FAIL = "自动删单退款尚未成功，客服将尽快处理。"
RESTRICT_TEXTS = (
    "アカウントが制限されています",
    "購入ができるユーザーが制限されています",
)
THREEDS_TEXTS = (
    "ワンタイムパスワード",
    "ご購入のための本人確認",
    "本人認証",
    "3Dセキュア",
    "3-D Secure",
)
THREEDS_URLS = ("acs-jcn.dnp-cdms.jp", "idpassword_receive")
SUCCESS_TEXTS = (
    "クレジットカード払いを受け付けました",
    "購入が完了",
    "取引が始まりました",
)
PAY_FAIL_TEXTS = (
    "カード決済の受付に失敗しました",
    "支払い方法を選択しなおしてください",
)
REQUEST_APPLY_USER_LOG = (
    "该订单需要申请购买，已为您申请，卖家同意申请后，将自动为您购买。——rakuma自动下单试行版"
)


def extract_rakuma_item_id(url: str) -> str:
    m = _ITEM_ID_RE.search(url or "")
    return m.group(1) if m else ""


def _norm_title(raw: Any) -> str:
    text = html.unescape(str(raw or ""))
    text = unicodedata.normalize("NFKC", text)
    for sep in ("｜", "|"):
        if sep in text:
            text = text.split(sep)[0]
    return " ".join(text.split()).strip()


def _compact_title(raw: Any) -> str:
    return _TITLE_PUNCT_RE.sub("", _norm_title(raw)).casefold()


def _titles_match(expected: Any, page: Any) -> bool:
    """标题去掉空格、全角和标点后比对。允许一边是另一边的主要部分，避免符号差异误杀。"""
    left, right = _compact_title(expected), _compact_title(page)
    if not left or not right:
        return False
    if left == right:
        return True
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    if len(short) < 8 or short not in long:
        return False
    return len(short) / len(long) >= 0.6


def _yen_int(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    m = _YEN_RE.search(str(raw).replace("¥", "").replace("円", ""))
    if not m:
        return None
    try:
        n = int(m.group(1).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


class RakumaOrderProcessor(LoggerMixin):
    def __init__(self, config: Dict[str, Any], browser_manager: BrowserManager):
        self.config = config
        self.browser_manager = browser_manager
        self.feishu_notifier = FeishuNotifier(config)
        self.request_store = RakumaRequestStore(config)
        self._numeric_item_id = ""
        self._attach_site_log()

    def _attach_site_log(self) -> None:
        site_id = str((self.config.get("_site") or {}).get("id") or "rakuma").strip() or "rakuma"
        try:
            from src.utils.site_logging import attach_site_file_logger, site_log_path

            attach_site_file_logger(site_id, self.config)
            self.logger.setLevel(logging.INFO)
            self.logger.info("rakuma：站点日志已接入 file=%s", site_log_path(site_id, self.config))
        except Exception as e:
            self.logger.warning("rakuma：接入站点日志失败: %s", e)

    def _is_dry_run(self) -> bool:
        if self.config.get("_playbook_dry_run") or self.config.get("_rakuma_dry_run"):
            return True
        from src.utils.dev_test import stop_before_purchase

        return bool(stop_before_purchase(self.config))

    def _page_state(self, driver) -> str:
        try:
            return "url=%s" % ((driver.current_url or "").strip(),)
        except Exception:
            return "url=-"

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
        request_waiting: bool = False,
    ) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "order_no": str(order.get("order_no") or order.get("order_id") or ""),
            "success": success,
            "payment_method": "rakuma_creditcard",
            "failure_reason": failure_reason,
            "check_cart_requested": check_cart_requested,
            "check_cart_response": check_cart_response,
            "add_no_requested": add_no_requested,
            "add_no_response": add_no_response,
            "update_errors": update_errors or [],
        }
        if request_waiting:
            d["request_waiting"] = True
        return d

    def _send_work_order(self, order: Dict[str, Any], title: str, content: str, scene: str) -> str:
        """给用户建工单，返回写进飞书的结果说明。"""
        if self._is_dry_run():
            self.logger.info("rakuma：试运行，跳过工单 order=%s", order.get("order_id"))
            return "试运行未建工单"
        use_curl = bool((self.config.get("order_api") or {}).get("use_curl_for_order_api", True))
        try:
            ok, msg = send_create_work_order(
                order,
                work_order_title(order, title),
                content,
                self.config,
                scene=scene,
                use_curl=use_curl,
            )
        except Exception as e:
            ok, msg = False, "调用异常: %s" % e
        if ok:
            return "此前已创建工单" if msg == "already_sent" else "已创建工单"
        self.logger.error("rakuma：创建工单失败 order=%s err=%s", order.get("order_id"), msg)
        return "工单发送失败: %s" % (msg or "-")

    def _cancel_work_order(
        self,
        order: Dict[str, Any],
        title: str,
        text: str,
        product_url: str,
        scene: str,
        cancel_ok: bool,
        cancel_err: str,
    ) -> str:
        if not cancel_ok and self._cancel_blocked_need_human(cancel_err):
            self.logger.info(
                "rakuma：订单当前状态不允许自动取消，不给用户建工单 order=%s",
                order.get("order_id"),
            )
            return "订单状态不允许自动取消，未建工单"
        lines = [text]
        if product_url:
            lines.append("商品链接：%s" % product_url)
        lines.append(TICKET_REFUND_OK if cancel_ok else TICKET_REFUND_FAIL)
        return self._send_work_order(order, title, "\n".join(lines), scene)

    def _fail(
        self,
        order: Dict[str, Any],
        messages: List[str],
        reason: str,
        ticket_note: str = "",
    ) -> None:
        order_id = order.get("order_id", "未知")
        user_id = order.get("user_id")
        self.logger.warning("rakuma：订单 %s %s", order_id, reason)
        for msg in messages:
            self.logger.warning("  - %s", msg)
        from src.utils.dev_test import skip_feishu

        if skip_feishu(self.config):
            self.logger.info("rakuma：测试模式，跳过飞书")
            return
        try:
            note = ticket_note or "未建工单，请人工处理"
            extra = "%s，%s。" % (reason, note) if reason else "%s。" % note
            self.feishu_notifier.notify_order_issue(
                order_id, messages, user_id=user_id, extra=extra
            )
        except Exception as e:
            self.logger.warning("飞书提醒失败: %s", e)

    def process_order(self, order: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        order_id = order.get("order_id", "未知")
        products: List[Dict[str, Any]] = list(order.get("products") or [])
        self.logger.info(
            "rakuma：开始订单 %s，商品数 %s dry_run=%s",
            order_id,
            len(products),
            self._is_dry_run(),
        )
        if not products:
            return False, self._summary(order, failure_reason="订单无商品")
        if len(products) > 1:
            self.logger.warning("rakuma 按单商品处理，本单含 %s 个商品，仅处理第一个", len(products))

        self._numeric_item_id = ""
        product = products[0]
        product_url = str(product.get("url") or "").strip()
        item_id = extract_rakuma_item_id(product_url)
        if not product_url or not item_id:
            msg = "无法从商品 URL 解析 rakuma 商品: %s" % product_url
            self._fail(order, [msg], "商品URL")
            return False, self._summary(order, failure_reason=msg)

        try:
            logged_in = self._ensure_login()
        except Exception as e:
            msg = "登录检查失败: %s" % e
            self._fail(order, [msg], "登录")
            return False, self._summary(order, failure_reason=msg)
        if not logged_in:
            msg = "rakuma 未登录，已停止本单。请先在该站点浏览器里登录后再跑。"
            self._fail(order, [msg], "登录")
            return False, self._summary(order, failure_reason=msg)

        driver = self.browser_manager.get_driver()
        if not self._open_product_page(driver, product_url, item_id):
            msg = "商品页未打开 %s" % self._page_state(driver)
            self._fail(order, [msg, product_url], "商品页")
            return False, self._summary(order, failure_reason=msg)

        if self._is_deleted_item_page(driver):
            return self._handle_deleted_item(order, item_id, product_url)

        mismatch = self._product_mismatch(driver, product, item_id)
        if mismatch:
            self._fail(order, [mismatch], "商品核对")
            return False, self._summary(order, failure_reason=mismatch)
        self._remember_title(order, self._product_title(driver))
        self._numeric_item_id = self._read_numeric_item_id(driver)
        if self._numeric_item_id:
            self.logger.info("rakuma：商品数字ID=%s", self._numeric_item_id)

        page_src = driver.page_source or ""
        btn = self._buy_button(driver)
        btn_text = self._el_text(btn)
        approved = "取引ページへ" in btn_text
        if (not approved) and self._page_has_any(page_src, SOLD_TEXTS):
            msg = "商品不可购/已售出 item=%s url=%s" % (item_id, product_url)
            if not self._is_dry_run():
                self.request_store.consume(str(order_id), "sold", msg)
            self._fail(order, [msg], "售罄")
            return False, self._summary(order, failure_reason=msg)

        name = self._product_name(driver) or str(product.get("name") or item_id)
        page_price = self._product_price(driver)
        self.logger.info("rakuma：商品页 name=%s price=%s %s", name, page_price or "-", self._page_state(driver))

        has_direct = self._has_direct_buy_icon(driver)
        self.logger.info(
            "rakuma：商品页判断 すぐに購入可=%s 按钮=%s",
            has_direct,
            btn_text or "-",
        )

        if approved:
            self.logger.info("rakuma：申请已通过，点击取引ページへ item=%s", item_id)
            self._click(driver, btn, "取引ページへ")
            time.sleep(3)
            if not self._wait_payment_page(driver, 30):
                msg = "点击取引ページへ后未进入付款页 %s" % self._page_state(driver)
                self._fail(order, [msg], "付款页")
                return False, self._summary(order, failure_reason=msg)
            return self._pay_from_checkout(
                order, product, driver, item_id, product_url, name, page_price
            )

        if "購入申請中" in btn_text:
            expired = self._expire_request_if_needed(order, item_id)
            if expired:
                return False, expired
            if not self._is_dry_run():
                self.request_store.upsert_waiting(
                    order, item_id=item_id, product_url=product_url, note="購入申請中"
                )
                self._remember_title(order, self._product_title(driver))
            msg = "購入申請中，等待卖家通过 item=%s" % item_id
            self.logger.info("rakuma：%s", msg)
            return False, self._summary(order, failure_reason=msg, request_waiting=True)

        if has_direct:
            return self._buy_now(order, product, driver, item_id, product_url, name, page_price)

        if btn is None:
            msg = "商品页没有购买/申请按钮 item=%s %s" % (item_id, self._page_state(driver))
            self._fail(order, [msg], "商品页")
            return False, self._summary(order, failure_reason=msg)

        self.logger.info("rakuma：无すぐに購入可，点击商品页按钮进入申请或结算 text=%s", btn_text or "-")
        self._click(driver, btn, "商品页购买/申请按钮")
        time.sleep(3)
        landed = self._wait_any_url(
            driver,
            (
                "/purchase/direct_payment",
                "/purchase/request",
                "/v2/purchase",
                "/transaction",
            ),
            25,
        )
        if not landed:
            msg = "点击商品页按钮后未进入申请或结算页 %s" % self._page_state(driver)
            self._fail(order, [msg], "申请/结算")
            return False, self._summary(order, failure_reason=msg)

        if self._is_request_page(driver):
            if self._is_dry_run():
                msg = "付款前测试：该商品需要購入申請，测试不会提交申请 item=%s" % item_id
                self.logger.info("rakuma：%s", msg)
                return False, self._summary(order, failure_reason=msg)
            return self._submit_request(order, driver, item_id, product_url)

        if self._is_checkout_page(driver):
            self.logger.info("rakuma：申请后或当前已可结算，转入直购付款")
            return self._pay_from_checkout(
                order, product, driver, item_id, product_url, name, page_price
            )

        msg = "点击后页面既不是申请页也不是结算页 %s" % self._page_state(driver)
        self._fail(order, [msg], "申请/结算")
        return False, self._summary(order, failure_reason=msg)

    def watch_waiting_orders(self, skip_ids: Optional[set] = None) -> List[Dict[str, Any]]:
        """回看已申请订单。skip_ids 为本轮已经处理过的 order_id。"""
        skip = {str(x) for x in (skip_ids or set()) if x}
        summaries: List[Dict[str, Any]] = []
        waiting = self.request_store.list_waiting()
        if not waiting:
            return summaries
        self.logger.info("rakuma：回看購入申請队列 %s 单", len(waiting))
        for rec in waiting:
            oid = str(rec.get("order_id") or "").strip()
            if not oid or oid in skip:
                continue
            order = rec.get("order") if isinstance(rec.get("order"), dict) else {}
            if not order.get("order_id"):
                order = dict(order)
                order["order_id"] = oid
            products = list(order.get("products") or [])
            if not products:
                url = str(rec.get("product_url") or "").strip()
                products = [{"url": url, "goods_no": "", "quantity": 1}]
            first = dict(products[0]) if isinstance(products[0], dict) else {}
            saved_title = str(rec.get("item_title") or "").strip()
            if saved_title and not str(first.get("item_title") or "").strip():
                first["item_title"] = saved_title
            products[0] = first
            order = dict(order)
            order["products"] = products
            self.logger.info("rakuma：回看申请单 order=%s url=%s", oid, rec.get("product_url") or "-")
            expired = self._expire_request_if_needed(order, str(rec.get("item_id") or ""), rec)
            if expired:
                summaries.append(expired)
                continue
            try:
                ok, summary = self.process_order(order)
            except Exception as e:
                self.logger.error("rakuma：回看申请单异常 order=%s err=%s", oid, e, exc_info=True)
                summary = self._summary(order, failure_reason="回看异常: %s" % e)
                ok = False
            summaries.append(summary)
            if ok:
                self.request_store.consume(oid, "ok", "购买完成")
            elif not (summary or {}).get("request_waiting"):
                self.request_store.touch(oid, str((summary or {}).get("failure_reason") or ""))
        return summaries

    def _buy_now(
        self,
        order: Dict[str, Any],
        product: Dict[str, Any],
        driver,
        item_id: str,
        product_url: str,
        name: str,
        page_price: Optional[int],
    ) -> Tuple[bool, Dict[str, Any]]:
        btn = self._buy_button(driver)
        if btn is None:
            msg = "直购商品页没有購入に進む按钮 item=%s" % item_id
            self._fail(order, [msg], "加购")
            return False, self._summary(order, failure_reason=msg)
        self.logger.info("rakuma：直购，点击購入に進む text=%s", self._el_text(btn) or "-")
        self._click(driver, btn, "購入に進む")
        time.sleep(3)
        if not self._wait_url(driver, ("/purchase/direct_payment", "/v2/purchase"), 25):
            msg = "点击購入に進む后未进入结算页 %s" % self._page_state(driver)
            self._fail(order, [msg], "加购")
            return False, self._summary(order, failure_reason=msg)
        return self._pay_from_checkout(
            order, product, driver, item_id, product_url, name, page_price
        )

    def _submit_request(
        self,
        order: Dict[str, Any],
        driver,
        item_id: str,
        product_url: str,
    ) -> Tuple[bool, Dict[str, Any]]:
        self.logger.info("rakuma：进入申请页 %s", self._page_state(driver))
        open_btn = self._first_displayed(driver, "a#dialog-btn")
        if open_btn is None:
            open_btn = self._find_text_button(driver, "購入申請する")
        if open_btn is None:
            msg = "申请页找不到購入申請する %s" % self._page_state(driver)
            self._fail(order, [msg], "購入申請")
            return False, self._summary(order, failure_reason=msg)
        self._click(driver, open_btn, "申请页購入申請する")
        time.sleep(1.5)
        modal_btn = self._wait_displayed(driver, "button.request-btn", 10)
        if modal_btn is None:
            msg = "申请弹窗找不到 button.request-btn %s" % self._page_state(driver)
            self._fail(order, [msg], "購入申請")
            return False, self._summary(order, failure_reason=msg)
        self._click(driver, modal_btn, "弹窗購入申請する")
        time.sleep(3)
        self.browser_manager.navigate(product_url)
        time.sleep(2)
        btn_text = self._el_text(self._buy_button(driver))
        self.logger.info("rakuma：申请后回商品页按钮=%s %s", btn_text or "-", self._page_state(driver))
        if "購入申請中" not in btn_text:
            msg = "提交申请后商品页按钮不是購入申請中，当前=%s" % (btn_text or "-")
            self._fail(order, [msg, self._page_state(driver)], "購入申請")
            return False, self._summary(order, failure_reason=msg)
        self.request_store.upsert_waiting(
            order, item_id=item_id, product_url=product_url, note="已提交購入申請"
        )
        self._remember_title(order, self._product_title(driver))
        self._write_request_apply_log(order)
        msg = "已提交購入申請，等待卖家通过 item=%s" % item_id
        self.logger.info("rakuma：%s", msg)
        return False, self._summary(order, failure_reason=msg, request_waiting=True)

    def _pay_from_checkout(
        self,
        order: Dict[str, Any],
        product: Dict[str, Any],
        driver,
        item_id: str,
        product_url: str,
        name: str,
        page_price: Optional[int],
    ) -> Tuple[bool, Dict[str, Any]]:
        time.sleep(2)
        src = driver.page_source or ""
        if self._page_has_any(src, RESTRICT_TEXTS):
            self.logger.warning(
                "rakuma：付款页有账号限制横幅，付款按钮仍在则继续 item=%s", item_id
            )

        pay_price = self._checkout_price(driver) or page_price
        if not pay_price:
            msg = "结算页未抓到支払金額 %s" % self._page_state(driver)
            self._fail(order, [msg], "结算金额")
            return False, self._summary(order, failure_reason=msg)
        self.logger.info("rakuma：结算页支払金額=%s %s", pay_price, self._page_state(driver))

        goods_no = str(product.get("goods_no") or product.get("no") or "").strip()
        callback_product = {
            "goods_id": str(product.get("goods_id") or "").strip(),
            "goods_no": goods_no,
            "shop_id": STORE_NAME,
            "quantity": int(product.get("quantity") or 1),
            "name": name,
            "price": pay_price,
            "url": product_url,
        }
        use_curl = bool((self.config.get("order_api") or {}).get("use_curl_for_order_api", True))
        self.logger.info(
            "rakuma：进入付款页后调用 addedCartCallbackSimple goods_no=%s price=%s",
            goods_no or "(空)",
            pay_price,
        )
        try:
            ok_cb, cb_msg = send_added_cart_callback(
                order,
                callback_product,
                config=self.config,
                is_lack=0,
                is_limit=0,
                use_curl=use_curl,
            )
        except Exception as e:
            msg = "加购回调异常: %s" % e
            self._fail(order, [msg], "加购回调")
            return False, self._summary(order, failure_reason=msg)
        if not ok_cb:
            msg = "addedCartCallbackSimple 未成功: %s" % (cb_msg or "-")
            self._fail(order, [msg], "加购回调")
            return False, self._summary(order, failure_reason=msg)

        pay_err = self._walk_card_pay(driver)
        if pay_err:
            self._fail(order, [pay_err, self._page_state(driver)], "确认支付")
            return False, self._summary(order, failure_reason=pay_err)

        card_err = self._require_card_last4(driver)
        if card_err:
            self._fail(order, [card_err, self._page_state(driver)], "确认支付")
            return False, self._summary(order, failure_reason=card_err)

        pay_price = self._checkout_price(driver) or pay_price
        if not pay_price:
            msg = "选卡后未抓到支払金額 %s" % self._page_state(driver)
            self._fail(order, [msg], "结算金额")
            return False, self._summary(order, failure_reason=msg)
        callback_product["price"] = pay_price
        self.logger.info("rakuma：选卡后支払金額=%s %s", pay_price, self._page_state(driver))

        shot_url = self._shot_url(driver, order, "结算页截图")
        goods_list = [
            {
                "No": goods_no,
                "Num": int(product.get("quantity") or 1),
                "StoreName": STORE_NAME,
                "Price": pay_price,
            }
        ]
        self.logger.info(
            "rakuma：选卡后调用 checkCartGoodsSimple total=%s goods_no=%s",
            pay_price,
            goods_no or "(空)",
        )
        ok_chk, chk_err, chk_raw = check_cart_goods_simple(
            order,
            total=pay_price,
            goods_fee=pay_price,
            operate_fee=0,
            screenshot_url=shot_url,
            config=self.config,
            goods_list_override=goods_list,
            use_curl=use_curl,
        )
        if not ok_chk:
            msg = chk_err or "checkCartGoodsSimple 失败"
            self._fail(order, [msg], "结算校验")
            return False, self._summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response=(chk_raw or "")[:500],
            )

        open_err = self._open_confirm_modal(driver)
        if open_err:
            self._fail(order, [open_err, self._page_state(driver)], "确认购买")
            return False, self._summary(
                order,
                failure_reason=open_err,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        confirm_btn = self._wait_displayed(driver, "button#payment-btn", 15)
        if confirm_btn is None:
            confirm_btn = self._find_text_button(driver, "確定する")
        if confirm_btn is None:
            msg = "确认弹窗找不到確定する %s" % self._page_state(driver)
            self._fail(order, [msg], "确认购买")
            return False, self._summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        rakuma_order_no = self._rakuma_order_id(driver)
        direct_pay = self._body_id(driver) == "purchases_direct_payment" or (
            "direct_payment" in (driver.current_url or "")
        )
        if rakuma_order_no:
            self.logger.info("rakuma：付款页9位オーダーID=%s", rakuma_order_no)
        elif direct_pay:
            self.logger.info(
                "rakuma：直购付款页付款前没有オーダーID，成功页再取 %s",
                self._page_state(driver),
            )
        else:
            msg = "付款页未抓到9位オーダーID，未点击確定する %s" % self._page_state(driver)
            self._fail(order, [msg], "订单号")
            return False, self._summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        if self._is_dry_run():
            msg = "dry-run：已停在確定する前 %s" % self._page_state(driver)
            self.logger.info("rakuma：%s", msg)
            return True, self._summary(
                order,
                success=True,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        self.logger.info("rakuma：点击確定する")
        self._click(driver, confirm_btn, "確定する")
        time.sleep(3)
        paid, pay_note = self._wait_paid(driver, order, 90)
        if not paid:
            msg = pay_note or ("点击確定する后未进入成功页 %s" % self._page_state(driver))
            self._fail(order, [msg], "下单成功")
            return False, self._summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        success_order_no = self._success_url_order_id(driver)
        if success_order_no:
            self.logger.info("rakuma：成功页 URL order_id=%s", success_order_no)
        else:
            msg = "支付已成功，但成功页 URL 未抓到9位 order_id，未调用 addNo %s" % self._page_state(driver)
            self._fail(order, [msg], "订单号")
            return False, self._summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        purchase_no = success_order_no
        if not self._is_dry_run():
            greet_err = self._send_greeting(driver, order, purchase_no)
            if greet_err:
                self._notify_greeting_failed(order, purchase_no, greet_err)
        purchase_url = "https://fril.jp/item/%s" % item_id
        credit = str(
            (self.config.get("payment") or {}).get("add_no_credit_card") or CREDIT_CARD
        ).strip() or CREDIT_CARD
        self.logger.info("rakuma：调用 addNoCallbackSimple purchase_no=%s", purchase_no)
        ok_add, add_err, add_raw = send_add_no_callback(
            order,
            [{"no": purchase_no, "url": purchase_url}],
            credit_card=credit,
            config=self.config,
            use_curl=use_curl,
        )
        if not ok_add:
            msg = add_err or "addNoCallbackSimple 失败"
            self._fail(order, [msg], "完成回调")
            return False, self._summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
                add_no_requested=True,
                add_no_response=(add_raw or "")[:500],
            )

        success_shot = self._shot_url(driver, order, "成功页截图")
        update_errors: List[str] = []
        ok_u, uerr = send_update_goods_no_callback(
            order,
            purchase_no,
            [{"no": goods_no, "price": pay_price, "num": int(product.get("quantity") or 1)}],
            success_shot,
            STORE_NAME,
            self.config,
            use_curl=use_curl,
        )
        if not ok_u:
            update_errors.append(uerr or "updateGoodsNoCallback 失败")
            self.logger.warning("rakuma：updateGoodsNoCallback 失败: %s", uerr)

        if not self._is_dry_run():
            self.request_store.consume(str(order.get("order_id") or ""), "ok", "购买完成")
        self.logger.info("rakuma：订单 %s 完成 purchase_no=%s", order.get("order_id"), purchase_no)
        return True, self._summary(
            order,
            success=True,
            check_cart_requested=True,
            check_cart_response="ok",
            add_no_requested=True,
            add_no_response="ok",
            update_errors=update_errors,
        )

    def _review_button(self, driver):
        review_btn = self._first_displayed(driver, "a#dialog-btn")
        if review_btn is None:
            review_btn = self._first_displayed(driver, "#dialog-btn")
        if review_btn is None:
            return None
        if "購入内容を確認する" not in self._el_text(review_btn):
            return None
        return review_btn

    def _walk_card_pay(self, driver) -> str:
        """选完信用卡并回到付款页。checkCart 在这一步之后、打开确认弹窗之前。"""
        for _ in range(6):
            url = driver.current_url or ""
            self.logger.info("rakuma：支付步骤 %s", self._page_state(driver))
            if self._first_displayed(driver, "button#payment-btn") is not None:
                return ""
            if "/purchase/select" in url:
                card_btn = self._credit_card_button(driver)
                if card_btn is None:
                    return "支付方式页找不到クレジットカード按钮"
                self._click(driver, card_btn, "クレジットカード")
                time.sleep(3)
                if not self._wait_url(driver, ("/purchase/card",), 20):
                    return "点击クレジットカード后未进入选卡页 %s" % self._page_state(driver)
                continue
            if "/purchase/card" in url:
                same_btn = self._first_displayed(driver, "button.card__same__next")
                if same_btn is None:
                    same_btn = self._first_displayed(driver, "button.creditcard-secondtime-button")
                if same_btn is None:
                    return "选卡页找不到前回のカードと同じものを利用"
                self._click(driver, same_btn, "前回のカードと同じものを利用")
                time.sleep(3)
                if not self._wait_payment_page(driver, 25):
                    return "使用上次的卡后未回到结算页 %s" % self._page_state(driver)
                wait_end = time.time() + 10
                while time.time() < wait_end and self._review_button(driver) is None:
                    time.sleep(0.3)
                continue
            if self._is_checkout_page(driver):
                if self._review_button(driver) is not None:
                    self.logger.info("rakuma：已选好支付方式，准备核对金额")
                    return ""
                open_btn = self._first_displayed(
                    driver, "button.payment_method_selection__btn-before"
                )
                if open_btn is None:
                    open_btn = self._find_text_button(driver, "選択してください")
                if open_btn is None:
                    return "结算页找不到選択してください，也还不能确认购买"
                self._click(driver, open_btn, "選択してください")
                time.sleep(3)
                if not self._wait_url(driver, ("/purchase/select",), 20):
                    return "点击選択してください后未进入支付方式页 %s" % self._page_state(driver)
                continue
            return "当前不在 rakuma 支付流程页 %s" % self._page_state(driver)
        return "支付步骤超过预期次数 %s" % self._page_state(driver)

    def _open_confirm_modal(self, driver) -> str:
        if self._first_displayed(driver, "button#payment-btn") is not None:
            return ""
        review_btn = self._review_button(driver)
        if review_btn is None:
            return "选卡并核对金额后，購入内容を確認する仍不可点 %s" % self._page_state(driver)
        self._click(driver, review_btn, "購入内容を確認する")
        time.sleep(1.5)
        if self._wait_displayed(driver, "button#payment-btn", 15) is None:
            return "点击購入内容を確認する后未出现確定する"
        return ""

    def _ensure_login(self) -> bool:
        driver = self.browser_manager.get_driver()
        if self._looks_logged_in(driver):
            self.logger.info("rakuma：已看到マイページ，跳过登录")
            return True
        self.logger.info("rakuma：打开首页检查登录")
        self.browser_manager.navigate(LOGIN_URL)
        time.sleep(2)
        if self._looks_logged_in(driver):
            self.logger.info("rakuma：首页已登录")
            return True
        self.logger.warning("rakuma：未见登录态，本单停止。请先手动登录并保持会话")
        return False

    def _looks_logged_in(self, driver) -> bool:
        try:
            src = driver.page_source or ""
        except Exception:
            return False
        return ("マイページ" in src) or ("/mypage" in src)

    def _has_direct_buy_icon(self, driver) -> bool:
        try:
            els = driver.find_elements(By.CSS_SELECTOR, "div.item__icon.request-required")
        except Exception:
            return False
        for el in els:
            text = self._el_text(el)
            if "すぐに購入可" in text or text == "":
                if self._displayed(el):
                    return True
        return False

    def _buy_button(self, driver):
        for css in ("p.sell-btn-fixed a.btn_buy", "a.btn_buy", "a.ga-item-buybutton"):
            el = self._first_displayed(driver, css)
            if el is not None:
                return el
        return None

    def _product_name(self, driver) -> str:
        for css in ("h1.item__name", "h1.item-name", ".item__name", "h1"):
            el = self._first_displayed(driver, css)
            text = _norm_title(self._el_text(el))
            if text and not self._title_unusable(text):
                return text
        try:
            el = driver.find_element(By.CSS_SELECTOR, "meta[property='og:title']")
            text = _norm_title(el.get_attribute("content") or "")
        except Exception:
            text = ""
        if text and not self._title_unusable(text):
            return text
        return ""

    def _product_title(self, driver) -> str:
        return self._product_name(driver)

    def _title_unusable(self, title: str) -> bool:
        text = _norm_title(title)
        if len(_compact_title(text)) < 2:
            return True
        return bool(_GENERIC_TITLE_RE.match(text))

    def _expected_title(self, product: Dict[str, Any], item_id: str) -> str:
        goods_no = str(product.get("goods_no") or product.get("no") or "").strip()
        item_key = (item_id or "").strip().lower()
        for key in ("item_title", "title", "goods_name", "name"):
            text = _norm_title(product.get(key))
            if not text or text in ("未知商品", goods_no):
                continue
            if text.lower() == item_key or re.fullmatch(r"[0-9a-f]{16,}", text, re.I):
                continue
            if self._title_unusable(text):
                continue
            return text
        return ""

    def _dom_item_ids(self, driver) -> List[str]:
        found: List[str] = []
        specs = (
            ("link[rel='canonical']", "href"),
            ("meta[property='og:url']", "content"),
        )
        for css, attr in specs:
            try:
                els = driver.find_elements(By.CSS_SELECTOR, css)
            except Exception:
                continue
            for el in els:
                iid = extract_rakuma_item_id(el.get_attribute(attr) or "")
                if iid and iid.lower() not in {x.lower() for x in found}:
                    found.append(iid)
        return found

    def _is_deleted_item_page(self, driver) -> bool:
        """卖家删除商品后，原链接会落到「ページは見つかりませんでした」。按页面正文判断，不用浏览器标题。"""
        blob = self._page_blob(driver)
        if self._page_has_any(blob, DELETED_PAGE_TEXTS):
            return True
        return "not-found-message" in blob and "見つかりませんでした" in blob

    def _handle_deleted_item(
        self,
        order: Dict[str, Any],
        item_id: str,
        product_url: str,
    ) -> Tuple[bool, Dict[str, Any]]:
        oid = str(order.get("order_id") or "").strip()
        msg = "商品页已删除或不存在 item=%s url=%s" % (item_id, product_url)
        self.logger.warning("rakuma：%s", msg)
        if self._is_dry_run():
            self._fail(order, [msg, "试运行不调用删单"], "商品已删除")
            return False, self._summary(order, failure_reason=msg)

        use_curl = bool((self.config.get("order_api") or {}).get("use_curl_for_order_api", True))
        try:
            ok, err, raw = send_cancel_order_simple(
                order,
                self.config,
                reason=DELETED_CANCEL_REASON,
                use_curl=use_curl,
            )
        except Exception as e:
            ok, err, raw = False, "调用异常: %s" % e, ""

        if ok:
            user_log = DELETED_USER_LOG + "已为您删单退款。"
            cancel_note = "已调用 cancelOrderSimple 取消订单"
        else:
            user_log = DELETED_USER_LOG + "自动删单退款尚未成功，客服将尽快处理。"
            cancel_note = "cancelOrderSimple 失败: %s" % (err or "-")
            if raw:
                cancel_note = "%s 响应: %s" % (cancel_note, str(raw)[:300])

        try:
            log_ok, log_err, _ = send_add_order_log_simple(
                order, user_log, self.config, use_curl=use_curl
            )
        except Exception as e:
            log_ok, log_err = False, str(e)
        if log_ok:
            self.logger.info("rakuma：已写入商品删除订单日志 order=%s", oid or "-")
        else:
            self.logger.warning(
                "rakuma：商品删除订单日志写入失败 order=%s err=%s",
                oid or "-",
                log_err or "-",
            )

        if oid and (ok or self._cancel_blocked_need_human(err)):
            note = "商品页已删除，已取消" if ok else "商品页已删除，取消被拒绝，转人工"
            self.request_store.consume(oid, "sold", note)
        ticket_note = self._cancel_work_order(
            order, DELETED_TICKET_TITLE, DELETED_USER_LOG, product_url, "deleted", ok, err
        )
        self._fail(order, [msg, cancel_note, user_log], "商品已删除", ticket_note)
        return False, self._summary(order, failure_reason=msg)

    def _cancel_blocked_need_human(self, err: str) -> bool:
        text = str(err or "")
        return ("不允许自动取消" in text) or ("订单当前状态" in text and "人工" in text)

    def _product_mismatch(self, driver, product: Dict[str, Any], item_id: str) -> str:
        """当前页必须是这单商品。链接或标题对不上时返回原因，对上返回空串。"""
        try:
            cur = driver.current_url or ""
        except Exception:
            cur = ""
        url_id = extract_rakuma_item_id(cur)
        if not url_id or url_id.lower() != item_id.lower():
            return (
                "当前页商品链接与订单不一致，未继续。订单item=%s 当前item=%s %s"
                % (item_id, url_id or "-", self._page_state(driver))
            )
        dom_ids = self._dom_item_ids(driver)
        if not dom_ids:
            self.logger.info(
                "rakuma：页面没有 canonical/og:url，改用地址和标题核对 item=%s",
                item_id,
            )
        wrong = [x for x in dom_ids if x.lower() != item_id.lower()]
        if wrong:
            return (
                "页面商品ID与订单不一致，未继续。订单item=%s 页面item=%s %s"
                % (item_id, ",".join(wrong), self._page_state(driver))
            )
        page_title = self._product_title(driver)
        expected = self._expected_title(product, item_id)
        if self._title_unusable(page_title):
            return "商品页标题未加载，未继续判断可购。订单item=%s %s" % (
                item_id,
                self._page_state(driver),
            )
        if expected and not _titles_match(expected, page_title):
            return (
                "商品标题与订单不一致，未继续。订单item=%s 订单标题=%s 页面标题=%s %s"
                % (item_id, expected[:80], page_title[:80], self._page_state(driver))
            )
        self.logger.info(
            "rakuma：商品核对通过 item=%s 标题=%s",
            item_id,
            page_title[:80],
        )
        return ""

    def _read_numeric_item_id(self, driver) -> str:
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        m = _NUMERIC_ITEM_RE.search(src)
        return m.group(1) if m else ""

    def _receipt_url(self, numeric_id: str) -> str:
        return "https://web.fril.jp/v2/purchase/receipt/item?is_web=1&item_id=%s" % numeric_id

    def _greeting_sent(self, driver) -> bool:
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "div.comment-row.left-user")
        except Exception:
            rows = []
        for row in rows:
            text = self._el_text(row)
            if "このたびは商品を購入させていただきました" in text and "JPGOODBUY" in text:
                return True
        return False

    def _send_greeting(self, driver, order: Dict[str, Any], purchase_no: str) -> str:
        """支付成功后打开取引页发送寒暄语。成功返回空串，失败返回原因。"""
        numeric_id = self._numeric_item_id or self._read_numeric_item_id(driver)
        if not numeric_id:
            return "支付已成功，但未抓到商品数字ID，无法打开取引页发送寒暄语"
        self._numeric_item_id = numeric_id
        url = self._receipt_url(numeric_id)
        last_err = ""
        for attempt in range(1, GREETING_RETRY + 1):
            self.logger.info(
                "rakuma：发送寒暄语 第%s/%s次 item_id=%s purchase_no=%s",
                attempt,
                GREETING_RETRY,
                numeric_id,
                purchase_no,
            )
            try:
                self.browser_manager.navigate(url)
                time.sleep(2)
                if self._greeting_sent(driver):
                    self.logger.info("rakuma：寒暄语已在取引页，无需重发")
                    return ""
                box = self._wait_displayed(driver, "textarea#order-comment", 15)
                btn = self._first_displayed(driver, "button#comment-btn")
                if box is None or btn is None:
                    last_err = "取引页没有留言框或发送按钮 %s" % self._page_state(driver)
                    self.logger.warning("rakuma：%s", last_err)
                    continue
                box.clear()
                box.send_keys(GREETING_TEXT)
                typed = box.get_attribute("value") or ""
                if "JPGOODBUYでございます" not in typed:
                    driver.execute_script(
                        "arguments[0].value = arguments[1];"
                        "arguments[0].dispatchEvent(new Event('input', {bubbles:true}));",
                        box,
                        GREETING_TEXT,
                    )
                self._click(driver, btn, "取引メッセージを送る")
                time.sleep(2)
                driver.refresh()
                time.sleep(2)
                if self._greeting_sent(driver):
                    self.logger.info("rakuma：寒暄语发送成功")
                    return ""
                last_err = "刷新后未看到寒暄语 %s" % self._page_state(driver)
                self.logger.warning("rakuma：%s", last_err)
            except Exception as e:
                last_err = "发送寒暄语异常: %s" % e
                self.logger.warning("rakuma：%s", last_err)
        return "支付已成功，寒暄语重试%s次仍失败。%s url=%s" % (
            GREETING_RETRY,
            last_err or "-",
            url,
        )

    def _notify_greeting_failed(self, order: Dict[str, Any], purchase_no: str, reason: str) -> None:
        self.logger.warning("rakuma：%s", reason)
        from src.utils.dev_test import skip_feishu

        if skip_feishu(self.config):
            self.logger.info("rakuma：测试模式，跳过寒暄语飞书提醒")
            return
        try:
            self.feishu_notifier.notify_order_issue(
                order.get("order_id", "未知"),
                [reason, "支付已成功，请到取引页补发寒暄语。"],
                user_id=order.get("user_id"),
                extra="支付已成功，寒暄语发送失败",
                purchase_no=purchase_no,
            )
        except Exception as e:
            self.logger.warning("rakuma：寒暄语飞书提醒失败: %s", e)

    def _remember_title(self, order: Dict[str, Any], title: str) -> None:
        text = _norm_title(title)
        if self._title_unusable(text) or self._is_dry_run():
            return
        self.request_store.remember_title(str(order.get("order_id") or ""), text)

    def _product_price(self, driver) -> Optional[int]:
        for css in ("span.item__price", "span.item__value"):
            el = self._first_displayed(driver, css)
            n = _yen_int(self._el_text(el))
            if n:
                return n
        return _yen_int(driver.page_source or "")

    def _checkout_price(self, driver) -> Optional[int]:
        xpath = (
            "//div[contains(@class,'row')][./div[normalize-space()='支払金額']]"
            "/div[contains(@class,'right-align')]"
        )
        try:
            els = driver.find_elements(By.XPATH, xpath)
        except Exception:
            els = []
        for el in els:
            n = _yen_int(self._el_text(el))
            if n:
                return n
        return None

    def _credit_card_button(self, driver):
        xpath = "//button[contains(@class,'payment-arr')][.//*[normalize-space()='クレジットカード']]"
        try:
            els = driver.find_elements(By.XPATH, xpath)
        except Exception:
            els = []
        for el in els:
            if self._displayed(el):
                return el
        return None

    def _is_request_page(self, driver) -> bool:
        url = driver.current_url or ""
        if "/purchase/request" in url:
            return True
        try:
            body = driver.find_element(By.TAG_NAME, "body")
            bid = (body.get_attribute("id") or "").strip()
            if bid == "purchases_request_item":
                return True
        except Exception:
            pass
        src = driver.page_source or ""
        return "商品の購入申請" in src and "購入申請する" in src

    def _body_id(self, driver) -> str:
        try:
            body = driver.find_element(By.TAG_NAME, "body")
            return (body.get_attribute("id") or "").strip()
        except Exception:
            return ""

    def _is_checkout_page(self, driver) -> bool:
        url = driver.current_url or ""
        bid = self._body_id(driver)
        if bid in ("purchases_direct_payment", "purchases_payment_item"):
            return True
        if "/purchase/request" in url:
            return False
        return (
            "/purchase/direct_payment" in url
            or "/purchase/payment" in url
            or ("/v2/purchase" in url and "/purchase/select" not in url and "/purchase/card" not in url)
        )

    def _wait_payment_page(self, driver, timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            self._focus_relevant_window(driver)
            if self._is_checkout_page(driver):
                src = ""
                try:
                    src = driver.page_source or ""
                except Exception:
                    src = ""
                if (
                    "支払金額" in src
                    or "選択してください" in src
                    or "購入内容を確認する" in src
                    or "商品代金をお支払いください" in src
                ):
                    self.logger.info("rakuma：到达付款页 %s body=%s", self._page_state(driver), self._body_id(driver) or "-")
                    return True
            time.sleep(0.4)
        self.logger.warning("rakuma：等待付款页超时 %s", self._page_state(driver))
        return False

    def _page_blob(self, driver) -> str:
        url = ""
        src = ""
        try:
            url = driver.current_url or ""
        except Exception:
            url = ""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        return "%s\n%s" % (url, src)

    def _is_pay_failed_page(self, driver) -> bool:
        blob = self._page_blob(driver)
        if "error_messages" in blob:
            return True
        return self._page_has_any(blob, PAY_FAIL_TEXTS)

    def _is_success_page(self, driver) -> bool:
        if self._is_pay_failed_page(driver):
            return False
        return self._page_has_any(self._page_blob(driver), SUCCESS_TEXTS)

    def _is_threeds_page(self, driver) -> bool:
        url = (driver.current_url or "").lower()
        if any(x in url for x in THREEDS_URLS):
            return True
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        return self._page_has_any(src, THREEDS_TEXTS)

    def _focus_relevant_window(self, driver) -> None:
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
            if self._is_success_page(driver):
                success_handle = handle
                break
            if self._is_threeds_page(driver):
                threeds_handle = handle
        target = success_handle or threeds_handle or current
        try:
            driver.switch_to.window(target)
        except Exception:
            pass

    def _wait_paid(self, driver, order: Dict[str, Any], timeout: float) -> Tuple[bool, str]:
        """等到成功页。进入 3DS 后停止其它操作，每 10 秒检查一次，直到成功页出现。"""
        end = time.time() + timeout
        waiting_3ds = False
        notified = False
        while True:
            self._focus_relevant_window(driver)
            if self._is_pay_failed_page(driver):
                msg = "卡支付受理失败 %s" % self._page_state(driver)
                self.logger.warning("rakuma：%s", msg)
                return False, msg
            if self._is_success_page(driver):
                self.logger.info(
                    "rakuma：支付成功页 body=%s %s",
                    self._body_id(driver) or "-",
                    self._page_state(driver),
                )
                return True, ""
            if self._is_threeds_page(driver):
                if not waiting_3ds:
                    waiting_3ds = True
                    self.logger.warning(
                        "rakuma：进入 3DS，停止其它操作并待机，每 %s 秒检查成功页 %s",
                        THREEDS_POLL_SECONDS,
                        self._page_state(driver),
                    )
                if not notified:
                    notified = True
                    self._notify_threeds(order)
                time.sleep(THREEDS_POLL_SECONDS)
                continue
            if waiting_3ds:
                self.logger.info(
                    "rakuma：3DS 待机中，尚未看到成功页，%s 秒后再检查 %s",
                    THREEDS_POLL_SECONDS,
                    self._page_state(driver),
                )
                time.sleep(THREEDS_POLL_SECONDS)
                continue
            if time.time() >= end:
                return False, "点击確定する后未进入成功页 %s" % self._page_state(driver)
            time.sleep(1.0)

    def _notify_threeds(self, order: Dict[str, Any]) -> None:
        from src.utils.dev_test import skip_feishu

        if skip_feishu(self.config):
            self.logger.info("rakuma：测试模式，跳过 3DS 飞书提醒")
            return
        try:
            self.feishu_notifier.notify_order_issue(
                order.get("order_id", "未知"),
                [
                    "浏览器已进入银行卡 3DS。",
                    "请把飞书群里这一单的ワンタイムパスワード填进当前页面，再点送信。",
                    "程序已停止其它操作，每 10 秒检查一次，直到出现「クレジットカード払いを受け付けました」。这一步先不建工单。",
                ],
                user_id=order.get("user_id"),
                extra="3DS 待人工输入验证码",
            )
        except Exception as e:
            self.logger.warning("rakuma：3DS 飞书提醒失败: %s", e)

    def _card_last4(self) -> str:
        credit = str(
            (self.config.get("payment") or {}).get("add_no_credit_card") or CREDIT_CARD
        ).strip() or CREDIT_CARD
        digits = re.sub(r"\D", "", credit)
        return digits[-4:] if len(digits) >= 4 else "2167"

    def _require_card_last4(self, driver) -> str:
        """选卡回到付款页后，页面会显示 Master***2167。尾号不对就停，不点確定する。"""
        want = self._card_last4()
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        found = _CARD_LAST4_RE.findall(src)
        if want in found:
            self.logger.info("rakuma：付款页卡尾号=%s", want)
            return ""
        if found:
            return "付款页卡尾号不是 %s，当前=%s，未点击確定する" % (want, ",".join(found))
        return "付款页未读到卡尾号 %s，未点击確定する" % want

    def _parse_iso(self, raw: Any) -> Optional[datetime]:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text)
        except Exception:
            return None

    def _request_expired(self, rec: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(rec, dict):
            return False
        started = self._parse_iso(rec.get("created_at")) or self._parse_iso(rec.get("updated_at"))
        if started is None:
            return False
        now = datetime.now().astimezone()
        if started.tzinfo is None:
            started = started.replace(tzinfo=now.tzinfo)
        return now - started >= timedelta(hours=REQUEST_TIMEOUT_HOURS)

    def _expire_request_if_needed(
        self,
        order: Dict[str, Any],
        item_id: str,
        rec: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        oid = str(order.get("order_id") or "").strip()
        record = rec if isinstance(rec, dict) else self.request_store.get(oid)
        if not self._request_expired(record):
            return None
        msg = "購入申請超过 %s 小时未通过，准备取消 order=%s item=%s" % (
            REQUEST_TIMEOUT_HOURS,
            oid or "-",
            item_id or "-",
        )
        self.logger.warning("rakuma：%s", msg)
        if self._is_dry_run():
            return self._summary(order, failure_reason=msg)
        use_curl = bool((self.config.get("order_api") or {}).get("use_curl_for_order_api", True))
        ok, err, _raw = send_cancel_order_simple(
            order,
            self.config,
            reason="購入申請超过48小时未通过",
            use_curl=use_curl,
        )
        product_url = str((record or {}).get("product_url") or "").strip()
        if not ok:
            fail = "購入申請超过48小时，cancelOrderSimple 失败: %s" % (err or "-")
            if self._cancel_blocked_need_human(err) and oid:
                self.request_store.consume(
                    oid, "lost", "購入申請超时，取消被拒绝，转人工"
                )
                fail = fail + "。已移出回看队列，不再每分钟重试"
            ticket_note = self._cancel_work_order(
                order, TIMEOUT_TICKET_TITLE, TIMEOUT_USER_TEXT, product_url, "timeout", False, err
            )
            self._fail(order, [msg, fail], "申請超时", ticket_note)
            return self._summary(order, failure_reason=fail)
        self.request_store.consume(oid, "lost", "購入申請超过48小时未通过，已取消")
        ticket_note = self._cancel_work_order(
            order, TIMEOUT_TICKET_TITLE, TIMEOUT_USER_TEXT, product_url, "timeout", True, ""
        )
        self._fail(order, [msg, "已调用 cancelOrderSimple 取消订单"], "申請超时", ticket_note)
        return self._summary(order, failure_reason=msg)

    def _success_url_order_id(self, driver) -> str:
        """成功页 URL 的 order_id，例如 result/card_v2?order_id=193425552。不用商品 ID。"""
        try:
            url = driver.current_url or ""
        except Exception:
            url = ""
        m = re.search(r"[?&]order_id=(\d{9})(?:&|$)", url)
        return m.group(1) if m else ""

    def _rakuma_order_id(self, driver) -> str:
        """付款页上的 9 位オーダーID。只用于申请通过后的付款页核对，addNo 不用这个号。"""
        try:
            els = driver.find_elements(
                By.XPATH,
                "//span[contains(@class,'caption-text') and contains(normalize-space(),'オーダーID')]"
                "/ancestor::div[contains(@class,'row')][1]/following-sibling::div[contains(@class,'row')][1]"
                "//p[contains(@class,'large-text')]",
            )
        except Exception:
            els = []
        for el in els:
            text = re.sub(r"\D", "", self._el_text(el))
            if len(text) == 9:
                return text
        try:
            rat = driver.find_element(By.ID, "ratOrderId")
            text = re.sub(r"\D", "", rat.get_attribute("value") or "")
            if len(text) == 9:
                return text
        except Exception:
            pass
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        m = re.search(r"オーダーID[\s\S]{0,400}?(\d{9})(?!\d)", src)
        if m:
            return m.group(1)
        m = re.search(
            r'id=["\']ratOrderId["\'][^>]*value=["\'](\d{9})["\']',
            src,
        )
        if m:
            return m.group(1)
        m = re.search(
            r'value=["\'](\d{9})["\'][^>]*id=["\']ratOrderId["\']',
            src,
        )
        return m.group(1) if m else ""

    def _shot_url(self, driver, order: Dict[str, Any], reason: str) -> str:
        if self._is_dry_run():
            return "https://example.local/rakuma/dryrun.png"
        path = None
        uploaded = ""
        try:
            path = take_full_page_screenshot(driver)
            uploaded = upload_screenshot_get_url(path, self.config) or ""
        except Exception as e:
            self.logger.warning("rakuma：%s 截图/上传异常: %s", reason, e)
        finally:
            if path:
                try:
                    import os

                    os.remove(path)
                except Exception:
                    pass
        shot_url, used_placeholder = screenshot_url_or_placeholder(uploaded, self.config)
        if used_placeholder:
            self.logger.warning("rakuma：%s 截图上传失败，使用占位图继续提交接口", reason)
        return shot_url

    def _click(self, driver, el, label: str) -> None:
        text = self._el_text(el)
        self.logger.info("rakuma：点击 %s text=%s %s", label, text or "-", self._page_state(driver))
        try:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
        except Exception:
            pass
        try:
            el.click()
        except Exception:
            driver.execute_script("arguments[0].click();", el)

    def _first_displayed(self, driver, css: str):
        try:
            els = driver.find_elements(By.CSS_SELECTOR, css)
        except Exception:
            return None
        for el in els:
            if self._displayed(el):
                return el
        return None

    def _wait_displayed(self, driver, css: str, timeout: float):
        end = time.time() + timeout
        while time.time() < end:
            el = self._first_displayed(driver, css)
            if el is not None:
                return el
            time.sleep(0.3)
        return None

    def _find_text_button(self, driver, text: str):
        xpath = (
            "//*[self::a or self::button][contains(normalize-space(), '%s')]" % text
        )
        try:
            els = driver.find_elements(By.XPATH, xpath)
        except Exception:
            return None
        for el in els:
            if self._displayed(el):
                return el
        return None

    def _open_product_page(self, driver, product_url: str, item_id: str) -> bool:
        """打开本单商品页。上一单若停在成功页，加载超时后要重开，不能把旧页当成本单商品页。"""
        for attempt in (1, 2):
            self.logger.info(
                "rakuma：打开商品页 item=%s url=%s 第%s次", item_id, product_url, attempt
            )
            self.browser_manager.navigate(product_url)
            time.sleep(2)
            if self._wait_url(driver, ("item.fril.jp/", "fril.jp/item/"), 15):
                cur = ""
                try:
                    cur = driver.current_url or ""
                except Exception:
                    cur = ""
                if item_id and item_id in cur:
                    return True
                self.logger.warning(
                    "rakuma：打开后不是本单商品页，期望 item=%s %s",
                    item_id,
                    self._page_state(driver),
                )
            if attempt == 1:
                self.logger.warning(
                    "rakuma：商品页未打开，重试 item=%s %s",
                    item_id,
                    self._page_state(driver),
                )
        return False

    def _write_request_apply_log(self, order: Dict[str, Any]) -> None:
        if self._is_dry_run():
            return
        use_curl = bool((self.config.get("order_api") or {}).get("use_curl_for_order_api", True))
        try:
            ok, err, _ = send_add_order_log_simple(
                order,
                REQUEST_APPLY_USER_LOG,
                self.config,
                use_curl=use_curl,
            )
        except Exception as e:
            self.logger.warning("rakuma：申请后写订单日志异常 order=%s err=%s", order.get("order_id"), e)
            return
        if ok:
            self.logger.info(
                "rakuma：已写入申请购买订单日志 order=%s", order.get("order_id")
            )
        else:
            self.logger.warning(
                "rakuma：申请后写订单日志失败 order=%s err=%s",
                order.get("order_id"),
                err or "-",
            )

    def _wait_url(self, driver, needles: Tuple[str, ...], timeout: float) -> bool:
        return self._wait_any_url(driver, needles, timeout)

    def _wait_any_url(self, driver, needles: Tuple[str, ...], timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            cur = driver.current_url or ""
            if any(n in cur for n in needles):
                self.logger.info("rakuma：到达 %s", self._page_state(driver))
                return True
            time.sleep(0.4)
        self.logger.warning("rakuma：等待 URL %s 超时 %s", list(needles), self._page_state(driver))
        return False

    def _displayed(self, el) -> bool:
        try:
            return bool(el.is_displayed())
        except Exception:
            return False

    def _el_text(self, el) -> str:
        if el is None:
            return ""
        try:
            return " ".join((el.text or "").split())
        except Exception:
            return ""

    def _page_has_any(self, src: str, texts: Tuple[str, ...]) -> bool:
        blob = src or ""
        return any(t in blob for t in texts if t)
