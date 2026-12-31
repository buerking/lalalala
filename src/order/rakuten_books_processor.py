# -*- coding: utf-8 -*-
"""
乐天书店（books.rakuten.co.jp）：多商品 → 购物车 → 结算确认 → 一键注文確定 → 注文完了。

后端回调与乐天市场对齐（同一套接口，仅用拉单凭证）：
  getOrderListSimple 拉单 Mark/Secret
  → 按 List 行加购 → 每行 addedCartCallbackSimple
  → 确认页金额 + checkCartGoodsSimple
  → 注文確定 → addNoCallbackSimple → updateGoodsNoCallback

不再调用已禁用的 getOrderSimple 刷新 Mark。
"""

from __future__ import annotations

import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select
from selenium.webdriver.support.ui import WebDriverWait

from src.browser.browser_manager import BrowserManager
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.ticket_creator import TicketCreator
from src.order.add_no_callback import format_add_no_feishu_extra, send_add_no_callback
from src.order.added_cart_callback import send_added_cart_callback
from src.order.prohibited_item_guard import (
    ProhibitedItemBlocked,
    match_visible_page,
    notify_prohibited_stop,
)
from src.order.cancel_order import (
    LIMIT_CANCEL_REASON,
    LIMIT_CANCEL_TICKET,
    LIMIT_CANCEL_USER_LOG,
    auto_cancel_and_notify,
    looks_like_purchase_limit,
)
from src.order.update_goods_no_callback import send_update_goods_no_callback
from src.payment.confirm_page_verifier import (
    take_full_page_screenshot,
    upload_screenshot_get_url,
    check_cart_goods_simple,
    is_cart_goods_mismatch_error,
)
from src.auth.rakuten_session import RakutenLoginError, RakutenSessionGuard
from src.utils.browser_errors import format_browser_error
from src.utils.logger import LoggerMixin

_RB_ID_RE = re.compile(r"/rb/(?P<id>\d+)", re.IGNORECASE)
_BOOK_MOBILE_ID_RE = re.compile(
    r"(?:m\.rakuten\.co\.jp/book/i/|/book/i/)(?P<id>\d+)",
    re.IGNORECASE,
)


def _cfg_text(*vals: Any, default: str = "") -> str:
    """YAML 里纯数字可能被解析成 int，不能直接 .strip()。"""
    for v in vals:
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return str(default or "")
_BOOK_SHOP_ID_RE = re.compile(
    r"item\.rakuten\.co\.jp/book/(?P<id>\d+)", re.IGNORECASE
)
_BOOK_SHOP_ID_ENCODED_RE = re.compile(
    r"item\.rakuten\.co\.jp(?:/|%2[Ff])book(?:/|%2[Ff])(?P<id>\d+)",
    re.IGNORECASE,
)
_PERSON_QTY_LIMIT_RE = re.compile(r"1人\s*(\d+)\s*個まで")
_CART_ITEM_ROW_CSS = ".item-list .item.js-item, .item-list .js-item"
_CART_UNITS_CSS = (
    "select.js-units, input.js-units, "
    "select[name^='units['], input[name^='units['], "
    "input[type='number'][name^='units']"
)
# 书店详情页数量已从 <select id="units"> 改为 <input type="number" id="units">
_PDP_UNITS_CSS = (
    "div.new_buyButton input#units, div.new_buyButton select#units, "
    "input#units[name='units'], select#units, input#units"
)
_KOBO_URL_RE = re.compile(
    r"rakutenkobo-ebooks|books\.rakuten\.co\.jp/rk/|/rk/[0-9a-f]{16,}",
    re.IGNORECASE,
)

_JS_SELECT_VALUES = """
var sel = arguments[0];
var vals = [];
var seen = {};
if (!sel || !sel.options) return vals;
for (var i = 0; i < sel.options.length; i++) {
  var v = parseInt(sel.options[i].value, 10);
  if (!isNaN(v) && !seen[v]) { seen[v] = 1; vals.push(v); }
}
return vals;
"""
_JS_SELECT_VALUE = """
var sel = arguments[0];
if (!sel) return '';
return String(sel.value || '');
"""
_JS_SET_SELECT_QTY = """
var sel = arguments[0];
var qty = String(arguments[1]);
if (!sel || !sel.options) return '';
var found = false;
for (var i = 0; i < sel.options.length; i++) {
  if (String(sel.options[i].value) === qty) {
    sel.selectedIndex = i;
    found = true;
    break;
  }
}
if (!found) return String(sel.value || '');
sel.value = qty;
try {
  sel.dispatchEvent(new Event('change', {bubbles: true}));
} catch (e1) {
  var ev = document.createEvent('HTMLEvents');
  ev.initEvent('change', true, true);
  sel.dispatchEvent(ev);
}
try { sel.dispatchEvent(new Event('input', {bubbles: true})); } catch (e2) {}
var jq = window.jQuery || window.$;
if (jq) {
  try { jq(sel).val(qty).trigger('change'); } catch (e3) {}
}
var wrap = sel.parentElement;
if (wrap) {
  var inner = wrap.querySelector('.customSelectInner');
  if (inner) inner.textContent = qty;
}
return String(sel.value || '');
"""
_JS_SET_INPUT_QTY = """
var el = arguments[0];
var qty = String(arguments[1]);
if (!el) return '';
try { el.focus(); } catch (e0) {}
try {
  var proto = window.HTMLInputElement && window.HTMLInputElement.prototype;
  var desc = proto && Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc && desc.set) desc.set.call(el, qty);
  else el.value = qty;
} catch (e1) {
  el.value = qty;
}
try { el.dispatchEvent(new Event('input', {bubbles: true})); } catch (e2) {}
try { el.dispatchEvent(new Event('change', {bubbles: true})); } catch (e3) {}
var jq = window.jQuery || window.$;
if (jq) {
  try { jq(el).val(qty).trigger('input').trigger('change'); } catch (e4) {}
}
return String(el.value || '');
"""


def extract_rakuten_book_id(url: str) -> Optional[str]:
    """从 books.../rb/{id}、item.../book/{id} 或联盟 pc 参数中提取书店商品 ID。"""
    if not url:
        return None
    from urllib.parse import parse_qs, unquote, urlparse

    candidates = [str(url).strip()]
    try:
        candidates.append(unquote(candidates[0]))
    except Exception:
        pass
    try:
        parsed = urlparse(candidates[0])
        if "afl.rakuten.co.jp" in (parsed.netloc or "").lower():
            qs = parse_qs(parsed.query)
            for key in ("pc", "m"):
                val = (qs.get(key) or [""])[0].strip()
                if not val:
                    continue
                candidates.append(val)
                try:
                    candidates.append(unquote(val))
                except Exception:
                    pass
    except Exception:
        pass

    seen = set()
    for c in candidates:
        if not c or c in seen:
            continue
        seen.add(c)
        m = _RB_ID_RE.search(c)
        if m:
            return m.group("id")
        m2 = _BOOK_SHOP_ID_RE.search(c)
        if m2:
            return m2.group("id")
        m3 = _BOOK_SHOP_ID_ENCODED_RE.search(c)
        if m3:
            return m3.group("id")
    return None


def normalize_rakuten_books_product_url(url: str) -> str:
    """统一为 books.rakuten.co.jp/rb/{id}/，便于书店加购页选择器生效。"""
    raw = (url or "").strip()
    bid = extract_rakuten_book_id(raw)
    if bid:
        return "https://books.rakuten.co.jp/rb/%s/" % bid
    return raw


def _unwrap_afl_product_url(url: str) -> str:
    """联盟跟踪链优先取 pc 参数中的真实商品地址。"""
    from urllib.parse import parse_qs, unquote, urlparse

    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if "afl.rakuten.co.jp" in (parsed.netloc or "").lower():
            pc = (parse_qs(parsed.query).get("pc") or [""])[0].strip()
            pc = unquote(pc).strip()
            if pc.startswith(("http://", "https://")):
                return pc
    except Exception:
        pass
    return raw


class RakutenIchibaHandoffNeeded(Exception):
    """书店链接打开后落到 item.rakuten.co.jp 普通店铺，应转交市场流程。"""

    def __init__(self, url: str = ""):
        self.url = (url or "").strip()
        super().__init__(
            "商品已跳转乐天市场详情页，需转交市场流程: %s" % self.url
        )


def is_kobo_ebook_url(url: str) -> bool:
    """Kobo 电子书：不能走书店实体「買い物かご」。"""
    blob = " ".join(
        [str(url or ""), _unwrap_afl_product_url(url or "")]
    ).lower()
    return bool(_KOBO_URL_RE.search(blob))


def _parse_yen_int(text: str) -> int:
    if not text:
        return 0
    s = re.sub(r"[^\d]", "", str(text).strip())
    return int(s) if s else 0


class RakutenBooksOrderProcessor(LoggerMixin):
    def __init__(self, config: Dict[str, Any], browser_manager: BrowserManager):
        self.config = config
        self.browser_manager = browser_manager
        self.rb_cfg = config.get("rakuten_books") or {}
        self.ticket_creator = TicketCreator(config)
        self.feishu_notifier = FeishuNotifier(config)
        self.session_guard = (
            RakutenSessionGuard(browser_manager, config)
            if RakutenSessionGuard.is_enabled(config)
            else None
        )

    def _navigate(self, driver, url: str) -> None:
        target = (url or "").split("#")[0]
        BrowserManager.navigate_allow_timeout(driver, target, self.logger)
        self._ensure_session_after_nav(driver, resume_url=target)

    def _ensure_rakuten_session(self, resume_url=None) -> None:
        if not self.session_guard:
            return
        self.session_guard.ensure_logged_in(resume_url=resume_url)

    def _ensure_session_after_nav(self, driver, resume_url: Optional[str] = None) -> None:
        """任意跳转后：若落在登录站则自动填密，再回到业务页。"""
        target = (resume_url or "").strip()
        if not target:
            try:
                target = (driver.current_url or "").strip()
            except Exception:
                target = ""
        target = self._sanitize_books_resume_url(target)
        self._ensure_rakuten_session(resume_url=target or None)

    def _ensure_session_after_action(
        self, resume_url: Optional[str] = None, wait_seconds: float = 3.0
    ):
        """点击確定/次へ后可能异步跳到 session/upgrade。"""
        if not self.session_guard:
            return
        target = self._sanitize_books_resume_url(resume_url or "")
        # 空 resume 不要默认改成购物车：SSO 若已重定向到确认页，再 get Cart 会打回结算前
        if not target:
            try:
                driver = self.browser_manager.get_driver()
                cur = (driver.current_url or "").strip()
            except Exception:
                driver = None
                cur = ""
            target = self._sanitize_books_resume_url(cur)
            try:
                if not target and driver is not None and self._is_books_site_home(driver):
                    target = self._books_cart_url()
                # 已在登录页：冻壳换 SSO 必须回书店 Cart。
                # 转交单 adapter 仍是 rakuten，默认 _site_home_url 会落到 cart.step。
                if (
                    not target
                    and driver is not None
                    and self.session_guard
                    and self.session_guard.is_login_page(driver)
                ):
                    target = self._books_cart_url()
            except Exception:
                pass
        # 与市场购物车「購入手続き」一致：session/upgrade 可能异步跳转，最多等 8 秒
        wait = min(max(float(wait_seconds), 0.2), 8.0)
        return self.session_guard.ensure_after_possible_redirect(
            resume_url=target or None, wait_seconds=wait
        )

    @staticmethod
    def _sanitize_books_resume_url(resume_url: str) -> str:
        """登录站 / AuthReturn(u0001) 不能当 resume，否则 SSO 后再 get 一次会把 Cookie 弄乱。"""
        target = (resume_url or "").strip()
        if not target:
            return ""
        low = target.lower()
        if any(
            h in low
            for h in (
                "login.account.rakuten",
                "login.rakuten.co.jp",
                "member.id.rakuten",
                "glogin.rakuten",
                "id.rakuten.co.jp",
            )
        ):
            return ""
        if "authreturn" in low:
            return ""
        return target

    def _books_cart_url(self) -> str:
        return (self.rb_cfg.get("cart_url") or "").strip() or (
            "https://books.step.rakuten.co.jp/rms/mall/book/bs/Cart"
        )


    def _random_pre_click_wait(self, action: str) -> None:
        pay_cfg = self.config.get("payment") or {}
        rng = self.rb_cfg.get("pre_click_wait_seconds_range") or pay_cfg.get(
            "pre_click_wait_seconds_range", [0.7, 1.8]
        )
        try:
            mn = float(rng[0])
            mx = float(rng[1])
        except Exception:
            mn, mx = 0.7, 1.8
        sec = random.uniform(min(mn, mx), max(mn, mx))
        self.logger.info("乐天书店：关键点击前随机等待 %.2f 秒（%s）", sec, action)
        time.sleep(sec)

    def _is_ichiba_handoff(self) -> bool:
        return bool(self.rb_cfg.get("handoff_from_ichiba"))

    @staticmethod
    def _looks_like_ichiba_pdp(url: str) -> bool:
        """item.rakuten.co.jp 普通店铺详情（不含 /book/ 书店店铺）。"""
        u = (url or "").strip().lower()
        if "item.rakuten.co.jp/" not in u:
            return False
        if "item.rakuten.co.jp/book/" in u:
            return False
        if "item.rakuten.co.jp/book%" in u:
            return False
        return True

    def _handoff_to_ichiba_processor(
        self,
        order: Dict[str, Any],
        products: List[Dict[str, Any]],
        landed_url: str = "",
        source_url: str = "",
    ) -> Tuple[bool, Dict[str, Any]]:
        """书店单实际是市场商品：同浏览器转交市场流程，回调仍用本单拉单身份。"""
        from src.order.rakuten_ichiba_processor import RakutenIchibaOrderProcessor

        landed = (landed_url or "").strip()
        src = (source_url or "").strip()
        srcs = products or order.get("products") or []
        only_one = len(srcs) == 1
        rows: List[Dict[str, Any]] = []
        for p in srcs:
            row = dict(p)
            u = str(row.get("url") or "").strip()
            if landed and (only_one or (src and u == src)):
                row["url"] = landed
            rows.append(row)

        snap = self._pull_site_from_order(order)
        books_pc = (
            snap.get("pc_mark") or self._ensure_callback_pc_mark(order) or ""
        ).strip()
        books_store = (snap.get("store_name") or self._store_name(order) or "").strip()
        books_card = (
            snap.get("credit_card") or self._credit_card_label(order) or ""
        ).strip()

        cfg = dict(self.config)
        ri = dict(cfg.get("rakuten_ichiba") or {})
        api = dict(cfg.get("order_api") or {})
        if books_pc:
            api["pc_mark"] = books_pc
        if books_store:
            ri["store_name"] = books_store
        if books_card:
            ri["add_no_credit_card"] = books_card
        ri["handoff_from_books"] = True
        cfg["order_api"] = api
        cfg["rakuten_ichiba"] = ri

        order2 = dict(order)
        if rows:
            order2["products"] = rows
        order2["_pull_site"] = {
            "pc_mark": books_pc,
            "store_name": books_store,
            "credit_card": books_card,
        }
        order2["_handoff_from_books"] = True
        self.logger.info(
            "乐天书店：订单 %s 打开后为市场商品，转交市场流程 url=%s "
            "PcMark=%s StoreName=%s",
            order.get("order_id"),
            landed or (rows[0].get("url") if rows else ""),
            books_pc,
            books_store,
        )
        ichiba = RakutenIchibaOrderProcessor(cfg, self.browser_manager)
        return ichiba.process_order(order2)

    def _pull_site_from_order(self, order: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        """拉单站身份快照（市场→书店转交流程时写入 order._pull_site）。"""
        snap = {}
        if isinstance(order, dict):
            raw = order.get("_pull_site")
            if isinstance(raw, dict):
                snap = raw
        return {
            "pc_mark": str(snap.get("pc_mark") or "").strip(),
            "store_name": str(snap.get("store_name") or "").strip(),
            "credit_card": str(snap.get("credit_card") or "").strip(),
        }

    def _store_name(self, order: Optional[Dict[str, Any]] = None) -> str:
        snap = self._pull_site_from_order(order)
        if snap.get("store_name"):
            return snap["store_name"]
        if self._is_ichiba_handoff():
            return _cfg_text(
                self.rb_cfg.get("pull_store_name"),
                self.rb_cfg.get("store_name"),
                default="乐天市场",
            )
        return _cfg_text(self.rb_cfg.get("store_name"), default="乐天书店")

    def _credit_card_label(self, order: Optional[Dict[str, Any]] = None) -> str:
        snap = self._pull_site_from_order(order)
        if snap.get("credit_card"):
            return str(snap["credit_card"]).strip()
        pay = (self.config.get("payment") or {})
        if self._is_ichiba_handoff():
            # 转交时绝不能落到书店 PcMark；卡号与市场同为 8828
            return _cfg_text(
                self.rb_cfg.get("pull_credit_card"),
                self.rb_cfg.get("add_no_credit_card"),
                pay.get("add_no_credit_card"),
                default="8828",
            )
        return _cfg_text(
            self.rb_cfg.get("add_no_credit_card"),
            pay.get("add_no_credit_card"),
            default="8828",
        )

    def _ensure_callback_pc_mark(self, order: Optional[Dict[str, Any]] = None) -> str:
        """保证 config.order_api.pc_mark 为拉单站；转交时强制 rakuten。"""
        api = dict(self.config.get("order_api") or {})
        snap = self._pull_site_from_order(order)
        want = (
            snap.get("pc_mark")
            or (self.rb_cfg.get("pull_pc_mark") if self._is_ichiba_handoff() else "")
            or (api.get("pc_mark") or "")
        ).strip()
        if self._is_ichiba_handoff() and not want:
            want = "rakuten"
        if want and api.get("pc_mark") != want:
            api["pc_mark"] = want
            self.config["order_api"] = api
            self.logger.info("乐天书店：回调 PcMark 锁定为拉单站 %s", want)
        return (api.get("pc_mark") or want or "").strip()

    def _log_callback_identity(self, phase: str, order: Dict[str, Any]) -> None:
        api = self.config.get("order_api") or {}
        self.logger.info(
            "乐天书店：%s 回调身份 PcMark=%s StoreName=%s CreditCard=%s handoff=%s",
            phase,
            api.get("pc_mark") or "",
            self._store_name(order),
            self._credit_card_label(order),
            self._is_ichiba_handoff(),
        )

    def _refresh_order_mark(self, order: Dict[str, Any], *, reason: str = "") -> str:
        """已废弃：getOrderSimple 已禁用。保留空实现以免旧调用报错。"""
        _ = (order, reason)
        return ""

    def _make_summary(
        self,
        order: Dict[str, Any],
        *,
        success: bool = False,
        failure_reason: str = "",
        payment_method: str = "rakuten_one_click",
        check_cart_requested: bool = False,
        check_cart_response: str = "未请求",
        add_no_requested: bool = False,
        add_no_response: str = "未请求",
        update_errors: Optional[List[str]] = None,
        runner_pause_requested: bool = False,
    ) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "order_no": str(order.get("order_no") or order.get("order_id") or ""),
            "success": success,
            "payment_method": payment_method,
            "failure_reason": failure_reason,
            "check_cart_requested": check_cart_requested,
            "check_cart_response": check_cart_response,
            "add_no_requested": add_no_requested,
            "add_no_response": add_no_response,
            "update_errors": update_errors or [],
        }
        if runner_pause_requested:
            d["runner_pause_requested"] = True
        return d

    def _cart_item_count(self, driver) -> int:
        """以商品行 / js-itemNum 为准；勿用 page_source 搜空车文案（隐藏 DOM 常驻）。"""
        try:
            el = driver.find_element(By.CSS_SELECTOR, "#js-itemNum")
            text = (el.text or "").strip()
            if text.isdigit():
                return int(text)
        except Exception:
            pass
        try:
            rows = driver.find_elements(
                By.CSS_SELECTOR, ".item-list .js-item, .item-list .item.selected, .item-list .item"
            )
            return len(rows or [])
        except Exception:
            return -1

    def _clear_cart(self, driver) -> None:
        cart_url = (self.rb_cfg.get("cart_url") or "").strip() or (
            "https://books.step.rakuten.co.jp/rms/mall/book/bs/Cart"
        )
        self._navigate(driver, cart_url.split("#")[0])
        time.sleep(float(self.rb_cfg.get("wait_after_cart_load_seconds", 2)))
        n = self._cart_item_count(driver)
        if n == 0:
            self.logger.info("乐天书店：购物车已为空（itemNum=0），跳过清空")
            return
        if n < 0:
            self.logger.info("乐天书店：未能读取购物车件数，仍尝试清空按钮")
        else:
            self.logger.info("乐天书店：购物车有 %s 件，执行清空", n)
        sel = (self.rb_cfg.get("clear_cart_button_css") or "button[name=basket_clear]").strip()
        try:
            btn = WebDriverWait(driver, 8).until(EC.element_to_be_clickable((By.CSS_SELECTOR, sel)))
            driver.execute_script("arguments[0].click();", btn)
            time.sleep(2)
            n2 = self._cart_item_count(driver)
            if n2 == 0:
                self.logger.info("乐天书店：清空购物车完成")
            elif n2 > 0:
                self.logger.warning("乐天书店：清空后仍有 %s 件", n2)
        except Exception as e:
            # 仅当确认已空才当作可忽略
            if self._cart_item_count(driver) == 0:
                self.logger.info("乐天书店：无清空按钮且购物车为空")
            else:
                self.logger.warning("乐天书店：清空购物车失败: %s", e)
                raise

    def _book_cart_key(self, url: str) -> str:
        return extract_rakuten_book_id(str(url or "").strip()) or ""

    @staticmethod
    def _book_line_alias_keys(url: str, goods_no: str = "") -> List[str]:
        """同一 SKU 的书号别名：/rb/{id}、item.../book/{id}、m.../i/{id}、GoodsNo book:{itemId}。"""
        keys: List[str] = []
        raw = str(url or "").strip()
        bid = extract_rakuten_book_id(raw)
        if bid:
            keys.append(bid)
        gno = str(goods_no or "").strip()
        if gno:
            keys.append(gno)
            if ":" in gno:
                tail = gno.split(":", 1)[-1].strip()
                if tail.isdigit():
                    keys.append(tail)
                    keys.append("book:%s" % tail)
        blob = raw
        try:
            from urllib.parse import unquote

            blob = "%s %s" % (raw, unquote(raw))
        except Exception:
            pass
        for m in _BOOK_MOBILE_ID_RE.finditer(blob):
            mid = m.group("id")
            keys.append(mid)
            keys.append("book:%s" % mid)
        seen = set()
        out: List[str] = []
        for k in keys:
            if k and k not in seen:
                seen.add(k)
                out.append(k)
        return out

    def _book_alias_to_canonical(
        self, products: List[Dict[str, Any]]
    ) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        for product in products or []:
            lines = list(product.get("_source_lines") or [product])
            for line in lines:
                url = str(line.get("url") or product.get("url") or "")
                canon = self._book_cart_key(url)
                if not canon:
                    continue
                _, gno = self._api_goods_id_and_no(line)
                for key in self._book_line_alias_keys(url, gno):
                    mapping[key] = canon
        return mapping

    @staticmethod
    def _normalize_qty_map_keys(
        qty: Dict[str, int], alias_to_canon: Dict[str, str]
    ) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for key, val in (qty or {}).items():
            ck = alias_to_canon.get(str(key or "").strip()) or str(key or "").strip()
            if not ck:
                continue
            try:
                n = int(val or 0)
            except Exception:
                n = 0
            out[ck] = int(out.get(ck) or 0) + n
        return out

    def _merge_duplicate_book_products(
        self, products: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        按 /rb/{id} 合并接口重复行，数量相加。
        书店详情页再点一次「買い物かごに入れる」通常不会把已在车内的同一书号从 1 累加到 N，
        必须在数量框一次选好合计数量后加购。
        回调仍按 _source_lines 逐行 addedCartCallbackSimple。
        """
        merged: List[Dict[str, Any]] = []
        index_by_key: Dict[str, int] = {}
        for product in products or []:
            key = self._book_cart_key(str(product.get("url") or ""))
            try:
                qty = max(1, int(product.get("quantity") or 1))
            except Exception:
                qty = 1
            if not key:
                merged.append(
                    {
                        **product,
                        "quantity": qty,
                        "_source_lines": list(product.get("_source_lines") or [product]),
                    }
                )
                continue
            if key in index_by_key:
                item = merged[index_by_key[key]]
                item["quantity"] = int(item.get("quantity") or 0) + qty
                item["_source_lines"].extend(
                    list(product.get("_source_lines") or [product])
                )
                continue
            index_by_key[key] = len(merged)
            row = dict(product)
            row["quantity"] = qty
            row["_source_lines"] = list(product.get("_source_lines") or [product])
            merged.append(row)
        if len(merged) < len(products or []):
            self.logger.info(
                "乐天书店：接口商品行 %s 条已合并为 %s 次加购（按书号）",
                len(products or []),
                len(merged),
            )
            for item in merged:
                self.logger.info(
                    "乐天书店：合并项 qty=%s lines=%s url=%s",
                    item.get("quantity"),
                    len(item.get("_source_lines") or []),
                    normalize_rakuten_books_product_url(str(item.get("url") or "")),
                )
        return merged

    def _expected_book_quantities(
        self, products: List[Dict[str, Any]]
    ) -> Dict[str, int]:
        expected: Dict[str, int] = {}
        for product in products or []:
            lines = list(product.get("_source_lines") or [product])
            for line in lines:
                key = self._book_cart_key(
                    str(line.get("url") or product.get("url") or "")
                )
                if not key:
                    continue
                try:
                    qty = max(1, int(line.get("quantity") or 1))
                except Exception:
                    qty = 1
                expected[key] = int(expected.get(key) or 0) + qty
        return expected

    @staticmethod
    def _qty_maps_match(expected: Dict[str, int], actual: Dict[str, int]) -> bool:
        if not expected:
            return False
        for key, qty in expected.items():
            if int(actual.get(key) or 0) != int(qty or 0):
                return False
        if sum(int(v or 0) for v in expected.values()) != sum(
            int(v or 0) for v in actual.values()
        ):
            return False
        return True

    def _units_tag(self, el) -> str:
        try:
            return (el.tag_name or "").strip().lower()
        except Exception:
            return ""

    def _select_option_values(self, driver, sel_el) -> List[int]:
        if self._units_tag(sel_el) == "input":
            try:
                mx = str(sel_el.get_attribute("max") or "").strip()
                mn_raw = str(sel_el.get_attribute("min") or "1").strip()
                mn = int(re.sub(r"[^\d]", "", mn_raw) or "1")
                if mx:
                    hi = int(re.sub(r"[^\d]", "", mx) or "0")
                    if hi >= mn and hi <= 200:
                        return list(range(mn, hi + 1))
            except Exception:
                pass
            return []
        try:
            raw = driver.execute_script(_JS_SELECT_VALUES, sel_el) or []
        except Exception:
            raw = []
        out: List[int] = []
        for x in raw:
            try:
                n = int(x)
            except Exception:
                continue
            if n > 0 and n not in out:
                out.append(n)
        if out:
            return out
        try:
            picker = Select(sel_el)
            for opt in picker.options:
                n = int(re.sub(r"[^\d]", "", opt.get_attribute("value") or "") or "0")
                if n > 0 and n not in out:
                    out.append(n)
        except Exception:
            pass
        return out

    def _read_select_qty(self, driver, sel_el) -> int:
        try:
            raw = driver.execute_script(_JS_SELECT_VALUE, sel_el) or ""
            n = int(re.sub(r"[^\d]", "", str(raw)) or "0")
            if n > 0:
                return n
        except Exception:
            pass
        try:
            picker = Select(sel_el)
            raw = picker.first_selected_option.get_attribute("value") or ""
            return int(re.sub(r"[^\d]", "", raw) or "0")
        except Exception:
            return 0

    def _set_native_units_select(self, driver, sel_el, quantity: int) -> int:
        qty = max(1, int(quantity or 1))
        if self._units_tag(sel_el) == "input":
            try:
                raw = driver.execute_script(_JS_SET_INPUT_QTY, sel_el, qty)
                n = int(re.sub(r"[^\d]", "", str(raw or "")) or "0")
                if n == qty:
                    return n
            except Exception as e:
                self.logger.warning("乐天书店：JS 设置数量框失败: %s", e)
            try:
                sel_el.clear()
                sel_el.send_keys(str(qty))
            except Exception:
                pass
            return self._read_select_qty(driver, sel_el)
        options = self._select_option_values(driver, sel_el)
        if options and qty not in options:
            self.logger.warning(
                "乐天书店：数量下拉无选项 %s，可选=%s", qty, options
            )
            return self._read_select_qty(driver, sel_el)
        try:
            raw = driver.execute_script(_JS_SET_SELECT_QTY, sel_el, qty)
            n = int(re.sub(r"[^\d]", "", str(raw or "")) or "0")
            if n == qty:
                return n
        except Exception as e:
            self.logger.warning("乐天书店：JS 设置数量失败: %s", e)
        try:
            Select(sel_el).select_by_value(str(qty))
        except Exception:
            try:
                Select(sel_el).select_by_visible_text(str(qty))
            except Exception:
                pass
        return self._read_select_qty(driver, sel_el)

    def _parse_person_qty_limit(self, driver) -> Optional[int]:
        texts: List[str] = []
        try:
            for el in driver.find_elements(
                By.CSS_SELECTOR, "p.status__warning__text, .status__warning"
            ):
                texts.append(el.text or "")
        except Exception:
            pass
        blob = "\n".join(texts)
        m = _PERSON_QTY_LIMIT_RE.search(blob)
        if m:
            return int(m.group(1))
        return None

    def _cart_item_rows(self, driver):
        css = (self.rb_cfg.get("cart_item_row_css") or _CART_ITEM_ROW_CSS).strip()
        try:
            return list(driver.find_elements(By.CSS_SELECTOR, css) or [])
        except Exception:
            return []

    def _cart_row_book_id(self, row) -> str:
        try:
            for a in row.find_elements(By.CSS_SELECTOR, "a[href*='/rb/']"):
                bid = extract_rakuten_book_id(a.get_attribute("href") or "") or ""
                if bid:
                    return bid
        except Exception:
            pass
        return ""

    def _cart_row_units_el(self, row):
        css = (self.rb_cfg.get("cart_units_select_css") or _CART_UNITS_CSS).strip()
        return row.find_element(By.CSS_SELECTOR, css)

    def _cart_row_qty(self, driver, row) -> int:
        try:
            sel = self._cart_row_units_el(row)
            n = self._read_select_qty(driver, sel)
            if n > 0:
                return n
        except Exception:
            pass
        try:
            inner = row.find_element(By.CSS_SELECTOR, ".customSelectInner")
            return int(re.sub(r"[^\d]", "", inner.text or "0") or "0")
        except Exception:
            return 0

    def _log_cart_already_ordered(self, driver) -> None:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, ".duplicateAlert"):
                txt = " ".join((el.text or "").split())
                if txt:
                    self.logger.warning("乐天书店：购物车提示已下过单 %s", txt)
        except Exception:
            pass

    def _parse_cart_book_quantities(self, driver) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for row in self._cart_item_rows(driver):
            bid = self._cart_row_book_id(row)
            if not bid:
                continue
            num = self._cart_row_qty(driver, row)
            out[bid] = int(out.get(bid) or 0) + int(num or 0)
        return out

    def _try_fix_cart_quantities(
        self, driver, expected: Dict[str, int]
    ) -> Dict[str, int]:
        for row in self._cart_item_rows(driver):
            bid = self._cart_row_book_id(row)
            want = int(expected.get(bid) or 0)
            if not bid or want <= 0:
                continue
            actual = self._cart_row_qty(driver, row)
            if actual == want:
                continue
            try:
                sel = self._cart_row_units_el(row)
                options = self._select_option_values(driver, sel)
                if options and want not in options:
                    self.logger.error(
                        "乐天书店：购物车数量无法改为 %s book=%s 可选=%s",
                        want,
                        bid,
                        options,
                    )
                    continue
                got = self._set_native_units_select(driver, sel, want)
                self.logger.info(
                    "乐天书店：购物车改数量 book=%s want=%s was=%s got=%s options=%s",
                    bid,
                    want,
                    actual,
                    got,
                    options,
                )
            except Exception as e:
                self.logger.warning(
                    "乐天书店：购物车无法改数量 book=%s want=%s err=%s", bid, want, e
                )
        time.sleep(1.5)
        return self._parse_cart_book_quantities(driver)

    def _ensure_cart_quantities(
        self, driver, products: List[Dict[str, Any]]
    ) -> Tuple[bool, str]:
        expected = self._expected_book_quantities(products)
        self._log_cart_already_ordered(driver)
        rows = self._cart_item_rows(driver)
        actual = self._parse_cart_book_quantities(driver)
        self.logger.info(
            "乐天书店：加购后购物车数量 expected=%s actual=%s rows=%s",
            expected,
            actual,
            len(rows),
        )
        if self._qty_maps_match(expected, actual):
            return True, ""
        if expected and not rows:
            return False, "购物车为空 expected=%s" % expected
        actual = self._try_fix_cart_quantities(driver, expected)
        self.logger.info(
            "乐天书店：购物车改数量后 expected=%s actual=%s", expected, actual
        )
        if self._qty_maps_match(expected, actual):
            return True, ""
        msg = "购物车数量与订单不符 expected=%s actual=%s" % (expected, actual)
        return False, msg

    def _confirm_page_book_quantities(
        self, goods_list: List[Dict[str, Any]]
    ) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for g in goods_list or []:
            no = str(g.get("No") or "").strip()
            if not no or no.startswith("unknown_"):
                continue
            try:
                num = max(1, int(g.get("Num") or 1))
            except Exception:
                num = 1
            out[no] = int(out.get(no) or 0) + num
        return out

    def _books_pdp_url(self, product_url: str) -> str:
        raw = (product_url or "").strip()
        bid = extract_rakuten_book_id(raw)
        if bid:
            return "https://books.rakuten.co.jp/rb/%s/" % bid
        unwrapped = _unwrap_afl_product_url(raw)
        bid = extract_rakuten_book_id(unwrapped)
        if bid:
            return "https://books.rakuten.co.jp/rb/%s/" % bid
        return (unwrapped or raw).split("#")[0]

    def _find_pdp_add_button(self, driver, add_btn_css: str):
        sels = [
            s.strip()
            for s in str(add_btn_css or "").split(",")
            if s.strip()
        ] or ["button.new_addToCart"]
        sels.extend(
            [
                "div.new_buyButton button.new_addToCart",
                "div.new_buyButton button[type='submit']",
                "form[action*='/bs/Cart'] button[type='submit']",
            ]
        )
        seen = set()
        for sel in sels:
            if sel in seen:
                continue
            seen.add(sel)
            try:
                for el in driver.find_elements(By.CSS_SELECTOR, sel):
                    try:
                        if el.is_displayed():
                            return el
                    except Exception:
                        continue
            except Exception:
                continue
        return None

    def _pdp_units_css(self) -> str:
        """配置里的旧 select#units 不能挤掉现用的 input#units。"""
        extra = str(self.rb_cfg.get("units_select_css") or "").strip()
        parts: List[str] = []
        seen = set()
        for chunk in (
            extra,
            _PDP_UNITS_CSS,
            "input[name='units']",
            "input[id*='units']",
            "input[type='number'][id*='unit']",
        ):
            for sel in str(chunk).split(","):
                sel = sel.strip()
                if sel and sel not in seen:
                    seen.add(sel)
                    parts.append(sel)
        return ", ".join(parts)

    def _find_pdp_units_el(self, driver, timeout: float = 20.0):
        """找可见数量框；隐藏的旧 select#units 不算命中。"""
        css = self._pdp_units_css()
        deadline = time.time() + max(2.0, float(timeout))
        seen_dump: List[str] = []
        while time.time() < deadline:
            seen_dump = []
            try:
                els = driver.find_elements(By.CSS_SELECTOR, css)
            except Exception:
                els = []
            visible = None
            for el in els:
                try:
                    tag = (el.tag_name or "").strip().lower()
                    eid = (el.get_attribute("id") or "").strip()
                    vis = False
                    try:
                        vis = bool(el.is_displayed())
                    except Exception:
                        vis = False
                    seen_dump.append("%s#%s vis=%s" % (tag, eid, vis))
                    if vis and visible is None:
                        visible = el
                except Exception:
                    continue
            if visible is not None:
                return visible, seen_dump
            time.sleep(0.4)
        return None, seen_dump

    def _dump_pdp_qty_inputs(self, driver) -> str:
        try:
            raw = driver.execute_script(
                """
                var out = [];
                var nodes = document.querySelectorAll('input, select');
                for (var i = 0; i < nodes.length && out.length < 16; i++) {
                  var el = nodes[i];
                  var id = el.id || '';
                  var name = el.name || '';
                  var typ = (el.getAttribute('type') || el.tagName || '').toLowerCase();
                  var hay = (id + ' ' + name + ' ' + typ).toLowerCase();
                  if (hay.indexOf('unit') < 0 && hay.indexOf('qty') < 0
                      && typ !== 'number' && typ !== 'tel' && el.tagName !== 'SELECT')
                    continue;
                  out.push({
                    tag: el.tagName, id: id, name: name, type: typ,
                    vis: !!(el.getClientRects && el.getClientRects().length),
                    value: String(el.value || '').slice(0, 24)
                  });
                }
                var title = '';
                try { title = document.title || ''; } catch (e) {}
                var h1 = '';
                try {
                  var h = document.querySelector('h1');
                  h1 = h ? (h.innerText || '').replace(/\\s+/g, ' ').slice(0, 80) : '';
                } catch (e2) {}
                return {url: location.href, title: title, h1: h1, inputs: out};
                """
            )
        except Exception as e:
            return "dump_err=%s" % e
        return str(raw)[:900]

    def _books_checkout_fail_hint(self, driver) -> str:
        bits: List[str] = []
        try:
            bits.append("url=%s" % (driver.current_url or ""))
        except Exception:
            bits.append("url=?")
        try:
            title = (driver.title or "").strip()
            if title:
                bits.append("title=%s" % title[:80])
        except Exception:
            pass
        try:
            bits.append("confirm=%s" % self._is_books_confirm_page(driver))
        except Exception:
            pass
        try:
            bits.append("cart=%s" % self._is_books_cart_page(driver))
        except Exception:
            pass
        labels: List[str] = []
        try:
            for el in driver.find_elements(
                By.CSS_SELECTOR, "button, input[type='submit'], a.btn"
            ):
                try:
                    if not el.is_displayed():
                        continue
                    t = " ".join(
                        (
                            (el.text or "")
                            + " "
                            + (el.get_attribute("value") or "")
                            + " "
                            + (el.get_attribute("name") or "")
                        ).split()
                    )
                    if t:
                        labels.append(t[:40])
                    if len(labels) >= 8:
                        break
                except Exception:
                    continue
        except Exception:
            pass
        if labels:
            bits.append("buttons=%s" % labels)
        return " ".join(bits)

    def _raise_if_page_prohibited(self, driver) -> None:
        hit = match_visible_page(driver, self.config)
        if hit:
            raise ProhibitedItemBlocked(hit)

    def _notify_prohibited_and_stop(self, order: Dict[str, Any], hit) -> None:
        notify_prohibited_stop(
            self.feishu_notifier,
            order,
            hit,
            self.logger,
            "乐天书店",
            self.config,
        )

    def _add_product_to_cart(self, driver, product_url: str, quantity: int) -> None:
        target = self._books_pdp_url(product_url)
        if is_kobo_ebook_url(product_url) or is_kobo_ebook_url(target):
            raise RuntimeError(
                "该链接是乐天 Kobo 电子书，无法走书店实体购物车加购: %s"
                % (target or product_url)
            )
        self._navigate(driver, target)
        time.sleep(float(self.rb_cfg.get("wait_after_pdp_load_seconds", 2)))
        self._raise_if_page_prohibited(driver)
        landed = ""
        try:
            landed = str(driver.current_url or "").strip()
        except Exception:
            landed = ""
        if self._looks_like_ichiba_pdp(landed):
            self.logger.warning(
                "乐天书店：打开后落到市场详情页，转交市场流程 %s → %s",
                target,
                landed,
            )
            raise RakutenIchibaHandoffNeeded(landed)
        add_btn_css = (
            self.rb_cfg.get("add_to_cart_button_css") or "button.new_addToCart"
        ).strip()
        qty = max(1, int(quantity or 1))
        sel_el, found_dump = self._find_pdp_units_el(driver, 20)
        if sel_el is None:
            btn = self._find_pdp_add_button(driver, add_btn_css)
            extra = self._dump_pdp_qty_inputs(driver)
            self.logger.warning(
                "乐天书店：数量框超时 css命中=%s dump=%s url=%s",
                found_dump,
                extra,
                target,
            )
            if btn is not None and qty == 1:
                self.logger.warning(
                    "乐天书店：未找到数量框，数量=1 直接点加购 %s", target
                )
                self._random_pre_click_wait("買い物かごに入れる")
                driver.execute_script("arguments[0].click();", btn)
                time.sleep(float(self.rb_cfg.get("wait_after_add_cart_seconds", 3)))
                return
            raise RuntimeError(
                "详情页未找到数量框（现为 input#units 数字框，旧 select#units 已失效）"
                " url=%s found=%s dump=%s"
                % (target or product_url, found_dump, extra)
            )
        options = self._select_option_values(driver, sel_el)
        person_limit = self._parse_person_qty_limit(driver)
        max_allowed = None
        if options:
            max_allowed = max(options)
        if person_limit:
            max_allowed = (
                min(max_allowed, person_limit)
                if max_allowed is not None
                else person_limit
            )
        self.logger.info(
            "乐天书店：详情页数量 want=%s tag=%s options=%s 限购=%s %s",
            qty,
            self._units_tag(sel_el) or "?",
            options,
            person_limit,
            target,
        )
        if max_allowed is not None and qty > max_allowed:
            raise RuntimeError(
                "订单数量 %s 超过页面上限 %s（选项=%s 1人N个=%s）"
                % (qty, max_allowed, options, person_limit)
            )
        selected = self._set_native_units_select(driver, sel_el, qty)
        self.logger.info(
            "乐天书店：详情页加购 want_qty=%s selected=%s %s",
            qty,
            selected,
            target,
        )
        if selected != qty:
            raise RuntimeError(
                "详情页未能选择数量 want=%s selected=%s options=%s"
                % (qty, selected, options)
            )
        self._random_pre_click_wait("買い物かごに入れる")
        btn = self._find_pdp_add_button(driver, add_btn_css)
        if btn is None:
            try:
                btn = WebDriverWait(driver, 8).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, add_btn_css))
                )
            except TimeoutException:
                raise RuntimeError(
                    "详情页未找到「買い物かごに入れる」按钮 url=%s" % target
                )
        driver.execute_script("arguments[0].click();", btn)
        time.sleep(float(self.rb_cfg.get("wait_after_add_cart_seconds", 3)))

    def _is_books_confirm_page(self, driver) -> bool:
        """是否已在注文内容の確認（可点「注文を確定する」）。"""
        for el in driver.find_elements(
            By.CSS_SELECTOR, "button.btn-red[name='commit_order'], button[name='commit_order']"
        ):
            try:
                if el.is_displayed():
                    return True
            except Exception:
                continue
        try:
            title = (driver.title or "").strip()
            if "注文内容の確認" in title:
                return True
        except Exception:
            pass
        try:
            src = driver.page_source or ""
        except Exception:
            return False
        return "注文内容の確認" in src and "name=\"commit_order\"" in src.replace("'", '"')

    def _find_books_commit_button(self, driver, commit_sel: str = ""):
        """查找确认页红色「注文を確定する」（侧栏 float 也可能挡住 clickable 判定）。"""
        sels = [
            s.strip()
            for s in str(commit_sel or "").split(",")
            if s.strip()
        ] or [
            "button.btn-red[name='commit_order']",
            "button[name='commit_order']",
            "form[action*='ConfirmOrderFork'] button[name='commit_order']",
            ".js-float-box button[name='commit_order']",
            ".area-cost-detail button[name='commit_order']",
        ]
        for sel in sels:
            try:
                for el in driver.find_elements(By.CSS_SELECTOR, sel):
                    try:
                        if el.is_displayed():
                            return el
                    except Exception:
                        continue
            except Exception:
                continue
        try:
            for el in driver.find_elements(
                By.XPATH,
                "//button[@name='commit_order' or contains(normalize-space(.),'注文を確定する')]",
            ):
                try:
                    if el.is_displayed():
                        return el
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def _books_commit_button_disabled(self, driver, btn=None) -> bool:
        el = btn if btn is not None else self._find_books_commit_button(driver)
        if el is None:
            return False
        try:
            if bool(el.get_attribute("disabled")):
                return True
            aria = (el.get_attribute("aria-disabled") or "").strip().lower()
            if aria in ("true", "1"):
                return True
            cls = (el.get_attribute("class") or "").lower()
            if "disabled" in cls.split() or "btn-red disabled" in cls:
                return True
        except Exception:
            return False
        return False

    def _books_purchase_limit_reason(self, driver) -> str:
        """
        确认页限购：警告文案 + 「注文を確定する」禁用。
        例：ご注文可能な個数に制限のある商品がございました。
        """
        src = ""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        hints: List[str] = []
        page_keys = (
            "ご注文可能な個数に制限",
            "購入可能な個数を超えて",
            "購入可能な数量に限り",
            "個数に制限のある商品",
        )
        for k in page_keys:
            if k in src:
                hints.append(k)
        try:
            for el in driver.find_elements(
                By.CSS_SELECTOR,
                ".alert, .txt-red, .information, [class*='warning'], [class*='caution']",
            ):
                try:
                    if not el.is_displayed():
                        continue
                    t = " ".join((el.text or "").split())
                except Exception:
                    continue
                if t and any(
                    x in t
                    for x in ("個数に制限", "購入可能な個数", "購入可能な数量", "ご購入いただけません")
                ):
                    if t not in hints:
                        hints.append(t[:200])
        except Exception:
            pass
        disabled = self._books_commit_button_disabled(driver)
        if not hints:
            return ""
        msg = "限购商品已达上限: " + "；".join(hints[:3])
        if disabled:
            msg += "；注文を確定する已禁用"
        return msg

    def _handle_purchase_limit_cancel(self, order: Dict[str, Any], messages: List[str]) -> None:
        msgs = [LIMIT_CANCEL_TICKET] + [str(m) for m in (messages or []) if str(m).strip()]
        auto_cancel_and_notify(
            order,
            self.config,
            msgs,
            reason=LIMIT_CANCEL_REASON,
            feishu_notifier=self.feishu_notifier,
            logger=self.logger,
            ticket_creator=self.ticket_creator,
            human_reason="乐天书店限购自动删单失败，请人工处理。",
            user_log=LIMIT_CANCEL_USER_LOG,
            ticket_on_success=True,
        )

    def _click_books_commit_order(self, driver, commit_sel: str = "") -> None:
        """
        点击书店确认页「注文を確定する」。
        不依赖 element_to_be_clickable（右侧绝对定位浮层常导致误判不可点）。
        """
        from src.utils.dev_test import DevTestStopBeforePurchase, stop_before_purchase

        if stop_before_purchase(self.config):
            raise DevTestStopBeforePurchase("本地测试：停在注文確定前")
        self._random_pre_click_wait("注文を確定する")
        last_err = ""
        for attempt in range(1, 4):
            self._ensure_session_after_nav(driver)
            if self._is_books_cookie_invalid_page(driver):
                self._recover_from_cookie_error_via_cart(driver)
            if not self._is_books_confirm_page(driver):
                # 已离开确认页视为成功
                if self._is_books_success_page(driver):
                    return
                self._pass_books_checkout_intermediates(driver)

            btn = self._find_books_commit_button(driver, commit_sel)
            if btn is None:
                last_err = "未找到「注文を確定する」按钮"
                self.logger.warning("乐天书店：%s（第 %s 次）", last_err, attempt)
                time.sleep(1.5)
                continue

            limit = self._books_purchase_limit_reason(driver)
            if limit or self._books_commit_button_disabled(driver, btn):
                if not limit:
                    limit = self._books_purchase_limit_reason(driver)
                if limit:
                    raise RuntimeError(limit)
                last_err = "注文を確定する已禁用"
                self.logger.warning("乐天书店：%s（第 %s 次）", last_err, attempt)
                time.sleep(1.5)
                continue

            try:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center', inline:'nearest'});",
                    btn,
                )
            except Exception:
                pass
            time.sleep(0.35)

            clicked = False
            try:
                driver.execute_script("arguments[0].click();", btn)
                clicked = True
                self.logger.info(
                    "乐天书店：JS 点击注文を確定する（第 %s 次）", attempt
                )
            except Exception as e:
                last_err = "JS click 失败: %s" % e
            if not clicked:
                try:
                    btn.click()
                    clicked = True
                    self.logger.info(
                        "乐天书店：原生点击注文を確定する（第 %s 次）", attempt
                    )
                except Exception as e:
                    last_err = "原生 click 失败: %s" % e
            if not clicked:
                # 带 commit_order 字段提交表单（与按钮 name/value 一致）
                try:
                    ok = driver.execute_script(
                        """
                        var b = document.querySelector("button[name='commit_order']");
                        if (!b) return false;
                        var f = b.form || b.closest('form');
                        if (!f) { b.click(); return true; }
                        var h = document.createElement('input');
                        h.type = 'hidden';
                        h.name = 'commit_order';
                        h.value = 'true';
                        f.appendChild(h);
                        f.submit();
                        return true;
                        """
                    )
                    if ok:
                        clicked = True
                        self.logger.info(
                            "乐天书店：表单 submit(commit_order)（第 %s 次）", attempt
                        )
                    else:
                        last_err = "表单 submit 未找到 commit_order"
                except Exception as e:
                    last_err = "表单 submit 失败: %s" % e

            if not clicked:
                time.sleep(1.2)
                continue

            # 给跳转一点时间；确定后常出现 session/upgrade
            time.sleep(1.2)
            self._ensure_session_after_action(wait_seconds=8.0)
            if self._is_books_success_page(driver):
                return
            if self._is_books_cookie_invalid_page(driver):
                self.logger.warning(
                    "乐天书店：注文確定后落到 Cookie 无效页(u0001)，返回购物车重试结算"
                )
                self._recover_from_cookie_error_via_cart(driver)
                if not self._is_books_confirm_page(driver):
                    self._pass_books_checkout_intermediates(driver)
                continue
            if not self._is_books_confirm_page(driver):
                self.logger.info("乐天书店：已离开注文確認页")
                return
            self.logger.warning(
                "乐天书店：点击注文を確定する后仍在确认页，准备重试（%s/3）",
                attempt,
            )
            time.sleep(1.5)

        raise RuntimeError(
            last_err or "多次点击「注文を確定する」后仍停留在确认页"
        )

    def _is_books_success_page(self, driver) -> bool:
        """注文完了（step5 thankyou）页，或已进入注文・配送状況の確認。"""
        if self._is_books_cookie_invalid_page(driver):
            return False
        try:
            title = (driver.title or "").strip()
            if "注文完了" in title:
                return True
            # 用户提供的最终详情页 title
            if "注文配送状況の確認" in title or "注文・配送状況の確認" in title:
                return True
        except Exception:
            pass
        try:
            if driver.find_elements(By.CSS_SELECTOR, "div.order-number"):
                return True
        except Exception:
            pass
        # 配送状況確認页：有注文番号即可视为已下单成功
        if self._is_books_delivery_status_page(driver):
            return True
        try:
            el = driver.find_element(By.CSS_SELECTOR, "#ratOrderId")
            if (el.get_attribute("value") or "").strip():
                return True
        except Exception:
            pass
        try:
            src = driver.page_source or ""
        except Exception:
            return False
        success_kw = (self.rb_cfg.get("success_page_text") or "注文完了").strip()
        markers = (
            success_kw,
            "ご注文ありがとうございました",
            "step5_purchase_complete",
            "cart__main__step5",
            'id="ratOrderId"',
            "注文・配送状況の確認",
            "注文配送状況の確認",
            'class="order-info__number"',
            'name="rms_order_number"',
        )
        return any(m and m in src for m in markers)

    def _is_books_delivery_status_page(self, driver) -> bool:
        """
        Myページ「注文・配送状況の確認」详情页（截图目标页）。
        特征见用户提供的 HTML：.order-info__number / input[name=rms_order_number]
        """
        try:
            for el in driver.find_elements(
                By.CSS_SELECTOR,
                "span.order-info__number, input[name='rms_order_number']",
            ):
                try:
                    if el.tag_name.lower() == "input":
                        val = (el.get_attribute("value") or "").strip()
                    else:
                        val = (el.text or "").strip()
                    if val and re.search(r"\d{6}-\d{8}-\d+", val):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        try:
            title = (driver.title or "").strip()
            if "配送状況" in title and "確認" in title:
                return True
        except Exception:
            pass
        try:
            src = driver.page_source or ""
        except Exception:
            return False
        return ("注文・配送状況の確認" in src or "注文配送状況の確認" in src) and (
            "order-info__number" in src or 'name="rms_order_number"' in src
        )

    def _extract_books_order_info(self, driver) -> Tuple[str, str]:
        """
        从注文完了页或配送状況確認页解析注文番号与详情 URL。
        """
        purchase_no = ""
        detail_url = ""
        back_number = ""

        # 0) 配送状況確認页（用户提供的最终 HTML）
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, "span.order-info__number"):
                t = (el.text or "").strip()
                if re.search(r"\d{6}-\d{8}-\d+", t):
                    purchase_no = t
                    break
        except Exception:
            pass
        try:
            el = driver.find_element(By.CSS_SELECTOR, "input[name='rms_order_number']")
            v = (el.get_attribute("value") or "").strip()
            if v:
                purchase_no = purchase_no or v
        except Exception:
            pass
        try:
            el = driver.find_element(By.CSS_SELECTOR, "input[name='back_number']")
            back_number = (el.get_attribute("value") or "").strip()
        except Exception:
            pass
        if purchase_no and back_number and not detail_url:
            detail_url = (
                "https://books.rakuten.co.jp/mypage/delivery/status"
                "?order_number=%s&back_number=%s" % (purchase_no, back_number)
            )

        # 1) 変更・確認 按钮
        try:
            for el in driver.find_elements(
                By.CSS_SELECTOR, "div.order-number a.white-btn, a.white-btn"
            ):
                try:
                    txt = (el.text or "").strip()
                    href = (el.get_attribute("href") or "").strip()
                    if "ご注文内容の変更" in txt or "変更・確認" in txt:
                        if href:
                            detail_url = detail_url or href
                        break
                except Exception:
                    continue
        except Exception:
            pass

        # 2) 注文番号链接文字 + href
        num_sel = (self.rb_cfg.get("order_number_css") or "div.order-number dd a").strip()
        try:
            el = driver.find_element(By.CSS_SELECTOR, num_sel)
            purchase_no = purchase_no or (el.text or "").strip()
            href = (el.get_attribute("href") or "").strip()
            if href and not detail_url:
                detail_url = href
        except Exception:
            pass

        # 3) RAT / 正文兜底
        if not purchase_no:
            try:
                el = driver.find_element(By.CSS_SELECTOR, "#ratOrderId")
                purchase_no = (el.get_attribute("value") or "").strip()
            except Exception:
                pass
        if not purchase_no:
            try:
                m = re.search(r"(\d{6}-\d{8}-\d{10})", driver.page_source or "")
                if m:
                    purchase_no = m.group(1)
            except Exception:
                pass

        if detail_url:
            detail_url = detail_url.replace("&amp;", "&")
        return purchase_no, detail_url

    def _open_books_order_detail_for_screenshot(self, driver, detail_url: str) -> None:
        """
        打开注文详情页再截图（用户要求：先点「ご注文内容の変更・確認」）。
        目标页：注文・配送状況の確認（.order-info__number / rms_order_number）。
        """
        wait_s = float(self.rb_cfg.get("wait_after_detail_load_seconds", 3))
        clicked = False
        try:
            for el in driver.find_elements(
                By.XPATH,
                "//a[contains(@class,'white-btn') and contains(.,'ご注文内容の変更')]"
                " | //div[contains(@class,'order-number')]//a[contains(.,'ご注文内容の変更')]"
                " | //a[contains(.,'ご注文内容の変更・確認')]",
            ):
                try:
                    if not el.is_displayed():
                        continue
                    href = (el.get_attribute("href") or "").strip()
                    self.logger.info("乐天书店：打开ご注文内容の変更・確認 %s", href or "(click)")
                    driver.execute_script("arguments[0].click();", el)
                    clicked = True
                    break
                except Exception:
                    continue
        except Exception:
            pass

        if not clicked:
            url = (detail_url or "").strip()
            if not url:
                raise RuntimeError("无注文详情 URL，无法打开変更・確認页")
            self.logger.info("乐天书店：直连注文详情 %s", url)
            self._navigate(driver, url)

        time.sleep(max(1.0, wait_s))
        # 等待配送状況確認页关键节点出现（再截图）
        deadline = time.time() + max(12.0, wait_s + 8)
        while time.time() < deadline:
            if self._is_books_delivery_status_page(driver):
                self.logger.info("乐天书店：已进入注文・配送状況の確認页，准备截图")
                time.sleep(0.8)
                return
            try:
                url = (driver.current_url or "").lower()
                if "delivery/status" in url or (
                    "mypage" in url and "order_number=" in url
                ):
                    # URL 已到详情，再等 DOM
                    if driver.find_elements(
                        By.CSS_SELECTOR,
                        "span.order-info__number, .order-info, input[name='rms_order_number']",
                    ):
                        self.logger.info("乐天书店：详情页 DOM 已就绪，准备截图")
                        time.sleep(0.8)
                        return
            except Exception:
                pass
            time.sleep(0.5)
        self.logger.warning(
            "乐天书店：等待配送状況確認页超时，仍尝试截图 URL=%s",
            getattr(driver, "current_url", ""),
        )

    def _is_books_cookie_invalid_page(self, driver) -> bool:
        """SSO 回到 AuthReturn 后 Cookie 无效：エラー番号 u0001。"""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        if "クッキーが正しい内容ではございません" in src:
            return True
        if "u0001" in src and ("クッキー" in src or "エラー番号" in src):
            return True
        return False

    def _find_books_control_by_texts(self, driver, texts: Tuple[str, ...]):
        for t in texts:
            xps = (
                "//a[contains(normalize-space(.), '%s')]" % t,
                "//button[contains(normalize-space(.), '%s')]" % t,
                "//input[(@type='submit' or @type='button') and contains(@value, '%s')]" % t,
                "//*[contains(normalize-space(.), '%s')]/ancestor::a[1]" % t,
                "//*[contains(normalize-space(.), '%s')]/ancestor::button[1]" % t,
            )
            for xp in xps:
                try:
                    for el in driver.find_elements(By.XPATH, xp):
                        try:
                            if el.is_displayed():
                                return el
                        except Exception:
                            continue
                except Exception:
                    continue
        return None

    def _is_ichiba_step_cart(self, driver) -> bool:
        """市场统一购物车 cart.step.rakuten.co.jp，不是书店 /bs/Cart。"""
        try:
            url = (driver.current_url or "").lower()
        except Exception:
            return False
        return "cart.step.rakuten.co.jp" in url

    def _is_books_cart_page(self, driver) -> bool:
        try:
            url = (driver.current_url or "").lower()
        except Exception:
            return False
        if self._is_ichiba_step_cart(driver):
            return False
        if "/bs/cart" in url:
            return True
        host_ok = (
            "books.step.rakuten.co.jp" in url or "books.rakuten.co.jp" in url
        )
        return bool(host_ok and "cart" in url)

    def _is_books_site_home(self, driver) -> bool:
        try:
            url = (driver.current_url or "").strip().lower().split("#", 1)[0]
            url = url.split("?", 1)[0].rstrip("/")
        except Exception:
            return False
        return url in (
            "https://books.rakuten.co.jp",
            "http://books.rakuten.co.jp",
            "https://www.books.rakuten.co.jp",
            "http://www.books.rakuten.co.jp",
        )

    def _books_on_login_page(self, driver) -> bool:
        if not self.session_guard:
            return False
        try:
            return bool(self.session_guard.is_login_page(driver))
        except Exception:
            return False

    def _books_back_on_cart_or_home(self, driver) -> bool:
        return (
            self._is_books_cart_page(driver)
            or self._is_books_site_home(driver)
            or self._is_ichiba_step_cart(driver)
        )

    def _click_books_return_to_cart(self, driver) -> None:
        btn = self._find_books_control_by_texts(driver, ("買い物かごに戻る",))
        if btn is not None:
            self._random_pre_click_wait("買い物かごに戻る")
            try:
                driver.execute_script("arguments[0].click();", btn)
            except Exception:
                btn.click()
            time.sleep(float(self.rb_cfg.get("wait_after_cart_load_seconds", 2)))
        else:
            self.logger.warning("乐天书店：Cookie 无效页未找到「買い物かごに戻る」，改为打开购物车 URL")
            self._navigate(driver, self._books_cart_url().split("#")[0])
            time.sleep(float(self.rb_cfg.get("wait_after_cart_load_seconds", 2)))

        deadline = time.time() + 12
        while time.time() < deadline:
            if self._is_books_cart_page(driver) or self._is_books_confirm_page(driver):
                return
            if self._is_books_cookie_invalid_page(driver):
                time.sleep(0.4)
                continue
            time.sleep(0.4)
        if not self._is_books_cart_page(driver) and not self._is_books_confirm_page(driver):
            self.logger.warning(
                "乐天书店：点返回购物车后仍不在购物车，改导航 Cart URL=%s",
                self._books_cart_url(),
            )
            self._navigate(driver, self._books_cart_url().split("#")[0])
            time.sleep(float(self.rb_cfg.get("wait_after_cart_load_seconds", 2)))

    def _click_books_go_checkout(self, driver) -> None:
        if self._is_books_confirm_page(driver):
            return
        if self._is_ichiba_step_cart(driver):
            self.logger.warning(
                "乐天书店：结算停在市场购物车，改开书店 Cart 再点ご購入手続き URL=%s",
                getattr(driver, "current_url", "") or "",
            )
            self._navigate(driver, self._books_cart_url().split("#")[0])
            time.sleep(float(self.rb_cfg.get("wait_after_cart_load_seconds", 2)))
            if self._is_books_confirm_page(driver):
                return
        checkout_sel = (self.rb_cfg.get("checkout_button_css") or "button#js-cartBtn").strip()
        self._random_pre_click_wait("ご購入手続き")
        ck = WebDriverWait(driver, 25).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, checkout_sel))
        )
        try:
            ck.click()
        except Exception as click_err:
            self.logger.warning(
                "乐天书店：ご購入手続き原生点击失败，改脚本点击: %s",
                format_browser_error(click_err),
            )
            driver.execute_script("arguments[0].click();", ck)
        time.sleep(float(self.rb_cfg.get("wait_after_checkout_seconds", 4)))
        # 不把 resume 钉死购物车：登录 SSO 常直接落到确认页，再 get Cart 会白走一圈
        logged_in = self._ensure_session_after_action(wait_seconds=8.0)
        try:
            driver = self.browser_manager.get_driver()
        except Exception:
            pass
        if self._is_books_confirm_page(driver):
            return
        # 密码框没出来不等于登录失败：可能已经跳回购物车/确认页，或登录页又出现了
        if self._books_on_login_page(driver):
            self.logger.warning(
                "乐天书店：点ご購入手続き后仍在登录页，继续判断登录 URL=%s",
                getattr(driver, "current_url", "") or "",
            )
            logged_in = self._ensure_session_after_action(wait_seconds=8.0)
            try:
                driver = self.browser_manager.get_driver()
            except Exception:
                pass
            if self._is_books_confirm_page(driver):
                return
            if self._books_on_login_page(driver):
                raise RuntimeError(
                    "乐天登录未完成，仍停在登录页 URL=%s"
                    % (getattr(driver, "current_url", "") or "")
                )
        if self._books_back_on_cart_or_home(driver):
            self.logger.warning(
                "乐天书店：结算后回到购物车或首页，交给后续重新点ご購入手続き logged_in=%s URL=%s",
                logged_in,
                getattr(driver, "current_url", "") or "",
            )
            return

    def _recover_from_cookie_error_via_cart(self, driver) -> bool:
        """
        SSO 后落到 u0001：点「買い物かごに戻る」，再从购物车走ご購入手続き。
        返回 True 表示已恢复并重新进入结算；超次则抛错。
        """
        if not self._is_books_cookie_invalid_page(driver):
            return False
        n = int(getattr(self, "_cookie_error_recoveries", 0) or 0)
        max_n = int(self.rb_cfg.get("cookie_error_retry_max", 3) or 3)
        if n >= max_n:
            raise RuntimeError(
                "乐天书店：SSO 后 Cookie 无效页(u0001)已重试 %s 次仍失败 URL=%s"
                % (max_n, getattr(driver, "current_url", "") or "")
            )
        self._cookie_error_recoveries = n + 1
        self.logger.warning(
            "乐天书店：检测到 Cookie 无效页(u0001)，返回购物车后重新结算（%s/%s） URL=%s",
            n + 1,
            max_n,
            getattr(driver, "current_url", "") or "",
        )
        self._click_books_return_to_cart(driver)
        if self._is_books_confirm_page(driver):
            return True
        self._click_books_go_checkout(driver)
        return True

    def _pass_books_checkout_intermediates(self, driver) -> None:
        """
        购物车「ご購入手続き」后，可能先停在「支払いと配送」等中间页。
        自动点「次へ」类按钮直到出现注文確認页。
        """
        self._checkout_reenter_after_login = 0
        max_rounds = int(self.rb_cfg.get("checkout_intermediate_max_rounds", 3) or 3)
        round_idx = 0
        login_retries = 0
        while round_idx < max(1, max_rounds):
            if self._recover_from_cookie_error_via_cart(driver):
                continue
            if self._books_on_login_page(driver):
                if login_retries >= 2:
                    raise RuntimeError(
                        "乐天书店：结算中反复出现登录页，URL=%s"
                        % (getattr(driver, "current_url", "") or "")
                    )
                login_retries += 1
                self.logger.warning(
                    "乐天书店：结算中再次出现登录页，继续判断登录（%s/2） URL=%s",
                    login_retries,
                    getattr(driver, "current_url", "") or "",
                )
                self._ensure_session_after_action(wait_seconds=8.0)
                continue
            if self._is_books_confirm_page(driver):
                if round_idx == 0:
                    self.logger.debug("乐天书店：已在注文確認页")
                else:
                    self.logger.info("乐天书店：已进入注文確認页")
                return

            if (
                self._is_books_cart_page(driver)
                or self._is_books_site_home(driver)
                or self._is_ichiba_step_cart(driver)
            ):
                n = int(getattr(self, "_checkout_reenter_after_login", 0) or 0)
                if n < 2:
                    self._checkout_reenter_after_login = n + 1
                    if self._is_books_site_home(driver):
                        where = "首页"
                    elif self._is_ichiba_step_cart(driver):
                        where = "市场购物车"
                    else:
                        where = "购物车"
                    self.logger.warning(
                        "乐天书店：登录后落在%s，重新走ご購入手続き（%s/2） URL=%s",
                        where,
                        n + 1,
                        getattr(driver, "current_url", ""),
                    )
                    if self._is_books_site_home(driver) or self._is_ichiba_step_cart(
                        driver
                    ):
                        self._navigate(driver, self._books_cart_url().split("#")[0])
                        time.sleep(
                            float(self.rb_cfg.get("wait_after_cart_load_seconds", 2))
                        )
                    self._click_books_go_checkout(driver)
                    continue
                raise RuntimeError(
                    "未能进入乐天书店注文確認页（登录后仍停在购物车），URL=%s"
                    % (getattr(driver, "current_url", "") or "")
                )
            next_btn = None
            # 优先：文案为「次へ」/进入确认；勿点「買い物かごに戻る」等返回按钮
            xpaths = (
                "//button[normalize-space(.)='次へ' or contains(normalize-space(.),'次へ')]",
                "//input[@type='submit' and (contains(@value,'次へ') or contains(@value,'確認'))]",
                "//a[normalize-space(.)='次へ' or contains(normalize-space(.),'次へ')]",
                "//button[contains(normalize-space(.),'注文内容の確認')]",
                "//button[contains(@class,'btn-red') and not(@name='commit_order') and not(contains(normalize-space(.),'戻る'))]",
            )
            for xp in xpaths:
                for el in driver.find_elements(By.XPATH, xp):
                    try:
                        if not el.is_displayed() or not el.is_enabled():
                            continue
                        name = (el.get_attribute("name") or "").strip()
                        label = (
                            (el.text or "")
                            + (el.get_attribute("value") or "")
                        )
                        # 避免点到变更/清空/返回类按钮（Cookie 错误页两个红按钮都带「戻る」）
                        if name in (
                            "edit_sender",
                            "edit_delivery",
                            "edit_payment",
                            "edit_wrapping",
                            "edit_orderer",
                            "edit_quantity",
                            "basket_clear",
                            "commit_order",
                        ):
                            continue
                        if "戻る" in label:
                            continue
                        next_btn = el
                        break
                    except Exception:
                        continue
                if next_btn is not None:
                    break

            if next_btn is None:
                url = getattr(driver, "current_url", "") or ""
                self.logger.warning(
                    "乐天书店：未在注文確認页且未找到「次へ」类按钮（URL=%s）",
                    url,
                )
                if self._is_ichiba_step_cart(driver) or self._is_books_cart_page(driver):
                    raise RuntimeError(
                        "未能进入乐天书店注文確認页（仍停在购物车），URL=%s" % url
                    )
                return

            try:
                nxt_label = " ".join(
                    (
                        (next_btn.text or "")
                        + " "
                        + (next_btn.get_attribute("value") or "")
                        + " "
                        + (next_btn.get_attribute("name") or "")
                    ).split()
                )[:60]
            except Exception:
                nxt_label = "?"
            self.logger.info(
                "乐天书店：检测到结算中间页，点击下一步（第 %s 次）btn=%s URL=%s",
                round_idx + 1,
                nxt_label,
                getattr(driver, "current_url", "") or "",
            )
            self._random_pre_click_wait("书店结算次へ")
            try:
                driver.execute_script("arguments[0].click();", next_btn)
            except Exception as click_err:
                self.logger.warning(
                    "乐天书店：中间页 JS 点击失败，改 native click: %s",
                    format_browser_error(click_err),
                )
                next_btn.click()
            time.sleep(float(self.rb_cfg.get("wait_after_checkout_seconds", 4)))
            # 中间页跳转后可能被踢到统一登录 / session/upgrade
            self._ensure_session_after_action(wait_seconds=8.0)
            round_idx += 1

        if self._recover_from_cookie_error_via_cart(driver):
            if self._is_books_confirm_page(driver):
                return
        if not self._is_books_confirm_page(driver):
            raise RuntimeError(
                "未能进入乐天书店注文確認页（仍停在中间步骤），URL=%s"
                % (getattr(driver, "current_url", "") or "")
            )

    def _rat_field_values(self, driver, field_id: str) -> List[str]:
        """读取确认页 RAT 隐藏域（如 ratItemManageNo / ratItemPrice）。"""
        out: List[str] = []
        for sel in ("#%s" % field_id, "input#%s" % field_id):
            try:
                el = driver.find_element(By.CSS_SELECTOR, sel)
                raw = (el.get_attribute("value") or "").strip()
                if not raw:
                    continue
                out.extend([x.strip() for x in re.split(r"\s*,\s*", raw) if x.strip()])
                break
            except Exception:
                continue
        return out

    def _rat_manage_nos(self, driver) -> List[str]:
        """确认页 RAT 隐藏域中的书店商品管理号（常即 /rb/{id}）。"""
        out: List[str] = []
        for x in self._rat_field_values(driver, "ratItemManageNo"):
            # 兼容 18681632 或 213310/22002624
            if "/" in x:
                x = x.split("/")[-1].strip()
            if x.isdigit():
                out.append(x)
        seen = set()
        uniq: List[str] = []
        for x in out:
            if x not in seen:
                seen.add(x)
                uniq.append(x)
        return uniq

    def _parse_books_confirm_totals(self, driver) -> Tuple[int, int, int]:
        """
        乐天书店确认页（注文内容の確認）金额：
          - 総合計 → Total（dl.cost-detail__head）
          - 商品合計 → GoodsFee（#js-totalPrice）
          - 送料 / ポイント利用 → OperateFee 组成
        与乐天市场（小計 / 支払い金額 / number-display）结构不同，不可混用。
        """
        goods_fee = 0
        shipping = 0
        point_use = 0
        total = 0

        try:
            tp = driver.find_element(By.CSS_SELECTOR, "#js-totalPrice")
            goods_fee = _parse_yen_int(tp.text)
        except Exception:
            pass

        try:
            head_dd = driver.find_element(By.CSS_SELECTOR, "dl.cost-detail__head dd")
            total = _parse_yen_int(head_dd.text)
        except Exception:
            pass

        # 侧栏明细：商品合計 / 送料 / ポイント利用
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "ul.cost-detail__body li")
        except Exception:
            rows = []
        for row in rows:
            try:
                txt = (row.text or "").replace("\n", " ").strip()
            except Exception:
                continue
            if not txt:
                continue
            if "商品合計" in txt and goods_fee <= 0:
                goods_fee = _parse_yen_int(txt)
            elif "送料" in txt:
                if "送料無料" in txt:
                    shipping = 0
                else:
                    shipping = _parse_yen_int(txt)
            elif "ポイント利用" in txt:
                if "利用なし" in txt or "なし" in txt:
                    point_use = 0
                else:
                    # 常见「-123円」或「123円」
                    point_use = abs(_parse_yen_int(txt))

        # RAT 兜底总价
        if total <= 0:
            for raw in self._rat_field_values(driver, "ratTotalPrice"):
                total = _parse_yen_int(raw)
                if total > 0:
                    break

        if goods_fee <= 0 and total > 0 and shipping == 0 and point_use == 0:
            goods_fee = total
        if total <= 0 and goods_fee > 0:
            total = goods_fee + shipping - point_use

        operate_fee = int(shipping) - int(point_use)
        # 后端要求 GoodsFee + OperateFee == Total
        if total > 0 and goods_fee > 0 and goods_fee + operate_fee != total:
            operate_fee = total - goods_fee

        return goods_fee, operate_fee, total

    @staticmethod
    def _api_goods_id_and_no(product: Dict[str, Any]) -> Tuple[str, str]:
        """
        与乐天市场一致：只用 getOrderListSimple List 落库后的 goods_id / goods_no。
        禁止用 URL 书号、product.no 等字段顶替（否则 Sign 参与字段与后端库内行不一致 → 验签失败）。
        """
        gid = str(product.get("goods_id") or "").strip()
        gno = str(product.get("goods_no") or "").strip()
        return gid, gno

    def _goods_list_from_order_products(
        self,
        products: List[Dict[str, Any]],
        order: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        用订单接口行的 GoodsNo（后端对账键）组装 GoodsList。
        市场→书店转交时尤其重要：确认页 DOM 常只有书目 ID/无链接，对不上接口 GoodsNo。
        """
        store = self._store_name(order)
        out: List[Dict[str, Any]] = []
        for p in products or []:
            lines = list(p.get("_source_lines") or [p])
            for line in lines:
                _gid, no = self._api_goods_id_and_no(line)
                if not no:
                    continue
                try:
                    price = int(round(float(line.get("price") or 0)))
                except Exception:
                    price = 0
                qty = max(1, int(line.get("quantity") or 1))
                out.append(
                    {
                        "No": no,
                        "Num": qty,
                        "StoreName": store,
                        "Price": price,
                    }
                )
        return out

    def _parse_goods_list_from_confirm_page(
        self, driver
    ) -> Tuple[List[Dict[str, Any]], int, int, int]:
        """
        从乐天书店「注文内容の確認」解析 GoodsList + 金额。

        页面结构（books.step）：
          - 商品块：.item-part（单价 .price.txt-red span，数量 span.quantity）
          - 确认页常无商品链接，No 优先取 #ratItemManageNo
          - 合计：総合計 / 商品合計(#js-totalPrice) / 送料
        """
        goods: List[Dict[str, Any]] = []
        store = self._store_name()
        manage_nos = self._rat_manage_nos(driver)
        rat_prices = [
            _parse_yen_int(x) for x in self._rat_field_values(driver, "ratItemPrice")
        ]
        rat_counts = []
        for x in self._rat_field_values(driver, "ratItemCount"):
            try:
                rat_counts.append(int(float(x)))
            except Exception:
                rat_counts.append(0)

        try:
            parts = driver.find_elements(
                By.CSS_SELECTOR, ".cart__main__item .item-part, .item-list .item-part"
            )
        except Exception:
            parts = []

        for idx, part in enumerate(parts):
            bid = ""
            try:
                link = part.find_element(By.CSS_SELECTOR, ".item-info a, a[href*='/rb/']")
                href = (link.get_attribute("href") or "").strip()
                bid = extract_rakuten_book_id(href) or ""
            except Exception:
                href = ""

            if not bid and idx < len(manage_nos):
                bid = manage_nos[idx]
            if not bid and len(parts) == 1 and len(manage_nos) == 1:
                bid = manage_nos[0]

            if not bid:
                # 图片柜路径偶发含商品 CD，仅作最后兜底（优先 manage no）
                try:
                    img = part.find_element(By.CSS_SELECTOR, ".item-img img")
                    src = (img.get_attribute("src") or "") + " " + (
                        img.get_attribute("alt") or ""
                    )
                    m = re.search(r"/rb/(\d+)", src)
                    if m:
                        bid = m.group(1)
                except Exception:
                    pass

            price = 0
            try:
                price_el = part.find_element(
                    By.CSS_SELECTOR, ".price-unit .price span, .price.txt-red span"
                )
                price = _parse_yen_int(price_el.text)
            except Exception:
                price = 0
            if price <= 0 and idx < len(rat_prices):
                price = rat_prices[idx]

            num = 1
            try:
                qty_el = part.find_element(By.CSS_SELECTOR, "span.quantity")
                num = int(re.sub(r"[^\d]", "", (qty_el.text or "1").strip()) or "1")
            except Exception:
                num = 1
            if num <= 0 and idx < len(rat_counts) and rat_counts[idx] > 0:
                num = rat_counts[idx]
            if num <= 0:
                num = 1

            if not bid:
                self.logger.warning(
                    "乐天书店：确认页第 %s 件无法解析 bookId，仍保留价格数量供对账",
                    idx + 1,
                )
                # 用占位 No，避免整行丢弃导致 GoodsFee 对不上
                bid = "unknown_%s" % (idx + 1)

            goods.append({"No": bid, "Num": num, "StoreName": store, "Price": price})

        # DOM 无 .item-part 时：完全走 RAT
        if not goods and manage_nos:
            for i, bid in enumerate(manage_nos):
                price = rat_prices[i] if i < len(rat_prices) else 0
                num = rat_counts[i] if i < len(rat_counts) and rat_counts[i] > 0 else 1
                goods.append(
                    {"No": bid, "Num": num, "StoreName": store, "Price": price}
                )

        goods_fee, operate_fee, total = self._parse_books_confirm_totals(driver)

        line_sum = sum(int(g.get("Price") or 0) * int(g.get("Num") or 1) for g in goods)
        # 侧栏「商品合計」优先；缺失或与行合计几乎一致时用行合计
        if goods_fee <= 0 and line_sum > 0:
            goods_fee = line_sum
        elif line_sum > 0 and abs(line_sum - goods_fee) <= 1:
            goods_fee = line_sum
        if total <= 0:
            total = goods_fee + operate_fee
        if total > 0 and goods_fee > 0 and goods_fee + operate_fee != total:
            operate_fee = total - goods_fee

        self.logger.info(
            "乐天书店：确认页解析 goods=%s GoodsFee=%s OperateFee=%s Total=%s",
            len(goods),
            goods_fee,
            operate_fee,
            total,
        )
        return goods, total, goods_fee, operate_fee

    def process_order(self, order: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        order_id = order.get("order_id", "未知")
        raw_products: List[Dict[str, Any]] = order.get("products") or []
        products: List[Dict[str, Any]] = self._merge_duplicate_book_products(
            raw_products
        )
        self.logger.info(
            "乐天书店：开始处理订单 %s，接口行 %s，加购组 %s",
            order_id,
            len(raw_products),
            len(products),
        )
        self._cookie_error_recoveries = 0
        if not products:
            return False, self._make_summary(order, failure_reason="订单无商品")

        # 市场转交：一开始就锁死拉单站 PcMark，避免后续回调落到独立书店默认
        self._ensure_callback_pc_mark(order)
        if self._is_ichiba_handoff():
            self._log_callback_identity("开单", order)
        # 与乐天市场一致：只用 getOrderListSimple 的 Mark/Secret，不调 getOrderSimple
        self.logger.info(
            "乐天书店：使用拉单 Mark=%s secret_len=%s（不刷新 getOrderSimple）",
            str(order.get("mark") or "")[:24],
            len(str(order.get("secret") or "")),
        )
        self._log_callback_identity("加购前回调身份", order)

        driver = self.browser_manager.get_driver()
        use_curl = (self.config.get("order_api") or {}).get("use_curl_for_order_api", True)

        try:
            driver = self.browser_manager.ensure_alive(restart_if_dead=True)
        except Exception as e:
            msg = "浏览器窗口不可用，无法继续: %s" % e
            self.logger.error("乐天书店：%s order=%s", msg, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天书店：Chrome 窗口已关闭，请检查浏览器后重试。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        try:
            self._ensure_rakuten_session(resume_url=self._books_cart_url())
        except RakutenLoginError as e:
            msg = "乐天登录失败: %s" % e
            self.logger.error("乐天书店：%s order=%s", msg, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天书店：请检查 login.password 或手动完成登录后重试。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        try:
            self._clear_cart(driver)
        except Exception as e:
            msg = "清空购物车失败: %s" % e
            self.logger.error("乐天书店：%s order=%s", msg, order_id)
            return False, self._make_summary(order, failure_reason=msg)

        for idx, product in enumerate(products, 1):
            purl = normalize_rakuten_books_product_url(
                str(product.get("url") or "").strip()
            )
            if not purl:
                continue
            source_lines: List[Dict[str, Any]] = list(
                product.get("_source_lines") or [product]
            )
            # GoodsId 仍必填；缺 GoodsNo 只记日志并继续尝试下单
            for line in source_lines:
                gid, gno = self._api_goods_id_and_no(line)
                if not gid:
                    msg = (
                        "订单商品缺少 GoodsId（getOrderListSimple List） "
                        "goods_id=%r goods_no=%r url=%s"
                        % (gid, gno, str(line.get("url") or purl))
                    )
                    self.logger.error("乐天书店：%s order=%s", msg, order_id)
                    try:
                        self.feishu_notifier.notify_order_issue(
                            str(order_id),
                            [msg],
                            user_id=order.get("user_id"),
                            extra="乐天书店：接口 List 缺 GoodsId，已跳过本单。",
                        )
                    except Exception:
                        pass
                    return False, self._make_summary(order, failure_reason=msg)
                if not gno:
                    msg = (
                        "订单商品缺少 GoodsNo（getOrderListSimple List），"
                        "已忽略并继续下单。goods_id=%r url=%s"
                        % (gid, str(line.get("url") or purl))
                    )
                    self.logger.warning("乐天书店：%s order=%s", msg, order_id)

            # 浏览器：同书号已合并，一次选数量后加购；回调仍按接口行
            try:
                group_qty = max(1, int(product.get("quantity") or 1))
                self.logger.info(
                    "乐天书店：加购组 %s/%s 接口行=%s qty=%s %s",
                    idx,
                    len(products),
                    len(source_lines),
                    group_qty,
                    purl,
                )
                self._add_product_to_cart(driver, purl, group_qty)
            except ProhibitedItemBlocked as e:
                self._notify_prohibited_and_stop(order, e.hit)
                return False, self._make_summary(order, failure_reason=str(e))
            except RakutenIchibaHandoffNeeded as e:
                return self._handoff_to_ichiba_processor(
                    order, raw_products, e.url, purl
                )
            except Exception as e:
                msg = "加购失败: %s url=%s" % (e, purl)
                self.logger.error(msg)
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id), [msg], user_id=order.get("user_id"), extra="乐天书店"
                    )
                except Exception:
                    pass
                return False, self._make_summary(order, failure_reason=msg)

            # 后端：List 每一行单独 addedCartCallbackSimple；缺 GoodsNo 仍尝试提交
            for line in source_lines:
                line_url = normalize_rakuten_books_product_url(
                    str(line.get("url") or purl)
                )
                gid, gno = self._api_goods_id_and_no(line)
                if not gid:
                    msg = (
                        "订单商品缺少 GoodsId（getOrderListSimple List），"
                        "goods_id=%r goods_no=%r url=%s"
                        % (gid, gno, line_url or purl)
                    )
                    self.logger.error("乐天书店：%s order=%s", msg, order_id)
                    return False, self._make_summary(order, failure_reason=msg)
                line_qty = max(1, int(line.get("quantity") or 1))
                store = self._store_name(order)
                callback_product: Dict[str, Any] = {
                    "goods_id": gid,
                    "goods_no": gno,
                    "shop_id": store,
                    "quantity": line_qty,
                }
                self.logger.info(
                    "乐天书店：addedCart 准备提交 "
                    "OrderId=%s GoodsId=%s GoodsNo=%s(来自List) qty=%s "
                    "StoreName=%s Mark=%s secret_len=%s url=%s "
                    "line.raw goods_id=%r goods_no=%r",
                    order_id,
                    gid,
                    gno,
                    line_qty,
                    store,
                    str(order.get("mark") or ""),
                    len(str(order.get("secret") or "")),
                    line_url or purl,
                    line.get("goods_id"),
                    line.get("goods_no"),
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
                    return False, self._make_summary(
                        order, failure_reason="加购回调异常: %s" % e
                    )
                if not ok_cb:
                    tip = str(cb_msg or "")
                    msgs = [
                        "乐天书店：addedCartCallbackSimple 未成功"
                        "（GoodsId=%s GoodsNo=%s Message=%s）"
                        % (gid, gno, tip or "-")
                    ]
                    if not gno:
                        self.logger.warning(
                            "%s order=%s（缺 GoodsNo，忽略回调失败并继续下单）",
                            msgs[0],
                            order_id,
                        )
                        continue
                    self.logger.error("%s order=%s", msgs[0], order_id)
                    try:
                        self.ticket_creator.create_ticket(
                            str(order_id), msgs, user_id=order.get("user_id")
                        )
                    except Exception:
                        pass
                    try:
                        self.feishu_notifier.notify_order_issue(
                            str(order_id),
                            msgs,
                            user_id=order.get("user_id"),
                            extra="乐天书店加购回调失败",
                        )
                    except Exception:
                        pass
                    return False, self._make_summary(
                        order,
                        failure_reason="addedCartCallbackSimple 未成功: %s"
                        % (tip or "-"),
                    )

        if self._is_books_cart_page(driver):
            self.logger.info("乐天书店：加购后已在购物车，跳过再次打开 Cart")
        else:
            self._navigate(driver, self._books_cart_url().split("#")[0])
            time.sleep(float(self.rb_cfg.get("wait_after_cart_load_seconds", 2)))
        cart_ok, cart_qty_err = self._ensure_cart_quantities(driver, products)
        if not cart_ok:
            self.logger.error("乐天书店：%s order=%s", cart_qty_err, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [cart_qty_err],
                    user_id=order.get("user_id"),
                    extra="乐天书店：加购后购物车数量与订单不符，未点确定。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=cart_qty_err)

        try:
            self._click_books_go_checkout(driver)
        except Exception as e:
            hint = self._books_checkout_fail_hint(driver)
            return False, self._make_summary(
                order,
                failure_reason="进入结算失败: %s %s"
                % (format_browser_error(e), hint),
            )

        # 偶发停在「支払いと配送」等中间页，需点「次へ」才到注文確認
        try:
            self._pass_books_checkout_intermediates(driver)
        except Exception as e:
            hint = self._books_checkout_fail_hint(driver)
            msg = "进入注文確認失败: %s %s" % (format_browser_error(e), hint)
            self.logger.error("乐天书店：%s", msg)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天书店：购物车后未到达注文内容の確認页。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        if not self._is_books_confirm_page(driver):
            url = getattr(driver, "current_url", "") or ""
            msg = "进入注文確認失败：当前不在注文内容の確認页 URL=%s" % url
            self.logger.error("乐天书店：%s order=%s", msg, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天书店：购物车后未到达注文内容の確認页。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        goods_list: List[Dict[str, Any]] = []
        total = goods_fee = operate_fee = 0
        try:
            goods_list, total, goods_fee, operate_fee = (
                self._parse_goods_list_from_confirm_page(driver)
            )
        except Exception as e:
            self.logger.warning("乐天书店：解析结算页商品列表失败: %s", e)

        if not goods_list:
            # 确认页解析失败时仍用 List.GoodsNo，不用 /rb/{id} 书号顶替
            goods_list = list(self._goods_list_from_order_products(products, order))
            try:
                gf, of, tot = self._parse_books_confirm_totals(driver)
                goods_fee = gf or goods_fee
                operate_fee = of
                total = tot or total
            except Exception:
                pass
            if goods_fee <= 0:
                goods_fee = sum(int(x["Price"]) * int(x["Num"]) for x in goods_list)
            if total <= 0:
                total = goods_fee + operate_fee
            if total > 0 and goods_fee + operate_fee != total:
                operate_fee = total - goods_fee

        expected_qty = self._expected_book_quantities(products)
        page_qty = self._confirm_page_book_quantities(goods_list)
        alias_to_canon = self._book_alias_to_canonical(products)
        expected_n = self._normalize_qty_map_keys(expected_qty, alias_to_canon)
        page_n = self._normalize_qty_map_keys(page_qty, alias_to_canon)
        self.logger.info(
            "乐天书店：确认页数量核对 expected=%s actual=%s canonical expected=%s actual=%s",
            expected_qty,
            page_qty,
            expected_n,
            page_n,
        )
        if not self._qty_maps_match(expected_n, page_n):
            msg = "确认页数量与订单不符 expected=%s actual=%s" % (
                expected_qty,
                page_qty,
            )
            self.logger.error("乐天书店：%s order=%s", msg, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天书店：确认页件数与订单不符，未点确定。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        # 仅当接口真有 GoodsNo 时，才用它对账；空 GoodsNo 不要用 GoodsId 顶替
        order_goods = self._goods_list_from_order_products(products, order)
        if order_goods:
            # 页面有单价时覆写价格，数量以订单为准（合并后更稳）
            if goods_list:
                page_by_idx = list(goods_list)
                for i, og in enumerate(order_goods):
                    if i < len(page_by_idx):
                        pp = int(page_by_idx[i].get("Price") or 0)
                        if pp > 0:
                            og["Price"] = pp
            # 若订单价仍为 0 而总价已知且仅一行，用总价摊
            if (
                len(order_goods) == 1
                and int(order_goods[0].get("Price") or 0) <= 0
                and goods_fee > 0
            ):
                order_goods[0]["Price"] = int(goods_fee) // max(
                    1, int(order_goods[0].get("Num") or 1)
                )
            goods_list = order_goods
            self.logger.info(
                "乐天书店：checkCart GoodsList 改用订单 GoodsNo store=%s n=%s sample=%s",
                self._store_name(order),
                len(goods_list),
                (goods_list[0].get("No") if goods_list else ""),
            )

        shot_path = None
        screen_url = ""
        ok_chk = False
        chk_err = ""
        chk_raw = ""
        try:
            try:
                shot_path = take_full_page_screenshot(driver)
                screen_url = upload_screenshot_get_url(shot_path, self.config) or ""
            except Exception as e:
                self.logger.warning(
                    "乐天书店：确认页截图/上传失败（不阻断下单）: %s", e
                )
                screen_url = ""
            if not screen_url:
                self.logger.warning(
                    "乐天书店：无 ScreenShotUrl，仍继续 checkCart / 点击确定"
                )

            self._ensure_callback_pc_mark(order)
            self._log_callback_identity("checkCart", order)
            self.logger.info(
                "乐天书店：调用 checkCartGoodsSimple Total=%s GoodsFee=%s OperateFee=%s goods=%s",
                total,
                goods_fee,
                operate_fee,
                len(goods_list or []),
            )
            ok_chk, chk_err, chk_raw = check_cart_goods_simple(
                order,
                total=total,
                goods_fee=goods_fee,
                operate_fee=operate_fee,
                screenshot_url=screen_url,
                config=self.config,
                goods_list_override=goods_list,
                use_curl=use_curl,
            )
            self.logger.info(
                "乐天书店：checkCart 结果 ok=%s err=%s GoodsList=%s raw=%s",
                ok_chk,
                chk_err or "",
                goods_list,
                (chk_raw or "")[:400],
            )
            # 与乐天市场一致：不调 getOrderSimple 刷 Mark 重试
        finally:
            if shot_path:
                try:
                    import os

                    os.remove(shot_path)
                except Exception:
                    pass

        if not ok_chk:
            mismatch = is_cart_goods_mismatch_error(chk_err, chk_raw)
            allow_continue = bool(
                self.rb_cfg.get("commit_even_if_check_cart_fails", False)
            )
            # 商品/数量不一致：无论缺 GoodsNo、转交配置如何，禁止点确定
            if mismatch:
                msg = chk_err or "checkCartGoodsSimple：购物车与订单商品不一致"
                self.logger.error(
                    "乐天书店：禁止点击注文を確定する（商品不一致） err=%s order=%s",
                    msg,
                    order_id,
                )
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [msg],
                        user_id=order.get("user_id"),
                        extra="乐天书店：购物车与订单商品不一致，已停止，未点确定。",
                    )
                except Exception:
                    pass
                return False, self._make_summary(
                    order,
                    failure_reason=msg,
                    check_cart_requested=True,
                    check_cart_response=(chk_raw or "")[:500],
                )
            if allow_continue:
                # 仅非「商品不一致」：如转交验签/Mark；不得覆盖上面的硬停止
                self.logger.warning(
                    "乐天书店：checkCart 失败仍继续点「注文を確定する」 err=%s",
                    chk_err,
                )
            else:
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [chk_err or "checkCartGoodsSimple 失败"],
                        user_id=order.get("user_id"),
                        extra="乐天书店结算校验失败，未点确定。",
                    )
                except Exception:
                    pass
                return False, self._make_summary(
                    order,
                    failure_reason=chk_err or "checkCartGoodsSimple 失败",
                    check_cart_requested=True,
                    check_cart_response=(chk_raw or "")[:500],
                )

        commit_sel = (
            self.rb_cfg.get("commit_order_button_css")
            or "button.btn-red[name='commit_order'], button[name='commit_order'], "
            "form[action*='ConfirmOrderFork'] button[name='commit_order'], "
            ".js-float-box button[name='commit_order'], "
            ".area-cost-detail button[name='commit_order']"
        ).strip()
        try:
            # 截图/校验期间若会话失效，先自动登录再点确定
            self._ensure_session_after_nav(driver)
            if self._recover_from_cookie_error_via_cart(driver):
                pass
            if not self._is_books_confirm_page(driver):
                self._pass_books_checkout_intermediates(driver)
            limit = self._books_purchase_limit_reason(driver)
            if limit:
                self.logger.warning("乐天书店：%s order=%s", limit, order_id)
                self._handle_purchase_limit_cancel(order, [limit])
                return False, self._make_summary(
                    order,
                    failure_reason=limit,
                    check_cart_requested=True,
                    check_cart_response="ok" if ok_chk else (chk_err or "checkCart失败"),
                )
            self._click_books_commit_order(driver, commit_sel)
        except Exception as e:
            from src.utils.dev_test import DevTestStopBeforePurchase

            if isinstance(e, DevTestStopBeforePurchase):
                self.logger.warning("%s order=%s", e, order_id)
                return True, self._make_summary(
                    order,
                    success=True,
                    failure_reason=str(e),
                    check_cart_requested=True,
                    check_cart_response="ok",
                )
            msg = "点击注文確定失败: %s" % e
            if looks_like_purchase_limit(msg) or self._books_purchase_limit_reason(driver):
                limit = self._books_purchase_limit_reason(driver) or msg
                self.logger.warning("乐天书店：%s order=%s", limit, order_id)
                self._handle_purchase_limit_cancel(order, [limit])
                return False, self._make_summary(
                    order,
                    failure_reason=limit,
                    check_cart_requested=True,
                    check_cart_response="ok",
                )
            return False, self._make_summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        sec = int(self.rb_cfg.get("success_page_wait_seconds", 120))
        deadline = time.time() + max(10, sec)
        ok_page = False
        while time.time() < deadline:
            try:
                self._ensure_session_after_nav(driver)
            except Exception:
                pass
            if self._is_books_success_page(driver):
                ok_page = True
                break
            if self._is_books_cookie_invalid_page(driver):
                try:
                    self.logger.warning(
                        "乐天书店：等待完了页期间落到 Cookie 无效页，返回购物车重试结算"
                    )
                    self._recover_from_cookie_error_via_cart(driver)
                    if not self._is_books_confirm_page(driver):
                        self._pass_books_checkout_intermediates(driver)
                except Exception as e:
                    self.logger.warning("乐天书店：Cookie 无效页恢复失败: %s", e)
                time.sleep(1.5)
                continue
            # 仍停在确认页：限购则删单；否则再点一次确定
            if self._is_books_confirm_page(driver) and (deadline - time.time()) > 30:
                limit = self._books_purchase_limit_reason(driver)
                if limit:
                    self.logger.warning("乐天书店：等待完了页期间确认限购 order=%s %s", order_id, limit)
                    self._handle_purchase_limit_cancel(order, [limit])
                    return False, self._make_summary(
                        order,
                        failure_reason=limit,
                        check_cart_requested=True,
                        check_cart_response="ok" if ok_chk else (chk_err or "checkCart失败"),
                    )
                try:
                    self.logger.warning("乐天书店：等待完了页期间仍在确认页，再次点击确定")
                    self._click_books_commit_order(driver, commit_sel)
                except Exception as e:
                    if looks_like_purchase_limit(str(e)):
                        limit = str(e)
                        self._handle_purchase_limit_cancel(order, [limit])
                        return False, self._make_summary(
                            order,
                            failure_reason=limit,
                            check_cart_requested=True,
                            check_cart_response="ok",
                        )
                    self.logger.warning("乐天书店：再次点击确定失败: %s", e)
            time.sleep(1.5)

        if not ok_page:
            limit = ""
            try:
                if self._is_books_confirm_page(driver):
                    limit = self._books_purchase_limit_reason(driver)
            except Exception:
                limit = ""
            if limit:
                self.logger.warning("乐天书店：完了页超时且确认为限购 order=%s %s", order_id, limit)
                self._handle_purchase_limit_cancel(order, [limit, driver.current_url or ""])
                return False, self._make_summary(
                    order,
                    failure_reason=limit,
                    check_cart_requested=True,
                    check_cart_response="ok" if ok_chk else (chk_err or "checkCart失败"),
                )
            msg = "乐天书店：超时未检测到注文完了页"
            self.logger.error("%s URL=%s", msg, getattr(driver, "current_url", ""))
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg, driver.current_url or ""],
                    user_id=order.get("user_id"),
                    extra="将跳过本单并继续后续订单（非暂停）。",
                )
            except Exception:
                pass
            return False, self._make_summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
                runner_pause_requested=False,
            )

        purchase_no, detail_url = self._extract_books_order_info(driver)
        if not purchase_no:
            msg = "乐天书店：成功页未解析到注文番号"
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id), [msg], user_id=order.get("user_id"), extra="乐天书店"
                )
            except Exception:
                pass
            return False, self._make_summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        if not detail_url:
            tpl = (self.rb_cfg.get("purchase_url_template") or "").strip() or (
                "https://books.rakuten.co.jp/mypage/delivery/status?order_number={purchase_no}"
            )
            detail_url = tpl.format(purchase_no=purchase_no)
        self.logger.info(
            "乐天书店：注文完了 purchase_no=%s detail=%s", purchase_no, detail_url
        )
        purchase_nobs = [{"no": purchase_no, "url": detail_url}]

        self._ensure_callback_pc_mark(order)
        self._log_callback_identity("addNo", order)
        self.logger.info(
            "乐天书店：调用 addNoCallbackSimple CreditCard=%s PurchaseNo=%s",
            self._credit_card_label(order),
            purchase_no,
        )
        ok_add, add_err, add_raw = send_add_no_callback(
            order,
            purchase_nobs,
            credit_card=self._credit_card_label(order),
            config=self.config,
            use_curl=use_curl,
        )
        self.logger.info(
            "乐天书店：addNoCallbackSimple ok=%s err=%s body=%s",
            ok_add,
            add_err or "",
            (add_raw or "")[:300],
        )
        if not ok_add:
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [add_err or "addNoCallbackSimple 失败"],
                    user_id=order.get("user_id"),
                    extra=format_add_no_feishu_extra(
                        "乐天书店",
                        str(order_id),
                        purchase_no,
                        add_err or "",
                        add_raw or "",
                    ),
                    purchase_no=purchase_no,
                )
            except Exception:
                pass
            return False, self._make_summary(
                order,
                failure_reason=add_err or "addNoCallbackSimple 失败",
                check_cart_requested=True,
                check_cart_response="ok" if ok_chk else (chk_err or "checkCart失败"),
                add_no_requested=True,
                add_no_response=(add_raw or "")[:500],
            )

        shot2 = None
        update_errors: List[str] = []
        goods_no_list = [
            {
                "no": str(g.get("No") or ""),
                "price": int(g.get("Price") or 0),
                "num": int(g.get("Num") or 1),
            }
            for g in goods_list
            if str(g.get("No") or "").strip()
        ]
        if not goods_no_list:
            goods_no_list = [
                {"no": purchase_no, "price": total or goods_fee, "num": 1}
            ]

        detail_shot_url = ""
        use_curl_upload = bool(
            (self.config.get("order_api") or {}).get("use_curl_for_order_api", True)
        )
        try:
            # 成功截图：优先打开「ご注文内容の変更・確認」详情页（含 back_number）
            self._open_books_order_detail_for_screenshot(driver, detail_url)
            for up_try in range(1, 4):
                try:
                    if shot2:
                        try:
                            import os

                            os.remove(shot2)
                        except Exception:
                            pass
                        shot2 = None
                    shot2 = take_full_page_screenshot(driver)
                    detail_shot_url = (
                        upload_screenshot_get_url(
                            shot2,
                            self.config,
                            use_curl=use_curl_upload,
                            use_requests=not use_curl_upload,
                        )
                        or ""
                    )
                    if detail_shot_url:
                        self.logger.info(
                            "乐天书店：详情截图上传成功 try=%s url=%s",
                            up_try,
                            detail_shot_url[:120],
                        )
                        break
                    self.logger.warning(
                        "乐天书店：详情截图上传返回空 try=%s/%s", up_try, 3
                    )
                except Exception as e:
                    self.logger.warning(
                        "乐天书店：详情截图/上传异常 try=%s/%s: %s", up_try, 3, e
                    )
                    detail_shot_url = ""
                time.sleep(1.0)

            if not detail_shot_url:
                msg = "详情页截图上传失败（将仍提交 updateGoodsNoCallback，ScreenShotUrls 为空）"
                update_errors.append(msg)
                self.logger.error("乐天书店：%s", msg)

            self._ensure_callback_pc_mark(order)
            self._log_callback_identity("updateGoodsNo", order)
            self.logger.info(
                "乐天书店：调用 updateGoodsNoCallback PurchaseNo=%s shot=%s goods=%s StoreName=%s",
                purchase_no,
                "yes" if detail_shot_url else "no",
                len(goods_no_list),
                self._store_name(order),
            )
            ok_u, uerr = send_update_goods_no_callback(
                order,
                purchase_no,
                goods_no_list,
                detail_shot_url or "",
                self._store_name(order),
                self.config,
                use_curl=use_curl,
            )
            self.logger.info(
                "乐天书店：updateGoodsNoCallback ok=%s err=%s",
                ok_u,
                uerr or "",
            )
            if not ok_u:
                update_errors.append(uerr or "updateGoodsNoCallback 失败")
        except Exception as e:
            self.logger.exception("乐天书店：分单回调阶段异常: %s", e)
            update_errors.append(str(e))
        finally:
            if shot2:
                try:
                    import os

                    os.remove(shot2)
                except Exception:
                    pass

        if update_errors:
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    update_errors
                    + [
                        "purchase_no=%s" % purchase_no,
                        "页面已下单；请核对 addNo/updateGoodsNo/截图是否落库",
                    ],
                    user_id=order.get("user_id"),
                    extra="乐天书店分单回调异常，请核对是否已出单。",
                    purchase_no=purchase_no,
                )
            except Exception:
                pass

        return True, self._make_summary(
            order,
            success=True,
            payment_method="rakuten_one_click",
            check_cart_requested=True,
            check_cart_response="ok" if ok_chk else (chk_err or "checkCart失败仍下单"),
            add_no_requested=True,
            add_no_response=(add_raw or "")[:500],
            update_errors=update_errors,
        )
