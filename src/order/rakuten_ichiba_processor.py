# -*- coding: utf-8 -*-
"""
乐天市场（item.rakuten.co.jp / cart.step.rakuten.co.jp，以及 biccamera 等独立店 /step/ 购物车）：
清空购物车 → 逐品加购（含 SKU 弹窗/备用按钮）→ 领券 → 购物车取金额并 checkCart → 店铺结算 → 注文確定 → 回调。
"""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse, urlunparse

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

from src.browser.browser_manager import BrowserManager
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.ticket_creator import TicketCreator
from src.order.add_no_callback import format_add_no_feishu_extra, send_add_no_callback
from src.order.rakuten_ichiba_seller_rules import (
    extract_card_last4_from_text,
    load_seller_rules,
)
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
    STOCK_QTY_CANCEL_REASON,
    auto_cancel_and_notify,
    looks_like_purchase_limit,
)
from src.order.update_goods_no_callback import send_update_goods_no_callback
from src.order.rakuten_spec_check import (
    compare_order_and_cart_specs,
    keep_cart_spec_text,
    order_spec_raw,
)
from src.payment.confirm_page_verifier import (
    take_full_page_screenshot,
    upload_screenshot_get_url,
    check_cart_goods_simple,
    is_cart_goods_mismatch_error,
    screenshot_url_or_placeholder,
)
from src.auth.rakuten_session import RakutenLoginError, RakutenSessionGuard
from src.utils.logger import LoggerMixin

_BOOKS_RB_URL_RE = re.compile(r"books\.rakuten\.co\.jp/rb/", re.IGNORECASE)


def _cfg_text(*vals: Any, default: str = "") -> str:
    """YAML 里 8828 可能被解析成 int，不能直接 .strip()。"""
    for v in vals:
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return str(default or "")


_BOOKS_HOST_RE = re.compile(r"books\.rakuten\.co\.jp", re.IGNORECASE)
# 接口常给 item.rakuten.co.jp/book/...，打开后会跳到书店站
_BOOKS_ICHIBA_SHOP_RE = re.compile(
    r"item\.rakuten\.co\.jp/book(?:/|$)", re.IGNORECASE
)
# 联盟链接里斜杠常为 %2F：item.rakuten.co.jp%2Fbook%2F17959171
_BOOKS_ICHIBA_SHOP_ENCODED_RE = re.compile(
    r"item\.rakuten\.co\.jp(?:/|%2[Ff])book(?:/|%2[Ff]|$)", re.IGNORECASE
)
_ORDER_NO_RE = re.compile(r"(\d+)-(\d{8})-(\d{10})")
_ADD_OK_TEXT = "商品をかごに追加しました"
# 独立店域名（biccamera.rakuten.co.jp）不要当成 item.rakuten.co.jp 标准详情页
_SHOP_SUBDOMAIN_SKIP = frozenset(
    {
        "item",
        "www",
        "books",
        "cart",
        "basket",
        "search",
        "event",
        "coupon",
        "login",
        "member",
        "ichiba",
        "hb",
        "afl",
    }
)
# 加购后使用店铺自有结算车（{shop}.step.rakuten.co.jp/step/cart，非 cart.step）
_SHOP_OWNED_CART_SLUGS = frozenset({"biccamera"})
_SHOP_OWNED_CART_BIDS = {"biccamera": "269553"}


class RakutenAddCartVerifyFailed(RuntimeError):
    """加购点击后购物车核验失败，携带当时页面快照供飞书转发。"""

    def __init__(self, message: str, dump: str = ""):
        super().__init__(message)
        self.dump = dump or ""


class RakutenBooksHandoffNeeded(Exception):
    """商品实为乐天书店，应转交书店流程（保留当前订单回调身份）。"""

    def __init__(self, url: str = ""):
        self.url = (url or "").strip()
        super().__init__(
            "商品已跳转乐天书店（books.rakuten.co.jp），需转交书店流程: %s" % self.url
        )


def _parse_yen_int(text: str) -> int:
    if not text:
        return 0
    s = re.sub(r"[^\d]", "", str(text).strip())
    return int(s) if s else 0


def _strip_phone_and_postal_noise(text: str) -> str:
    """去掉电话/邮编等，避免把 080-7535-8884 误当成金额 8884。"""
    raw = str(text or "")
    # 日式电话：080-7535-8884 / 03-1234-5678 / 0120-xxx-xxx
    raw = re.sub(r"\b0\d{1,4}-\d{1,4}-\d{3,4}\b", " ", raw)
    raw = re.sub(r"\b0\d{9,11}\b", " ", raw)
    # 邮编 〒550-0022
    raw = re.sub(r"〒?\s*\d{3}-\d{4}", " ", raw)
    return raw


def _extract_yen_candidates(text: str) -> List[int]:
    """
    从一行文案中提取金额候选。
    避免把「5点」「电话号」「邮编」误当成金额。
    优先识别带 円/¥/千分位 的金额。
    """
    raw = _strip_phone_and_postal_noise(text)
    found: List[int] = []
    explicit: List[int] = []

    # 明确货币：¥9,418 / 9,418円 / 9418円
    for m in re.finditer(
        r"[¥￥]\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)|([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\s*円",
        raw,
    ):
        g = m.group(1) or m.group(2) or ""
        try:
            v = int(g.replace(",", ""))
        except Exception:
            continue
        end = m.end()
        tail = raw[end : end + 2]
        if tail.startswith(("点", "個", "个")):
            continue
        explicit.append(v)

    if explicit:
        out: List[int] = []
        for v in explicit:
            if v not in out:
                out.append(v)
        return out

    # 退路：千分位数字（9,418）；避免匹配电话残留碎数字
    for m in re.finditer(r"\b([0-9]{1,3}(?:,[0-9]{3})+)\b", raw):
        try:
            v = int(m.group(1).replace(",", ""))
        except Exception:
            continue
        found.append(v)

    out = []
    for v in found:
        if v not in out:
            out.append(v)
    return out


def _pick_row_yen_amount(text: str, *, prefer_max: bool = True) -> int:
    cands = _extract_yen_candidates(text)
    if not cands:
        return 0
    if prefer_max:
        return max(cands)
    return cands[-1]


def _url_candidates_for_books_detect(url: str) -> List[str]:
    """原始 URL、解码 URL、联盟 pc/m 参数，用于识别书店商品。"""
    raw = str(url or "").strip()
    if not raw:
        return []
    out: List[str] = [raw]
    try:
        out.append(unquote(raw))
    except Exception:
        pass
    try:
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        if "afl.rakuten.co.jp" in host:
            qs = parse_qs(parsed.query)
            for key in ("pc", "m"):
                val = (qs.get(key) or [""])[0].strip()
                if not val:
                    continue
                out.append(val)
                try:
                    out.append(unquote(val))
                except Exception:
                    pass
    except Exception:
        pass
    # 去重保序
    seen = set()
    uniq: List[str] = []
    for u in out:
        if u and u not in seen:
            seen.add(u)
            uniq.append(u)
    return uniq


def is_rakuten_books_product_url(url: str) -> bool:
    """
    乐天书店商品：含 rb 直链、books 域名、市场站 book 店铺链，
    以及联盟跟踪链（hb.afl...?...pc=...item.../book/...，斜杠可能是 %2F）。
    """
    for u in _url_candidates_for_books_detect(url):
        if (
            _BOOKS_RB_URL_RE.search(u)
            or _BOOKS_HOST_RE.search(u)
            or _BOOKS_ICHIBA_SHOP_RE.search(u)
            or _BOOKS_ICHIBA_SHOP_ENCODED_RE.search(u)
        ):
            return True
    return False


class RakutenIchibaOrderProcessor(LoggerMixin):
    def __init__(self, config: Dict[str, Any], browser_manager: BrowserManager):
        self.config = config
        self.browser_manager = browser_manager
        self.ri_cfg = config.get("rakuten_ichiba") or {}
        self.ticket_creator = TicketCreator(config)
        self.feishu_notifier = FeishuNotifier(config)
        self.session_guard = (
            RakutenSessionGuard(browser_manager, config)
            if RakutenSessionGuard.is_enabled(config)
            else None
        )
        # 独立店（楽天ビック等）加购后进自家 /step/ 购物车，记住以免核验时跳去空的 cart.step
        self._last_shop_cart_url = ""
        # 确认页实际选用的信用卡尾号，供 addNoCallbackSimple.CreditCard
        self._checkout_credit_last4 = ""

    def _random_pre_click_wait(self, action: str) -> None:
        pay_cfg = self.config.get("payment") or {}
        rng = self.ri_cfg.get("pre_click_wait_seconds_range") or pay_cfg.get(
            "pre_click_wait_seconds_range", [0.7, 1.8]
        )
        try:
            mn = float(rng[0])
            mx = float(rng[1])
        except Exception:
            mn, mx = 0.7, 1.8
        sec = random.uniform(min(mn, mx), max(mn, mx))
        self.logger.info("乐天市场：关键点击前随机等待 %.2f 秒（%s）", sec, action)
        time.sleep(sec)

    def _store_name(self) -> str:
        return _cfg_text(self.ri_cfg.get("store_name"), default="乐天市场")

    def _credit_card_label(self) -> str:
        """addNoCallbackSimple 回传的 CreditCard：确认页实际尾号优先，否则默认 8828。"""
        used = str(getattr(self, "_checkout_credit_last4", "") or "").strip()
        if used:
            return used
        pay = self.config.get("payment") or {}
        return _cfg_text(
            self.ri_cfg.get("add_no_credit_card"),
            pay.get("add_no_credit_card"),
            default="8828",
        )

    @staticmethod
    def _line_no_for_check_cart(product: Dict[str, Any]) -> str:
        """checkCart 对账键必须是 List.GoodsNo；空时不要用 GoodsId 顶替。"""
        return str(product.get("goods_no") or "").strip()

    @staticmethod
    def _api_goods_id_and_no(product: Dict[str, Any]) -> Tuple[str, str]:
        gid = str(product.get("goods_id") or "").strip()
        gno = str(product.get("goods_no") or "").strip()
        return gid, gno

    def _make_summary(
        self,
        order: Dict[str, Any],
        *,
        success: bool = False,
        failure_reason: str = "",
        payment_method: str = "rakuten_creditcard",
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

    def _navigate(self, driver, url: str) -> None:
        target = url.split("#")[0]
        BrowserManager.navigate_allow_timeout(driver, target, self.logger)
        # 跳转后若落到统一登录站：自动填密再回到目标业务页
        self._ensure_session_after_nav(driver, resume_url=target)

    def _default_page_load_timeout(self) -> float:
        try:
            return float((self.config.get("browser") or {}).get("page_load_timeout") or 30)
        except Exception:
            return 30.0

    def _pdp_load_limits(self) -> Tuple[float, float]:
        """详情页单次打开：Selenium 超时，以及含超时后继续等待的最长时间。"""
        try:
            timeout = float(self.ri_cfg.get("pdp_page_load_timeout_seconds", 60) or 60)
        except Exception:
            timeout = 60.0
        try:
            max_s = float(self.ri_cfg.get("pdp_load_max_seconds", 90) or 90)
        except Exception:
            max_s = 90.0
        timeout = max(15.0, timeout)
        max_s = max(timeout, max_s)
        return timeout, max_s

    def _restore_page_load_timeout(self, driver) -> None:
        try:
            driver.set_page_load_timeout(self._default_page_load_timeout())
        except Exception:
            pass

    def _load_pdp_once(self, driver, url: str, *, refresh: bool) -> None:
        """
        打开或刷新详情页。超时后若正文已出，再 window.stop()。
        仍是白屏时先不 stop，继续等到单次最长时间，避免把还在渲染的脚本停掉。
        """
        timeout, max_s = self._pdp_load_limits()
        started = time.time()
        action = "刷新" if refresh else "打开"
        try:
            driver.set_page_load_timeout(timeout)
        except Exception:
            pass
        timed_out = False
        try:
            if refresh:
                driver.refresh()
            else:
                driver.get(url)
        except TimeoutException:
            timed_out = True
            self.logger.warning(
                "乐天市场：详情页%s超时 %.0f 秒 url=%s",
                action,
                timeout,
                url,
            )
        finally:
            self._restore_page_load_timeout(driver)

        state = self._pdp_render_state(driver)
        if not state.get("blank"):
            if timed_out:
                try:
                    driver.execute_script("window.stop();")
                except Exception:
                    pass
                self.logger.info(
                    "乐天市场：详情页%s超时但正文已渲染，已停止剩余加载 textLen=%s",
                    action,
                    state.get("textLen"),
                )
            return

        if not timed_out:
            return

        self.logger.warning(
            "乐天市场：详情页%s超时后仍是白屏，暂不停止加载，继续等到单次上限 %.0f 秒",
            action,
            max_s,
        )
        deadline = started + max_s
        while time.time() < deadline:
            state = self._pdp_render_state(driver)
            if not state.get("blank"):
                try:
                    driver.execute_script("window.stop();")
                except Exception:
                    pass
                self.logger.info(
                    "乐天市场：详情页%s超时后正文已渲染 textLen=%s 用时=%.1f秒",
                    action,
                    state.get("textLen"),
                    time.time() - started,
                )
                return
            time.sleep(0.4)
        try:
            driver.execute_script("window.stop();")
        except Exception:
            pass
        self.logger.warning(
            "乐天市场：详情页%s达到单次上限 %.0f 秒仍是白屏，已停止本次加载",
            action,
            max_s,
        )

    def _navigate_pdp(self, driver, url: str) -> None:
        target = url.split("#")[0]
        self._load_pdp_once(driver, target, refresh=False)
        self._ensure_session_after_nav(driver, resume_url=target)

    def _ensure_rakuten_session(self, resume_url=None) -> None:
        """若落在乐天统一登录域名，则按配置自动填密码继续。"""
        if not self.session_guard:
            return
        self.session_guard.ensure_logged_in(resume_url=resume_url)

    def _ensure_session_after_nav(self, driver, resume_url=None) -> None:
        """任意跳转后：若落在登录站则自动填密（含 session/upgrade）。"""
        target = (resume_url or "").strip()
        if not target:
            try:
                target = (driver.current_url or "").strip()
            except Exception:
                target = ""
        try:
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
                target = ""
        except Exception:
            pass
        self._ensure_rakuten_session(resume_url=target or None)

    def _ensure_session_after_action(self, resume_url=None, wait_seconds: float = 1.0) -> None:
        """
        点击購入手続き/次へ/注文確定等后可能异步跳到 session/upgrade。
        独立店结算可能再出「追加の会員情報」性别页。
        """
        target = (resume_url or "").strip()
        try:
            low = target.lower()
            if any(
                h in low
                for h in (
                    "login.account.rakuten",
                    "login.rakuten.co.jp",
                    "member.id.rakuten",
                    "glogin.rakuten",
                )
            ):
                target = ""
        except Exception:
            pass
        cap = 8.0 if (getattr(self, "_last_shop_cart_url", "") or "") else 1.5
        if self.session_guard:
            self.session_guard.ensure_after_possible_redirect(
                resume_url=target or None,
                wait_seconds=min(float(wait_seconds), cap),
            )
        try:
            driver = self.browser_manager.get_driver()
            self._handle_additional_member_profile_if_present(driver, timeout=4.0)
        except Exception:
            pass

    def _handle_additional_member_profile_if_present(
        self, driver, timeout: float = 6.0
    ) -> bool:
        """
        楽天ビック SSO：追加の会員情報を登録する。
        选择女性（#single-option-gender-F）后点「続く」（#cta）。
        """
        deadline = time.time() + max(1.0, float(timeout))
        handled = False
        while time.time() < deadline:
            try:
                src = driver.page_source or ""
            except Exception:
                return handled
            is_profile = (
                "single-option-gender-F" in src
                or ("追加の会員情報" in src and "性別" in src)
            )
            if not is_profile:
                if handled:
                    return True
                time.sleep(0.25)
                continue
            self.logger.info("乐天市场：检测到追加会员信息页，选择女性并继续")
            try:
                gender = None
                for el in self._find_elements_now(
                    driver, By.CSS_SELECTOR, "#single-option-gender-F"
                ):
                    gender = el
                    break
                if gender is None:
                    driver.execute_script(
                        "var el=document.getElementById('single-option-gender-F');"
                        "if(el){el.click();}"
                    )
                else:
                    driver.execute_script("arguments[0].click();", gender)
                time.sleep(0.35)
                cta = None
                for el in self._find_elements_now(driver, By.CSS_SELECTOR, "#cta"):
                    try:
                        txt = (el.text or "") + " " + (el.get_attribute("id") or "")
                        if el.is_displayed() or "cta" in (el.get_attribute("id") or ""):
                            cta = el
                            break
                    except Exception:
                        continue
                if cta is None:
                    driver.execute_script(
                        "var el=document.getElementById('cta'); if(el){el.click();}"
                    )
                else:
                    driver.execute_script("arguments[0].click();", cta)
                handled = True
                time.sleep(1.0)
            except Exception as e:
                self.logger.warning("乐天市场：补充会员信息页操作失败: %s", e)
                return handled
        return handled

    def _default_cart_url(self) -> str:
        return (self.ri_cfg.get("cart_url") or "https://cart.step.rakuten.co.jp/cart").strip()

    def _cart_url(self, driver=None) -> str:
        """优先独立店 {shop}.step.rakuten.co.jp/step/cart，否则标准 cart.step。"""
        last = (getattr(self, "_last_shop_cart_url", "") or "").strip()
        if driver is not None:
            shop = self._shop_owned_cart_url(driver)
            if shop:
                return shop
        if last:
            return last
        return self._default_cart_url()

    @staticmethod
    def _shop_slug_from_host(host: str) -> str:
        host = (host or "").split(":")[0].lower()
        if not host.endswith(".rakuten.co.jp"):
            return ""
        shop = host[: -len(".rakuten.co.jp")]
        if not shop or "." in shop or shop in _SHOP_SUBDOMAIN_SKIP:
            return ""
        return shop

    @staticmethod
    def _shop_slug_from_step_cart_host(host: str) -> str:
        """biccamera.step.rakuten.co.jp → biccamera；排除 cart.step。"""
        host = (host or "").split(":")[0].lower()
        suffix = ".step.rakuten.co.jp"
        if not host.endswith(suffix):
            return ""
        shop = host[: -len(suffix)]
        if not shop or "." in shop or shop in ("cart", "basket"):
            return ""
        return shop

    def _shop_owned_cart_slugs(self) -> set:
        known = set(_SHOP_OWNED_CART_SLUGS)
        extra = self.ri_cfg.get("shop_owned_cart_hosts") or []
        for item in extra:
            raw = str(item or "").strip().lower()
            if not raw:
                continue
            raw = raw.replace("https://", "").replace("http://", "")
            raw = raw.split("/")[0]
            raw = raw.replace(".step.rakuten.co.jp", "").replace(".rakuten.co.jp", "")
            if raw:
                known.add(raw)
        return known

    def _shop_uses_owned_cart_slug(self, slug: str) -> bool:
        slug = (slug or "").strip().lower()
        return bool(slug) and slug in self._shop_owned_cart_slugs()

    def _shop_uses_owned_cart(self, host: str) -> bool:
        slug = self._shop_slug_from_host(host) or self._shop_slug_from_step_cart_host(
            host
        )
        return self._shop_uses_owned_cart_slug(slug)

    def _shop_owned_cart_bid(self, slug: str) -> str:
        cfg = self.ri_cfg.get("shop_owned_cart_bids") or {}
        if isinstance(cfg, dict):
            v = str(cfg.get(slug) or "").strip()
            if v:
                return v
        return str(_SHOP_OWNED_CART_BIDS.get(slug) or "").strip()

    def _shop_owned_cart_slug_from_url(self, url: str) -> str:
        try:
            parsed = urlparse(self._direct_product_url(url or ""))
        except Exception:
            return ""
        host = parsed.netloc
        path = (parsed.path or "").lower()
        slug = self._shop_slug_from_host(host)
        if self._shop_uses_owned_cart_slug(slug):
            return slug
        slug = self._shop_slug_from_step_cart_host(host)
        if self._shop_uses_owned_cart_slug(slug):
            return slug
        host_only = host.split(":")[0].lower()
        if host_only in ("item.rakuten.co.jp", "m.rakuten.co.jp"):
            parts = [p for p in path.split("/") if p]
            if parts and self._shop_uses_owned_cart_slug(parts[0]):
                return parts[0]
        return ""

    @staticmethod
    def _is_shop_owned_cart_url(url: str) -> bool:
        try:
            parsed = urlparse(url or "")
        except Exception:
            return False
        slug = RakutenIchibaOrderProcessor._shop_slug_from_step_cart_host(parsed.netloc)
        if not slug:
            return False
        path = (parsed.path or "").lower()
        return "/step/cart" in path

    def _shop_owned_cart_url_from_page_url(self, url: str) -> str:
        slug = self._shop_owned_cart_slug_from_url(url)
        if not slug:
            return ""
        out = "https://%s.step.rakuten.co.jp/step/cart" % slug
        bid = self._shop_owned_cart_bid(slug)
        if bid:
            out += "?shop_bid=%s" % bid
        return out

    def _remember_shop_cart_from_url(self, url: str) -> None:
        shop = self._shop_owned_cart_url_from_page_url(url)
        if shop:
            self._last_shop_cart_url = shop

    def _shop_owned_cart_url(self, driver) -> str:
        try:
            current = driver.current_url or ""
        except Exception:
            current = ""
        if self._is_shop_owned_cart_url(current):
            return current
        return self._shop_owned_cart_url_from_page_url(current)

    def _is_shop_owned_cart_page(self, driver) -> bool:
        try:
            url = driver.current_url or ""
        except Exception:
            url = ""
        if self._is_shop_owned_cart_url(url):
            return True
        try:
            src = driver.page_source or ""
        except Exception:
            return False
        if "p-cartv2__orderItem" not in src and 'id="go_next"' not in src:
            return False
        parsed = urlparse(url)
        path = (parsed.path or "").lower()
        if "/item/" in path or "/step/confirm" in path:
            return False
        slug = self._shop_slug_from_step_cart_host(parsed.netloc)
        return bool(slug)

    def _already_on_wanted_cart(self, current: str, wanted: str) -> bool:
        if self._is_shop_owned_cart_url(wanted):
            return self._is_shop_owned_cart_url(current)
        if self._is_shop_owned_cart_url(current):
            return False
        return "cart.step.rakuten.co.jp" in (current or "").lower()

    def _cart_urls_to_clear(
        self, driver, products: Optional[List[Dict[str, Any]]] = None
    ) -> List[str]:
        urls: List[str] = []
        seen = set()

        def _add(raw: str) -> None:
            u = (raw or "").strip()
            if not u or u in seen:
                return
            seen.add(u)
            urls.append(u)

        _add(self._default_cart_url())
        _add(self._shop_owned_cart_url(driver))
        _add(getattr(self, "_last_shop_cart_url", "") or "")
        for p in products or []:
            _add(self._shop_owned_cart_url_from_page_url(str(p.get("url") or "")))
        return urls

    def _find_elements_now(self, driver, by: By, value: str):
        """探测可选元素时禁用隐式等待，避免每个不存在的选择器额外等待 10 秒。"""
        implicit_wait = float((self.config.get("browser") or {}).get("implicit_wait", 10))
        try:
            driver.implicitly_wait(0)
            return driver.find_elements(by, value)
        finally:
            driver.implicitly_wait(implicit_wait)

    def _find_elements_in(self, driver, root, by: By, value: str):
        """在 driver 或 WebElement 子树内查找，同样禁用隐式等待。"""
        implicit_wait = float((self.config.get("browser") or {}).get("implicit_wait", 10))
        try:
            driver.implicitly_wait(0)
            return root.find_elements(by, value)
        finally:
            driver.implicitly_wait(implicit_wait)

    @staticmethod
    def _is_on_cart_page(driver) -> bool:
        try:
            url = (driver.current_url or "").lower()
        except Exception:
            return False
        # 仅认真正购物车域；basket.step 多为结算中间页，不能当成已在购物车
        if "cart.step.rakuten.co.jp" in url:
            return True
        return RakutenIchibaOrderProcessor._is_shop_owned_cart_url(url)

    def _ensure_cart_page(self, driver, *, quick: bool = False) -> None:
        """进入本单应对应的购物车；Bic 单不得停在 cart.step。"""
        wanted = self._cart_url(driver)
        try:
            current = driver.current_url or ""
        except Exception:
            current = ""
        if self._already_on_wanted_cart(current, wanted):
            if not quick:
                time.sleep(
                    float(self.ri_cfg.get("wait_after_cart_load_seconds", 2)) * 0.2
                )
            return
        self._navigate(driver, wanted)
        base = float(self.ri_cfg.get("wait_after_cart_load_seconds", 2))
        time.sleep(min(base, 0.8) if quick else base)

    @staticmethod
    def _direct_product_url(url: str) -> str:
        """乐天跟踪链接优先取 pc 参数中的真实 item.rakuten.co.jp 地址。"""
        import html as _html
        from urllib.parse import unquote

        raw = _html.unescape((url or "").strip())
        try:
            parsed = urlparse(raw)
            if parsed.netloc.lower() == "hb.afl.rakuten.co.jp":
                pc = (parse_qs(parsed.query).get("pc") or [""])[0].strip()
                pc = _html.unescape(unquote(pc)).strip()
                if pc.startswith(("http://", "https://")):
                    return pc
        except Exception:
            pass
        return raw

    def _refresh_allow_timeout(self, driver) -> None:
        try:
            driver.refresh()
        except TimeoutException:
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
            self.logger.warning("乐天市场：刷新页面超时，已停止加载并继续检查")
        except Exception as e:
            # 刷新时窗口已死：上抛给 clear_cart 做恢复重试
            raise

    def _pdp_render_state(self, driver) -> Dict[str, Any]:
        """详情页是否还是白屏空壳。标题可能已有，正文和加购按钮尚未出来。"""
        try:
            state = driver.execute_script(
                """
                var body = document.body;
                var text = '';
                var htmlLen = 0;
                if (body) {
                  text = (body.innerText || '').replace(/\\s+/g, ' ').trim();
                  htmlLen = (body.innerHTML || '').length;
                }
                var marker = document.querySelector(
                  'h1, #addToCartMainPcButton, #addToCartFloatingPcButton,'
                  + '[irc="AddToCartPurchaseButtonFixed"],'
                  + '[irc="AddToCartPurchaseButtonFloating"],'
                  + 'button[aria-label*="かご"], button[aria-label*="購入手続き"]'
                );
                return {
                  textLen: text.length,
                  htmlLen: htmlLen,
                  hasMarker: !!marker,
                  readyState: document.readyState || ''
                };
                """
            ) or {}
        except Exception:
            return {
                "blank": True,
                "textLen": 0,
                "htmlLen": 0,
                "hasMarker": False,
                "readyState": "",
            }
        text_len = int(state.get("textLen") or 0)
        html_len = int(state.get("htmlLen") or 0)
        has_marker = bool(state.get("hasMarker"))
        # 1141177 白屏时 body 只有一条统计脚本，正文长度为 0。
        blank = (not has_marker) and text_len < 40 and html_len < 800
        return {
            "blank": blank,
            "textLen": text_len,
            "htmlLen": html_len,
            "hasMarker": has_marker,
            "readyState": str(state.get("readyState") or ""),
        }

    def _ensure_pdp_rendered(self, driver, url: str) -> None:
        """
        详情页白屏时刷新。加载超时后的 window.stop() 会停掉尚未执行的脚本，
        页面只剩标题；手动刷新后正文才会出来。
        """
        state = self._pdp_render_state(driver)
        if not state.get("blank"):
            return
        retries = max(1, int(self.ri_cfg.get("pdp_blank_refresh_retries", 2) or 2))
        _, max_s = self._pdp_load_limits()
        self.logger.warning(
            "乐天市场：详情页白屏，正文未渲染 textLen=%s htmlLen=%s ready=%s，开始刷新 url=%s",
            state.get("textLen"),
            state.get("htmlLen"),
            state.get("readyState"),
            url,
        )
        for i in range(retries):
            self.logger.info(
                "乐天市场：详情页白屏，刷新 %s/%s，单次最长 %.0f 秒",
                i + 1,
                retries,
                max_s,
            )
            try:
                self._load_pdp_once(driver, url, refresh=True)
            except Exception as e:
                self.logger.warning("乐天市场：详情页刷新失败: %s", e)
            state = self._pdp_render_state(driver)
            if not state.get("blank"):
                self.logger.info(
                    "乐天市场：详情页刷新后已渲染 textLen=%s htmlLen=%s",
                    state.get("textLen"),
                    state.get("htmlLen"),
                )
                return
        state = self._pdp_render_state(driver)
        raise RuntimeError(
            "详情页白屏，刷新 %s 次后仍未渲染出商品内容 textLen=%s htmlLen=%s url=%s"
            % (retries, state.get("textLen"), state.get("htmlLen"), url)
        )

    def _cart_is_explicitly_empty(self, driver) -> bool:
        texts = self.ri_cfg.get("cart_empty_texts") or [
            "買い物かごに商品がありません",
            "買い物かごは空です",
            "現在、買い物かごには商品がありません",
            "買い物かごに商品は入っていません",
            "商品が入っていません",
        ]
        try:
            src = driver.page_source or ""
        except Exception:
            return False
        if any(str(text).strip() and str(text).strip() in src for text in texts):
            return True
        if not self._is_shop_owned_cart_page(driver):
            return False
        # 楽天ビック /step/：空车没有 p-cartv2__orderItem / delete[n]
        try:
            items = self._find_elements_now(
                driver, By.CSS_SELECTOR, ".p-cartv2__orderItem"
            )
            deletes = self._find_elements_now(driver, By.CSS_SELECTOR, 'a[id^="delete"]')
        except Exception:
            return False
        if items or deletes:
            return False
        # 页面壳已出来且无商品行，才认定空车；避免 /step/ 仍在加载时误判
        return "p-cartv2" in src or 'id="go_next"' in src

    def _dismiss_interruptions(self, driver, timeout: float = 4.0) -> None:
        """关闭捐赠弹窗、通用 modal 等（失败不阻断）。"""
        deadline = time.time() + max(0.5, timeout)
        while time.time() < deadline:
            dismissed = False
            try:
                popup = self._find_elements_now(
                    driver, By.CSS_SELECTOR, "#give-freely-checkout-popup a[href='#']"
                )
                for el in popup:
                    if el.is_displayed():
                        driver.execute_script("arguments[0].click();", el)
                        dismissed = True
                        time.sleep(0.3)
            except Exception:
                pass
            try:
                # 有选项+「変更する」的弹窗必须走选项处理，不能直接点 X 关掉
                blocking = {
                    id(m)
                    for m in self._iter_visible_modals(driver)
                    if self._modal_looks_option_required(driver, m)
                }
                for el in self._find_elements_now(
                    driver,
                    By.CSS_SELECTOR, 'button[aria-label="モーダルを閉じる"]'
                ):
                    if not el.is_displayed():
                        continue
                    try:
                        root = el.find_element(
                            By.XPATH,
                            './ancestor::*[@aria-modal="true" or @role="dialog"][1]',
                        )
                        if id(root) in blocking:
                            continue
                    except Exception:
                        pass
                    driver.execute_script("arguments[0].click();", el)
                    dismissed = True
                    time.sleep(0.3)
            except Exception:
                pass
            try:
                for el in self._find_elements_now(
                    driver,
                    By.CSS_SELECTOR, 'button[aria-label="ポップアップを閉じる"]'
                ):
                    if el.is_displayed():
                        driver.execute_script("arguments[0].click();", el)
                        dismissed = True
                        time.sleep(0.3)
            except Exception:
                pass
            if not dismissed:
                break
            time.sleep(0.25)

    def _is_medicine_confirmation_page(self, driver) -> bool:
        """乐天市场：药品/特殊品类购买前确认页（【楽天市場】注意 / 医薬品をご購入の方へ）。"""
        try:
            title = (driver.title or "").strip()
            if "注意" in title and "楽天" in title:
                # 需再确认有同意按钮或药品文案，避免误伤其它「注意」页
                pass
            else:
                # 无标题特征时仍可用正文/按钮识别
                pass
        except Exception:
            title = ""
        try:
            for el in self._find_elements_now(
                driver,
                By.CSS_SELECTOR,
                'button[aria-label="内容に同意して購入手続きへ"]',
            ):
                if el.is_displayed():
                    return True
        except Exception:
            pass
        try:
            body = (driver.find_element(By.TAG_NAME, "body").text or "")[:4000]
        except Exception:
            body = ""
        markers = (
            "医薬品をご購入の方へ",
            "内容に同意して購入手続きへ",
            "医薬品を購入にあたっての確認事項",
            "special-genre-confirm-message",
        )
        if any(m in body for m in markers):
            return True
        try:
            html = (driver.page_source or "")[:12000]
            if "specialGenreInfo" in html or "special-genre-confirm-message" in html:
                if "内容に同意して購入手続きへ" in html or "医薬品" in html:
                    return True
        except Exception:
            pass
        return False

    def _handle_medicine_confirmation_page(
        self, driver, timeout: float = 8.0
    ) -> bool:
        """
        加购/进入購入手続き后可能跳转药品确认页；点「内容に同意して購入手続きへ」继续。
        不点「商品ページに戻る」。
        """
        deadline = time.time() + max(1.0, float(timeout))
        handled = False
        while time.time() < deadline:
            if not self._is_medicine_confirmation_page(driver):
                if handled:
                    return True
                # 页面可能仍在加载，短暂再等
                time.sleep(0.35)
                if not self._is_medicine_confirmation_page(driver):
                    return handled
            btn = None
            for css in (
                'button[aria-label="内容に同意して購入手続きへ"]',
                'button.type-primary--3XUZe',
            ):
                for el in self._find_elements_now(driver, By.CSS_SELECTOR, css):
                    try:
                        aria = (el.get_attribute("aria-label") or "").strip()
                        text = (el.text or "").strip()
                        blob = "%s %s" % (aria, text)
                        if "商品ページに戻る" in blob or "戻る" == text:
                            continue
                        if "内容に同意" in blob or "購入手続きへ" in aria:
                            if el.is_displayed() and el.is_enabled():
                                btn = el
                                break
                    except Exception:
                        continue
                if btn is not None:
                    break
            if btn is None:
                # XPath 兜底
                try:
                    for el in driver.find_elements(
                        By.XPATH,
                        "//button[contains(@aria-label,'内容に同意して購入手続きへ') "
                        "or contains(normalize-space(.), '内容に同意して購入手続きへ')]",
                    ):
                        if el.is_displayed() and el.is_enabled():
                            btn = el
                            break
                except Exception:
                    pass
            if btn is None:
                time.sleep(0.4)
                continue
            try:
                self._random_pre_click_wait("药品确认同意")
                driver.execute_script("arguments[0].click();", btn)
                handled = True
                self.logger.info("乐天市场：已点击药品确认页「内容に同意して購入手続きへ」")
                time.sleep(1.2)
                self._ensure_session_after_action(wait_seconds=1.0)
                # 偶发连续两页确认，再扫一次
                if self._is_medicine_confirmation_page(driver):
                    continue
                return True
            except Exception as e:
                self.logger.warning("乐天市场：药品确认页点击失败: %s", e)
                time.sleep(0.5)
        return handled

    def _iter_visible_modals(self, driver) -> List[Any]:
        """返回当前可见的确认页/通用 modal 根节点。"""
        roots: List[Any] = []
        seen = set()
        for css in ('[aria-modal="true"]', 'div[role="dialog"]'):
            for el in self._find_elements_now(driver, By.CSS_SELECTOR, css):
                try:
                    if id(el) in seen:
                        continue
                    seen.add(id(el))
                    aria_hidden = (el.get_attribute("aria-hidden") or "").strip().lower()
                    if aria_hidden == "true":
                        continue
                    if not el.is_displayed():
                        continue
                    roots.append(el)
                except Exception:
                    continue
        return roots

    def _modal_looks_option_required(self, driver, modal) -> bool:
        """有可选项 + 应用按钮的弹窗（お届け日時 / 配送方法等），不可直接点 X 关掉。"""
        try:
            has_choice = bool(
                self._find_elements_in(
                    driver, modal, By.CSS_SELECTOR, 'input[type="radio"], select'
                )
            )
        except Exception:
            has_choice = False
        if not has_choice:
            # 文案型选项（最短お届け日）也可能没有原生 radio
            blob = self._modal_text_blob(modal)
            has_choice = "最短お届け日" in blob or "日付指定" in blob
        if not has_choice:
            return False
        return self._find_modal_confirm_button(driver, modal) is not None

    def _has_blocking_confirm_modal(self, driver) -> bool:
        for modal in self._iter_visible_modals(driver):
            if self._modal_looks_option_required(driver, modal):
                return True
            if self._find_modal_confirm_button(driver, modal) is not None:
                return True
        return False

    def _modal_text_blob(self, modal) -> str:
        try:
            return (modal.text or "").strip()
        except Exception:
            return ""

    def _is_delivery_datetime_force_modal(self, modal) -> bool:
        """强制指定お届け日時的弹窗（标题含「を指定してください」）。"""
        blob = self._modal_text_blob(modal)
        return "お届け日時" in blob and (
            "を指定してください" in blob or "1回の配達" in blob
        )

    def _click_radio_by_label_texts(self, driver, modal, labels: tuple) -> bool:
        """按可见文案点选 radio / 可点击行（兼容自定义控件）。"""
        for label in labels:
            if not label:
                continue
            # 优先：带该文案的 label 包住的 radio
            try:
                for lab in self._find_elements_in(
                    driver, modal, By.XPATH, ".//label[contains(., '%s')]" % label
                ):
                    try:
                        if not lab.is_displayed():
                            continue
                        radios = lab.find_elements(By.CSS_SELECTOR, 'input[type="radio"]')
                        if radios:
                            driver.execute_script("arguments[0].click();", radios[0])
                        else:
                            driver.execute_script("arguments[0].click();", lab)
                        time.sleep(0.3)
                        return True
                    except Exception:
                        continue
            except Exception:
                pass
            # 其次：role=radio 或含文案的可点击块
            try:
                for el in self._find_elements_in(
                    driver,
                    modal,
                    By.XPATH,
                    ".//*[@role='radio' and contains(., '%s')]" % label,
                ):
                    try:
                        if el.is_displayed():
                            driver.execute_script("arguments[0].click();", el)
                            time.sleep(0.3)
                            return True
                    except Exception:
                        continue
            except Exception:
                pass
        return False

    def _click_first_option_in_modal(self, driver, modal) -> bool:
        """
        在弹窗内选择选项。
        - 「お届け日時を指定してください」：固定点第一项「最短お届け日」（业务约定）
        - 其它弹窗：已有选中则保留；否则第一项可见 radio
        - select：占位未选时优先「指定なし」，否则第一项有效值
        """
        chose = False
        force_delivery = self._is_delivery_datetime_force_modal(modal)
        if force_delivery:
            if self._click_radio_by_label_texts(
                driver,
                modal,
                ("最短お届け日", "最短"),
            ):
                return True

        radios = self._find_elements_in(
            driver, modal, By.CSS_SELECTOR, 'input[type="radio"]'
        )
        visible_radios = []
        for radio in radios:
            try:
                if radio.is_displayed():
                    visible_radios.append(radio)
            except Exception:
                continue
        if visible_radios:
            selected = None
            for radio in visible_radios:
                try:
                    if radio.is_selected():
                        selected = radio
                        break
                except Exception:
                    continue
            # 强制お届け日時弹窗：即使已选「指定なし」也改点第一项
            if force_delivery:
                target = visible_radios[0]
            elif selected is not None:
                target = selected
            else:
                target = visible_radios[0]
            try:
                if selected is None or target is not selected or force_delivery:
                    if force_delivery or not target.is_selected():
                        driver.execute_script("arguments[0].click();", target)
                        time.sleep(0.25)
                chose = True
            except Exception:
                try:
                    label = target.find_element(By.XPATH, "./ancestor::label[1]")
                    driver.execute_script("arguments[0].click();", label)
                    time.sleep(0.25)
                    chose = True
                except Exception:
                    pass

        if not chose and not force_delivery:
            # 无原生 radio 时，尝试点第一段可选文案
            if self._click_radio_by_label_texts(
                driver, modal, ("最短お届け日",)
            ):
                chose = True

        placeholder_texts = (
            "選択してください",
            "選択",
            "時間を選択",
            "日付を選択",
            "",
        )
        prefer_texts = ("指定なし", "日付指定なし", "指定無し")

        for select_el in self._find_elements_in(driver, modal, By.CSS_SELECTOR, "select"):
            try:
                if not select_el.is_displayed():
                    continue
                select = Select(select_el)
                valid = []
                for option in select.options:
                    text = (option.text or "").strip()
                    value = (option.get_attribute("value") or "").strip()
                    if text in placeholder_texts and not value:
                        continue
                    if text in ("選択してください", "選択", "時間を選択", "日付を選択"):
                        continue
                    valid.append((value, text))
                if not valid:
                    continue
                current = ""
                try:
                    current = (select.first_selected_option.text or "").strip()
                except Exception:
                    current = ""
                if current and current not in placeholder_texts:
                    continue
                pick = None
                for value, text in valid:
                    if value == "unspecifiedDate" or any(
                        p in text for p in prefer_texts
                    ):
                        pick = (value, text)
                        break
                if pick is None:
                    pick = valid[0]
                value, text = pick
                if value:
                    select.select_by_value(value)
                else:
                    select.select_by_visible_text(text)
                time.sleep(0.25)
                chose = True
            except Exception:
                continue
        return chose

    def _find_modal_confirm_button(self, driver, modal):
        """
        查找弹窗内「确认/应用」类按钮。
        お届け日時强制弹窗主按钮是「決定する」；部分设置弹窗是「変更する」。
        """
        exact_labels = (
            "決定する",
            "決定",
            "確認する",
            "確認",
            "同意する",
            "了承しました",
            "OK",
            "変更する",
            "追加する",
            "この内容で変更する",
            "この内容で確定する",
        )
        for label in exact_labels:
            for el in self._find_elements_in(
                driver, modal, By.CSS_SELECTOR, 'button[aria-label="%s"]' % label
            ):
                try:
                    if el.is_displayed() and el.is_enabled():
                        return el
                except Exception:
                    continue
        skip_tokens = (
            "キャンセル",
            "閉じる",
            "戻る",
            "解除",
            "さらに表示",
            "編集",
            "詳細",
            "更新",
        )
        primary_fallback = None
        for el in self._find_elements_in(driver, modal, By.CSS_SELECTOR, "button"):
            try:
                if not el.is_displayed() or not el.is_enabled():
                    continue
                aria = (el.get_attribute("aria-label") or "").strip()
                text = (el.text or "").strip()
                blob = "%s %s" % (aria, text)
                if any(tok in blob for tok in skip_tokens):
                    continue
                if "変更" in blob and aria not in exact_labels and text not in exact_labels:
                    if aria != "変更する" and text != "変更する":
                        continue
                if aria in exact_labels or text in exact_labels:
                    return el
                cls = (el.get_attribute("class") or "")
                if "type-primary" in cls and primary_fallback is None:
                    primary_fallback = el
            except Exception:
                continue
        return primary_fallback

    def _handle_confirm_page_option_modal(
        self, driver, timeout: float = 6.0
    ) -> bool:
        """
        确认订单页弹窗：选好选项后点「決定する/変更する/確認」。
        常见：点击「注文を確定する」之后才弹出「お届け日時を指定してください」。
        """
        deadline = time.time() + max(0.5, float(timeout))
        handled_any = False
        idle_rounds = 0
        warned_no_btn = False
        while time.time() < deadline:
            modals = self._iter_visible_modals(driver)
            if not modals:
                if handled_any:
                    return True
                idle_rounds += 1
                if idle_rounds >= 3:
                    return handled_any
                time.sleep(0.2)
                continue
            idle_rounds = 0
            progressed = False
            for modal in modals:
                if self._is_ichiba_seller_settings_modal(driver, modal):
                    continue
                confirm_btn = self._find_modal_confirm_button(driver, modal)
                if confirm_btn is None:
                    if not warned_no_btn:
                        snippet = self._modal_text_blob(modal).replace("\n", " ")[:120]
                        self.logger.warning(
                            "乐天市场：确认页可见弹窗但未找到決定する/変更する按钮 text=%s",
                            snippet,
                        )
                        warned_no_btn = True
                    continue
                self._click_first_option_in_modal(driver, modal)
                confirm_btn = self._find_modal_confirm_button(driver, modal)
                if confirm_btn is None:
                    continue
                try:
                    label = (
                        (confirm_btn.get_attribute("aria-label") or "")
                        or (confirm_btn.text or "")
                    ).strip()
                    driver.execute_script("arguments[0].click();", confirm_btn)
                    handled_any = True
                    progressed = True
                    self.logger.info(
                        "乐天市场：已处理确认页弹窗（选项+「%s」）", label or "确认"
                    )
                    time.sleep(0.8)
                    break
                except Exception as e:
                    self.logger.warning("乐天市场：确认页弹窗点击失败: %s", e)
            if not progressed:
                time.sleep(0.25)
        return handled_any

    def _click_commit_order_button(self, driver, commit_sel: str) -> None:
        """点击确认页「注文を確定する」（调用方需先确保无阻塞弹窗）。"""
        from src.utils.dev_test import DevTestStopBeforePurchase, stop_before_purchase

        if stop_before_purchase(self.config):
            raise DevTestStopBeforePurchase("本地测试：停在注文確定前")
        self._random_pre_click_wait("注文を確定する")
        commit_btn = None
        deadline = time.time() + 25.0
        while time.time() < deadline:
            commit_btn = self._find_visible_commit_order_button(driver, commit_sel)
            if commit_btn is not None:
                break
            time.sleep(0.35)
        if commit_btn is None:
            raise RuntimeError("确认页未找到可点击的「注文を確定する」（含 #order_confirm）")
        driver.execute_script("arguments[0].click();", commit_btn)
        self._ensure_session_after_action(wait_seconds=1.0)

    def _commit_order_button_selectors(self, commit_sel: str) -> List[str]:
        out: List[str] = []
        for sel in (
            (commit_sel or "").strip(),
            '.commit-order-button button[aria-label="注文を確定する"]',
            'button[aria-label="注文を確定する"]',
            "#order_confirm",
            "button#order_confirm",
        ):
            s = (sel or "").strip()
            if s and s not in out:
                out.append(s)
        return out

    def _find_visible_commit_order_button(self, driver, commit_sel: str = ""):
        for css in self._commit_order_button_selectors(commit_sel):
            for el in self._find_elements_now(driver, By.CSS_SELECTOR, css):
                try:
                    if el.is_displayed() and el.is_enabled():
                        return el
                except Exception:
                    continue
        for el in self._find_elements_now(
            driver,
            By.XPATH,
            "//button[@id='order_confirm' or contains(normalize-space(.), '注文を確定する')]",
        ):
            try:
                if el.is_displayed() and el.is_enabled():
                    return el
            except Exception:
                continue
        return None

    def _commit_order_with_delivery_modal_gate(
        self, driver, commit_sel: str
    ) -> None:
        """
        点注文確定；若之后弹出「お届け日時を指定してください」，
        选最短お届け日 → 決定する；仅在真正处理过该弹窗且仍停在确认页时再点一次確定。
        无弹窗的正常单：最多多等约 2 秒探测，不拖慢主流程。
        """
        # 点之前若已有弹窗，先处理（不穿透遮罩点確定）
        self._handle_confirm_page_option_modal(driver, timeout=4.0)
        if self._has_blocking_confirm_modal(driver):
            raise RuntimeError(
                "确认页选项弹窗未关闭（お届け日時需选「最短お届け日」并点「決定する」）"
            )

        self._click_commit_order_button(driver, commit_sel)

        # 短探测：点完后才弹出的お届け日時（正常无弹窗单很快进入成功/继续等待）
        handled_delivery_modal = False
        gate_deadline = time.time() + 2.5
        while time.time() < gate_deadline:
            try:
                if self._is_order_success_page(driver):
                    return
            except Exception:
                pass
            modals = self._iter_visible_modals(driver)
            if not modals:
                time.sleep(0.3)
                continue
            self.logger.info("乐天市场：注文確定后出现弹窗，按选项处理")
            self._handle_confirm_page_option_modal(driver, timeout=8.0)
            handled_delivery_modal = True
            break

        if handled_delivery_modal and self._has_blocking_confirm_modal(driver):
            raise RuntimeError(
                "注文確定后お届け日時弹窗未能关闭（需「最短お届け日」+「決定する」）"
            )

        # 仅当我们刚关掉强制弹窗、且确认按钮仍在时，再点一次（避免正常单重复提交）
        if not handled_delivery_modal:
            return
        retry_btn = self._find_visible_commit_order_button(driver, commit_sel)
        if retry_btn is not None:
            self.logger.info(
                "乐天市场：お届け日時弹窗已关，再次点击注文を確定する"
            )
            self._click_commit_order_button(driver, commit_sel)

    def _is_ichiba_seller_settings_modal(self, driver, modal) -> bool:
        """お届け先选址 / 支払い方法选卡弹窗，不要当お届け日時选项窗去点「変更する」。"""
        try:
            if self._find_elements_in(
                driver,
                modal,
                By.CSS_SELECTOR,
                '[data-testid="pc-single-shipping-address-card-clickable-area"],'
                '[data-testid="multi-shipping-address-card-clickable-area"],'
                "#shopPaymentSelectFormList,"
                'input[name="address-selected"],'
                'input[name="selectedContact"],'
                "#modal09-3,"
                "#shippingFromSelect,"
                "#select_credit_select",
            ):
                return True
        except Exception:
            pass
        blob = self._modal_text_blob(modal)
        if "支払い方法" in blob and "クレジットカード" in blob:
            return True
        if "お届け先の選択" in blob:
            return True
        if "お届け先" in blob and ("別のお届け先" in blob or "デフォルトお届け先" in blob):
            return True
        return False

    def _first_displayed(self, driver, css: str):
        for el in self._find_elements_now(driver, By.CSS_SELECTOR, css):
            try:
                if el.is_displayed():
                    return el
            except Exception:
                continue
        return None

    def _is_ichiba_confirm_page(self, driver) -> bool:
        """注文確認：SPA 卡片 / 注文確定 / Bic #order_confirm。购物车不算。"""
        if self._first_displayed(
            driver,
            "#confirm-shipping-address-card, #confirm-payment-method-card, "
            ".commit-order-button, "
            'button[aria-label="注文を確定する"]',
        ):
            return True
        if self._first_displayed(driver, "#order_confirm"):
            return True
        if self._is_bic_shop_step_confirm(driver):
            return True
        return False

    def _is_ichiba_mall_cart_page(self, driver) -> bool:
        """市场购物车 cart.step.../cart（h1 買い物かご + 購入手続き）。确认页同域但不是购物车。"""
        if self._is_ichiba_confirm_page(driver):
            return False
        if self._is_shop_owned_cart_page(driver):
            return False
        try:
            url = (driver.current_url or "").lower()
        except Exception:
            url = ""
        has_go = False
        try:
            has_go = bool(list(self._iter_visible_cart_checkout_buttons(driver)))
        except Exception:
            has_go = False
        title = ""
        try:
            title = driver.title or ""
        except Exception:
            title = ""
        try:
            for el in self._find_elements_now(driver, By.CSS_SELECTOR, "h1"):
                try:
                    if el.is_displayed():
                        title += " " + (el.text or "")
                except Exception:
                    continue
        except Exception:
            pass
        if has_go and "買い物かご" in title:
            return True
        path = ""
        try:
            path = (urlparse(url).path or "").lower()
        except Exception:
            path = ""
        return bool(
            has_go
            and "cart.step.rakuten.co.jp" in url
            and path.rstrip("/").endswith("/cart")
        )

    def _ichiba_checkout_stage(self, driver) -> str:
        """按当前 URL / 页面决定结算走到哪一步。购物车不是确认页。"""
        if self.session_guard and self.session_guard.is_login_page(driver):
            return "login"
        if self._is_ichiba_confirm_page(driver):
            return "confirm"
        try:
            if self._is_delivery_address_step(driver):
                return "delivery"
        except Exception:
            pass
        if self._is_ichiba_mall_cart_page(driver):
            return "cart"
        try:
            url = (driver.current_url or "").lower()
        except Exception:
            url = ""
        path = ""
        try:
            path = (urlparse(url).path or "").lower()
        except Exception:
            path = ""
        if "cart.step.rakuten.co.jp" in url and path.rstrip("/").endswith("/cart"):
            return "cart"
        return "other"

    def _resume_ichiba_checkout_by_url(self, driver) -> None:
        """
        登录后预期是注文確認。若 URL 仍是购物车，按页面重新走購入手続き，
        不要直接去改地址/信用卡。
        """
        try:
            max_n = int(self.ri_cfg.get("checkout_url_resume_max", 3) or 3)
        except (TypeError, ValueError):
            max_n = 3
        max_n = max(1, min(max_n, 5))
        for i in range(max_n):
            stage = self._ichiba_checkout_stage(driver)
            url = ""
            try:
                url = driver.current_url or ""
            except Exception:
                url = ""
            self.logger.info(
                "乐天市场：结算按 URL 续走 stage=%s（%s/%s） URL=%s",
                stage,
                i + 1,
                max_n,
                url,
            )
            if stage == "confirm":
                if i:
                    self.logger.info("乐天市场：已重新进入注文確認页")
                return
            if stage == "delivery":
                self._pass_delivery_address_step_if_present(driver)
                continue
            if stage == "login":
                self._ensure_session_after_action(wait_seconds=8.0)
                continue
            if stage == "cart":
                self.logger.warning(
                    "乐天市场：登录后仍在购物车，按 URL 重新走購入手続き（%s/%s） URL=%s",
                    i + 1,
                    max_n,
                    url,
                )
                self._shop_checkout(driver)
                continue
            try:
                self._pass_delivery_address_step_if_present(driver)
            except Exception:
                pass
            if self._is_ichiba_confirm_page(driver):
                return
            if not self._is_ichiba_mall_cart_page(driver):
                return
        if self._ichiba_checkout_stage(driver) == "cart":
            url = ""
            try:
                url = driver.current_url or ""
            except Exception:
                url = ""
            raise RuntimeError(
                "登录后仍停在购物车，未进入注文確認 URL=%s" % url
            )

    def _reenter_ichiba_checkout_if_still_on_cart(self, driver) -> None:
        self._resume_ichiba_checkout_by_url(driver)

    def _detect_ichiba_confirm_layout(self, driver) -> str:
        """
        spa: cart.step / 楽天24 注文内容の確認（弹窗改地址/卡）
        shop_step: 楽天ビック等独立店 /step/confirm（#order_confirm / #sender_address）
        cart: 仍停在買い物かご（不能当确认页改地址）
        """
        if self._is_ichiba_mall_cart_page(driver):
            return "cart"
        if self._first_displayed(
            driver, "#confirm-shipping-address-card, #confirm-payment-method-card"
        ) or self._first_displayed(driver, ".commit-order-button"):
            return "spa"
        try:
            url = (driver.current_url or "").lower()
        except Exception:
            url = ""
        if (
            self._first_displayed(driver, "#order_confirm")
            or self._first_displayed(
                driver, "#confirm_total_amount, #confirm_sub_total, #confirm_address"
            )
            or self._first_displayed(
                driver, "#sender_address, #change_sender, #select_credit_select"
            )
            or "/step/confirm" in url
        ):
            return "shop_step"
        if "cart.step.rakuten.co.jp" in url:
            return "spa"
        return "unknown"

    def _confirm_block_by_titles(self, driver, titles: Tuple[str, ...]):
        """用可见标题「お届け先 / 支払い方法」定位卡片（不依赖 hashed class）。"""
        for title in titles:
            if not title:
                continue
            xpath = (
                "//*[self::span or self::h1 or self::h2 or self::h3 or self::dt or self::legend]"
                "[normalize-space()='%s']" % title
            )
            for el in self._find_elements_now(driver, By.XPATH, xpath):
                try:
                    if not el.is_displayed():
                        continue
                except Exception:
                    continue
                node = el
                for _ in range(8):
                    try:
                        node = node.find_element(By.XPATH, "..")
                    except Exception:
                        break
                    try:
                        text = node.text or ""
                    except Exception:
                        continue
                    if "変更" in text and 8 < len(text) < 900:
                        return node
        return None

    def _confirm_section_text(
        self, driver, section_id: str, titles: Tuple[str, ...] = ()
    ) -> str:
        for el in self._find_elements_now(driver, By.ID, section_id):
            try:
                if el.is_displayed():
                    return (el.text or "").replace("\n", " ").strip()
            except Exception:
                continue
        if titles:
            block = self._confirm_block_by_titles(driver, titles)
            if block is not None:
                try:
                    return (block.text or "").replace("\n", " ").strip()
                except Exception:
                    pass
        return ""

    def _confirm_address_matches(self, driver, spec) -> bool:
        text = self._confirm_section_text(
            driver, "confirm-shipping-address-card", ("お届け先",)
        )
        if not text or not spec:
            return False
        return any(t and t in text for t in (spec.match_texts or []))

    def _confirm_card_matches(self, driver, last4: str) -> bool:
        last4 = str(last4 or "").strip()
        if not last4:
            return False
        text = self._confirm_section_text(
            driver, "confirm-payment-method-card", ("支払い方法", "お支払い方法")
        )
        got = extract_card_last4_from_text(text)
        return got == last4 or last4 in text

    def _wait_visible_css(self, driver, css: str, timeout: float = 10.0):
        deadline = time.time() + max(0.5, float(timeout))
        while time.time() < deadline:
            found = []
            for el in self._find_elements_now(driver, By.CSS_SELECTOR, css):
                try:
                    if el.is_displayed():
                        found.append(el)
                except Exception:
                    continue
            if found:
                return found
            time.sleep(0.2)
        return []

    def _click_confirm_section_change(self, driver, section_id: str, title: str) -> None:
        roots = [
            el
            for el in self._find_elements_now(driver, By.ID, section_id)
            if self._el_displayed(el)
        ]
        if not roots:
            titles = (
                ("お届け先",)
                if "届け" in (title or "")
                else ("支払い方法", "お支払い方法")
            )
            block = self._confirm_block_by_titles(driver, titles)
            if block is not None:
                roots = [block]
        if not roots:
            raise RuntimeError("确认页未找到「%s」卡片 #%s" % (title, section_id))
        root = roots[0]
        btn = None
        for css in (
            'button[aria-label="変更"]',
            'a[aria-label="変更"]',
            'button[aria-label*="変更"]',
        ):
            for el in self._find_elements_in(driver, root, By.CSS_SELECTOR, css):
                try:
                    if el.is_displayed() and el.is_enabled():
                        aria = (el.get_attribute("aria-label") or "").strip()
                        text = (el.text or "").strip()
                        if "変更する" in aria or "変更する" in text:
                            continue
                        btn = el
                        break
                except Exception:
                    continue
            if btn is not None:
                break
        if btn is None:
            raise RuntimeError("确认页「%s」未找到可点的「変更」" % title)
        self._random_pre_click_wait("确认页%s変更" % title)
        driver.execute_script("arguments[0].click();", btn)

    @staticmethod
    def _el_displayed(el) -> bool:
        try:
            return bool(el.is_displayed())
        except Exception:
            return False

    def _click_modal_apply_if_present(self, driver) -> bool:
        for el in self._find_elements_now(
            driver, By.CSS_SELECTOR, 'button[aria-label="変更する"]'
        ):
            try:
                if not el.is_displayed() or not el.is_enabled():
                    continue
                cls = el.get_attribute("class") or ""
                if "button-disabled" in cls or "disabled" in cls:
                    continue
                driver.execute_script("arguments[0].click();", el)
                time.sleep(0.6)
                return True
            except Exception:
                continue
        return False

    def _close_active_checkout_modal(self, driver) -> None:
        for el in self._find_elements_now(
            driver, By.CSS_SELECTOR, 'button[aria-label="モーダルを閉じる"]'
        ):
            try:
                if el.is_displayed() and el.is_enabled():
                    driver.execute_script("arguments[0].click();", el)
                    time.sleep(0.4)
                    return
            except Exception:
                continue

    def _select_shipping_address_in_modal(self, driver, match_texts: List[str]) -> bool:
        needles = [t for t in (match_texts or []) if str(t).strip()]
        if not needles:
            return False
        try:
            return bool(
                driver.execute_script(
                    """
                    const needles = arguments[0];
                    const sel = [
                      '[data-testid="pc-single-shipping-address-card-clickable-area"]',
                      '[data-testid="multi-shipping-address-card-clickable-area"]'
                    ].join(',');
                    const cards = Array.from(document.querySelectorAll(sel));
                    const vis = cards.filter(c => c.getClientRects().length > 0);
                    const pool = vis.length ? vis : cards;
                    for (const c of pool) {
                      const t = (c.innerText || c.textContent || '');
                      if (!needles.some(n => t.indexOf(n) >= 0)) continue;
                      const radio = c.querySelector('input[name="address-selected"]');
                      const readonly = !!(radio && (
                        radio.readOnly
                        || radio.getAttribute('aria-readonly') === 'true'
                      ));
                      if (radio && !readonly) { radio.click(); return true; }
                      c.click();
                      return true;
                    }
                    const radios = Array.from(document.querySelectorAll(
                      'input[name="address-selected"], input[name*="address"][type="radio"]'
                    ));
                    for (const r of radios) {
                      let node = r;
                      for (let i = 0; i < 10 && node; i++) {
                        const t = node.innerText || '';
                        if (needles.some(n => t.indexOf(n) >= 0)) {
                          r.click();
                          return true;
                        }
                        node = node.parentElement;
                      }
                    }
                    return false;
                    """,
                    needles,
                )
            )
        except Exception as e:
            self.logger.warning("乐天市场：点选お届け先脚本失败: %s", e)
            return False

    def _select_payment_card_in_modal(self, driver, last4: str) -> bool:
        last4 = str(last4 or "").strip()
        if not last4:
            return False
        try:
            return bool(
                driver.execute_script(
                    """
                    const last4 = arguments[0];
                    const form = document.getElementById('shopPaymentSelectFormList')
                      || document.body;
                    const labels = Array.from(form.querySelectorAll('label'));
                    for (const lab of labels) {
                      if (lab.getClientRects().length === 0) continue;
                      const t = lab.innerText || '';
                      if (t.indexOf(last4) < 0) continue;
                      if (t.indexOf('****') < 0 && t.indexOf('下4桁') < 0
                          && t.indexOf('Mastercard') < 0 && t.indexOf('MASTER') < 0
                          && t.indexOf('Visa') < 0 && t.indexOf('VISA') < 0
                          && t.indexOf('JCB') < 0) continue;
                      const radio = lab.querySelector('input[type=radio]');
                      if (radio) { radio.click(); return true; }
                      lab.click();
                      return true;
                    }
                    const spans = Array.from(form.querySelectorAll('span'));
                    for (const s of spans) {
                      if (s.getClientRects().length === 0) continue;
                      const t = s.innerText || '';
                      if ((t.indexOf('****') < 0 && t.indexOf('下4桁') < 0)
                          || t.indexOf(last4) < 0) continue;
                      const lab = s.closest('label');
                      if (!lab) continue;
                      const radio = lab.querySelector('input[type=radio]');
                      if (radio) { radio.click(); return true; }
                      lab.click();
                      return true;
                    }
                    return false;
                    """,
                    last4,
                )
            )
        except Exception as e:
            self.logger.warning("乐天市场：点选信用卡脚本失败: %s", e)
            return False

    def _dismiss_qty_confirm_if_present(self, driver) -> None:
        """改お届け先后偶发「数量の確認」，数量仍为 1 时点 OK。"""
        try:
            driver.execute_script(
                """
                const nodes = Array.from(document.querySelectorAll(
                  '[role="dialog"], .modal--2uMmF, .root--2R0qP'
                ));
                for (const r of nodes) {
                  if (r.getClientRects().length === 0) continue;
                  const t = r.innerText || '';
                  if (t.indexOf('数量の確認') < 0) continue;
                  const btns = Array.from(r.querySelectorAll(
                    '[role="button"], button, .footer-right-button--5Rlxk'
                  ));
                  for (const b of btns) {
                    const lab = (
                      (b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')
                    ).trim();
                    if (lab.indexOf('OK') >= 0 || lab.indexOf('はい') >= 0) {
                      b.click();
                      return true;
                    }
                  }
                }
                return false;
                """
            )
        except Exception:
            pass

    def _ensure_confirm_shipping_address(self, driver, spec) -> None:
        if spec is None:
            return
        if self._confirm_address_matches(driver, spec):
            self.logger.info("乐天市场：确认页お届け先已是 %s，无需改", spec.label)
            return
        self._click_confirm_section_change(
            driver, "confirm-shipping-address-card", "お届け先"
        )
        time.sleep(0.5)
        cards = self._wait_visible_css(
            driver,
            '[data-testid="pc-single-shipping-address-card-clickable-area"],'
            '[data-testid="multi-shipping-address-card-clickable-area"]',
            10.0,
        )
        if not cards:
            radios = self._wait_visible_css(
                driver, 'input[name="address-selected"]', 3.0
            )
            if not radios:
                raise RuntimeError("确认页お届け先弹窗未出现")
        if not self._select_shipping_address_in_modal(driver, spec.match_texts):
            raise RuntimeError(
                "お届け先弹窗未找到目标地址 %s（%s）"
                % (spec.label, " / ".join((spec.match_texts or [])[:2]))
            )
        time.sleep(0.35)
        if self._click_modal_apply_if_present(driver):
            self.logger.info("乐天市场：お届け先已点「変更する」→ %s", spec.label)
        else:
            self.logger.info(
                "乐天市场：お届け先已点选 %s（弹窗无「変更する」，等待页面更新）",
                spec.label,
            )
        self._dismiss_qty_confirm_if_present(driver)
        self._ensure_session_after_action(wait_seconds=1.5)
        deadline = time.time() + 12.0
        while time.time() < deadline:
            self._dismiss_qty_confirm_if_present(driver)
            if self._confirm_address_matches(driver, spec):
                self._close_active_checkout_modal(driver)
                return
            time.sleep(0.35)
        if self._confirm_address_matches(driver, spec):
            self._close_active_checkout_modal(driver)
            return
        self._close_active_checkout_modal(driver)
        text = self._confirm_section_text(driver, "confirm-shipping-address-card")
        raise RuntimeError(
            "改お届け先后确认页仍不是 %s，当前：%s" % (spec.label, text[:120])
        )

    def _ensure_confirm_payment_card(self, driver, last4: str) -> None:
        last4 = str(last4 or "").strip()
        if not last4:
            return
        if self._confirm_card_matches(driver, last4):
            self.logger.info("乐天市场：确认页信用卡已是 **** %s，无需改", last4)
            return
        self._click_confirm_section_change(
            driver, "confirm-payment-method-card", "支払い方法"
        )
        time.sleep(0.5)
        form = self._wait_visible_css(driver, "#shopPaymentSelectFormList", 8.0)
        if not form:
            # 部分弹窗没有该 id，有可见 **** 尾号即可
            form = self._wait_visible_css(
                driver,
                '#shopPaymentSelectFormList, [id="new-card-registration-form"]',
                3.0,
            )
        if not form and not self._select_payment_card_in_modal(driver, last4):
            raise RuntimeError("确认页支払い方法弹窗未出现")
        if not self._select_payment_card_in_modal(driver, last4):
            raise RuntimeError(
                "支払い方法弹窗未找到尾号 %s 的信用卡（请先在乐天账号绑定该卡）" % last4
            )
        time.sleep(0.35)
        if not self._click_modal_apply_if_present(driver):
            raise RuntimeError("支払い方法弹窗未找到「変更する」")
        self.logger.info("乐天市场：信用卡已点「変更する」→ **** %s", last4)
        self._ensure_session_after_action(wait_seconds=1.0)
        deadline = time.time() + 12.0
        while time.time() < deadline:
            if self._confirm_card_matches(driver, last4):
                return
            time.sleep(0.35)
        text = self._confirm_section_text(driver, "confirm-payment-method-card")
        raise RuntimeError(
            "改信用卡后确认页仍不是 **** %s，当前：%s" % (last4, text[:120])
        )

    def _apply_ichiba_seller_checkout(self, driver, order: Dict[str, Any]) -> None:
        """
        按 JSON 规则在确认页改お届け先 / クレジットカード。
        未命中特殊 URL 时改回本田地址 + 8828。
        """
        bundle = load_seller_rules(logger=self.logger)
        urls = [
            str(p.get("url") or "").strip()
            for p in (order.get("products") or [])
            if str(p.get("url") or "").strip()
        ]
        intent = bundle.resolve(urls)
        for w in intent.warnings or []:
            self.logger.warning("乐天市场：卖家规则 %s", w)
        if intent.skipped:
            self.logger.info("乐天市场：卖家规则%s", intent.describe())
            return
        self._checkout_credit_last4 = intent.card_last4 or self._credit_card_label()
        self.logger.info(
            "乐天市场：卖家规则 %s hit_urls=%s CreditCard=%s",
            intent.describe(),
            intent.matched_urls[:3],
            self._checkout_credit_last4,
        )
        layout = self._detect_ichiba_confirm_layout(driver)
        try:
            page_url = driver.current_url or ""
        except Exception:
            page_url = ""
        self.logger.info("乐天市场：确认页布局 layout=%s url=%s", layout, page_url)
        if layout == "cart":
            raise RuntimeError(
                "仍在购物车页，未进入注文確認，无法改地址/信用卡 URL=%s" % page_url
            )
        if layout != "spa":
            self._apply_seller_checkout_non_spa(driver, intent, layout)
            return
        if intent.change_address and intent.address:
            self._ensure_confirm_shipping_address(driver, intent.address)
        if intent.change_card and intent.card_last4:
            self._ensure_confirm_payment_card(driver, intent.card_last4)
        self._checkout_credit_last4 = intent.card_last4 or self._checkout_credit_last4

    def _legacy_visible_blob(self, driver, css_list: List[str]) -> str:
        parts: List[str] = []
        for css in css_list:
            el = self._first_displayed(driver, css)
            if el is None:
                continue
            try:
                t = (el.text or "").replace("\n", " ").strip()
            except Exception:
                t = ""
            if t:
                parts.append(t)
        return " ".join(parts)

    def _is_bic_shop_step_confirm(self, driver) -> bool:
        return bool(
            self._first_displayed(driver, "#sender_address")
            or self._first_displayed(driver, "#change_sender")
            or self._first_displayed(driver, "#select_credit_select")
        )

    def _non_spa_address_matches(self, driver, spec) -> bool:
        if spec is None:
            return False
        blob = self._legacy_visible_blob(
            driver,
            [
                "#sender_address",
                "#sender_name",
                "#confirm_address",
                "#confirm_address_sp",
                "#confirm_shipping_address",
                "#shipping_address",
            ],
        )
        if not blob:
            block = self._confirm_block_by_titles(driver, ("お届け先",))
            if block is not None:
                try:
                    blob = (block.text or "").replace("\n", " ")
                except Exception:
                    blob = ""
        if not blob:
            return False
        return any(t and t in blob for t in (spec.match_texts or []))

    def _shop_step_selected_card_text(self, driver) -> str:
        sel = self._first_displayed(driver, "#select_credit_select")
        if sel is None:
            return ""
        try:
            return (Select(sel).first_selected_option.text or "").strip()
        except Exception:
            try:
                return (sel.text or "").strip()
            except Exception:
                return ""

    def _non_spa_card_matches(self, driver, last4: str) -> bool:
        last4 = str(last4 or "").strip()
        if not last4:
            return False
        blob = self._shop_step_selected_card_text(driver)
        blob = (
            blob
            + " "
            + self._legacy_visible_blob(
                driver,
                [
                    "#confirm_payment",
                    "#confirm_payment_sp",
                    "#confirm_settlement",
                    "#payment_method",
                    "#confirm_pay_method",
                    ".c-payment__num",
                ],
            )
        )
        if not blob.strip():
            block = self._confirm_block_by_titles(
                driver, ("支払い方法", "お支払い方法", "お支払方法")
            )
            if block is not None:
                try:
                    blob = (block.text or "").replace("\n", " ")
                except Exception:
                    blob = ""
        if not blob.strip():
            return False
        got = extract_card_last4_from_text(blob)
        return got == last4 or last4 in blob

    def _select_shop_step_shipping_radio(self, driver, match_texts: List[str]) -> bool:
        needles = [t for t in (match_texts or []) if str(t).strip()]
        if not needles:
            return False
        try:
            return bool(
                driver.execute_script(
                    """
                    const needles = arguments[0];
                    function shown(el) {
                      if (!el || !el.getClientRects) return false;
                      return el.getClientRects().length > 0;
                    }
                    const radios = Array.from(
                      document.querySelectorAll('input[name="selectedContact"]')
                    );
                    const pool = radios.filter(shown);
                    const use = pool.length ? pool : radios;
                    for (const r of use) {
                      let node = r.closest(
                        '.c-senderInfo__box, .l-grid__colL-3, .l-grid__box'
                      ) || r.parentElement;
                      for (let i = 0; i < 8 && node; i++) {
                        const t = node.innerText || '';
                        if (needles.some(n => t.indexOf(n) >= 0)) {
                          const box = r.closest('.c-senderInfo__box')
                            || r.closest('.l-grid__box');
                          if (box) box.click();
                          r.checked = true;
                          r.click();
                          r.dispatchEvent(new Event('change', {bubbles: true}));
                          r.dispatchEvent(new Event('input', {bubbles: true}));
                          return true;
                        }
                        node = node.parentElement;
                      }
                    }
                    return false;
                    """,
                    needles,
                )
            )
        except Exception as e:
            self.logger.warning("乐天市场：Bic お届け先单选脚本失败: %s", e)
            return False

    def _submit_shop_step_shipping_form(self, driver) -> bool:
        try:
            return bool(
                driver.execute_script(
                    """
                    const checked = document.querySelector(
                      'input[name="selectedContact"]:checked'
                    );
                    const form = (checked && checked.form)
                      || document.getElementById('shippingFromSelect');
                    if (!form) return false;
                    if (checked) {
                      const hiddens = form.querySelectorAll(
                        'input[name="selectedContactId"]'
                      );
                      if (hiddens.length === 1) {
                        hiddens[0].value = checked.value;
                      }
                    }
                    if (typeof form.requestSubmit === 'function') {
                      form.requestSubmit();
                    } else {
                      form.submit();
                    }
                    return true;
                    """
                )
            )
        except Exception as e:
            self.logger.warning("乐天市场：提交 Bic お届け先表单失败: %s", e)
            return False

    def _close_shop_step_shipping_modal(self, driver) -> None:
        for css in (
            "#modal09-3 .js-modalClose",
            ".mfp-content .js-modalClose",
            ".mfp-close",
        ):
            btn = self._first_displayed(driver, css)
            if btn is None:
                continue
            try:
                driver.execute_script("arguments[0].click();", btn)
                time.sleep(0.3)
                return
            except Exception:
                continue

    def _wait_non_spa_address(self, driver, spec, timeout: float = 12.0) -> bool:
        deadline = time.time() + max(0.5, float(timeout))
        while time.time() < deadline:
            try:
                if self._non_spa_address_matches(driver, spec):
                    return True
            except Exception:
                pass
            time.sleep(0.35)
        try:
            return self._non_spa_address_matches(driver, spec)
        except Exception:
            return False

    def _wait_non_spa_card(self, driver, last4: str, timeout: float = 12.0) -> bool:
        deadline = time.time() + max(0.5, float(timeout))
        while time.time() < deadline:
            try:
                if self._non_spa_card_matches(driver, last4):
                    return True
            except Exception:
                pass
            time.sleep(0.35)
        try:
            return self._non_spa_card_matches(driver, last4)
        except Exception:
            return False

    def _ensure_shop_step_shipping_address(self, driver, spec) -> None:
        if spec is None:
            return
        if self._non_spa_address_matches(driver, spec):
            self.logger.info("乐天市场：Bic 确认页お届け先已是 %s，无需改", spec.label)
            return
        btn = self._first_displayed(driver, "#change_sender")
        if btn is None:
            raise RuntimeError("Bic 确认页未找到お届け先「変更」#change_sender")
        self._random_pre_click_wait("Bicお届け先変更")
        driver.execute_script("arguments[0].click();", btn)
        radios = self._wait_visible_css(
            driver, 'input[name="selectedContact"]', 10.0
        )
        if not radios:
            raise RuntimeError("Bic お届け先弹窗未出现（#modal09-3 selectedContact）")
        if not self._select_shop_step_shipping_radio(driver, spec.match_texts):
            raise RuntimeError(
                "Bic お届け先弹窗未找到目标地址 %s（%s）"
                % (spec.label, " / ".join((spec.match_texts or [])[:2]))
            )
        time.sleep(0.8)
        if self._wait_non_spa_address(driver, spec, 4.0):
            self._close_shop_step_shipping_modal(driver)
            self.logger.info("乐天市场：Bic お届け先已改为 %s", spec.label)
            return
        if self._first_displayed(driver, 'input[name="selectedContact"]'):
            self._submit_shop_step_shipping_form(driver)
        self._ensure_session_after_action(wait_seconds=1.5)
        if self._wait_non_spa_address(driver, spec, 12.0):
            self._close_shop_step_shipping_modal(driver)
            self.logger.info("乐天市场：Bic お届け先已提交为 %s", spec.label)
            return
        blob = self._legacy_visible_blob(driver, ["#sender_address"])
        raise RuntimeError(
            "Bic 改お届け先后确认页仍不是 %s，当前：%s" % (spec.label, blob[:120])
        )

    def _select_shop_step_card_dropdown(self, driver, last4: str) -> bool:
        last4 = str(last4 or "").strip()
        sel = self._first_displayed(driver, "#select_credit_select")
        if sel is None or not last4:
            return False
        try:
            options = list(Select(sel).options)
        except Exception:
            options = []
        target = None
        for opt in options:
            try:
                text = (opt.text or "").strip()
                val = (opt.get_attribute("value") or "").strip()
            except Exception:
                continue
            blob = text + " " + val
            if last4 in blob or extract_card_last4_from_text(blob) == last4:
                target = opt
                break
        if target is None:
            return False
        try:
            Select(sel).select_by_value(target.get_attribute("value"))
        except Exception:
            try:
                driver.execute_script(
                    """
                    const sel = arguments[0];
                    const val = arguments[1];
                    sel.value = val;
                    sel.dispatchEvent(new Event('change', {bubbles: true}));
                    """,
                    sel,
                    target.get_attribute("value"),
                )
            except Exception as e:
                self.logger.warning("乐天市场：Bic 信用卡下拉选择失败: %s", e)
                return False
        try:
            driver.execute_script(
                """
                const sel = arguments[0];
                sel.dispatchEvent(new Event('change', {bubbles: true}));
                """,
                sel,
            )
        except Exception:
            pass
        return True

    def _select_shop_step_change_page_card(self, driver, last4: str) -> bool:
        last4 = str(last4 or "").strip()
        if not last4:
            return False
        try:
            return bool(
                driver.execute_script(
                    """
                    const last4 = arguments[0];
                    const pay = document.querySelector(
                      'input[name="selectPayment"][value="1"]'
                    );
                    if (pay && !pay.checked) pay.click();
                    const radios = Array.from(
                      document.querySelectorAll('input[name="setCard"]')
                    );
                    for (const r of radios) {
                      if ((r.value || '') === '9999') continue;
                      const wrap = r.closest('li, .c-formv2__listItem, label')
                        || r.parentElement;
                      const t = (wrap && wrap.innerText) || '';
                      if (t.indexOf(last4) < 0) continue;
                      if (t.indexOf('追加') >= 0) continue;
                      r.click();
                      return true;
                    }
                    return false;
                    """,
                    last4,
                )
            )
        except Exception as e:
            self.logger.warning("乐天市场：Bic 支払い变更页选卡失败: %s", e)
            return False

    def _ensure_shop_step_payment_card(self, driver, last4: str, restore: bool) -> None:
        last4 = str(last4 or "").strip()
        if not last4:
            return
        if self._non_spa_card_matches(driver, last4):
            self.logger.info("乐天市场：Bic 确认页信用卡已是 **** %s，无需改", last4)
            return
        if self._select_shop_step_card_dropdown(driver, last4):
            self._ensure_session_after_action(wait_seconds=1.5)
            if self._wait_non_spa_card(driver, last4, 8.0):
                self.logger.info("乐天市场：Bic 已用下拉切换信用卡 **** %s", last4)
                return
            try:
                driver.execute_script(
                    """
                    const form = document.getElementById('select_credit');
                    if (!form) return false;
                    if (typeof form.requestSubmit === 'function') form.requestSubmit();
                    else form.submit();
                    return true;
                    """
                )
            except Exception:
                pass
            self._ensure_session_after_action(wait_seconds=1.5)
            if self._wait_non_spa_card(driver, last4, 10.0):
                self.logger.info("乐天市场：Bic 已提交信用卡下拉 **** %s", last4)
                return
        page_btn = self._first_displayed(driver, "#show_payment_way_page")
        if page_btn is None:
            msg = (
                "Bic 确认页信用卡下拉里没有尾号 %s，且没有「变更支払い」按钮。"
                "请先在乐天账号绑定该卡。" % last4
            )
            if restore:
                self.logger.warning("乐天市场：%s（普通单继续）", msg)
                return
            raise RuntimeError(msg)
        self.logger.info(
            "乐天市场：Bic 下拉无 **** %s，进入支払い变更页", last4
        )
        self._random_pre_click_wait("Bic支払い方法変更")
        driver.execute_script("arguments[0].click();", page_btn)
        cards = self._wait_visible_css(driver, 'input[name="setCard"]', 12.0)
        if not cards:
            nxt = self._wait_visible_css(driver, "#confirmBtn", 4.0)
            if not nxt:
                raise RuntimeError("Bic 支払い变更页未出现")
        if not self._select_shop_step_change_page_card(driver, last4):
            msg = "Bic 支払い变更页未找到尾号 %s 的信用卡（请先绑定，勿点カードを追加）" % last4
            if restore:
                back = self._first_displayed(driver, "#confirmBtn")
                if back is not None:
                    driver.execute_script("arguments[0].click();", back)
                    self._ensure_session_after_action(wait_seconds=1.5)
                self.logger.warning("乐天市场：%s（普通单返回确认页继续）", msg)
                return
            raise RuntimeError(msg)
        nxt = self._first_displayed(driver, "#confirmBtn")
        if nxt is None:
            raise RuntimeError("Bic 支払い变更页未找到「次へ」#confirmBtn")
        driver.execute_script("arguments[0].click();", nxt)
        self._ensure_session_after_action(wait_seconds=1.5)
        deadline = time.time() + 15.0
        while time.time() < deadline:
            if self._is_bic_shop_step_confirm(driver) and self._non_spa_card_matches(
                driver, last4
            ):
                self.logger.info("乐天市场：Bic 变更页已切信用卡 **** %s", last4)
                return
            time.sleep(0.4)
        if self._non_spa_card_matches(driver, last4):
            return
        blob = self._shop_step_selected_card_text(driver)
        raise RuntimeError(
            "Bic 改信用卡后确认页仍不是 **** %s，当前：%s" % (last4, blob[:80])
        )

    def _apply_seller_checkout_non_spa(
        self, driver, intent, layout: str
    ) -> None:
        """Bic /step/confirm：弹窗改地址，确认页下拉换卡。"""
        if self._is_bic_shop_step_confirm(driver):
            if intent.change_address and intent.address:
                self._ensure_shop_step_shipping_address(driver, intent.address)
            if intent.change_card and intent.card_last4:
                self._ensure_shop_step_payment_card(
                    driver, intent.card_last4, bool(intent.restore)
                )
            return
        addr_ok = True
        card_ok = True
        if intent.change_address and intent.address:
            addr_ok = self._non_spa_address_matches(driver, intent.address)
        if intent.change_card and intent.card_last4:
            card_ok = self._non_spa_card_matches(driver, intent.card_last4)
        if addr_ok and card_ok:
            self.logger.info(
                "乐天市场：%s 确认页已是目标地址/卡，无需改 UI", layout
            )
            return
        missing: List[str] = []
        if intent.change_address and not addr_ok:
            missing.append("お届け先")
        if intent.change_card and not card_ok:
            missing.append("信用卡")
        try:
            page_url = driver.current_url or ""
        except Exception:
            page_url = ""
        msg = (
            "确认页布局=%s，当前无法按规则改%s。"
            "请打开该页点「変更」后把 HTML/截图发来补选择器。URL=%s"
            % (layout, "+".join(missing) or "地址/卡", page_url)
        )
        if intent.restore:
            self.logger.warning("乐天市场：%s（普通单先继续下单，避免卡住）", msg)
            return
        raise RuntimeError(msg)

    @staticmethod
    def _is_window_dead_error(err: Exception) -> bool:
        msg = str(err or "").lower()
        return any(
            tok in msg
            for tok in (
                "no such window",
                "web view not found",
                "target window already closed",
                "invalid session id",
                "chrome not reachable",
            )
        )

    def _find_cart_delete_buttons(self, driver) -> List[Any]:
        found: List[Any] = []
        seen = set()
        css_list = [
            (self.ri_cfg.get("delete_item_button_css") or 'button[aria-label="削除する"]').strip(),
            'a[id^="delete"]',
        ]
        for css in css_list:
            if not css:
                continue
            try:
                els = self._find_elements_now(driver, By.CSS_SELECTOR, css)
            except Exception:
                els = []
            for el in els:
                key = id(el)
                if key in seen:
                    continue
                seen.add(key)
                found.append(el)
        try:
            extra = self._find_elements_now(
                driver,
                By.XPATH,
                "//button[@aria-label='削除する'] | //a[starts-with(@id,'delete')]",
            )
        except Exception:
            extra = []
        for el in extra:
            key = id(el)
            if key in seen:
                continue
            seen.add(key)
            found.append(el)
        visible: List[Any] = []
        for el in found:
            try:
                if el.is_displayed():
                    visible.append(el)
            except Exception:
                continue
        return visible

    def _clear_cart(
        self, driver, products: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        """逐条删除；标准 cart.step 与独立店 /step/ 购物车都清。"""
        urls = self._cart_urls_to_clear(driver, products)
        if not urls:
            urls = [self._default_cart_url()]
        for url in urls:
            self.logger.info("乐天市场：清空购物车 url=%s", url)
            driver = self._clear_cart_at_url(driver, url)

    def _clear_cart_at_url(self, driver, cart_url: str):
        """逐条删除；每次等待原按钮失效并刷新，禁止连续点击同一个旧按钮。"""
        try:
            self._navigate(driver, cart_url)
        except Exception as e:
            if self._is_window_dead_error(e):
                self.logger.warning(
                    "乐天市场：打开购物车时窗口失效，尝试恢复浏览器后重试: %s", e
                )
                driver = self.browser_manager.ensure_alive(restart_if_dead=True)
                self._navigate(driver, cart_url)
            else:
                raise

        time.sleep(float(self.ri_cfg.get("wait_after_cart_load_seconds", 2)))
        self._dismiss_interruptions(driver)
        max_rounds = int(self.ri_cfg.get("clear_cart_max_delete_rounds", 30))
        no_button_checks = 0
        for rnd in range(max_rounds):
            try:
                visible = self._find_cart_delete_buttons(driver)
            except Exception as e:
                if self._is_window_dead_error(e):
                    self.logger.warning(
                        "乐天市场：清车过程窗口失效，恢复后重开购物车: %s", e
                    )
                    driver = self.browser_manager.ensure_alive(restart_if_dead=True)
                    self._navigate(driver, cart_url)
                    time.sleep(
                        float(self.ri_cfg.get("wait_after_cart_load_seconds", 2))
                    )
                    self._dismiss_interruptions(driver)
                    no_button_checks = 0
                    continue
                visible = []
            if not visible:
                if self._cart_is_explicitly_empty(driver):
                    self.logger.info("乐天市场：已确认购物车为空 url=%s", cart_url)
                    return driver
                no_button_checks += 1
                if no_button_checks >= 3:
                    raise RuntimeError(
                        "购物车未找到删除按钮，也未检测到明确空购物车文案；"
                        "可能页面未完成加载、登录失效或页面结构变化"
                    )
                self.logger.info(
                    "乐天市场：暂未找到商品/空购物车标志，刷新后复查 %s/3",
                    no_button_checks,
                )
                try:
                    self._refresh_allow_timeout(driver)
                except Exception as e:
                    if self._is_window_dead_error(e):
                        self.logger.warning(
                            "乐天市场：刷新购物车时窗口失效，恢复后重开: %s", e
                        )
                        driver = self.browser_manager.ensure_alive(
                            restart_if_dead=True
                        )
                        self._navigate(driver, cart_url)
                        time.sleep(
                            float(self.ri_cfg.get("wait_after_cart_load_seconds", 2))
                        )
                        self._dismiss_interruptions(driver)
                        no_button_checks = 0
                        continue
                    raise
                time.sleep(float(self.ri_cfg.get("wait_after_cart_refresh_seconds", 2)))
                self._dismiss_interruptions(driver, timeout=1.0)
                continue

            no_button_checks = 0
            btn = visible[0]
            before_count = len(visible)
            self.logger.info(
                "乐天市场：删除购物车商品（第 %s 轮，当前 %s 个删除按钮）",
                rnd + 1,
                before_count,
            )
            try:
                driver.execute_script("arguments[0].click();", btn)
            except Exception as e:
                raise RuntimeError("点击削除失败: %s" % e) from e
            try:
                WebDriverWait(
                    driver,
                    float(self.ri_cfg.get("delete_item_complete_wait_seconds", 15)),
                    poll_frequency=0.4,
                ).until(EC.staleness_of(btn))
            except Exception:
                self.logger.warning("乐天市场：删除后商品行未及时失效，将刷新页面确认")

            self._refresh_allow_timeout(driver)
            time.sleep(float(self.ri_cfg.get("wait_after_cart_refresh_seconds", 2)))
            self._dismiss_interruptions(driver, timeout=1.0)
        raise RuntimeError("清空购物车超过最大删除轮次 %s" % max_rounds)

    @staticmethod
    def _read_control_quantity(el) -> int:
        """读取数量控件当前值；失败返回 0。"""
        try:
            raw = (el.get_attribute("value") or "").strip()
            m = re.match(r"(\d+)", raw or "")
            return int(m.group(1)) if m else 0
        except Exception:
            return 0

    def _dispatch_react_select_value(self, driver, el, apply_qty: int) -> bool:
        """
        给 React 受控 <select> 写入 value 并触发 input/change。
        购物车改数必须让 Redux/接口收到事件，仅改 DOM selected 会刷新后还原。
        """
        try:
            result = driver.execute_script(
                """
                const el = arguments[0];
                const want = String(arguments[1]);
                if (!el || !el.options) return false;
                let chosen = null;
                for (let i = 0; i < el.options.length; i++) {
                    const raw = String(
                        el.options[i].value || el.options[i].text || ''
                    ).trim();
                    const n = parseInt(raw.replace(/\\+$/, ''), 10);
                    if (n === Number(want) || raw === want) {
                        chosen = el.options[i];
                        break;
                    }
                }
                if (!chosen) return false;
                const proto = window.HTMLSelectElement
                    ? window.HTMLSelectElement.prototype : null;
                const desc = proto
                    ? Object.getOwnPropertyDescriptor(proto, 'value') : null;
                try { el.focus(); } catch (e) {}
                try {
                    const tracker = el._valueTracker;
                    if (tracker && typeof tracker.setValue === 'function') {
                        tracker.setValue('');
                    }
                } catch (e) {}
                const val = chosen.value;
                if (desc && desc.set) { desc.set.call(el, val); }
                else { el.value = val; }
                for (let i = 0; i < el.options.length; i++) {
                    el.options[i].selected = (el.options[i] === chosen);
                }
                try { el.selectedIndex = chosen.index; } catch (e) {}
                const opts = { bubbles: true, cancelable: true };
                try {
                    el.dispatchEvent(new Event('input', opts));
                } catch (e) {}
                try {
                    if (typeof InputEvent !== 'undefined') {
                        el.dispatchEvent(new InputEvent('input', Object.assign(
                            { data: String(val), inputType: 'insertReplacementText' },
                            opts
                        )));
                    }
                } catch (e) {}
                try { el.dispatchEvent(new Event('change', opts)); } catch (e) {}
                try {
                    chosen.dispatchEvent(new MouseEvent('click', { bubbles: true }));
                } catch (e) {}
                return true;
                """,
                el,
                str(apply_qty),
            )
            return bool(result)
        except Exception:
            return False

    def _poll_control_quantity(self, el, qty: int, timeout: float = 2.5) -> int:
        deadline = time.time() + max(0.4, float(timeout))
        last = 0
        while time.time() < deadline:
            last = self._read_control_quantity(el)
            if last == qty:
                return last
            time.sleep(0.2)
        return last

    def _apply_quantity_to_control(
        self, driver, el, quantity: int, *, allow_partial: bool = True
    ) -> bool:
        """
        设置数量控件。tel/input 必须用 React native value setter，
        直接赋值会出现「页面显示已改、购物车仍为 1」的假成功。
        select 若最大选项 < 目标值，则设为可选最大值（剩余由逐件补加兜底）。
        allow_partial：详情页可为 True；购物车改数必须 False（避免读回 1 却报设为 4）。
        """
        qty = max(1, min(100, int(quantity or 1)))
        tag = (el.tag_name or "").lower()
        try:
            if tag == "select":
                select = Select(el)
                numeric_values: List[int] = []
                for option in select.options:
                    raw = (option.get_attribute("value") or option.text or "").strip()
                    if re.fullmatch(r"\d+\+?", raw):
                        numeric_values.append(int(raw.rstrip("+")))
                if not numeric_values:
                    return False
                apply_qty = qty
                if qty not in numeric_values:
                    capped = max(
                        (v for v in numeric_values if v <= qty), default=0
                    )
                    if capped < 1:
                        return False
                    if capped < qty:
                        self.logger.info(
                            "乐天市场：数量 select 最大可选 %s，目标 %s，先设为 %s",
                            max(numeric_values),
                            qty,
                            capped,
                        )
                    apply_qty = capped
                dispatched = self._dispatch_react_select_value(driver, el, apply_qty)
                actual = self._poll_control_quantity(el, apply_qty, 2.2)
                if actual != apply_qty:
                    matched = False
                    try:
                        select.select_by_value(str(apply_qty))
                        matched = True
                    except Exception:
                        for option in select.options:
                            raw = (
                                option.get_attribute("value") or option.text or ""
                            ).strip()
                            if (
                                re.fullmatch(r"\d+\+?", raw)
                                and int(raw.rstrip("+")) == apply_qty
                            ):
                                try:
                                    select.select_by_visible_text(
                                        (option.text or "").strip() or str(apply_qty)
                                    )
                                    matched = True
                                except Exception:
                                    try:
                                        select.select_by_value(
                                            option.get_attribute("value")
                                        )
                                        matched = True
                                    except Exception:
                                        matched = False
                                break
                    if matched:
                        dispatched = True
                        try:
                            driver.execute_script(
                                "arguments[0].dispatchEvent("
                                "new Event('input', {bubbles:true}));"
                                "arguments[0].dispatchEvent("
                                "new Event('change', {bubbles:true}));",
                                el,
                            )
                        except Exception:
                            pass
                        self._close_open_native_select(driver)
                        actual = self._poll_control_quantity(el, apply_qty, 1.6)
                    elif not dispatched:
                        self._close_open_native_select(driver)
                        return False
                if actual == qty:
                    return True
                if allow_partial and actual < qty:
                    return True
                # 购物车：控件读回可能被 React 瞬时还原，change 已派发则交给上层刷新核验
                if dispatched and not allow_partial:
                    self.logger.info(
                        "乐天市场：数量 select 已派发 change 目标=%s 读回=%s，交由购物车刷新核验",
                        qty,
                        actual,
                    )
                    return True
                return False
            else:
                # React 受控组件：必须走 HTMLInputElement.prototype.value setter + InputEvent
                ok = driver.execute_script(
                    """
                    const el = arguments[0];
                    const next = String(arguments[1]);
                    const proto = window.HTMLInputElement
                        ? window.HTMLInputElement.prototype
                        : null;
                    const desc = proto
                        ? Object.getOwnPropertyDescriptor(proto, 'value')
                        : null;
                    el.focus();
                    if (desc && desc.set) {
                        desc.set.call(el, next);
                    } else {
                        el.value = next;
                    }
                    el.dispatchEvent(new InputEvent('input', {
                        bubbles: true,
                        cancelable: true,
                        data: next,
                        inputType: 'insertText'
                    }));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                    el.blur();
                    return String(el.value || '') === next;
                    """,
                    el,
                    str(qty),
                )
                if not ok:
                    return False
            time.sleep(0.35)
            actual = self._read_control_quantity(el)
            if actual <= 0:
                return False
            if actual == qty:
                return True
            # 详情页：允许被上限截断后由逐件补加凑齐；购物车改数必须精确命中
            if allow_partial and tag == "select" and actual < qty:
                return True
            return False
        except Exception:
            return False

    def _try_set_quantity_via_stepper(self, driver, root, quantity: int) -> bool:
        """步进器兜底：仅在 select / React input 均失败时使用。"""
        qty = max(1, min(100, int(quantity or 1)))
        if qty <= 1:
            return True
        try:
            qty_roots = []
            for css in (
                'div[irc="Quantity"]',
                "div.stepper--3h7VX",
            ):
                qty_roots.extend(
                    self._find_elements_in(driver, root, By.CSS_SELECTOR, css)
                )
            for qty_root in qty_roots:
                try:
                    if not qty_root.is_displayed():
                        continue
                except Exception:
                    continue
                inputs = self._find_elements_in(
                    driver,
                    qty_root,
                    By.CSS_SELECTOR,
                    'input[type="tel"], input[type="number"]',
                )
                if not inputs:
                    continue
                control = inputs[0]
                current = self._read_control_quantity(control) or 1
                if current == qty:
                    return True
                plus = None
                minus = None
                for a in self._find_elements_in(
                    driver, qty_root, By.CSS_SELECTOR, "a[class*='incrementor']"
                ):
                    cls = (a.get_attribute("class") or "").lower()
                    if "plus" in cls:
                        plus = a
                    elif "minus" in cls:
                        minus = a
                if current < qty and plus is not None:
                    for _ in range(qty - current):
                        try:
                            if "disabled" in ((plus.get_attribute("class") or "").lower()):
                                break
                            driver.execute_script("arguments[0].click();", plus)
                            time.sleep(0.08)
                        except Exception:
                            break
                elif current > qty and minus is not None:
                    for _ in range(current - qty):
                        try:
                            if "disabled" in ((minus.get_attribute("class") or "").lower()):
                                break
                            driver.execute_script("arguments[0].click();", minus)
                            time.sleep(0.08)
                        except Exception:
                            break
                time.sleep(0.25)
                if self._read_control_quantity(control) == qty:
                    return True
            return False
        except Exception:
            return False

    def _quantity_control_candidates(
        self, driver, root, scope: str
    ) -> List[Any]:
        """按页面区域收集数量控件；select 优先于 tel input（已验证有效路径）。"""
        cfg_key = {
            "pdp": "quantity_input_css",
            "dialog": "quantity_dialog_css",
            "cart": "quantity_cart_css",
        }.get(scope, "quantity_input_css")
        defaults = {
            "pdp": (
                'div[irc="Quantity"] select,'
                'div[irc="Quantity"] input[type="tel"],'
                'div.quantity--qnq4Z select,'
                'div.quantity--qnq4Z input[type="tel"],'
                'div.stepper--3h7VX select,'
                'div.stepper--3h7VX input[type="tel"],'
                "#mainItemUnitPullDown,"
                "#floatingItemUnitPullDown,"
                'select[name="unit__pc"],'
                'select[name="unit__sp"]'
            ),
            "dialog": (
                'div[role="dialog"] div[irc="Quantity"] select,'
                'div[role="dialog"] div[irc="Quantity"] input[type="tel"],'
                'div[role="dialog"] div.quantity--qnq4Z select,'
                '[aria-modal="true"] div[irc="Quantity"] select,'
                '[aria-modal="true"] div[irc="Quantity"] input[type="tel"]'
            ),
            "cart": (
                'select.select--3Nrso, select[class*="select--"], '
                "select.c-formv2__selectItem, select[id*='item_unit'], "
                "select[name*='itemKeyUnit'], input[type='tel']"
            ),
        }
        default = defaults.get(scope) or defaults["pdp"]
        css_list = str(self.ri_cfg.get(cfg_key) or default).split(",")
        seen = set()
        controls: List[Any] = []
        for css in css_list:
            css = css.strip()
            if not css or css in seen:
                continue
            seen.add(css)
            for el in self._find_elements_in(driver, root, By.CSS_SELECTOR, css):
                if el in controls:
                    continue
                try:
                    if not el.is_displayed():
                        continue
                except Exception:
                    pass
                controls.append(el)
        return controls

    def _try_set_quantity_with_controls(
        self,
        driver,
        root,
        quantity: int,
        *,
        scope: str,
        label: str = "",
    ) -> bool:
        """主路径：select → React native input；步进器仅最后兜底。

        scope: 控件区域键（pdp / dialog / cart），不可用中文展示文案。
        label: 仅用于日志。
        """
        qty = max(1, min(100, int(quantity or 1)))
        if qty <= 1:
            return True
        log_label = (label or scope or "数量").strip()
        candidates = self._quantity_control_candidates(driver, root, scope)
        selects = [
            el for el in candidates if (el.tag_name or "").lower() == "select"
        ]
        inputs = [
            el
            for el in candidates
            if (el.tag_name or "").lower() != "select"
        ]
        for el in selects:
            if self._apply_quantity_to_control(driver, el, qty):
                actual = self._read_control_quantity(el)
                self.logger.info(
                    "乐天市场：%s数量已设为 %s（select，读回=%s）",
                    log_label,
                    qty,
                    actual,
                )
                return True
        for el in inputs:
            if self._apply_quantity_to_control(driver, el, qty):
                actual = self._read_control_quantity(el)
                self.logger.info(
                    "乐天市场：%s数量已设为 %s（React input，读回=%s）",
                    log_label,
                    qty,
                    actual,
                )
                return True
        if self._try_set_quantity_via_stepper(driver, root, qty):
            self.logger.info(
                "乐天市场：%s数量已通过步进器兜底设为 %s", log_label, qty
            )
            return True
        return False

    def _try_set_quantity_on_pdp(self, driver, quantity: int) -> bool:
        qty = max(1, min(100, int(quantity or 1)))
        if qty <= 1:
            return True
        if self._try_set_quantity_with_controls(
            driver, driver, qty, scope="pdp", label="详情页"
        ):
            return True
        self.logger.info(
            "乐天市场：详情页未找到数量控件，qty=%s（将依赖购物车/逐件补加）", qty
        )
        return False

    def _try_set_quantity_in_dialog(self, driver, quantity: int) -> bool:
        qty = max(1, min(100, int(quantity or 1)))
        if qty <= 1:
            return False
        for container_sel in ('div[role="dialog"]', '[aria-modal="true"]'):
            containers = self._find_elements_now(driver, By.CSS_SELECTOR, container_sel)
            for container in containers:
                try:
                    if not container.is_displayed():
                        continue
                except Exception:
                    continue
                if self._try_set_quantity_with_controls(
                    driver,
                    container,
                    qty,
                    scope="dialog",
                    label="加购弹窗",
                ):
                    return True
        return False

    def _find_cart_row_for_key(self, driver, product_key: str):
        path = product_key.split("?")[0].strip().lower()
        item_id = self._cart_key_item_id(product_key)
        search_tokens = []
        if path:
            search_tokens.append(path)
        if item_id and item_id not in search_tokens:
            search_tokens.append(item_id)
        for token in search_tokens:
            if not token:
                continue
            anchors = self._find_elements_now(
                driver,
                By.XPATH,
                "//a[contains(translate(@href, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', "
                "'abcdefghijklmnopqrstuvwxyz'), %r)]" % token,
            )
            for anchor in anchors:
                try:
                    rows = self._find_elements_in(
                        driver,
                        anchor,
                        By.XPATH,
                        "./ancestor::*[contains(@class,'p-cartv2__orderItem') "
                        "or .//button[@aria-label='削除する'] "
                        "or .//a[starts-with(@id,'delete')]][1]",
                    )
                    if rows:
                        return rows[0]
                except Exception:
                    continue
        return None

    def _close_open_native_select(self, driver) -> None:
        """关掉未选完的原生下拉，避免购物车页停在数量列表展开。"""
        try:
            driver.execute_script(
                "if (document.activeElement) document.activeElement.blur();"
            )
        except Exception:
            pass
        try:
            from selenium.webdriver.common.keys import Keys

            driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        except Exception:
            pass

    def _wait_cart_update_settled(self, driver, timeout: float = 12.0) -> None:
        """购物车改数量后会暂时禁用「購入手続き」，等其恢复再核验。"""
        deadline = time.time() + max(1.0, float(timeout))
        saw_busy = False
        while time.time() < deadline:
            try:
                btns = self._iter_visible_cart_checkout_buttons(driver)
                if not btns:
                    time.sleep(0.25)
                    continue
                btn = btns[0]
                disabled = bool(btn.get_attribute("disabled"))
                aria_dis = (btn.get_attribute("aria-disabled") or "").lower()
                busy = disabled or aria_dis in ("true", "1")
                if busy:
                    saw_busy = True
                    time.sleep(0.3)
                    continue
                # 见到过禁用再恢复，或一直可用都可结束
                if saw_busy or time.time() + 0.5 >= deadline:
                    return
                time.sleep(0.25)
            except Exception:
                time.sleep(0.25)
        # 超时不抛错，交由后续数量核验判定

    def _find_cart_quantity_select(self, driver, row):
        """
        购物车数量控件（实测稳定结构）：
          <div class="container--IfXHk">
            <div class="prefix-text--...">数量：</div>
            <select class="select--3Nrso ..."><option value="1">1</option>...</select>
          </div>
        需与同页都道府县 select（同 class）区分。
        """
        qty_select_css = (
            "select.select--3Nrso, select[class*='select--'], "
            "select.c-formv2__selectItem, select[id*='item_unit'], "
            "select[name*='itemKeyUnit']"
        )

        def _select_parent_text(sel) -> str:
            for xp in (
                "./ancestor::div[contains(@class,'c-formv2__select')][1]",
                "./ancestor::div[contains(@class,'container--')][1]",
                "./../..",
                "./..",
            ):
                try:
                    parent = sel.find_element(By.XPATH, xp)
                    text = (parent.text or "").strip()
                    if text:
                        return text
                except Exception:
                    continue
            return ""

        def _numeric_opts(sel) -> List[str]:
            values = []
            try:
                for option in Select(sel).options:
                    raw = (option.get_attribute("value") or option.text or "").strip()
                    values.append(raw)
            except Exception:
                return []
            return [v for v in values if re.fullmatch(r"\d+\+?", v)]

        # 1) 优先：同容器内带「数量」前缀的 select
        # 预约商品可能只有 option 1，不能要求至少 2 个数字选项
        for sel in self._find_elements_in(driver, row, By.CSS_SELECTOR, qty_select_css):
            try:
                if not sel.is_displayed():
                    continue
            except Exception:
                continue
            parent_text = _select_parent_text(sel)
            if "数量" not in parent_text:
                continue
            numeric_opts = _numeric_opts(sel)
            if numeric_opts and "1" in {v.rstrip("+") for v in numeric_opts}:
                return sel

        # 2) 兜底：沿用候选过滤（排除都道府县等）
        for el in self._quantity_control_candidates(driver, row, "cart"):
            if (el.tag_name or "").lower() != "select":
                continue
            parent_text = _select_parent_text(el)
            option_values = []
            for option in Select(el).options:
                raw = (option.get_attribute("value") or option.text or "").strip()
                option_values.append(raw)
            if not option_values or option_values[0] == "":
                continue
            numeric_opts = [v for v in option_values if re.fullmatch(r"\d+\+?", v)]
            if "数量" in parent_text and numeric_opts:
                return el
            if len(numeric_opts) < 2 or "1" not in {v.rstrip("+") for v in numeric_opts}:
                continue
            if len(numeric_opts) < len(option_values) * 0.9:
                continue
            return el
        return None

    def _cart_qty_select_info(self, driver, product_key: str) -> Dict[str, Any]:
        """购物车该行数量下拉的选项 / 上限。找不到控件则 found=False。"""
        info: Dict[str, Any] = {
            "found": False,
            "options": [],
            "max": None,
            "current": None,
        }
        try:
            self._ensure_cart_page(driver, quick=True)
            row = self._find_cart_row_for_key(driver, product_key)
            if row is None:
                return info
            el = self._find_cart_quantity_select(driver, row)
            if el is None:
                return info
            info["found"] = True
            opts: List[int] = []
            try:
                for option in Select(el).options:
                    raw = (option.get_attribute("value") or option.text or "").strip()
                    if re.fullmatch(r"\d+\+?", raw):
                        n = int(raw.rstrip("+"))
                        if n > 0 and n not in opts:
                            opts.append(n)
            except Exception:
                opts = []
            info["options"] = opts
            if opts:
                info["max"] = max(opts)
            info["current"] = self._read_control_quantity(el) or None
        except Exception:
            return info
        return info

    def _try_set_quantity_in_cart(self, driver, product_key: str, quantity: int) -> bool:
        qty = max(1, min(100, int(quantity or 1)))
        self._ensure_cart_page(driver, quick=True)
        self._dismiss_interruptions(driver, timeout=0.8)
        row = self._find_cart_row_for_key(driver, product_key)
        if row is None:
            self.logger.info("乐天市场：购物车未找到商品行 key=%s", product_key)
            return False
        el = self._find_cart_quantity_select(driver, row)
        if el is None:
            self.logger.info("乐天市场：购物车行无可用数量控件 key=%s", product_key)
            return False
        opt_vals: List[str] = []
        try:
            for option in Select(el).options:
                raw = (option.get_attribute("value") or option.text or "").strip()
                if raw:
                    opt_vals.append(raw)
        except Exception:
            opt_vals = []
        self.logger.info(
            "乐天市场：购物车数量控件 options=%s 目标=%s key=%s",
            opt_vals,
            qty,
            product_key,
        )
        applied = self._apply_quantity_to_control(
            driver, el, qty, allow_partial=False
        )
        if not applied:
            self.logger.warning(
                "乐天市场：购物车数量 select 写入失败，目标=%s 读回=%s key=%s",
                qty,
                self._read_control_quantity(el),
                product_key,
            )
            return False

        # 改数后页面会短暂禁用「購入手続き」，需等结算恢复
        self._wait_cart_update_settled(
            driver,
            timeout=float(self.ri_cfg.get("wait_after_cart_qty_change_seconds", 12)),
        )
        # __INITIAL_STATE__ 不会在客户端改数后即时更新；刷新后再读 state
        try:
            self._refresh_allow_timeout(driver)
            time.sleep(1.0)
            self._dismiss_interruptions(driver, timeout=0.8)
        except Exception:
            pass

        actual_cart = self._get_cart_quantity_for_key(driver, product_key)
        if actual_cart == qty:
            self.logger.info(
                "乐天市场：购物车数量已设为 %s（key=%s，已刷新核验）", qty, product_key
            )
            return True
        self.logger.warning(
            "乐天市场：购物车数量写入后核验失败，目标=%s 实际=%s key=%s",
            qty,
            actual_cart,
            product_key,
        )
        return False

    def _get_cart_quantity_for_key(self, driver, product_key: str) -> int:
        self._ensure_cart_page(driver, quick=True)
        actual = self._actual_cart_quantities(driver)
        if not actual:
            return 0
        return self._lookup_cart_quantity(actual, product_key)

    def _set_quantity_on_pdp(self, driver, quantity: int) -> None:
        """兼容旧调用：失败时不抛错，由后续购物车/逐件补加兜底。"""
        self._try_set_quantity_on_pdp(driver, quantity)

    @staticmethod
    def _button_label(el) -> str:
        try:
            return (
                (el.get_attribute("aria-label") or "")
                + " "
                + (el.text or "")
            ).strip()
        except Exception:
            return ""

    @staticmethod
    def _is_store_pickup_label(label: str) -> bool:
        text = label or ""
        return any(
            tok in text for tok in ("来店予約", "店舗に行く", "在庫のある店舗")
        )

    @staticmethod
    def _is_cart_add_label(label: str) -> bool:
        text = label or ""
        if RakutenIchibaOrderProcessor._is_store_pickup_label(text):
            return False
        return any(
            tok in text
            for tok in (
                "商品をかごに追加",
                "かごに追加",
                "カートに入れる",
                "カートに追加",
                "予約する",
            )
        )

    @staticmethod
    def _is_purchase_as_add_label(label: str) -> bool:
        """详情页「購入手続きへ」在部分店铺等价于加购（无单独かご按钮时）。"""
        text = label or ""
        if RakutenIchibaOrderProcessor._is_store_pickup_label(text):
            return False
        if "購入手続き" not in text:
            return False
        # 购物车页结算按钮通常只有「購入手続き」，详情加购等价按钮多为「購入手続きへ」
        return "へ" in text or "購入手続きへ" in text

    @staticmethod
    def _is_cart_checkout_label(label: str) -> bool:
        t = label or ""
        if "御見積" in t or "見積書" in t:
            return False
        if "手続きへ" in t:
            return False
        return "購入手続き" in t

    def _cart_checkout_css_selectors(self) -> List[str]:
        cfg = (
            self.ri_cfg.get("shop_checkout_button_css")
            or 'button[aria-label="購入手続き"]'
        ).strip()
        out: List[str] = []
        for sel in (
            cfg,
            'button[aria-label="購入手続き"]',
            "#go_next",
            "button[name='go_next']",
            "button[name='go_next_2']",
        ):
            s = (sel or "").strip()
            if s and s not in out:
                out.append(s)
        return out

    def _iter_visible_cart_checkout_buttons(self, driver) -> List[Any]:
        found: List[Any] = []
        seen = set()

        def _take(el) -> None:
            key = id(el)
            if key in seen:
                return
            try:
                if not el.is_displayed():
                    return
            except Exception:
                return
            cls = el.get_attribute("class") or ""
            if "estimate_confirm" in cls:
                return
            eid = (el.get_attribute("id") or "").strip()
            name = (el.get_attribute("name") or "").strip()
            label = self._button_label(el)
            if eid == "go_next" or name in ("go_next", "go_next_2"):
                seen.add(key)
                found.append(el)
                return
            if self._is_cart_checkout_label(label):
                seen.add(key)
                found.append(el)

        for css in self._cart_checkout_css_selectors():
            try:
                els = self._find_elements_now(driver, By.CSS_SELECTOR, css)
            except Exception:
                els = []
            for el in els:
                _take(el)
        try:
            extra = self._find_elements_now(
                driver,
                By.XPATH,
                "//button[@id='go_next' or @name='go_next' or @name='go_next_2' "
                "or @aria-label='購入手続き' "
                "or contains(normalize-space(.), 'ご購入手続き') "
                "or contains(normalize-space(.), '購入手続き')]",
            )
        except Exception:
            extra = []
        for el in extra:
            _take(el)
        return found

    def _is_usable_add_element(self, el, *, allow_hidden: bool = False) -> bool:
        try:
            eid = (el.get_attribute("id") or "").strip()
            cls = " %s " % (el.get_attribute("class") or "")
            if " goShop " in cls or "c-btn--goShop" in cls:
                return False
            label = self._button_label(el)
            if self._is_store_pickup_label(label):
                return False
            if el.get_attribute("disabled"):
                return False
            known_add = eid in (
                "addToCartMainPcButton",
                "addToCartFloatingPcButton",
            )
            displayed = False
            try:
                displayed = bool(el.is_displayed())
            except Exception:
                displayed = False
            if displayed:
                try:
                    return bool(el.is_enabled()) or known_add
                except Exception:
                    return True
            return bool(allow_hidden or known_add)
        except Exception:
            return False

    def _looks_like_shop_subdomain_pdp(self, driver) -> bool:
        """乐天ビック等独立店域名 / Nuxt 详情页（非 item.rakuten.co.jp 标准模板）。"""
        try:
            parsed = urlparse(driver.current_url or "")
            host = parsed.netloc.split(":")[0].lower()
            path = (parsed.path or "").lower()
            if "/step" in path:
                return False
            if host.endswith(".rakuten.co.jp"):
                shop = host[: -len(".rakuten.co.jp")]
                if shop and "." not in shop and shop not in _SHOP_SUBDOMAIN_SKIP:
                    if "/item/" in path:
                        return True
            return bool(
                self._find_elements_now(
                    driver,
                    By.CSS_SELECTOR,
                    "#addToCartMainPcButton, .p-productDetailv2__cartButton, "
                    ".p-productDetailv2",
                )
            )
        except Exception:
            return False

    def _wait_for_add_to_cart_button(self, driver, timeout: float = 8.0) -> None:
        if not self._looks_like_shop_subdomain_pdp(driver):
            return
        deadline = time.time() + max(1.0, float(timeout))
        while time.time() < deadline:
            if self._find_add_to_cart_button(
                driver, True
            ) or self._find_add_to_cart_button(driver, False):
                return
            time.sleep(0.3)
        self.logger.info("乐天市场：独立店详情页等待加购按钮超时")

    def _find_add_to_cart_button(self, driver, prefer_fixed: bool):
        """
        查找加购按钮。
        优先「かごに追加」；若无，则「購入手続きへ」等价于加购。
        标准店铺：button[aria-label=...] + irc 容器。
        楽天24 / 楽天ビック：文案或固定 id，无 irc。
        楽天ビック PC：#addToCartMainPcButton（商品をかごに追加）；
        浮动条是 div#addToCartFloatingPcButton，不是 button。
        """
        bic_fixed = [
            "#addToCartMainPcButton",
            ".p-productDetailv2__cartButton.u-pc .c-btn--cartAdd button",
            ".p-productDetailv2__cartButton .c-btn--cartAdd button",
            ".c-sideProductv2--sp .c-btn--cartAdd button",
        ]
        bic_float = [
            "#addToCartFloatingPcButton .c-btn__act.addCart",
            "#addToCartFloatingPcButton .addCart",
            "#addToCartFloatingPcButton",
        ]
        css_list: List[str] = []
        if prefer_fixed:
            css_list = [
                (self.ri_cfg.get("add_to_cart_fixed_css") or "").strip(),
                *bic_fixed,
                '#AddToCartPurchaseButtonFixed button[aria-label="かごに追加"]',
                '[irc="AddToCartPurchaseButtonFixed"] button[aria-label="かごに追加"]',
                '#AddToCartPurchaseButtonFixed button[aria-label="予約する"]',
                '[irc="AddToCartPurchaseButtonFixed"] button[aria-label="予約する"]',
                '#AddToCartPurchaseButtonFixed button[aria-label*="購入手続き"]',
                '[irc="AddToCartPurchaseButtonFixed"] button[aria-label*="購入手続き"]',
                '#AddToCartPurchaseButtonFixed button',
                '[irc="AddToCartPurchaseButtonFixed"] button',
            ]
        else:
            css_list = [
                (self.ri_cfg.get("add_to_cart_floating_css") or "").strip(),
                *bic_float,
                '[irc="AddToCartPurchaseButtonFloating"] button[aria-label="かごに追加"]',
                '#floatingCartContainer button[aria-label="かごに追加"]',
                '[irc="AddToCartPurchaseButtonFloating"] button[aria-label="予約する"]',
                '#floatingCartContainer button[aria-label="予約する"]',
                '[irc="AddToCartPurchaseButtonFloating"] button[aria-label*="購入手続き"]',
                '#floatingCartContainer button[aria-label*="購入手続き"]',
                '[irc="AddToCartPurchaseButtonFloating"] button',
                '#floatingCartContainer button',
                *bic_fixed,
            ]
        purchase_btn = None
        seen_css = set()
        for css in css_list:
            if not css or css in seen_css:
                continue
            seen_css.add(css)
            try:
                allow_hidden = any(
                    tok in css
                    for tok in (
                        "addToCartMainPcButton",
                        "addToCartFloatingPcButton",
                        "p-productDetailv2__cartButton",
                    )
                )
                for el in self._find_elements_now(driver, By.CSS_SELECTOR, css):
                    if not self._is_usable_add_element(el, allow_hidden=allow_hidden):
                        continue
                    eid = (el.get_attribute("id") or "").strip()
                    label = self._button_label(el)
                    if eid in (
                        "addToCartMainPcButton",
                        "addToCartFloatingPcButton",
                    ) or self._is_cart_add_label(label):
                        return el
                    if css.endswith('aria-label="かごに追加"]') or css.endswith(
                        'aria-label="予約する"]'
                    ):
                        return el
                    if self._is_purchase_as_add_label(label) and purchase_btn is None:
                        purchase_btn = el
            except Exception:
                continue

        xpaths_cart = [
            "//*[@id='addToCartMainPcButton']",
            "//*[@id='addToCartFloatingPcButton']",
            "//div[contains(@class,'c-btn--cartAdd') and not(contains(@class,'goShop'))]"
            "//button[contains(normalize-space(.), 'かごに追加')]",
            "//button[@aria-label='かごに追加']",
            "//button[@aria-label='予約する']",
            "//button[contains(normalize-space(.), '商品をかごに追加')]",
            "//button[contains(normalize-space(.), 'かごに追加')]",
            "//button[normalize-space(.)='予約する']",
            "//button[contains(normalize-space(.), 'カートに入れる')]",
            "//button[contains(normalize-space(.), 'カートに追加')]",
            "//a[contains(normalize-space(.), 'かごに追加')]",
        ]
        for xp in xpaths_cart:
            try:
                for el in self._find_elements_now(driver, By.XPATH, xp):
                    allow_hidden = "addToCart" in xp
                    if self._is_usable_add_element(
                        el, allow_hidden=allow_hidden
                    ) and (
                        self._is_cart_add_label(self._button_label(el))
                        or (el.get_attribute("id") or "")
                        in (
                            "addToCartMainPcButton",
                            "addToCartFloatingPcButton",
                        )
                    ):
                        return el
            except Exception:
                continue

        if purchase_btn is not None:
            return purchase_btn

        xpaths_buy = [
            "//*[@id='purchaseProcedureMainPcButton']",
            "//button[contains(@aria-label,'購入手続きへ')]",
            "//button[contains(normalize-space(.), 'ご購入手続きへ')]",
            "//button[contains(normalize-space(.), '購入手続きへ')]",
            "//a[contains(normalize-space(.), '購入手続きへ')]",
        ]
        for xp in xpaths_buy:
            try:
                for el in self._find_elements_now(driver, By.XPATH, xp):
                    if not self._is_usable_add_element(el):
                        continue
                    if self._is_on_cart_page(driver):
                        continue
                    if self._is_purchase_as_add_label(self._button_label(el)):
                        return el
            except Exception:
                continue
        return None

    def _confirm_sku_modal_if_needed(self, driver) -> None:
        """仅在真正 dialog/aria-modal 容器内确认；加购成功文案出现则立即返回。"""
        try:
            if self._is_on_cart_page(driver):
                return
        except Exception:
            pass
        wait_sec = float(self.ri_cfg.get("sku_modal_wait_seconds", 2))
        selectors = [
            'div[role="dialog"] button[aria-label="購入手続きへ"]',
            '[aria-modal="true"] button[aria-label="購入手続きへ"]',
        ]
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            try:
                if driver.execute_script(
                    "return (document.body && document.body.innerText || '')"
                    ".indexOf(arguments[0]) >= 0;",
                    _ADD_OK_TEXT,
                ):
                    return
            except Exception:
                pass
            for sel in selectors:
                try:
                    for el in self._find_elements_now(driver, By.CSS_SELECTOR, sel):
                        if not el.is_displayed():
                            continue
                        self._random_pre_click_wait("SKU弹窗購入手続きへ")
                        driver.execute_script("arguments[0].click();", el)
                        time.sleep(0.4)
                        return
                except Exception:
                    continue
            time.sleep(0.2)

    def _click_add_to_cart_once(self, driver, prefer_fixed: bool) -> None:
        btn = self._find_add_to_cart_button(driver, prefer_fixed=prefer_fixed)
        if btn is None:
            raise RuntimeError("未找到可点击的加购按钮（かごに追加 / 予約する / 購入手続きへ）")
        label = self._button_label(btn)
        eid = ""
        try:
            eid = (btn.get_attribute("id") or "").strip()
        except Exception:
            eid = ""
        if self._is_purchase_as_add_label(label):
            action = "購入手続きへ(加购)"
        elif "予約する" in label:
            action = "予約する(加购)"
        elif "商品をかごに追加" in label:
            action = "商品をかごに追加"
        else:
            action = "かごに追加"
        if eid:
            self.logger.info("乐天市场：点击 %s id=%s", action, eid)
        else:
            self.logger.info("乐天市场：点击 %s", action)
        self._random_pre_click_wait(action)
        try:
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'center', inline:'nearest'});",
                btn,
            )
        except Exception:
            pass
        try:
            driver.execute_script("arguments[0].click();", btn)
        except Exception:
            btn.click()

    @staticmethod
    def _product_cart_identifiers(product: Dict[str, Any]) -> Tuple[str, str]:
        direct_url = RakutenIchibaOrderProcessor._direct_product_url(
            str(product.get("url") or "")
        )
        try:
            parsed = urlparse(direct_url)
            path = RakutenIchibaOrderProcessor._normalize_ichiba_item_path(
                parsed.netloc, parsed.path
            )
        except Exception:
            path = ""
        name = str(product.get("name") or "").strip()
        return path, name

    @staticmethod
    def _normalize_ichiba_item_path(host: str, path: str) -> str:
        """
        独立店域名详情页与市场商品页对齐：
        biccamera.rakuten.co.jp/item/4902370554922
        → /biccamera/4902370554922
        （与 item.rakuten.co.jp/biccamera/4902370554922 同一核验键）
        """
        host = (host or "").split(":")[0].lower()
        path = (path or "").rstrip("/").lower()
        if not host.endswith(".rakuten.co.jp") or not path.startswith("/item/"):
            return path
        shop = host[: -len(".rakuten.co.jp")]
        if not shop or "." in shop or shop in _SHOP_SUBDOMAIN_SKIP:
            return path
        item_id = path[len("/item/") :].split("/")[0]
        if item_id:
            return "/%s/%s" % (shop, item_id)
        return path

    @staticmethod
    def _product_cart_key(url: str) -> str:
        """购物车核验键：商品路径 + variantId（规格不同必须分开统计）。"""
        direct_url = RakutenIchibaOrderProcessor._direct_product_url(url)
        try:
            parsed = urlparse(direct_url)
            path = RakutenIchibaOrderProcessor._normalize_ichiba_item_path(
                parsed.netloc, parsed.path
            )
            variant_id = (
                (parse_qs(parsed.query).get("variantId") or [""])[0].strip()
                or (parse_qs(parsed.query).get("variantid") or [""])[0].strip()
            )
            return "%s?variantId=%s" % (path, variant_id) if variant_id else path
        except Exception:
            return ""

    @staticmethod
    def _cart_key_item_id(key: str) -> str:
        """从核验键取商品 ID（路径最后一段），用于跳转子站后路径变化时的模糊匹配。"""
        base = (key or "").split("?")[0].rstrip("/").lower()
        if not base:
            return ""
        return base.rsplit("/", 1)[-1]

    @staticmethod
    def _cart_key_variant_id(key: str) -> str:
        raw = (key or "").lower()
        if "variantid=" not in raw:
            return ""
        try:
            # key 形如 /shop/item?variantId=xxx
            q = raw.split("?", 1)[1]
            return (parse_qs(q).get("variantid") or [""])[0].strip()
        except Exception:
            return ""

    def _lookup_cart_quantity(self, actual: Dict[str, int], product_key: str) -> int:
        """精确键优先；否则按商品 ID（+variantId）模糊匹配（楽天24 跳转等）。"""
        if not actual or not product_key:
            return 0
        if product_key in actual:
            return int(actual.get(product_key) or 0)
        item_id = self._cart_key_item_id(product_key)
        if not item_id:
            return 0
        want_variant = self._cart_key_variant_id(product_key)
        total = 0
        hit = False
        for key, qty in actual.items():
            if self._cart_key_item_id(key) != item_id:
                continue
            got_variant = self._cart_key_variant_id(key)
            if want_variant and got_variant and want_variant != got_variant:
                continue
            total += int(qty or 0)
            hit = True
        return total if hit else 0

    def _cart_quantity_maps_equal(
        self, expected: Dict[str, int], actual: Optional[Dict[str, int]]
    ) -> bool:
        """
        比较期望与购物车实际数量。
        接口 URL 常无 variantId，加购后购物车键却带 ?variantId=…（如选中 BLUE），
        此时精确字典不相等，但应按商品路径/ID 匹配（期望无 variant 时接受实际唯一/合计规格）。
        """
        if actual is None:
            return False
        if expected == actual:
            return True
        for key, qty in expected.items():
            if self._lookup_cart_quantity(actual, key) != int(qty or 0):
                return False
        # 总量一致，避免漏检购物车里多出来的其它 SKU
        if sum(int(v or 0) for v in expected.values()) != sum(
            int(v or 0) for v in actual.values()
        ):
            return False
        return True

    def _merge_duplicate_products(
        self, products: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        按商品路径+variantId 合并接口重复行，数量相加。
        例如 5 条 A×1 → 1 条 A×5，详情页一次设数量后加购，大幅降低操作次数与失败率。
        """
        merged: List[Dict[str, Any]] = []
        index_by_key: Dict[str, int] = {}
        for product in products:
            key = self._product_cart_key(str(product.get("url") or ""))
            if not key:
                # 无法识别时保留原样，避免误合并。
                merged.append(
                    {
                        **product,
                        "quantity": max(1, int(product.get("quantity") or 1)),
                        "_source_lines": [product],
                    }
                )
                continue
            try:
                qty = max(1, int(product.get("quantity") or 1))
            except Exception:
                qty = 1
            if key in index_by_key:
                item = merged[index_by_key[key]]
                item["quantity"] = int(item.get("quantity") or 0) + qty
                item["_source_lines"].append(product)
                continue
            index_by_key[key] = len(merged)
            row = dict(product)
            row["quantity"] = qty
            row["_source_lines"] = [product]
            merged.append(row)
        if len(merged) < len(products):
            self.logger.info(
                "乐天市场：接口商品行 %s 条已合并为 %s 次加购（按 URL+variantId）",
                len(products),
                len(merged),
            )
            for item in merged:
                self.logger.info(
                    "乐天市场：合并项 qty=%s lines=%s url=%s",
                    item.get("quantity"),
                    len(item.get("_source_lines") or []),
                    self._direct_product_url(str(item.get("url") or "")),
                )
        return merged

    def _expected_cart_quantities(
        self, expected_products: List[Dict[str, Any]]
    ) -> Dict[str, int]:
        """
        按真实商品 URL 路径聚合接口行。
        例如 A×1、A×1、A×1 聚合为 {A: 3}。
        """
        expected: Dict[str, int] = {}
        for product in expected_products:
            key = self._product_cart_key(str(product.get("url") or ""))
            if not key:
                continue
            try:
                quantity = int(product.get("quantity") or 1)
            except Exception:
                quantity = 1
            quantity = max(1, quantity)
            expected[key] = expected.get(key, 0) + quantity
        return expected

    def _read_initial_state(self, driver) -> Optional[Dict[str, Any]]:
        try:
            state = driver.execute_script("return window.__INITIAL_STATE__ || null;")
        except Exception:
            return None
        return state if isinstance(state, dict) else None

    def _read_shop_owned_cart_rows(self, driver) -> Optional[List[Dict[str, Any]]]:
        """楽天ビック p-cartv2 购物车行：url / qty / price。非该页返回 None，空车返回 []。"""
        try:
            rows = driver.execute_script(
                """
                var hasCart = !!(
                  document.querySelector('.p-cartv2')
                  || document.getElementById('go_next')
                  || document.querySelector('select[id*="item_unit"]')
                );
                if (!hasCart) return null;
                var items = document.querySelectorAll('.p-cartv2__orderItem');
                if (!items.length) {
                  items = document.querySelectorAll('[id^="item["]');
                }
                var filtered = [];
                for (var i = 0; i < items.length; i++) {
                  var id = items[i].id || '';
                  if (id.indexOf('item_sec') === 0) continue;
                  filtered.push(items[i]);
                }
                var out = [];
                for (var j = 0; j < filtered.length; j++) {
                  var root = filtered[j];
                  var a = root.querySelector('a[href*="/item/"], a[href*="item.rakuten"]');
                  if (!a) continue;
                  var sel = root.querySelector(
                    'select[id*="item_unit"], select[name*="itemKeyUnit"], select.c-formv2__selectItem'
                  );
                  var qty = 1;
                  if (sel) {
                    var v = parseInt(sel.value, 10);
                    if (isFinite(v) && v > 0) qty = v;
                  }
                  var priceEl = root.querySelector('[id*="item_price"]');
                  var price = 0;
                  if (priceEl) {
                    var pt = (priceEl.innerText || priceEl.textContent || '').replace(/[^0-9]/g, '');
                    if (pt) price = parseInt(pt, 10);
                  }
                  out.push({url: a.href || '', qty: qty, price: price});
                }
                return out;
                """
            )
        except Exception as e:
            self.logger.debug("乐天市场：独立店购物车 DOM 读取失败: %s", e)
            return None
        if rows is None:
            return None
        if not isinstance(rows, list):
            return None
        cleaned: List[Dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict):
                cleaned.append(row)
        return cleaned

    def _parse_shop_owned_cart_totals(self, driver) -> Optional[Tuple[int, int, int]]:
        try:
            info = driver.execute_script(
                """
                function yenById(id) {
                  var el = document.getElementById(id);
                  if (!el) return 0;
                  var t = (el.innerText || el.textContent || '').replace(/[^0-9]/g, '');
                  return t ? parseInt(t, 10) : 0;
                }
                var sub = yenById('sub_total') || yenById('sub_total_sp1');
                var itemSum = 0;
                var prices = document.querySelectorAll('[id*="item_price"]');
                for (var i = 0; i < prices.length; i++) {
                  var t = (prices[i].innerText || prices[i].textContent || '').replace(/[^0-9]/g, '');
                  if (t) itemSum += parseInt(t, 10);
                }
                var shipEl = document.getElementById('shippingPostage')
                  || document.getElementById('shippingPostage-s');
                var shipText = shipEl ? (shipEl.innerText || shipEl.textContent || '') : '';
                // 只认送料单元格本身的「送料無料」。整页广告常有免运文案，会把实收 550 打成 0。
                var free = shipText.indexOf('送料無料') >= 0;
                var shipYen = 0;
                var pending = /未定|未確定|計算/.test(shipText);
                if (!free && !pending) {
                  var st = (shipText || '').replace(/[^0-9]/g, '');
                  if (st) shipYen = parseInt(st, 10);
                }
                return {
                  sub: sub, itemSum: itemSum, free: free,
                  shipYen: shipYen, shipText: shipText, pending: pending
                };
                """
            )
        except Exception as e:
            self.logger.warning("乐天市场：独立店购物车金额读取失败: %s", e)
            return None
        if not isinstance(info, dict):
            return None
        goods = int(info.get("sub") or 0) or int(info.get("itemSum") or 0)
        if goods <= 0:
            return None
        operate = 0 if info.get("free") else int(info.get("shipYen") or 0)
        total = goods + operate
        self.logger.info(
            "乐天市场：独立店购物车金额 goods=%s operate=%s total=%s "
            "free=%s pending=%s shipYen=%s shipText=%s",
            goods,
            operate,
            total,
            bool(info.get("free")),
            bool(info.get("pending")),
            int(info.get("shipYen") or 0),
            str(info.get("shipText") or "").replace("\n", " ")[:80],
        )
        return goods, operate, total

    def _parse_cart_totals(self, driver) -> Tuple[int, int, int]:
        """
        从购物车页读取金额（优先 window.__INITIAL_STATE__.shopItemSubtotals）。
        返回 (goods_fee, operate_fee, total)。

        确认页含电话号，易把 080-7535-8884 误解析成运费；购物车侧栏更干净。
        """
        self._ensure_cart_page(driver, quick=True)
        if self._is_shop_owned_cart_page(driver):
            shop_totals = self._parse_shop_owned_cart_totals(driver)
            if shop_totals and shop_totals[2] > 0 and shop_totals[0] > 0:
                return shop_totals
        info = None
        try:
            info = driver.execute_script(
                """
                try {
                  var st = window.__INITIAL_STATE__ || {};
                  var subs = st.shopItemSubtotals || {};
                  var out = {
                    payment: 0, shipping: 0, itemTotal: 0, lineSum: 0,
                    fee: 0, shippingFeeType: '',
                    shippingKnown: false, itemKnown: false, paymentKnown: false,
                    feeKnown: false,
                    shopCount: 0, sampleKeys: []
                  };
                  function num(v) {
                    if (v === true || v === false || v === null || v === undefined) return null;
                    if (typeof v === 'string' && !v.trim()) return null;
                    var n = Number(v);
                    return isFinite(n) ? n : null;
                  }
                  function pick(obj, names) {
                    for (var i = 0; i < names.length; i++) {
                      var n = num(obj[names[i]]);
                      if (n !== null) return n;
                    }
                    return null;
                  }
                  Object.keys(subs).forEach(function(k) {
                    var s = subs[k] || {};
                    out.shopCount += 1;
                    if (out.sampleKeys.length < 12) {
                      try { out.sampleKeys = out.sampleKeys.concat(Object.keys(s).slice(0, 12)); } catch (e) {}
                    }
                    var pay = pick(s, [
                      'paymentAmount', 'totalPaymentAmount', 'payment',
                      'totalAmount', 'total', 'orderAmount'
                    ]);
                    var ship = pick(s, [
                      'shippingFee', 'shippingFeeTaxIncluded', 'postage',
                      'shippingCost', 'deliveryFee', 'shipping'
                    ]);
                    if (s.isShippingFree === true || s.shippingFree === true || s.freeShipping === true) {
                      ship = 0;
                    }
                    var ft = s.shippingFeeType;
                    if (typeof ft === 'string' && ft && !out.shippingFeeType) {
                      out.shippingFeeType = ft;
                      var fu = ft.toUpperCase();
                      if (ship === null && (fu.indexOf('FREE') >= 0 || fu === 'INCLUDED')) {
                        ship = 0;
                      }
                    }
                    var fee = pick(s, ['fee', 'charge', 'handlingFee']);
                    if (fee !== null) { out.fee += fee; out.feeKnown = true; }
                    var it = pick(s, [
                      'itemTotalPrice', 'itemTotal', 'itemsTotal', 'goodsTotal',
                      'merchandiseTotal', 'subTotal', 'subtotal',
                      'itemsPrice', 'itemPriceTotal'
                    ]);
                    if (pay !== null) { out.payment += pay; out.paymentKnown = true; }
                    if (ship !== null) { out.shipping += ship; out.shippingKnown = true; }
                    if (it !== null) { out.itemTotal += it; out.itemKnown = true; }
                  });
                  var shopItems = st.shopItems || {};
                  Object.keys(shopItems).forEach(function(sk) {
                    var shop = shopItems[sk] || {};
                    var container = shop.items;
                    var items = {};
                    if (container && container.items && typeof container.items === 'object') {
                      items = container.items;
                    } else if (container && typeof container === 'object') {
                      items = container;
                    }
                    Object.keys(items).forEach(function(ik) {
                      var it = items[ik] || {};
                      var price = Number(it.price) || 0;
                      var qty = Number(it.quantity) || 1;
                      if (qty < 1) qty = 1;
                      out.lineSum += price * qty;
                    });
                  });
                  return out;
                } catch (e) {
                  return { error: String(e) };
                }
                """
            )
        except Exception as e:
            self.logger.warning("乐天市场：读取购物车 INITIAL_STATE 金额失败: %s", e)
            info = None

        goods_fee = operate_fee = total = 0
        if isinstance(info, dict) and not info.get("error"):
            line_sum = int(info.get("lineSum") or 0)
            item_total = int(info.get("itemTotal") or 0) if info.get("itemKnown") else 0
            shipping = int(info.get("shipping") or 0) if info.get("shippingKnown") else None
            payment = int(info.get("payment") or 0) if info.get("paymentKnown") else 0

            goods_fee = item_total or line_sum
            if payment > 0:
                total = payment
            elif goods_fee > 0 and shipping is not None:
                total = goods_fee + int(shipping)
            elif goods_fee > 0:
                total = goods_fee

            if total > 0 and goods_fee > 0:
                operate_fee = total - goods_fee
            elif shipping is not None:
                operate_fee = int(shipping)

            self.logger.info(
                "乐天市场：购物车金额 state goods=%s operate=%s total=%s "
                "(itemTotal=%s lineSum=%s shipping=%s payment=%s fee=%s "
                "shippingFeeType=%s keys=%s)",
                goods_fee,
                operate_fee,
                total,
                item_total,
                line_sum,
                shipping,
                payment,
                int(info.get("fee") or 0) if info.get("feeKnown") else None,
                info.get("shippingFeeType") or "",
                list(dict.fromkeys(info.get("sampleKeys") or []))[:20],
            )

        # DOM 兜底：购物车摘要区（仍做电话噪声过滤）
        if total <= 0 or goods_fee <= 0:
            try:
                src = driver.page_source or ""
            except Exception:
                src = ""
            try:
                sub_txt = driver.execute_script(
                    "var e=document.getElementById('sub_total')"
                    "||document.getElementById('sub_total_sp1');"
                    "return e ? (e.innerText||e.textContent||'') : '';"
                )
                sub_v = _parse_yen_int(str(sub_txt or ""))
                if sub_v > 0:
                    if goods_fee <= 0:
                        goods_fee = sub_v
                    if total <= 0:
                        total = sub_v
            except Exception:
                pass
            # 送料無料
            shipping_dom = None
            if "送料無料" in src:
                shipping_dom = 0
            # 尝试侧栏数字
            try:
                # 常见「支払い金額」「合計」展示
                for sel in (
                    "[class*='number-display']",
                    "[class*='payment']",
                ):
                    els = self._find_elements_now(driver, By.CSS_SELECTOR, sel)
                    vals = []
                    for el in els[:30]:
                        try:
                            if not el.is_displayed():
                                continue
                            v = _pick_row_yen_amount(el.text or "")
                            if v > 0:
                                vals.append(v)
                        except Exception:
                            continue
                    if vals:
                        # 取最大的作为应付总额候选
                        cand_total = max(vals)
                        if total <= 0:
                            total = cand_total
                        break
            except Exception:
                pass
            if goods_fee <= 0 and total > 0 and shipping_dom == 0:
                goods_fee = total
                operate_fee = 0
            elif goods_fee <= 0 and total > 0 and shipping_dom is not None:
                goods_fee = max(0, total - int(shipping_dom))
                operate_fee = int(shipping_dom)

        if total > 0 and goods_fee > 0 and goods_fee + operate_fee != total:
            operate_fee = total - goods_fee

        if total <= 0 or goods_fee <= 0:
            raise RuntimeError(
                "购物车页未能解析总金额/商品金额（INITIAL_STATE/独立店DOM），"
                "请确认已在 cart.step 或店铺 /step/ 购物车"
            )
        return goods_fee, operate_fee, total

    def _cart_unit_prices_by_key(self, driver) -> Dict[str, int]:
        """购物车各商品 key → 单价（来自 INITIAL_STATE.shopItems）。"""
        state = self._read_initial_state(driver)
        out: Dict[str, int] = {}
        if not isinstance(state, dict):
            return out
        shop_items = state.get("shopItems")
        if not isinstance(shop_items, dict):
            return out
        for shop_data in shop_items.values():
            if not isinstance(shop_data, dict):
                continue
            items_container = shop_data.get("items")
            if isinstance(items_container, dict) and isinstance(
                items_container.get("items"), dict
            ):
                items = items_container.get("items") or {}
            elif isinstance(items_container, dict):
                items = items_container
            else:
                continue
            for item in items.values():
                if not isinstance(item, dict):
                    continue
                key = self._product_cart_key(str(item.get("itemUrl") or ""))
                if not key:
                    continue
                try:
                    price = int(round(float(item.get("price") or 0)))
                except Exception:
                    price = 0
                if price > 0:
                    out[key] = price
        if out:
            return out
        for row in self._read_shop_owned_cart_rows(driver) or []:
            key = self._product_cart_key(str(row.get("url") or ""))
            if not key:
                continue
            try:
                price = int(row.get("price") or 0)
            except Exception:
                price = 0
            if price > 0:
                out[key] = price
        return out

    def _collect_cart_item_spec_texts(self, driver) -> Dict[str, List[str]]:
        """
        购物车每件商品 → 规格文案列表（如 サイズ：MEDIUM）。
        优先 __INITIAL_STATE__ 里的规格轴，再用 DOM（gray 规格栏）兜底。
        """
        by_key: Dict[str, List[str]] = {}

        def _add(url: str, texts: List[str]) -> None:
            key = self._product_cart_key(str(url or ""))
            if not key:
                return
            bucket = by_key.setdefault(key, [])
            for t in texts or []:
                s = str(t or "").strip()
                if s and keep_cart_spec_text(s) and s not in bucket:
                    bucket.append(s)

        try:
            state_rows = driver.execute_script(
                """
                try {
                  var st = window.__INITIAL_STATE__ || {};
                  var shops = st.shopItems || {};
                  var rows = [];
                  function pushPair(pairs, name, value) {
                    name = String(name || '').trim();
                    value = String(value || '').trim();
                    if (!value) return;
                    if (name && value) pairs.push(name + '：' + value);
                    else pairs.push(value);
                  }
                  function walkPairs(node, depth, acc) {
                    if (!node || depth > 5) return;
                    if (Array.isArray(node)) {
                      node.forEach(function(x) { walkPairs(x, depth + 1, acc); });
                      return;
                    }
                    if (typeof node !== 'object') return;
                    var n = node.name || node.label || node.attributeName
                      || node.axisName || node.title || '';
                    var v = node.value || node.attributeValue || node.selectedValue
                      || node.text || '';
                    if (typeof n === 'string' && typeof v === 'string' && v && v.length < 80) {
                      pushPair(acc, n, v);
                    }
                    if (Array.isArray(node.selectorValues)) {
                      node.selectorValues.forEach(function(sv) {
                        if (typeof sv === 'string' && sv.trim()) acc.push(String(sv).trim());
                      });
                    }
                    Object.keys(node).forEach(function(k) {
                      var lk = String(k).toLowerCase();
                      if (lk.indexOf('sku') >= 0 || lk.indexOf('attr') >= 0
                          || lk.indexOf('option') >= 0 || lk.indexOf('select') >= 0
                          || lk.indexOf('variation') >= 0 || lk.indexOf('spec') >= 0) {
                        walkPairs(node[k], depth + 1, acc);
                      }
                    });
                  }
                  Object.keys(shops).forEach(function(sk) {
                    var shop = shops[sk] || {};
                    var box = shop.items || {};
                    var items = (box.items && typeof box.items === 'object') ? box.items : box;
                    Object.keys(items || {}).forEach(function(ik) {
                      var it = items[ik] || {};
                      if (typeof it !== 'object') return;
                      var texts = [];
                      walkPairs(it, 0, texts);
                      rows.push({ url: String(it.itemUrl || ''), texts: texts });
                    });
                  });
                  return rows;
                } catch (e) { return []; }
                """
            )
        except Exception as e:
            self.logger.debug("乐天市场：INITIAL_STATE 规格读取失败: %s", e)
            state_rows = []
        if isinstance(state_rows, list):
            for row in state_rows:
                if not isinstance(row, dict):
                    continue
                _add(str(row.get("url") or ""), list(row.get("texts") or []))

        try:
            dom_rows = driver.execute_script(
                """
                var out = [];
                var links = document.querySelectorAll('a[href]');
                function specTexts(root) {
                  var found = [];
                  if (!root) return found;
                  var spans = root.querySelectorAll('span');
                  for (var i = 0; i < spans.length; i++) {
                    var raw = (spans[i].innerText || spans[i].textContent || '').trim();
                    var t = raw.replace(/\\s+/g, '');
                    if (!t) continue;
                    if (t.indexOf('確認しました') >= 0 || t.indexOf('お届け') >= 0
                        || t.indexOf('転売') >= 0 || t.indexOf('注文で') >= 0
                        || t.indexOf('【') >= 0) continue;
                    if (/\\d{1,2}[:：]\\d{2}/.test(raw) || /\\d{1,2}[:：]\\d{2}/.test(t)) continue;
                    var sep = t.indexOf('：') >= 0 ? '：' : (t.indexOf(':') >= 0 ? ':' : '');
                    if (!sep) continue;
                    var left = t.split(sep)[0];
                    var right = t.slice(left.length + sep.length);
                    if (!left || !right || left.length > 12 || right.length > 40) continue;
                    if (t.length <= 80 && found.indexOf(t) < 0) found.push(t);
                  }
                  return found;
                }
                for (var i = 0; i < links.length; i++) {
                  var href = links[i].href || '';
                  if (href.indexOf('item.rakuten') < 0
                      && href.indexOf('.rakuten.co.jp/item/') < 0) continue;
                  var box = links[i];
                  var texts = [];
                  for (var up = 0; up < 14 && box; up++) {
                    texts = specTexts(box);
                    if (texts.length) break;
                    box = box.parentElement;
                  }
                  if (href) out.push({ url: href, texts: texts });
                }
                return out;
                """
            )
        except Exception as e:
            self.logger.debug("乐天市场：DOM 规格栏读取失败: %s", e)
            dom_rows = []
        if isinstance(dom_rows, list):
            for row in dom_rows:
                if not isinstance(row, dict):
                    continue
                _add(str(row.get("url") or ""), list(row.get("texts") or []))
        return by_key

    def _lookup_cart_specs(
        self, by_key: Dict[str, List[str]], product_url: str
    ) -> List[str]:
        key = self._product_cart_key(product_url)
        if key and key in by_key:
            return list(by_key.get(key) or [])
        path = key.split("?")[0] if key else ""
        if path:
            for ck, texts in by_key.items():
                if ck.split("?")[0] == path and texts:
                    return list(texts)
        return []

    def _verify_order_specs_in_cart(
        self,
        cart_products: List[Dict[str, Any]],
        driver,
    ) -> str:
        """
        结算前对照订单规格备注与购物车展示。
        返回空字符串表示通过；否则为失败说明（已含商品链接）。
        """
        need: List[Dict[str, Any]] = []
        for p in cart_products or []:
            spec, remark = order_spec_raw(p)
            if spec or remark:
                need.append(p)
        if not need:
            self.logger.info("乐天市场：订单规格备注为空，跳过购物车规格二次校验")
            return ""

        self._ensure_cart_page(driver, quick=True)
        by_key = self._collect_cart_item_spec_texts(driver)
        self.logger.info(
            "乐天市场：购物车规格栏 keys=%s",
            {k: v for k, v in list(by_key.items())[:8]},
        )
        page_has_any_spec = any(bool(v) for v in by_key.values())
        fails: List[str] = []
        for p in need:
            url = self._direct_product_url(str(p.get("url") or ""))
            cart_texts = self._lookup_cart_specs(by_key, url) or self._lookup_cart_specs(
                by_key, str(p.get("url") or "")
            )
            ok, why, expected, cart_vals = compare_order_and_cart_specs(p, cart_texts)
            spec, remark = order_spec_raw(p)
            self.logger.info(
                "乐天市场：规格校验 goods_no=%s expected=%s cart=%s result=%s why=%s "
                "Specification=%r SystemRemark=%r",
                p.get("goods_no"),
                expected,
                cart_vals,
                "ok" if ok else "mismatch",
                why,
                spec,
                remark,
            )
            if ok:
                continue
            if not cart_vals and not page_has_any_spec:
                self.logger.warning(
                    "乐天市场：购物车整页未解析到规格栏，本行跳过规格校验（避免误杀） goods_no=%s",
                    p.get("goods_no"),
                )
                continue
            if not cart_vals:
                fails.append(
                    "购物车该商品未显示规格，无法与订单备注核对: %s 订单规格=%s"
                    % (url, expected)
                )
            else:
                fails.append(
                    "订单规格与购物车不一致: %s 订单=%s 购物车=%s"
                    % (url, expected, cart_vals)
                )
        return "\n".join(fails)

    def _abort_after_spec_mismatch(self, driver, order: Dict[str, Any], detail: str) -> None:
        order_id = order.get("order_id", "未知")
        self.logger.error("乐天市场：规格二次校验失败 order=%s %s", order_id, detail)
        try:
            self._clear_cart(driver)
            self.logger.info("乐天市场：规格不符已清空购物车 order=%s", order_id)
        except Exception as e:
            self.logger.warning("乐天市场：规格不符后清空购物车失败: %s", e)
        try:
            self.feishu_notifier.notify_order_issue(
                str(order_id),
                [x for x in str(detail).split("\n") if x.strip()][:15]
                or ["订单规格与购物车不一致"],
                user_id=order.get("user_id"),
                extra="乐天市场：variantId/规格可能与订单备注不一致，已中止本单并清空购物车，继续后续订单。",
            )
        except Exception:
            pass

    def _build_check_cart_from_cart(
        self, cart_products: List[Dict[str, Any]], driver
    ) -> Tuple[List[Dict[str, Any]], int, int, int]:
        """
        在购物车页组装 checkCart 所需 GoodsList + 金额。

        重要：按接口 List **逐行**组装（与 addedCartCallback 一致），不要按 URL 合并。
        订单常把同 SKU 拆成多行（如 4 行×qty1）；合并成 1 条 Num=4 时，
        后台按订单行对账易 Data=false（浏览器车已正确也会被拦）。
        Price 用购物车单价；金额汇总仍以页面小计/实付为准。
        """
        store = self._store_name()
        price_by_key = self._cart_unit_prices_by_key(driver)
        goods_list: List[Dict[str, Any]] = []
        for p in cart_products:
            no = self._line_no_for_check_cart(p)
            if not no:
                continue
            key = self._product_cart_key(str(p.get("url") or "")) or ("no:" + no)
            try:
                num = max(1, int(p.get("quantity") or 1))
            except Exception:
                num = 1
            price = int(price_by_key.get(key) or 0)
            if price <= 0:
                base = key.split("?")[0]
                for ck, pv in price_by_key.items():
                    if ck.split("?")[0] == base and pv > 0:
                        price = int(pv)
                        break
            if price <= 0:
                try:
                    price = int(round(float(p.get("price") or 0)))
                except Exception:
                    price = 0
            goods_list.append(
                {"No": no, "Num": num, "StoreName": store, "Price": price}
            )

        goods_fee, operate_fee, total = self._parse_cart_totals(driver)
        if not goods_list:
            return [], total, goods_fee, operate_fee
        computed = sum(int(x["Price"]) * int(x["Num"]) for x in goods_list)
        if goods_fee <= 0 and computed > 0:
            goods_fee = computed
            if total > 0:
                operate_fee = total - goods_fee
        if total <= 0 and computed > 0:
            total = computed + operate_fee
        if total > 0 and goods_fee > 0 and goods_fee + operate_fee != total:
            operate_fee = total - goods_fee
        if computed > 0 and goods_fee > 0 and computed != goods_fee:
            self.logger.warning(
                "乐天市场：GoodsList 行合计=%s 与页面 GoodsFee=%s 不一致（仍以页面金额提交）",
                computed,
                goods_fee,
            )
        self.logger.info(
            "乐天市场：购物车组装 checkCart goods=%s GoodsFee=%s OperateFee=%s Total=%s "
            "lineSum=%s GoodsList=%s",
            len(goods_list),
            goods_fee,
            operate_fee,
            total,
            computed,
            goods_list,
        )
        return goods_list, total, goods_fee, operate_fee

    def _actual_cart_quantities_from_state(self, driver) -> Optional[Dict[str, int]]:
        """
        从乐天购物车 window.__INITIAL_STATE__.shopItems 读取真实商品 URL、规格和数量。
        不依赖 React 编译 class。
        """
        try:
            state = driver.execute_script("return window.__INITIAL_STATE__ || null;")
        except Exception:
            return None
        if not isinstance(state, dict):
            return None
        shop_items = state.get("shopItems")
        if not isinstance(shop_items, dict):
            return None

        actual: Dict[str, int] = {}
        for shop_data in shop_items.values():
            if not isinstance(shop_data, dict):
                continue
            items_container = shop_data.get("items")
            if isinstance(items_container, dict) and isinstance(
                items_container.get("items"), dict
            ):
                items = items_container.get("items") or {}
            elif isinstance(items_container, dict):
                items = items_container
            else:
                continue
            for item in items.values():
                if not isinstance(item, dict):
                    continue
                key = self._product_cart_key(str(item.get("itemUrl") or ""))
                if not key:
                    continue
                try:
                    quantity = max(1, int(item.get("quantity") or 1))
                except Exception:
                    quantity = 1
                actual[key] = actual.get(key, 0) + quantity
        return actual

    def _actual_cart_quantities_from_shop_dom(self, driver) -> Optional[Dict[str, int]]:
        rows = self._read_shop_owned_cart_rows(driver)
        if rows is None:
            return None
        actual: Dict[str, int] = {}
        for row in rows:
            key = self._product_cart_key(str(row.get("url") or ""))
            if not key:
                continue
            try:
                quantity = max(1, int(row.get("qty") or 1))
            except Exception:
                quantity = 1
            actual[key] = actual.get(key, 0) + quantity
        return actual

    def _actual_cart_quantities(self, driver) -> Optional[Dict[str, int]]:
        """优先独立店 DOM / __INITIAL_STATE__；缺失则刷新再读。"""
        if self._is_shop_owned_cart_page(driver):
            shop = self._actual_cart_quantities_from_shop_dom(driver)
            if shop is not None:
                return shop
        actual = self._actual_cart_quantities_from_state(driver)
        if actual is not None:
            return actual
        shop = self._actual_cart_quantities_from_shop_dom(driver)
        if shop is not None:
            return shop
        try:
            self._refresh_allow_timeout(driver)
            time.sleep(1.0)
            self._dismiss_interruptions(driver, timeout=1.0)
        except Exception:
            pass
        if self._is_shop_owned_cart_page(driver):
            shop = self._actual_cart_quantities_from_shop_dom(driver)
            if shop is not None:
                return shop
        actual = self._actual_cart_quantities_from_state(driver)
        if actual is not None:
            return actual
        return self._actual_cart_quantities_from_shop_dom(driver)

    def _cart_contains_expected_products(
        self,
        driver,
        expected_products: List[Dict[str, Any]],
        *,
        quick: bool = False,
    ) -> bool:
        """进入购物车，按商品 URL 聚合并精确核验每种商品的累计数量。"""
        self._ensure_cart_page(driver, quick=quick)
        dismiss_timeout = 0.8 if quick else 1.5
        self._dismiss_interruptions(driver, timeout=dismiss_timeout)
        expected_quantities = self._expected_cart_quantities(expected_products)
        if not expected_quantities:
            self.logger.warning("乐天市场：无法从订单商品链接生成购物车数量校验项")
            return False

        timeout_key = (
            "cart_verify_quick_seconds" if quick else "cart_verify_after_add_seconds"
        )
        default_timeout = 12.0 if quick else 45.0
        poll_interval = 0.35 if quick else 0.8
        deadline = time.time() + float(self.ri_cfg.get(timeout_key, default_timeout))
        last_actual: Optional[Dict[str, int]] = None
        while time.time() < deadline:
            actual_quantities = self._actual_cart_quantities(driver)
            last_actual = actual_quantities
            if actual_quantities is None:
                self.logger.warning(
                    "乐天市场：购物车状态未就绪，重新打开购物车后重试核验"
                )
                try:
                    self._navigate(driver, self._cart_url(driver))
                    retry_wait = float(
                        self.ri_cfg.get("wait_after_cart_load_seconds", 2)
                    )
                    time.sleep(min(retry_wait, 1.0) if quick else retry_wait + 1.0)
                    self._dismiss_interruptions(driver, timeout=dismiss_timeout)
                except Exception as e:
                    self.logger.warning("乐天市场：重新打开购物车失败: %s", e)
                time.sleep(0.5 if quick else 1.0)
                continue
            if actual_quantities == expected_quantities:
                self.logger.info(
                    "乐天市场：购物车商品及数量核验通过%s，期望=%s，实际=%s",
                    "（快速）" if quick else "",
                    expected_quantities,
                    actual_quantities,
                )
                return True
            if self._cart_quantity_maps_equal(expected_quantities, actual_quantities):
                self.logger.info(
                    "乐天市场：购物车商品及数量核验通过（按商品ID匹配%s），期望=%s，实际=%s",
                    "，快速" if quick else "",
                    expected_quantities,
                    actual_quantities,
                )
                return True

            time.sleep(poll_interval)
        self.logger.warning(
            "乐天市场：购物车商品或累计数量不一致，期望=%s，实际=%s",
            expected_quantities,
            last_actual,
        )
        return False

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
            "乐天市场",
            self.config,
        )

    def _prepare_product_page(
        self,
        driver,
        product_url: str,
        quantity: int,
        *,
        claim_coupon: bool,
        try_set_quantity: bool = True,
    ) -> str:
        direct_url = self._direct_product_url(product_url)
        if direct_url != product_url:
            self.logger.info("乐天市场：已将跟踪链接转换为商品直链: %s", direct_url)
        self._navigate_pdp(driver, direct_url)
        time.sleep(float(self.ri_cfg.get("wait_after_pdp_load_seconds", 2)))
        self._ensure_pdp_rendered(driver, direct_url)
        self._dismiss_interruptions(driver)
        self._raise_if_page_prohibited(driver)
        # 部分店铺（如楽天24エクスプレス）会跳转到子域，记录最终 URL 便于排查
        try:
            final_url = (driver.current_url or "").strip()
            if final_url and final_url.split("#")[0] != direct_url.split("#")[0]:
                self.logger.info("乐天市场：商品页发生跳转 %s → %s", direct_url, final_url)
                direct_url = final_url.split("#")[0]
                self._ensure_pdp_rendered(driver, direct_url)
        except Exception as e:
            if "详情页白屏" in str(e):
                raise
            final_url = ""
        # 跳到书店站后：抛出转交信号（整单未加购时由 process_order 转交书店流程）
        if is_rakuten_books_product_url(direct_url) or is_rakuten_books_product_url(
            final_url or ""
        ):
            raise RakutenBooksHandoffNeeded(direct_url or final_url)
        try:
            self._wait_for_add_to_cart_button(driver)
        except Exception:
            pass
        selected_variant = self._select_product_requirements(driver, direct_url)
        if selected_variant:
            stamped = self._stamp_variant_id_on_url(direct_url, selected_variant)
            if stamped != direct_url:
                direct_url = stamped
        if try_set_quantity:
            self._try_set_quantity_on_pdp(driver, quantity)
        # 领券已关闭：打开券页极慢且本店几乎领不到，会显著拉高多件失败率。
        if claim_coupon and self.ri_cfg.get("coupon_claim_enabled", False):
            self._try_claim_coupon(driver)
        return direct_url

    def _click_add_and_confirm(self, driver, prefer_fixed: bool, target_qty: int) -> None:
        # 加购前再扫一次：部分店铺确认框在选规格后才渲染
        try:
            clicked = self._accept_required_option_checkboxes(driver)
            # 药店等：勾选「理解/了承」后按钮才可点，稍等渲染
            if clicked:
                time.sleep(0.45)
        except Exception as e:
            self.logger.debug("乐天市场：加购前勾选确认项异常（忽略）: %s", e)
        self._click_add_to_cart_once(driver, prefer_fixed=prefer_fixed)
        time.sleep(float(self.ri_cfg.get("wait_after_add_click_seconds", 1.2)))
        # 药品等特殊品类：加购后可能整页跳到「医薬品をご購入の方へ」
        try:
            self._handle_medicine_confirmation_page(driver, timeout=6.0)
        except Exception as e:
            self.logger.debug("乐天市场：药品确认页处理异常（忽略）: %s", e)
        self._try_set_quantity_in_dialog(driver, target_qty)
        self._confirm_sku_modal_if_needed(driver)

    def _reconcile_product_quantity(
        self,
        driver,
        product_url: str,
        product_key: str,
        target_qty: int,
        expected_products: List[Dict[str, Any]],
    ) -> bool:
        """
        数量兜底：购物车改数量优先；仅当购物车下拉盖不住目标件数时才逐件补加。
        任一环节成功且购物车总量匹配即通过。
        """
        self._qty_stall_count = 0
        if self._cart_contains_expected_products(driver, expected_products, quick=True):
            return True

        current = self._get_cart_quantity_for_key(driver, product_key)
        cap_info = self._cart_qty_select_info(driver, product_key)
        opts = cap_info.get("options") or []
        select_can_hit = bool(
            cap_info.get("found") and target_qty in opts
        )
        if current > 0 and current != target_qty:
            # 不足上调、超量下调。购物车下拉能覆盖目标时优先改数，避免 10 次详情页往返。
            set_tries = 3 if select_can_hit else 1
            for set_i in range(set_tries):
                if self._try_set_quantity_in_cart(driver, product_key, target_qty):
                    if self._cart_contains_expected_products(
                        driver, expected_products, quick=True
                    ):
                        return True
                if set_i + 1 < set_tries:
                    self.logger.info(
                        "乐天市场：购物车改数未命中，重试 %s/%s key=%s",
                        set_i + 2,
                        set_tries,
                        product_key,
                    )
                    time.sleep(0.7)
            current = self._get_cart_quantity_for_key(driver, product_key)
            cap = cap_info.get("max")
            if (
                cap is not None
                and current > 0
                and cap <= current < target_qty
            ):
                reason = (
                    "购物车数量上限为 %s（选项=%s），订单要 %s，当前=%s；"
                    "属库存/店铺限购，停止逐件补加"
                    % (cap, cap_info.get("options"), target_qty, current)
                )
                self.logger.warning("乐天市场：%s key=%s", reason, product_key)
                self._last_qty_fail_reason = reason
                return False

        current = self._get_cart_quantity_for_key(driver, product_key)
        # 下拉已含目标数量：不要回详情页逐件点。详情页常无数量控件，
        # 每次只 +1，末次还可能与未完成加购叠成 +2（本单 9→11）。
        skip_piecewise = bool(
            select_can_hit and current > 0 and current != target_qty
        )
        if skip_piecewise:
            self.logger.info(
                "乐天市场：购物车下拉可直接改到 %s，跳过逐件补加 key=%s 当前=%s",
                target_qty,
                product_key,
                current,
            )
            self._last_qty_fail_reason = (
                "购物车数量下拉含 %s 但改数未生效（当前=%s）"
                % (target_qty, current)
            )

        max_attempts = max(2, max(0, target_qty - max(current, 0)) + 3)
        if skip_piecewise:
            max_attempts = 0
        for attempt in range(max_attempts):
            current = self._get_cart_quantity_for_key(driver, product_key)
            if self._cart_contains_expected_products(
                driver, expected_products, quick=True
            ):
                return True
            if current > target_qty:
                self.logger.warning(
                    "乐天市场：购物车超量，尝试下调 key=%s 当前=%s 目标=%s",
                    product_key,
                    current,
                    target_qty,
                )
                if self._try_set_quantity_in_cart(driver, product_key, target_qty):
                    if self._cart_contains_expected_products(
                        driver, expected_products, quick=True
                    ):
                        return True
                break
            if current >= target_qty:
                break
            need = target_qty - current
            self.logger.info(
                "乐天市场：逐件补加 key=%s 当前=%s 目标=%s 仍需=%s（%s/%s）",
                product_key,
                current,
                target_qty,
                need,
                attempt + 1,
                max_attempts,
            )
            # 必须强制把详情页数量设为 1，避免上次残留数量导致一次加多件
            self._prepare_product_page(
                driver,
                product_url,
                1,
                claim_coupon=False,
                try_set_quantity=True,
            )
            clicked = False
            for prefer_fixed in (True, False):
                try:
                    self._click_add_and_confirm(driver, prefer_fixed, 1)
                    clicked = True
                    break
                except Exception as e:
                    self.logger.warning(
                        "乐天市场：逐件补加点击失败 prefer_fixed=%s: %s",
                        prefer_fixed,
                        e,
                    )
            if not clicked:
                break
            time.sleep(float(self.ri_cfg.get("wait_after_add_click_seconds", 1.2)))
            self._wait_cart_update_settled(
                driver,
                timeout=float(self.ri_cfg.get("wait_after_cart_qty_change_seconds", 8)),
            )
            new_qty = self._get_cart_quantity_for_key(driver, product_key)
            if new_qty > target_qty:
                self.logger.warning(
                    "乐天市场：补加后超量 prev=%s now=%s 目标=%s，停止补加改下调 key=%s",
                    current,
                    new_qty,
                    target_qty,
                    product_key,
                )
                self._qty_stall_count = 0
                break
            if new_qty > current + 1 and new_qty < target_qty:
                self.logger.warning(
                    "乐天市场：单次补加跳变 prev=%s now=%s，改走购物车改数 key=%s",
                    current,
                    new_qty,
                    product_key,
                )
                if self._try_set_quantity_in_cart(driver, product_key, target_qty):
                    if self._cart_contains_expected_products(
                        driver, expected_products, quick=True
                    ):
                        return True
                break
            if new_qty <= current:
                stall = int(getattr(self, "_qty_stall_count", 0) or 0) + 1
                self._qty_stall_count = stall
                self.logger.warning(
                    "乐天市场：补加后数量未增加 prev=%s now=%s stall=%s key=%s",
                    current,
                    new_qty,
                    stall,
                    product_key,
                )
                if stall >= 2:
                    self._last_qty_fail_reason = (
                        "两次逐件补加后购物车数量仍为 %s（订单要 %s），"
                        "店铺二次加购不叠加件数"
                        % (new_qty, target_qty)
                    )
                    break
            else:
                self._qty_stall_count = 0

        # 补加循环结束后若仍超量，再尝试一次下调
        current = self._get_cart_quantity_for_key(driver, product_key)
        if current > target_qty:
            self.logger.warning(
                "乐天市场：补加后仍超量，最后尝试下调 key=%s 当前=%s 目标=%s",
                product_key,
                current,
                target_qty,
            )
            self._try_set_quantity_in_cart(driver, product_key, target_qty)

        return self._cart_contains_expected_products(
            driver, expected_products, quick=False
        )

    @staticmethod
    def _item_page_data(driver) -> Dict[str, Any]:
        try:
            script = driver.find_element(By.CSS_SELECTOR, "script#item-page-app-data")
            raw = script.get_attribute("textContent") or script.get_attribute("innerHTML") or ""
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _stamp_variant_id_on_url(self, url: str, variant_id: str) -> str:
        """
        详情页已选定规格时，把 variantId 写回链接，便于购物车键与实际一致。
        规则：URL 里已有 variantId 则原样返回（绝不覆盖/删除）；仅在缺失时追加。
        """
        vid = str(variant_id or "").strip()
        if not vid or not url:
            return url
        try:
            parsed = urlparse(url)
            q = parse_qs(parsed.query, keep_blank_values=True)
            existing = (q.get("variantId") or q.get("variantid") or [""])[0].strip()
            if existing:
                # 已有规格 ID：原样保留，不做任何改写
                return url
            # 保留其它查询参数，仅追加 variantId
            from urllib.parse import urlencode

            flat: List[Tuple[str, str]] = []
            for k, vals in q.items():
                if k.lower() == "variantid":
                    continue
                for v in vals:
                    flat.append((k, v))
            flat.append(("variantId", vid))
            return urlunparse(
                (
                    parsed.scheme,
                    parsed.netloc,
                    parsed.path,
                    parsed.params,
                    urlencode(flat, doseq=True),
                    parsed.fragment,
                )
            )
        except Exception:
            sep = "&" if "?" in url else "?"
            return "%s%svariantId=%s" % (url, sep, vid)

    def _select_product_requirements(self, driver, direct_url: str) -> str:
        """根据 variantId 选择 SKU，并填写卖家要求的全部确认下拉框。返回最终选用的 variantId（可空）。"""
        data = self._item_page_data(driver)
        api = data.get("api") if isinstance(data, dict) else {}
        api_data = api.get("data") if isinstance(api, dict) else {}
        info = api_data.get("itemInfoSku") if isinstance(api_data, dict) else {}
        if not isinstance(info, dict):
            info = {}

        purchase_info = info.get("purchaseInfo") or {}
        by_sell_type = (
            purchase_info.get("purchaseBySellType")
            if isinstance(purchase_info, dict)
            else {}
        ) or {}
        condition = str(by_sell_type.get("purchaseCondition") or "").strip().lower()
        if condition and condition != "enabled":
            raise RuntimeError("商品当前不可购买，purchaseCondition=%s" % condition)

        parsed = urlparse(direct_url)
        query = parse_qs(parsed.query)
        variant_id = (
            (query.get("variantId") or [""])[0].strip()
            or (query.get("variantid") or [""])[0].strip()
        )
        # 页面数据在不同模板中会把 SKU 放在 itemInfoSku.sku 或 purchaseInfo.sku；
        # 递归收集，避免只读其中一份导致合法 variantId 被误判为不存在。
        sku_list: List[Dict[str, Any]] = []
        seen_variants = set()
        stack: List[Any] = [info]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                node_variant = str(node.get("variantId") or "").strip()
                if (
                    node_variant
                    and isinstance(node.get("selectorValues"), list)
                    and node_variant not in seen_variants
                ):
                    seen_variants.add(node_variant)
                    sku_list.append(node)
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
        target_sku: Optional[Dict[str, Any]] = None
        if variant_id:
            for sku in sku_list:
                if str((sku or {}).get("variantId") or "") == variant_id:
                    target_sku = sku
                    break
            if sku_list and target_sku is None:
                raise RuntimeError("商品 URL 的 variantId 未在页面 SKU 数据中找到: %s" % variant_id)
        elif len(sku_list) == 1:
            target_sku = sku_list[0]
        elif len(sku_list) > 1:
            raise RuntimeError("多规格商品 URL 缺少 variantId，不能自动选择规格")

        selected_variant = ""
        if target_sku:
            selected_variant = str(
                variant_id or target_sku.get("variantId") or ""
            ).strip()
            selector_values = target_sku.get("selectorValues") or []
            for value in selector_values:
                value = str(value or "").strip()
                if not value:
                    continue
                clicked = False
                deadline = time.time() + float(
                    self.ri_cfg.get("sku_selector_wait_seconds", 15)
                )
                while time.time() < deadline and not clicked:
                    for button in self._find_elements_now(
                        driver,
                        By.CSS_SELECTOR,
                        'tr[irc="SkuSelectionArea"] button[aria-label]',
                    ):
                        try:
                            if (
                                button.is_displayed()
                                and button.is_enabled()
                                and (button.get_attribute("aria-label") or "").strip() == value
                            ):
                                driver.execute_script("arguments[0].click();", button)
                                clicked = True
                                time.sleep(0.35)
                                break
                        except Exception:
                            continue
                    if not clicked:
                        time.sleep(0.3)
                if not clicked:
                    raise RuntimeError("未找到 SKU 规格按钮: %s" % value)
            self.logger.info(
                "乐天市场：已选择 variantId=%s，规格=%s",
                selected_variant,
                selector_values,
            )

        # customizationOptions 中即使 required=false，页面也可能要求确认；全部选择有效项。
        option_selects = []
        has_customization_data = bool(info.get("customizationOptions"))
        option_deadline = time.time() + (
            float(self.ri_cfg.get("seller_option_wait_seconds", 5))
            if has_customization_data
            else 0.01
        )
        while time.time() < option_deadline:
            option_selects = self._find_elements_now(
                driver, By.CSS_SELECTOR, 'tr[irc="OptionArea"] select'
            )
            if option_selects:
                break
            time.sleep(0.25)
        for select_el in option_selects:
            try:
                select = Select(select_el)
                valid_options = []
                for option in select.options:
                    text = (option.text or "").strip()
                    value = (option.get_attribute("value") or "").strip()
                    if text and text != "選択してください" and value:
                        valid_options.append((value, text))
                if not valid_options:
                    continue
                selected_text = (select.first_selected_option.text or "").strip()
                if selected_text == "選択してください" or not selected_text:
                    select.select_by_value(valid_options[0][0])
                    time.sleep(0.25)
            except Exception as e:
                raise RuntimeError("填写卖家确认选项失败: %s" % e) from e
        if option_selects:
            self.logger.info("乐天市场：已处理卖家确认选项 %s 项", len(option_selects))

        # 卖家确认复选框（如 Amazon マルチチャネル「確認したので、了承の上購入する。」）
        # 未勾选时点击「かごに追加」往往无效果，购物车也核验不到商品。
        self._accept_required_option_checkboxes(driver)

        # React 状态更新有短暂延迟，等待可见的「未選択」警告消失。
        warning_deadline = time.time() + float(
            self.ri_cfg.get("required_selection_verify_seconds", 5)
        )
        while True:
            warning_visible = False
            for el in self._find_elements_now(
                driver,
                By.XPATH,
                "//*[contains(normalize-space(text()), '未選択の項目があります')]",
            ):
                try:
                    warning_visible = warning_visible or el.is_displayed()
                except Exception:
                    continue
            if not warning_visible:
                break
            if time.time() >= warning_deadline:
                raise RuntimeError("商品仍有未选择的必填规格或卖家确认项")
            time.sleep(0.25)
        return selected_variant

    def _accept_required_option_checkboxes(self, driver) -> int:
        """
        勾选 OptionArea / 页面上的必填确认复选框。
        典型文案：「確認したので、了承の上購入する。」（必須）
        """
        wait_sec = float(self.ri_cfg.get("seller_option_checkbox_wait_seconds", 4))
        deadline = time.time() + max(0.5, wait_sec)
        boxes = []
        while time.time() < deadline:
            boxes = self._find_elements_now(
                driver,
                By.CSS_SELECTOR,
                'tr[irc="OptionArea"] input[type="checkbox"], '
                "tr.normal-reserve-optionArea input[type=\"checkbox\"]",
            )
            if boxes:
                break
            # 部分模板未挂 irc，用了承文案兜底
            for xp in (
                "//label[.//*[contains(normalize-space(.),'了承')]]"
                "//input[@type='checkbox']",
                "//label[.//*[contains(normalize-space(.),'確認した')]]"
                "//input[@type='checkbox']",
                "//div[contains(@class,'control-group')]"
                "[.//*[contains(normalize-space(.),'了承')]]"
                "//input[@type='checkbox']",
            ):
                found = self._find_elements_now(driver, By.XPATH, xp)
                if found:
                    boxes = found
                    break
            if boxes:
                break
            time.sleep(0.25)

        skip_tokens = (
            "メルマガ",
            "メールマガジン",
            "ニュースレター",
            "お知らせメール",
        )
        confirm_tokens = (
            "了承",
            "確認した",
            "同意",
            "承諾",
            "購入する",
            "理解した",
        )
        clicked = 0
        seen = set()
        for box in boxes:
            try:
                uid = id(box)
                if uid in seen:
                    continue
                seen.add(uid)
                if not box.is_displayed():
                    continue
                try:
                    if box.is_selected():
                        continue
                except Exception:
                    pass

                context = ""
                try:
                    label = box.find_element(By.XPATH, "./ancestor::label[1]")
                    context = (label.text or "").strip()
                except Exception:
                    pass
                if not context:
                    try:
                        area = box.find_element(
                            By.XPATH,
                            "./ancestor::tr[@irc='OptionArea' or "
                            "contains(@class,'optionArea')][1]",
                        )
                        context = (area.text or "").strip()[:800]
                    except Exception:
                        context = ""

                if any(tok in context for tok in skip_tokens):
                    continue
                # OptionArea 内默认勾选；区外仅勾选确认类文案
                in_option_area = False
                try:
                    box.find_element(
                        By.XPATH,
                        "./ancestor::tr[@irc='OptionArea' or "
                        "contains(@class,'optionArea')][1]",
                    )
                    in_option_area = True
                except Exception:
                    in_option_area = False
                if not in_option_area and not any(
                    tok in context for tok in confirm_tokens
                ):
                    continue

                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center', inline:'nearest'});",
                    box,
                )
                time.sleep(0.12)
                try:
                    driver.execute_script("arguments[0].click();", box)
                except Exception:
                    box.click()
                time.sleep(0.15)
                try:
                    still_off = not box.is_selected()
                except Exception:
                    still_off = True
                if still_off:
                    try:
                        label = box.find_element(By.XPATH, "./ancestor::label[1]")
                        driver.execute_script("arguments[0].click();", label)
                    except Exception:
                        try:
                            # 点旁边文案节点
                            txt = box.find_element(
                                By.XPATH,
                                "./following::*[contains(@class,'text-display')][1]",
                            )
                            driver.execute_script("arguments[0].click();", txt)
                        except Exception:
                            pass
                clicked += 1
                self.logger.info(
                    "乐天市场：已勾选确认复选框（%s）",
                    (context[:60].replace("\n", " ") if context else "OptionArea"),
                )
                time.sleep(0.2)
            except Exception as e:
                self.logger.debug("乐天市场：勾选确认复选框跳过: %s", e)
                continue

        if clicked:
            self.logger.info("乐天市场：共勾选卖家确认复选框 %s 项", clicked)
        return clicked

    def _clip_debug_text(self, text: str, limit: int) -> str:
        s = str(text or "")
        if len(s) <= limit:
            return s
        return s[:limit] + "\n...[truncated %s chars]" % (len(s) - limit)

    def _feishu_safe_page_html(self, html: str) -> str:
        """飞书 lark_md 会吃掉 HTML 标签，改成全角括号方便原样复制。"""
        return (
            (html or "")
            .replace("&", "＆")
            .replace("<", "＜")
            .replace(">", "＞")
        )

    def _capture_add_fail_page_dump(
        self,
        driver,
        product: Dict[str, Any],
        expected_products: List[Dict[str, Any]],
    ) -> str:
        """加购核验失败时抓当前 URL / 购物车数量 / 可见文案 / 关键 HTML。"""
        lines: List[str] = [
            "【加购失败页面快照】请整段复制给开发（HTML 里的＜＞即原标签）",
        ]
        url = ""
        title = ""
        try:
            url = str(driver.current_url or "").strip()
        except Exception:
            url = ""
        try:
            title = str(driver.title or "").strip()
        except Exception:
            title = ""
        product_url = str((product or {}).get("url") or "").strip()
        lines.append("current_url: %s" % url)
        lines.append("title: %s" % title)
        lines.append("order_url: %s" % product_url)
        lines.append(
            "expected_key: %s qty=%s"
            % (
                self._product_cart_key(product_url),
                (product or {}).get("quantity"),
            )
        )
        try:
            expected = self._expected_cart_quantities(expected_products)
        except Exception as e:
            expected = "err:%s" % e
        try:
            actual = self._actual_cart_quantities(driver)
        except Exception as e:
            actual = "err:%s" % e
        lines.append("cart_expected: %s" % expected)
        lines.append("cart_actual: %s" % actual)
        diagnosis = str(getattr(self, "_last_qty_fail_reason", "") or "").strip()
        if not diagnosis:
            diagnosis = self._diagnose_add_qty_fail(
                product, expected, actual, url
            )
        if diagnosis:
            lines.append("diagnosis: %s" % diagnosis)
            if not str(getattr(self, "_last_qty_fail_reason", "") or "").strip():
                self._last_qty_fail_reason = diagnosis

        snap = None
        try:
            snap = driver.execute_script(
                r"""
                function clip(s, n) {
                  s = String(s || '');
                  return s.length > n ? s.slice(0, n) + '...[truncated]' : s;
                }
                function vis(el) {
                  try { return !!(el && el.getClientRects && el.getClientRects().length); }
                  catch (e) { return false; }
                }
                var out = {h1: '', add_buttons: [], sku_text: [], cart_text: [],
                           body_text: '', html: '', markers: []};
                var h = document.querySelector('h1, .item_name, [class*="itemName"]');
                if (h) out.h1 = clip((h.innerText || '').replace(/\s+/g, ' '), 240);
                var btnSel = [
                  '#addToCartMainPcButton', '#addToCartFloatingPcButton',
                  '#purchaseProcedureMainPcButton',
                  '[irc="AddToCartPurchaseButtonFixed"] button',
                  '[irc="AddToCartPurchaseButtonFloating"] button',
                  'button[aria-label*="かご"]', 'button[aria-label*="購入手続き"]',
                  'button[aria-label="予約する"]'
                ];
                var seen = {};
                btnSel.forEach(function(sel) {
                  document.querySelectorAll(sel).forEach(function(el) {
                    var t = ((el.id || '') + ' | ' + (el.getAttribute('aria-label') || '')
                      + ' | ' + (el.innerText || '')).replace(/\s+/g, ' ').trim();
                    if (!t || seen[t]) return;
                    seen[t] = 1;
                    out.add_buttons.push({
                      text: clip(t, 120),
                      visible: vis(el),
                      html: clip(el.outerHTML || '', 500)
                    });
                  });
                });
                document.querySelectorAll('select, [class*="sku"], [class*="Sku"], [class*="inventory"]').forEach(function(el) {
                  if (out.sku_text.length >= 8) return;
                  var t = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
                  if (t) out.sku_text.push(clip(t, 160));
                });
                document.querySelectorAll(
                  'a[href*="/item/"], a[href*="item.rakuten"], [class*="cartItem"], [class*="CartItem"]'
                ).forEach(function(el) {
                  if (out.cart_text.length >= 16) return;
                  var t = (el.innerText || '').replace(/\s+/g, ' ').trim();
                  var href = el.getAttribute && el.getAttribute('href') || '';
                  if (t.length >= 4 && t.length <= 220)
                    out.cart_text.push(clip((href ? href + ' :: ' : '') + t, 240));
                });
                var body = '';
                try { body = (document.body && document.body.innerText) || ''; } catch (e) {}
                var compact = body.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n');
                ['かごに追加', '購入手続きへ', '予約する', '売り切れ', '在庫なし', 'カートに商品がありません',
                 'ログイン', 'この商品は購入できません', 'お取り扱いできません',
                 '在庫切れ', '予約商品', 'カートに入れる', '買い物かごに入れる'].forEach(function(m) {
                  if (body.indexOf(m) >= 0) out.markers.push(m);
                });
                out.body_text = clip(compact, 2200);
                var htmlTarget = document.querySelector(
                  '#cart, .cart-page, [id*="cartItem"], form[action*="cart"], '
                  + '[irc="AddToCartPurchaseButtonFixed"], #item, main'
                ) || document.body;
                if (htmlTarget && (htmlTarget.outerHTML || '').length < 400) {
                  var bigger = document.querySelector(
                    '#rakutenLimitedId_aroundCart, .normal-reserve-addToCartPurchaseButtonFixed, '
                    + '[class*="buyButton"], main, #item'
                  ) || document.body;
                  if ((bigger.outerHTML || '').length > (htmlTarget.outerHTML || '').length)
                    htmlTarget = bigger;
                }
                out.html = clip(htmlTarget && htmlTarget.outerHTML || '', 6500);
                return out;
                """
            )
        except Exception as e:
            lines.append("js_snap_err: %s" % e)

        if isinstance(snap, dict):
            if snap.get("h1"):
                lines.append("h1: %s" % snap.get("h1"))
            if snap.get("markers"):
                lines.append("markers: %s" % snap.get("markers"))
            btns = snap.get("add_buttons") or []
            if btns:
                lines.append("add_buttons:")
                for b in btns[:8]:
                    if isinstance(b, dict):
                        lines.append(
                            "  - vis=%s %s"
                            % (b.get("visible"), b.get("text") or "")
                        )
                        if b.get("html"):
                            lines.append(
                                "    html: %s"
                                % self._feishu_safe_page_html(str(b.get("html")))
                            )
            sku = snap.get("sku_text") or []
            if sku:
                lines.append("sku_text: %s" % " | ".join(str(x) for x in sku[:8]))
            cart_text = snap.get("cart_text") or []
            if cart_text:
                lines.append("cart_links:")
                for row in cart_text[:16]:
                    lines.append("  - %s" % row)
            if snap.get("body_text"):
                lines.append("----- body_text -----")
                lines.append(str(snap.get("body_text")))
            if snap.get("html"):
                lines.append("----- html -----")
                lines.append(self._feishu_safe_page_html(str(snap.get("html"))))

        dump = "\n".join(lines)
        dump = self._clip_debug_text(dump, 12000)
        self.logger.warning("乐天市场：加购失败页面快照\n%s", dump[:4000])
        return dump

    def _diagnose_add_qty_fail(
        self,
        product: Dict[str, Any],
        expected: Any,
        actual: Any,
        url: str,
    ) -> str:
        want = 1
        try:
            want = max(1, int((product or {}).get("quantity") or 1))
        except Exception:
            want = 1
        product_url = str((product or {}).get("url") or "").strip()
        key = self._product_cart_key(product_url)
        on_pdp = "item.rakuten.co.jp" in (url or "") and "cart.step" not in (url or "")
        if not actual or actual == "None" or (
            isinstance(actual, str) and actual.startswith("err:")
        ):
            if on_pdp:
                blank_reason = str(getattr(self, "_last_qty_fail_reason", "") or "")
                if "详情页白屏" in blank_reason:
                    return blank_reason
                return (
                    "仍停在详情页，加购未进入购物车"
                    "（可能无按钮、售罄、预约空壳或加购点击未生效）"
                )
            return "购物车核验为空 expected=%s" % expected
        got = 0
        if isinstance(actual, dict):
            try:
                got = int(self._lookup_cart_quantity(actual, key) or 0)
            except Exception:
                got = 0
        if got and got < want:
            return (
                "商品已在购物车但数量不足 actual=%s expected=%s。"
                "常见原因：购物车下拉上限，或二次加购不叠加件数。"
                % (got, want)
            )
        return "购物车核验未通过 expected=%s actual=%s" % (expected, actual)

    def _add_product_to_cart(
        self,
        driver,
        product: Dict[str, Any],
        expected_products: List[Dict[str, Any]],
    ) -> None:
        """加购商品。无「かごに追加」时点击「購入手続きへ」（等价加购）。"""
        product_url = str(product.get("url") or "").strip()
        self._remember_shop_cart_from_url(product_url)
        target_qty = max(1, int(product.get("quantity") or 1))
        product_key = self._product_cart_key(product_url)
        self._last_qty_fail_reason = ""
        self._qty_stall_count = 0

        # 1) 详情页尝试设数量后加购（固定 → 浮动）
        # 点过加购后只走 reconcile（购物车改数 / 逐件补加），不再用全量 qty 点第二次加购。
        any_clicked = False
        for prefer_fixed in (True, False):
            if any_clicked:
                break
            label = "固定区域" if prefer_fixed else "浮动区域"
            try:
                prepared_url = self._prepare_product_page(
                    driver,
                    product_url,
                    target_qty,
                    claim_coupon=prefer_fixed,
                    try_set_quantity=True,
                )
                # 详情页选定规格后，把带 variantId 的键写回商品，避免期望键无规格、购物车有规格
                stamped_key = self._product_cart_key(prepared_url)
                if stamped_key and stamped_key != product_key:
                    product["url"] = prepared_url
                    product_url = prepared_url
                    product_key = stamped_key
                self.logger.info(
                    "乐天市场：尝试主加购方式：%s（かごに追加 / 予約する / 購入手続きへ）",
                    label,
                )
                self._click_add_and_confirm(driver, prefer_fixed, target_qty)
                any_clicked = True
                if self._reconcile_product_quantity(
                    driver, product_url, product_key, target_qty, expected_products
                ):
                    return
            except Exception as e:
                self.logger.warning("乐天市场：%s加购尝试失败: %s", label, e)
                if "详情页白屏" in str(e):
                    self._last_qty_fail_reason = str(e)
                # 书店跳转无法用市场按钮加购，不必再试浮动区域
                if "乐天书店" in str(e):
                    raise

        # 2) 已加进车但数量不够时，最后再兜底一次（避免浮动按钮找不到就整单失败）
        if any_clicked and self._reconcile_product_quantity(
            driver, product_url, product_key, target_qty, expected_products
        ):
            return

        dump = self._capture_add_fail_page_dump(driver, product, expected_products)
        reason = str(getattr(self, "_last_qty_fail_reason", "") or "").strip()
        if not reason:
            reason = "固定区域及浮动区域加购后，购物车均未核验到预期商品"
        raise RakutenAddCartVerifyFailed(reason, dump=dump)

    def _try_claim_coupon(self, driver) -> None:
        """领券默认关闭。历史逻辑保留但不执行，避免打开券页拖慢整单。"""
        if self.ri_cfg.get("coupon_claim_enabled", False) is not True:
            return
        # 以下仅在显式开启 coupon_claim_enabled=true 时执行。
        coupon_links = self._find_elements_now(
            driver,
            By.CSS_SELECTOR,
            '.sale_desc a[href*="coupon"], a[href*="coupon.rakuten.co.jp"]',
        )
        for link in coupon_links:
            original_handle = None
            try:
                href = (link.get_attribute("href") or "").strip()
                if not href:
                    continue
                self._random_pre_click_wait("领取图片优惠券")
                original_handle = driver.current_window_handle
                original_handles = set(driver.window_handles)
                driver.execute_script("window.open(arguments[0], '_blank');", href)
                WebDriverWait(driver, 8).until(
                    lambda d: len(set(d.window_handles) - original_handles) > 0
                )
                new_handle = next(iter(set(driver.window_handles) - original_handles))
                driver.switch_to.window(new_handle)
                time.sleep(float(self.ri_cfg.get("wait_after_coupon_click_seconds", 1.5)))
                page_text = driver.find_element(By.TAG_NAME, "body").text
                success_texts = (
                    "クーポンを獲得しました",
                    "獲得済み",
                    "クーポン獲得済み",
                    "このクーポンは獲得済みです",
                )
                verified = any(
                    text in page_text
                    for text in success_texts
                )
                if not verified:
                    claim_targets = self._find_elements_now(
                        driver,
                        By.XPATH,
                        "//button[contains(., 'クーポンを獲得') or contains(., '獲得する')]"
                        "|//a[contains(., 'クーポンを獲得') or contains(., '獲得する')]",
                    )
                    for target in claim_targets:
                        if target.is_displayed() and target.is_enabled():
                            driver.execute_script("arguments[0].click();", target)
                            time.sleep(
                                float(
                                    self.ri_cfg.get(
                                        "wait_after_coupon_click_seconds", 1.5
                                    )
                                )
                            )
                            page_text = driver.find_element(By.TAG_NAME, "body").text
                            verified = any(text in page_text for text in success_texts)
                            break
                driver.close()
                driver.switch_to.window(original_handle)
                # 领券可能把详情页弄到后台；回到原页再继续加购。
                try:
                    if "item.rakuten.co.jp" not in (driver.current_url or "").lower():
                        driver.switch_to.window(original_handle)
                except Exception:
                    pass
                if verified:
                    self.logger.info("乐天市场：图片优惠券领取状态已确认")
                else:
                    self.logger.warning(
                        "乐天市场：已打开图片优惠券页面，但未识别到领取成功文本"
                    )
                return
            except Exception as e:
                try:
                    if len(driver.window_handles) > 1:
                        driver.close()
                    if original_handle:
                        driver.switch_to.window(original_handle)
                except Exception:
                    pass
                self.logger.warning("乐天市场：图片优惠券领取失败: %s", e)

        xpaths = [
            "//button[contains(@aria-label, 'クーポン')]",
            "//button[contains(., 'クーポンを獲得')]",
            "//button[contains(., '獲得する')]",
            "//a[contains(., 'クーポン') and contains(., '獲得')]",
        ]
        for xp in xpaths:
            try:
                for el in self._find_elements_now(driver, By.XPATH, xp):
                    if not el.is_displayed():
                        continue
                    self._random_pre_click_wait("领取优惠券")
                    driver.execute_script("arguments[0].click();", el)
                    time.sleep(float(self.ri_cfg.get("wait_after_coupon_click_seconds", 1.5)))
                    self._dismiss_interruptions(driver, timeout=2.0)
                    self.logger.info("乐天市场：已尝试领取优惠券")
                    return
            except Exception:
                continue
        self.logger.warning("乐天市场：未找到可点击的优惠券领取按钮（已跳过，继续流程）")

    def _parse_confirm_page_lines(self, driver) -> List[Tuple[int, int]]:
        """确认页：按 #items-in-order-section 内商品块顺序解析 (单价, 数量)。"""
        rows: List[Tuple[int, int]] = []
        section_sel = (self.ri_cfg.get("confirm_items_section_css") or "#items-in-order-section").strip()
        try:
            section = driver.find_element(By.CSS_SELECTOR, section_sel)
            blocks = section.find_elements(
                By.XPATH,
                ".//div[contains(@class,'background-layer')]/ancestor::div[contains(@class,'block--')][1]",
            )
        except Exception:
            blocks = []
        if not blocks:
            try:
                blocks = driver.find_elements(
                    By.CSS_SELECTOR,
                    "%s .number-display--3UwWM" % section_sel,
                )
            except Exception:
                blocks = []

        if blocks and blocks[0].tag_name.lower() == "div" and "number-display" in (
            blocks[0].get_attribute("class") or ""
        ):
            for nd in blocks:
                try:
                    price = _pick_row_yen_amount(nd.text or "") or _parse_yen_int(nd.text or "")
                    rows.append((price, 1))
                except Exception:
                    rows.append((0, 1))
            return rows

        for block in blocks:
            price = 0
            num = 1
            try:
                nd = block.find_element(By.CSS_SELECTOR, ".number-display--3UwWM")
                price = _pick_row_yen_amount(nd.text or "") or _parse_yen_int(nd.text or "")
            except Exception:
                pass
            try:
                sel = block.find_element(By.CSS_SELECTOR, "select.select--3Nrso")
                opt = sel.find_element(By.CSS_SELECTOR, "option[selected]")
                num = int(opt.get_attribute("value") or opt.text or "1")
            except Exception:
                try:
                    num = int(
                        re.sub(
                            r"[^\d]",
                            "",
                            block.find_element(By.CSS_SELECTOR, "select.select--3Nrso").get_attribute("value")
                            or "1",
                        )
                        or "1"
                    )
                except Exception:
                    num = 1
            if num <= 0:
                num = 1
            rows.append((price, num))
        return rows

    def _parse_shop_owned_confirm_totals(self, driver) -> Optional[Tuple[int, int, int]]:
        """楽天ビック确认页：#confirm_sub_total / #confirm_total_amount / 送料無料。"""
        try:
            info = driver.execute_script(
                """
                function yenById(id) {
                  var el = document.getElementById(id);
                  if (!el) return 0;
                  var t = (el.innerText || el.textContent || '').replace(/[^0-9]/g, '');
                  return t ? parseInt(t, 10) : 0;
                }
                var sub = yenById('confirm_sub_total') || yenById('confirm_sub_total_sp');
                var total = yenById('confirm_total_amount') || yenById('confirm_total_amount_sp');
                var shipEl = document.getElementById('confirm_shipping')
                  || document.getElementById('confirm_shipping_sp');
                var shipText = shipEl ? (shipEl.innerText || shipEl.textContent || '') : '';
                var free = shipText.indexOf('送料無料') >= 0;
                var shipYen = 0;
                if (!free) {
                  var st = (shipText || '').replace(/[^0-9]/g, '');
                  if (st) shipYen = parseInt(st, 10);
                }
                var hasBtn = !!document.getElementById('order_confirm');
                return {sub: sub, total: total, free: free, shipYen: shipYen, hasBtn: hasBtn};
                """
            )
        except Exception:
            return None
        if not isinstance(info, dict):
            return None
        if not info.get("hasBtn") and not info.get("sub") and not info.get("total"):
            return None
        goods = int(info.get("sub") or 0)
        total = int(info.get("total") or 0) or goods
        if goods <= 0:
            goods = total
        if goods <= 0 or total <= 0:
            return None
        operate = 0 if info.get("free") else int(info.get("shipYen") or 0)
        if total > 0 and goods > 0:
            operate = total - goods
        self.logger.info(
            "乐天市场：独立店确认页金额 goods=%s operate=%s total=%s",
            goods,
            operate,
            total,
        )
        return goods, operate, total

    def _parse_confirm_totals(self, driver) -> Tuple[int, int, int]:
        """
        返回 (goods_fee, operate_fee, total)。

        页面常见：小計 / 送料 / クーポン・ポイント / 支払い金額。
        后端 checkCart 要求 GoodsFee + OperateFee == Total。
        OperateFee 最终一律用 Total - GoodsFee，避免把电话号/积分文案误当成运费或优惠。
        """
        shop_confirm = self._parse_shop_owned_confirm_totals(driver)
        if shop_confirm and shop_confirm[0] > 0 and shop_confirm[2] > 0:
            return shop_confirm
        goods_fee = shipping = total = 0
        coupon = 0

        def _row_amount(label: str, *, exact: bool = True) -> Tuple[int, bool]:
            try:
                if exact:
                    xp = (
                        "//span[normalize-space()='%s']"
                        "/ancestor::div[contains(@class,'flex-row')][1]"
                        % label
                    )
                else:
                    xp = (
                        "//span[contains(normalize-space(),'%s')]"
                        "/ancestor::div[contains(@class,'flex-row')][1]"
                        % label
                    )
                row = driver.find_element(By.XPATH, xp)
                txt = row.text or ""
                if label == "送料" and "送料無料" in txt:
                    return 0, True
                # 只信任行内价格节点，避免整行混入电话/地址
                try:
                    for sel in (
                        ".number-display--3UwWM",
                        ".number-display--1oihd",
                        "[class*='number-display']",
                    ):
                        els = row.find_elements(By.CSS_SELECTOR, sel)
                        for el in els:
                            v = _pick_row_yen_amount(el.text or "")
                            if v > 0:
                                return v, True
                            # 送料免费常见显示 0
                            if label == "送料" and _parse_yen_int(el.text or "") == 0:
                                return 0, True
                except Exception:
                    pass
                # 整行兜底也先去电话噪声
                return _pick_row_yen_amount(txt), True
            except Exception:
                return 0, False

        v, ok = _row_amount("小計")
        if ok:
            goods_fee = v
        v, ok = _row_amount("送料")
        if ok:
            shipping = v

        # 优惠项：避免用过于宽泛的「ポイント」（会误伤获得积分/说明文案）
        for label, exact in (
            ("クーポン利用", True),
            ("クーポン", True),
            ("ポイント利用", True),
            ("値引き", True),
            ("割引", True),
        ):
            try:
                amt, found = _row_amount(label, exact=exact)
                if found and amt > 0:
                    coupon = amt
                    self.logger.info("乐天市场：确认页优惠项 %s = %s", label, amt)
                    break
            except Exception:
                continue

        try:
            el = driver.find_element(
                By.CSS_SELECTOR,
                ".number-display--1oihd .value--21p0x, div.number-display--1oihd div.value--21p0x",
            )
            total = _pick_row_yen_amount(el.text or "") or _parse_yen_int(el.text or "")
        except Exception:
            pass
        if total <= 0:
            v, ok = _row_amount("支払い金額")
            if ok:
                total = v

        if goods_fee <= 0 and total > 0:
            goods_fee = max(0, total - shipping + coupon)

        # 关键：运费差额 = 实付 - 商品小计（优惠自然体现为 0 或负数）
        # 不再用「送料 - 误解析的电话号」去减，避免 OperateFee=-8884 这类脏值
        if total > 0 and goods_fee > 0:
            operate_fee = total - goods_fee
        else:
            operate_fee = int(shipping) - int(coupon)

        # 合理性兜底：若仍异常且能拿到送料，用送料-优惠再对齐一次
        if total > 0 and goods_fee > 0 and abs(operate_fee) > max(total, goods_fee):
            self.logger.warning(
                "乐天市场：OperateFee 异常(%s)，回退 shipping-coupon (%s-%s)",
                operate_fee,
                shipping,
                coupon,
            )
            operate_fee = int(shipping) - int(coupon)
            if goods_fee + operate_fee != total:
                operate_fee = total - goods_fee

        self.logger.info(
            "乐天市场：确认页金额 goods=%s operate=%s total=%s (shipping=%s coupon=%s)",
            goods_fee,
            operate_fee,
            total,
            shipping,
            coupon,
        )
        return goods_fee, operate_fee, total

    def _build_check_cart_goods_list(
        self,
        cart_products: List[Dict[str, Any]],
        page_lines: List[Tuple[int, int]],
        driver,
    ) -> Tuple[List[Dict[str, Any]], int, int, int]:
        store = self._store_name()
        goods_list: List[Dict[str, Any]] = []
        grouped: List[Dict[str, Any]] = []
        group_by_key: Dict[str, Dict[str, Any]] = {}
        for p in cart_products:
            no = self._line_no_for_check_cart(p)
            if not no:
                continue
            key = self._product_cart_key(str(p.get("url") or "")) or ("no:" + no)
            try:
                expected_num = max(1, int(p.get("quantity") or 1))
            except Exception:
                expected_num = 1
            if key in group_by_key:
                group_by_key[key]["quantity"] += expected_num
                continue
            group = {
                "key": key,
                "no": no,
                "quantity": expected_num,
                "product": p,
            }
            group_by_key[key] = group
            grouped.append(group)

        if page_lines and len(page_lines) != len(grouped):
            raise RuntimeError(
                "结算页商品行数与按 URL+variantId 聚合后的接口商品数不一致: 页面=%s, 接口=%s"
                % (len(page_lines), len(grouped))
            )

        for i, group in enumerate(grouped):
            p = group["product"]
            no = str(group["no"])
            expected_num = int(group["quantity"])
            if i < len(page_lines):
                price, num = page_lines[i]
                if num != expected_num:
                    raise RuntimeError(
                        "结算页商品数量不一致: key=%s, 页面=%s, 接口聚合=%s"
                        % (group["key"], num, expected_num)
                    )
            else:
                try:
                    price = int(round(float(p.get("price") or 0)))
                except Exception:
                    price = 0
                num = expected_num
            if num <= 0:
                num = 1
            goods_list.append({"No": no, "Num": num, "StoreName": store, "Price": price})

        goods_fee, operate_fee, total = self._parse_confirm_totals(driver)
        if not goods_list:
            return [], total, goods_fee, operate_fee
        computed = sum(int(x["Price"]) * int(x["Num"]) for x in goods_list)
        if goods_fee <= 0 and computed > 0:
            goods_fee = computed
        if total <= 0 and computed > 0:
            total = computed + operate_fee
        return goods_list, total, goods_fee, operate_fee

    def _cart_purchase_block_reason(self, driver) -> str:
        """
        购物车数量可能与订单一致，但店铺限购仍会禁用「購入手続き」。
        典型文案：注文個数が購入可能数を超えております。
        INITIAL_STATE：shopItemSubtotals.*.enablePurchase === false
        """
        hints: List[str] = []
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        limit_kw = (
            self.ri_cfg.get("cart_purchase_limit_text")
            or "注文個数が購入可能数を超えております"
        ).strip()
        if limit_kw and limit_kw in src:
            hints.append(limit_kw)

        # 页面警告条 / role=alert
        try:
            for el in self._find_elements_now(
                driver, By.CSS_SELECTOR, '[role="alert"], .container-warning--3r5zm'
            ):
                try:
                    if not el.is_displayed():
                        continue
                    t = (el.text or "").strip()
                except Exception:
                    continue
                if t and ("購入可能" in t or "注文個数" in t or "超えて" in t):
                    if t not in hints:
                        hints.append(t[:120])
        except Exception:
            pass

        # enablePurchase=false（任一店铺）
        try:
            blocked = driver.execute_script(
                """
                try {
                  var st = window.__INITIAL_STATE__ || {};
                  var subs = st.shopItemSubtotals || {};
                  var out = [];
                  Object.keys(subs).forEach(function(k) {
                    var s = subs[k] || {};
                    if (s.enablePurchase === false) out.push(String(k));
                  });
                  return out;
                } catch (e) { return []; }
                """
            )
            if blocked:
                hints.append("enablePurchase=false shops=%s" % ",".join(map(str, blocked)))
        except Exception:
            pass

        # 按钮存在但 disabled
        seen_disabled = False
        try:
            for b in self._iter_visible_cart_checkout_buttons(driver):
                try:
                    disabled = bool(b.get_attribute("disabled"))
                    aria_dis = (b.get_attribute("aria-disabled") or "").lower()
                    cls = (b.get_attribute("class") or "").lower()
                    if (
                        disabled
                        or aria_dis in ("true", "1")
                        or "button-disabled" in cls
                        or "type-primary-disabled" in cls
                    ):
                        seen_disabled = True
                        break
                except Exception:
                    continue
        except Exception:
            pass
        if seen_disabled:
            hints.append("「購入手続き」按钮已禁用")

        if not hints:
            return ""
        # 有限购文案或明确 enablePurchase=false 时视为限购阻断
        if any(
            ("購入可能" in h)
            or ("注文個数" in h)
            or ("超えて" in h)
            or h.startswith("enablePurchase=false")
            for h in hints
        ):
            return "购物车限购无法结算: " + "；".join(hints[:3])
        if seen_disabled:
            return "购物车「購入手続き」不可点击: " + "；".join(hints[:3])
        return ""

    def _ichiba_confirm_limit_reason(self, driver) -> str:
        src = ""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        keys = (
            "ご注文可能な個数に制限",
            "購入可能な個数を超えて",
            "注文個数が購入可能数を超えております",
            "個数に制限のある商品",
            "購入可能な数量に限り",
        )
        hits = [k for k in keys if k in src]
        if not hits:
            return ""
        return "限购商品已达上限: " + "；".join(hits[:3])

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
            human_reason="乐天市场限购自动删单失败，请人工处理。",
            user_log=LIMIT_CANCEL_USER_LOG,
            ticket_on_success=True,
        )

    @staticmethod
    def _is_cart_qty_cap_fail(err_text: str, dump: str = "") -> bool:
        blob = "%s\n%s" % (err_text or "", dump or "")
        keys = (
            "购物车数量上限",
            "属库存/店铺限购",
            "二次加购不叠加件数",
            "商品已在购物车但数量不足",
        )
        return any(k in blob for k in keys)

    def _stock_qty_user_texts(
        self, product: Dict[str, Any], err_text: str, dump: str = ""
    ) -> Tuple[str, str]:
        """返回 (用户订单日志, 工单首句)。"""
        want = 1
        try:
            want = max(1, int((product or {}).get("quantity") or 1))
        except Exception:
            want = 1
        blob = "%s\n%s" % (err_text or "", dump or "")
        got = 0
        m = re.search(r"数量上限为\s*(\d+)", blob)
        if m:
            got = int(m.group(1))
        if not got:
            m = re.search(r"actual\s*=\s*(\d+)", blob)
            if m:
                got = int(m.group(1))
        if not got:
            m = re.search(r"当前=(\d+)", blob)
            if m:
                got = int(m.group(1))
        url = str((product or {}).get("url") or "").strip()
        if got > 0:
            ticket = (
                "该店铺当前最多可买 %s 件，订单需要 %s 件，无法按原数量购买。"
                "建议按实际可买数量下单，可尝试分多笔下单。"
                % (got, want)
            )
            user_log = (
                "该商品店铺当前最多可买 %s 件（订单要 %s 件），无法按原数量下单。"
                "建议按实际可买数量下单，或拆成多笔订单。"
                % (got, want)
            )
        else:
            ticket = LIMIT_CANCEL_TICKET
            user_log = LIMIT_CANCEL_USER_LOG
        if url:
            ticket = "%s 商品：%s" % (ticket, url)
        return user_log[:500], ticket

    def _handle_stock_qty_limit_cancel(
        self,
        order: Dict[str, Any],
        product: Dict[str, Any],
        err_text: str,
        dump: str = "",
    ) -> None:
        user_log, ticket = self._stock_qty_user_texts(product, err_text, dump)
        msgs = [ticket]
        if err_text:
            msgs.append(err_text)
        auto_cancel_and_notify(
            order,
            self.config,
            msgs,
            reason=STOCK_QTY_CANCEL_REASON,
            feishu_notifier=self.feishu_notifier,
            logger=self.logger,
            ticket_creator=self.ticket_creator,
            human_reason="乐天市场库存/件数不足自动删单失败，请人工处理。",
            user_log=user_log,
            ticket_on_success=True,
        )

    def _shop_checkout(self, driver) -> None:
        self._ensure_cart_page(driver, quick=False)
        self._dismiss_interruptions(driver)
        # 改数后可能短暂禁用，先等一轮；若仍因限购禁用则明确失败
        self._wait_cart_update_settled(driver, timeout=8.0)
        block = self._cart_purchase_block_reason(driver)
        if block:
            raise RuntimeError(block)
        target = None
        for b in self._iter_visible_cart_checkout_buttons(driver):
            try:
                if b.is_enabled():
                    target = b
                    break
            except Exception:
                continue
        if target is None:
            # 再读一次限购原因，避免误报「未找到」
            block2 = self._cart_purchase_block_reason(driver)
            if block2:
                raise RuntimeError(block2)
            raise RuntimeError("购物车页未找到店铺「購入手続き」按钮")
        self._random_pre_click_wait("购物车購入手続き")
        driver.execute_script("arguments[0].click();", target)
        time.sleep(float(self.ri_cfg.get("wait_after_shop_checkout_seconds", 4)))
        try:
            self._handle_additional_member_profile_if_present(driver, timeout=6.0)
        except Exception as e:
            self.logger.debug("乐天市场：结算后会员信息页异常（忽略）: %s", e)
        wait_login = 8.0 if (getattr(self, "_last_shop_cart_url", "") or "") else 1.0
        self._ensure_session_after_action(wait_seconds=wait_login)
        try:
            self._handle_additional_member_profile_if_present(driver, timeout=6.0)
        except Exception as e:
            self.logger.debug("乐天市场：登录后会员信息页异常（忽略）: %s", e)
        # 药品确认页也可能出现在「購入手続き」之后
        try:
            self._handle_medicine_confirmation_page(driver, timeout=8.0)
        except Exception as e:
            self.logger.debug("乐天市场：结算后药品确认页异常（忽略）: %s", e)
        # 偶发中间页：お届け先 → 点「次へ」进入注文確認
        self._pass_delivery_address_step_if_present(driver)

    def _is_delivery_address_step(self, driver) -> bool:
        """
        购物车「購入手続き」后偶发的お届け先选择页。
        特征：进度/标题含お届け先，有「次へ」，且尚无「注文を確定する」。
        """
        # 已到确认页则不是中间页
        for el in self._find_elements_now(
            driver,
            By.CSS_SELECTOR,
            'button[aria-label="注文を確定する"], .commit-order-button button, #order_confirm',
        ):
            try:
                if el.is_displayed():
                    return False
            except Exception:
                continue

        has_next = False
        for el in self._find_next_step_buttons(driver):
            try:
                if el.is_displayed() and el.is_enabled():
                    has_next = True
                    break
            except Exception:
                continue
        if not has_next:
            return False

        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        markers = (
            "お届け先",
            "デフォルトのお届け先",
            "別の住所に送る",
            "別のお届け先に送る",
            "お支払い・お届け",
        )
        if any(m in src for m in markers):
            return True

        # 标题节点兜底
        for el in self._find_elements_now(
            driver,
            By.XPATH,
            "//*[self::h1 or self::h2 or self::h3]"
            "[contains(normalize-space(.),'お届け先')]",
        ):
            try:
                if el.is_displayed():
                    return True
            except Exception:
                continue
        return False

    def _find_next_step_buttons(self, driver):
        found = []
        cfg_sel = (self.ri_cfg.get("delivery_next_button_css") or "").strip()
        if cfg_sel:
            try:
                found.extend(self._find_elements_now(driver, By.CSS_SELECTOR, cfg_sel))
            except Exception:
                pass
        for sel in (
            'button[aria-label="次へ"]',
            'button[aria-label*="次へ"]',
        ):
            try:
                found.extend(self._find_elements_now(driver, By.CSS_SELECTOR, sel))
            except Exception:
                pass
        # 文案精确匹配，避免误点其它按钮
        for el in self._find_elements_now(
            driver,
            By.XPATH,
            "//button[normalize-space(.)='次へ' or @aria-label='次へ' "
            "or normalize-space(.)='次へ進む']",
        ):
            found.append(el)
        # 去重
        uniq = []
        seen = set()
        for el in found:
            try:
                key = id(el)
                if key in seen:
                    continue
                seen.add(key)
                uniq.append(el)
            except Exception:
                continue
        return uniq

    def _pass_delivery_address_step_if_present(self, driver) -> bool:
        """
        若当前为お届け先中间页，点击「次へ」进入注文確認。
        默认地址通常已勾选，无需改选。返回是否点击过。
        """
        max_rounds = int(self.ri_cfg.get("delivery_address_step_max_rounds", 2) or 2)
        clicked_any = False
        for round_idx in range(max(1, max_rounds)):
            if not self._is_delivery_address_step(driver):
                if round_idx == 0:
                    self.logger.debug("乐天市场：未出现お届け先中间页，继续确认流程")
                break

            next_btn = None
            for el in self._find_next_step_buttons(driver):
                try:
                    if el.is_displayed() and el.is_enabled():
                        text = ((el.text or "") + " " + (el.get_attribute("aria-label") or "")).strip()
                        if "次へ" in text or (el.get_attribute("aria-label") or "").strip() == "次へ":
                            next_btn = el
                            break
                except Exception:
                    continue
            if next_btn is None:
                # 严格按可见红钮文案再找一次
                for el in self._find_elements_now(
                    driver,
                    By.XPATH,
                    "//button[contains(normalize-space(.),'次へ')]",
                ):
                    try:
                        if el.is_displayed() and el.is_enabled():
                            next_btn = el
                            break
                    except Exception:
                        continue
            if next_btn is None:
                self.logger.warning("乐天市场：检测到お届け先页但未找到「次へ」按钮")
                break

            self.logger.info(
                "乐天市场：检测到お届け先中间页，点击「次へ」（第 %s 次）",
                round_idx + 1,
            )
            self._random_pre_click_wait("お届け先次へ")
            try:
                driver.execute_script("arguments[0].click();", next_btn)
            except Exception:
                next_btn.click()
            clicked_any = True
            time.sleep(
                float(self.ri_cfg.get("wait_after_delivery_next_seconds", 3) or 3)
            )
            self._ensure_session_after_action(wait_seconds=1.0)
            self._dismiss_interruptions(driver, timeout=2.0)

        return clicked_any

    def _is_order_success_page(self, driver) -> bool:
        """
        确认页正文里也会出现「注文完了」（积分/延保说明），不能单独用该词判断成功。
        成功页以感谢文案或「注文番号 + 注文番号样式单号」为准，且确认按钮应已消失。
        """
        # 选项弹窗未消时绝不能当成功（否则会误以为已点注文確定）
        try:
            if self._has_blocking_confirm_modal(driver):
                return False
        except Exception:
            pass

        src = driver.page_source or ""
        success_kw = (
            self.ri_cfg.get("success_page_text") or "ご注文ありがとうございます"
        ).strip()
        if success_kw and success_kw in src:
            return True

        # 仍停在确认页：可见「注文を確定する」则未完成。
        for el in self._find_elements_now(
            driver,
            By.CSS_SELECTOR,
            'button[aria-label="注文を確定する"], .commit-order-button button, #order_confirm',
        ):
            try:
                if el.is_displayed():
                    return False
            except Exception:
                continue

        if "注文番号" not in src:
            return False
        return bool(_ORDER_NO_RE.search(src))

    @staticmethod
    def _extract_purchase_no(driver) -> str:
        try:
            m = _ORDER_NO_RE.search(driver.page_source or "")
            if m:
                return m.group(0)
        except Exception:
            pass
        return ""

    def _build_books_handoff_config(self) -> Dict[str, Any]:
        """
        市场→书店：只切换浏览器下单流程。
        后台回调身份必须仍用拉单站（PcMark/StoreName/CreditCard/截图目录），
        绝不可改成独立书店站 rakuten_books / 乐天书店。
        """
        cfg = dict(self.config)
        rb = dict(cfg.get("rakuten_books") or {})
        api = dict(cfg.get("order_api") or {})
        ichiba_store = _cfg_text(self.ri_cfg.get("store_name"), default="乐天市场")
        ichiba_pc_mark = _cfg_text(api.get("pc_mark"), default="rakuten")
        ichiba_card = _cfg_text(
            self.ri_cfg.get("add_no_credit_card"),
            (cfg.get("payment") or {}).get("add_no_credit_card"),
            default="8828",
        )
        # 锁定拉单站身份（转书店仅换流程，不换站点回调身份）
        api["pc_mark"] = ichiba_pc_mark
        if not (api.get("upload_folder") or "").strip():
            api["upload_folder"] = "/rakutenscreen"
        rb["store_name"] = ichiba_store
        rb["add_no_credit_card"] = ichiba_card
        rb["handoff_from_ichiba"] = True
        rb["pull_pc_mark"] = ichiba_pc_mark
        rb["pull_store_name"] = ichiba_store
        rb["pull_credit_card"] = ichiba_card
        # 转交时验签/Mark 失败可继续；商品信息不一致仍由书店硬停止，禁止点确定
        rb.setdefault("commit_even_if_check_cart_fails", True)
        rb.setdefault(
            "purchase_url_template",
            "https://books.rakuten.co.jp/mypage/delivery/status?order_number={purchase_no}",
        )
        pay = dict(cfg.get("payment") or {})
        pay["add_no_credit_card"] = ichiba_card
        cfg["payment"] = pay
        cfg["order_api"] = api
        cfg["rakuten_books"] = rb
        self.logger.info(
            "乐天市场→书店转交（仅流程）：PcMark=%s StoreName=%s CreditCard=%s "
            "upload_folder=%s commit_even_if_check_cart_fails=%s",
            ichiba_pc_mark,
            ichiba_store,
            ichiba_card,
            api.get("upload_folder") or "",
            rb.get("commit_even_if_check_cart_fails"),
        )
        return cfg

    def _handoff_to_books_processor(
        self, order: Dict[str, Any], products: List[Dict[str, Any]]
    ) -> Tuple[bool, Dict[str, Any]]:
        """全部为书店商品时，转交乐天书店全流程（同账号、同浏览器）。"""
        from src.order.rakuten_books_processor import (
            RakutenBooksOrderProcessor,
            normalize_rakuten_books_product_url,
        )

        normalized: List[Dict[str, Any]] = []
        for p in products:
            row = dict(p)
            row["url"] = normalize_rakuten_books_product_url(str(p.get("url") or ""))
            normalized.append(row)
        merged = self._merge_duplicate_products(normalized)
        order_id = order.get("order_id", "未知")
        self.logger.info(
            "乐天市场：订单 %s 识别为乐天书店商品，转交书店流程（同浏览器，合并后 %s 种）",
            order_id,
            len(merged),
        )
        handoff_cfg = self._build_books_handoff_config()
        rb = handoff_cfg.get("rakuten_books") or {}
        order2 = dict(order)
        order2["products"] = merged
        # 订单级锁定：后续 addNo / updateGoodsNo 优先读此快照，避免误用书店站默认
        order2["_pull_site"] = {
            "pc_mark": _cfg_text(rb.get("pull_pc_mark"), default="rakuten"),
            "store_name": _cfg_text(rb.get("pull_store_name"), default="乐天市场"),
            "credit_card": _cfg_text(rb.get("pull_credit_card"), default="8828"),
        }
        books = RakutenBooksOrderProcessor(handoff_cfg, self.browser_manager)
        return books.process_order(order2)

    def process_order(self, order: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        order_id = order.get("order_id", "未知")
        products: List[Dict[str, Any]] = order.get("products") or []
        self._checkout_credit_last4 = ""
        self.logger.info("乐天市场：开始处理订单 %s，商品数 %s", order_id, len(products))
        if not products:
            return False, self._make_summary(order, failure_reason="订单无商品")

        url_products = [
            p for p in products if (p.get("url") or "").strip()
        ]
        books_products = [
            p
            for p in url_products
            if is_rakuten_books_product_url((p.get("url") or "").strip())
            or is_rakuten_books_product_url(
                self._direct_product_url((p.get("url") or "").strip())
            )
        ]
        non_books_products = [
            p
            for p in url_products
            if p not in books_products
        ]

        # 整单均为书店商品：同账号转交书店全流程
        if books_products and not non_books_products:
            return self._handoff_to_books_processor(order, books_products)

        # 市场+书店混单：购物车体系不同，无法一单自动完成
        if books_products and non_books_products:
            msg = (
                "乐天市场订单同时含市场商品与书店商品，无法自动混下，请人工拆单处理。"
            )
            details = [
                "书店链接: %s" % ((p.get("url") or "").strip())
                for p in books_products[:5]
            ]
            self.logger.warning("%s %s", msg, details)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg] + details,
                    user_id=order.get("user_id"),
                    extra="乐天市场 adapter=rakuten，已跳过本单并继续后续订单。",
                )
            except Exception:
                pass
            return False, self._make_summary(
                order, failure_reason=msg, runner_pause_requested=False
            )

        cart_products: List[Dict[str, Any]] = []
        for p in products:
            if not (p.get("url") or "").strip():
                self.logger.warning(
                    "乐天市场：跳过无 GoodsUrl 的商品 goods_no=%s",
                    p.get("goods_no"),
                )
                continue
            cart_products.append(p)
        if not cart_products:
            return False, self._make_summary(order, failure_reason="订单无有效商品链接（GoodsUrl）")

        if not str(order.get("secret") or "").strip():
            self.logger.warning(
                "乐天市场：订单 %s 无 secret，后续回调验签可能失败",
                order_id,
            )

        driver = self.browser_manager.get_driver()
        use_curl = (self.config.get("order_api") or {}).get("use_curl_for_order_api", True)

        try:
            driver = self.browser_manager.ensure_alive(restart_if_dead=True)
        except Exception as e:
            msg = "浏览器窗口不可用，无法继续: %s" % e
            self.logger.error("乐天市场：%s order=%s", msg, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天市场：Chrome 窗口已关闭，请检查浏览器后重试。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        try:
            self._ensure_rakuten_session(resume_url=self._default_cart_url())
        except RakutenLoginError as e:
            msg = "乐天登录失败: %s" % e
            self.logger.error("乐天市场：%s order=%s", msg, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天市场：请检查 login.password 或手动完成登录后重试。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        self._last_shop_cart_url = ""
        for p in cart_products:
            self._remember_shop_cart_from_url(str(p.get("url") or ""))
        try:
            self._clear_cart(driver, cart_products)
        except Exception as e:
            msg = "清空购物车失败: %s" % e
            self.logger.error("乐天市场：%s order=%s", msg, order_id)
            return False, self._make_summary(order, failure_reason=msg)

        verified_products: List[Dict[str, Any]] = []
        missing_gno_notified = False
        # 先按 URL+规格合并，详情页一次写入总数量再加购（25 行重复可降到约 6 次）。
        add_groups = self._merge_duplicate_products(cart_products)
        for idx, product in enumerate(add_groups, 1):
            purl = (product.get("url") or "").strip()
            qty = int(product.get("quantity") or 1)
            source_lines: List[Dict[str, Any]] = list(
                product.get("_source_lines") or [product]
            )
            for line in source_lines:
                gid, gno = self._api_goods_id_and_no(line)
                if not gid:
                    msg = (
                        "订单商品缺少 GoodsId（getOrderListSimple List） "
                        "goods_id=%r goods_no=%r"
                        % (gid, gno)
                    )
                    self.logger.error("乐天市场：%s order=%s", msg, order_id)
                    try:
                        self.feishu_notifier.notify_order_issue(
                            str(order_id),
                            [msg],
                            user_id=order.get("user_id"),
                            extra="乐天市场：接口 List 缺 GoodsId，已跳过本单。",
                        )
                    except Exception:
                        pass
                    return False, self._make_summary(order, failure_reason=msg)
                if not gno:
                    msg = (
                        "订单商品缺少 GoodsNo（getOrderListSimple List），"
                        "已忽略并继续下单。goods_id=%r"
                        % gid
                    )
                    self.logger.warning("乐天市场：%s order=%s", msg, order_id)
                    missing_gno_notified = True

            try:
                self.logger.info(
                    "乐天市场：加购 %s/%s（合并数量=%s，接口行=%s） %s",
                    idx,
                    len(add_groups),
                    qty,
                    len(source_lines),
                    purl,
                )
                expected_products = verified_products + [product]
                self._add_product_to_cart(driver, product, expected_products)
                verified_products = expected_products
            except ProhibitedItemBlocked as e:
                self._notify_prohibited_and_stop(order, e.hit)
                return False, self._make_summary(
                    order,
                    failure_reason=str(e),
                    runner_pause_requested=False,
                )
            except RakutenBooksHandoffNeeded as e:
                # 尚未成功加购任何市场商品时，整单转交书店流程（回调仍用当前订单）
                if not verified_products:
                    self.logger.warning(
                        "乐天市场：加购中发现书店商品（%s），尚未加购市场商品，转交书店流程",
                        e.url or purl,
                    )
                    return self._handoff_to_books_processor(order, cart_products)
                msg = (
                    "乐天市场订单加购中途出现书店商品，且已有市场商品在购物车，"
                    "无法自动混下，请人工拆单。书店链接: %s" % (e.url or purl)
                )
                self.logger.error(msg)
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [msg],
                        user_id=order.get("user_id"),
                        extra="乐天市场 adapter=rakuten，已跳过本单并继续后续订单。",
                    )
                except Exception:
                    pass
                return False, self._make_summary(
                    order, failure_reason=msg, runner_pause_requested=False
                )
            except Exception as e:
                err_text = str(e)
                dump = ""
                if isinstance(e, RakutenAddCartVerifyFailed):
                    dump = e.dump or ""
                if "sold-out" in err_text.lower() or "purchasecondition=sold" in err_text.lower():
                    msg = "商品已售罄，无法加购: %s" % purl
                elif "乐天书店" in err_text and not verified_products:
                    # 兼容旧异常文案：整单转交
                    self.logger.warning(
                        "乐天市场：捕获书店相关失败且未加购，转交书店流程: %s", err_text
                    )
                    return self._handoff_to_books_processor(order, cart_products)
                else:
                    msg = "加购失败: %s url=%s" % (err_text, purl)
                self.logger.error(msg)
                if not dump:
                    try:
                        dump = self._capture_add_fail_page_dump(
                            driver, product, expected_products
                        )
                    except Exception as dump_err:
                        dump = "页面快照采集失败: %s" % dump_err
                if self._is_cart_qty_cap_fail(err_text, dump):
                    self.logger.warning(
                        "乐天市场：购物车件数不足/限购，改为删单退款 order=%s %s",
                        order_id,
                        err_text,
                    )
                    self._handle_stock_qty_limit_cancel(
                        order, product, err_text, dump
                    )
                    return False, self._make_summary(order, failure_reason=msg)
                extra = "乐天市场"
                if dump:
                    extra = extra + "\n\n" + dump
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [msg],
                        user_id=order.get("user_id"),
                        extra=extra,
                    )
                except Exception:
                    pass
                return False, self._make_summary(order, failure_reason=msg)

            # 后端校验：接口 List 每一行必须单独调用 addedCartCallbackSimple，不可省略。
            for line in source_lines:
                gid, gno = self._api_goods_id_and_no(line)
                line_qty = max(1, int(line.get("quantity") or 1))
                callback_product: Dict[str, Any] = {
                    "goods_id": gid,
                    "goods_no": gno,
                    "shop_id": self._store_name(),
                    "quantity": line_qty,
                }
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
                    msgs = [
                        "乐天市场：addedCartCallbackSimple 未成功（GoodsNo=%s Message=%s）"
                        % (gno, cb_msg or "-")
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
                            extra="乐天市场加购回调失败",
                        )
                    except Exception:
                        pass
                    return False, self._make_summary(
                        order, failure_reason="addedCartCallbackSimple 未成功"
                    )

        # 在购物车页取总金额/运费并 checkCart（避免确认页电话号误解析成运费）
        try:
            self._ensure_cart_page(driver, quick=False)
            self._dismiss_interruptions(driver, timeout=2.0)
            spec_fail = self._verify_order_specs_in_cart(cart_products, driver)
            if spec_fail:
                self._abort_after_spec_mismatch(driver, order, spec_fail)
                return False, self._make_summary(
                    order,
                    failure_reason=spec_fail[:500],
                    runner_pause_requested=False,
                )
            goods_list, total, goods_fee, operate_fee = self._build_check_cart_from_cart(
                cart_products, driver
            )
        except Exception as e:
            msg = "购物车组装结算校验失败: %s" % e
            self.logger.error("乐天市场：%s order=%s", msg, order_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="乐天市场：请在购物车确认小计/送料后重试。",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        if not goods_list:
            if missing_gno_notified:
                self.logger.warning(
                    "乐天市场：缺 GoodsNo，无法按接口 No 组装 checkCart，跳过校验并继续结算 "
                    "Total=%s GoodsFee=%s OperateFee=%s",
                    total,
                    goods_fee,
                    operate_fee,
                )
                ok_chk, chk_err, chk_raw = True, "", "skip_empty_goods_no"
            else:
                return False, self._make_summary(
                    order,
                    failure_reason="无法组装结算校验商品列表（请确认接口 List 含 goods_no）",
                )
        else:
            ok_chk, chk_err, chk_raw = False, "", ""
            shot_path = None
            try:
                uploaded = ""
                try:
                    shot_path = take_full_page_screenshot(driver)
                    uploaded = upload_screenshot_get_url(shot_path, self.config) or ""
                except Exception as e:
                    self.logger.warning("乐天市场：确认页截图/上传异常: %s", e)
                screen_url, used_ph = screenshot_url_or_placeholder(uploaded, self.config)
                if used_ph:
                    self.logger.warning(
                        "乐天市场：确认页截图上传失败，使用占位图继续 checkCart url=%s",
                        screen_url,
                    )
                    try:
                        self.feishu_notifier.notify_order_issue(
                            str(order.get("order_id") or ""),
                            [
                                "确认页截图上传失败，已用占位图继续结算校验，请人工核对页面。",
                                "占位图: %s" % screen_url,
                            ],
                            user_id=order.get("user_id"),
                            extra="仅报警，不中断下单。",
                        )
                    except Exception as e:
                        self.logger.warning("乐天市场：截图占位飞书提醒失败: %s", e)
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
                    "乐天市场：checkCart 结果 ok=%s err=%s GoodsList=%s raw=%s",
                    ok_chk,
                    chk_err or "",
                    goods_list,
                    (chk_raw or "")[:400],
                )
            finally:
                if shot_path:
                    try:
                        import os

                        os.remove(shot_path)
                    except Exception:
                        pass

            if not ok_chk:
                if is_cart_goods_mismatch_error(chk_err, chk_raw):
                    msg = chk_err or "checkCartGoodsSimple：购物车与订单商品不一致"
                    self.logger.error(
                        "乐天市场：禁止继续结算（商品不一致） err=%s order=%s",
                        msg,
                        order_id,
                    )
                    try:
                        self.feishu_notifier.notify_order_issue(
                            str(order_id),
                            [msg],
                            user_id=order.get("user_id"),
                            extra="乐天市场：购物车与订单商品不一致，已停止，未进入结算。",
                        )
                    except Exception:
                        pass
                    return False, self._make_summary(
                        order,
                        failure_reason=msg,
                        check_cart_requested=True,
                        check_cart_response=(chk_raw or "")[:500],
                    )
                if missing_gno_notified:
                    self.logger.warning(
                        "乐天市场：checkCart 失败但本单缺 GoodsNo，且非商品不一致，继续结算 err=%s",
                        chk_err,
                    )
                else:
                    try:
                        self.feishu_notifier.notify_order_issue(
                            str(order_id),
                            [chk_err or "checkCartGoodsSimple 失败"],
                            user_id=order.get("user_id"),
                            extra="乐天市场结算校验失败（购物车金额）",
                        )
                    except Exception:
                        pass
                    return False, self._make_summary(
                        order,
                        failure_reason=chk_err or "checkCartGoodsSimple 失败",
                        check_cart_requested=True,
                        check_cart_response=(chk_raw or "")[:500],
                    )

        try:
            self._shop_checkout(driver)
            self._reenter_ichiba_checkout_if_still_on_cart(driver)
        except Exception as e:
            msg = "进入店铺结算失败: %s" % e
            self.logger.error("乐天市场：%s order=%s", msg, order_id)
            if looks_like_purchase_limit(msg):
                self._handle_purchase_limit_cancel(order, [msg])
            else:
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [msg],
                        user_id=order.get("user_id"),
                        extra="乐天市场：购物车无法进入購入手続き。",
                    )
                except Exception:
                    pass
            return False, self._make_summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        # 先处理需选选项的弹窗，再关信息类弹窗（避免 X 掉お届け日時）
        try:
            self._handle_confirm_page_option_modal(driver, timeout=5.0)
        except Exception as e:
            self.logger.warning("乐天市场：确认页预处理选项弹窗异常: %s", e)
        self._dismiss_interruptions(driver, timeout=3.0)
        try:
            self._pass_delivery_address_step_if_present(driver)
        except Exception as e:
            self.logger.warning("乐天市场：处理お届け先中间页异常（继续）: %s", e)

        commit_sel = (
            self.ri_cfg.get("commit_order_button_css")
            or '.commit-order-button button[aria-label="注文を確定する"]'
        ).strip()
        try:
            confirm_limit = self._ichiba_confirm_limit_reason(driver)
            if confirm_limit:
                self.logger.warning("乐天市场：%s order=%s", confirm_limit, order_id)
                self._handle_purchase_limit_cancel(order, [confirm_limit])
                return False, self._make_summary(
                    order,
                    failure_reason=confirm_limit,
                    check_cart_requested=True,
                    check_cart_response="ok",
                )
            try:
                self._apply_ichiba_seller_checkout(driver, order)
            except Exception as e:
                msg = "确认页按卖家规则改地址/信用卡失败: %s" % e
                self.logger.error("乐天市场：%s order=%s", msg, order_id)
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [msg],
                        user_id=order.get("user_id"),
                        extra="乐天市场：请检查 data/rakuten_ichiba_checkout_rules.json 与账号里是否已绑定目标卡/地址。",
                    )
                except Exception:
                    pass
                return False, self._make_summary(
                    order,
                    failure_reason=msg,
                    check_cart_requested=True,
                    check_cart_response="ok",
                )
            # 点注文確定；若之后才弹出お届け日時，选最短お届け日→決定する，必要时再点一次確定
            self._commit_order_with_delivery_modal_gate(driver, commit_sel)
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
            self.logger.error("乐天市场：%s order=%s", msg, order_id)
            confirm_limit = ""
            try:
                confirm_limit = self._ichiba_confirm_limit_reason(driver)
            except Exception:
                confirm_limit = ""
            if looks_like_purchase_limit(msg) or confirm_limit:
                self._handle_purchase_limit_cancel(
                    order, [confirm_limit or msg]
                )
            else:
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [msg],
                        user_id=order.get("user_id"),
                        extra="乐天市场：确认页无法完成注文確定（含お届け日時弹窗）。",
                    )
                except Exception:
                    pass
            return False, self._make_summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        sec = int(self.ri_cfg.get("success_page_wait_seconds", 120))
        deadline = time.time() + max(10, sec)
        ok_page = False
        modal_still_open = False
        while time.time() < deadline:
            try:
                # 仅处理弹窗，不再在等待循环里补点注文確定（避免正常单重复提交）
                self._handle_confirm_page_option_modal(driver, timeout=2.0)
                modal_still_open = self._has_blocking_confirm_modal(driver)
            except Exception:
                modal_still_open = False
            try:
                if self._is_order_success_page(driver):
                    ok_page = True
                    break
            except Exception:
                pass
            time.sleep(1.0)

        if not ok_page:
            hint = ""
            try:
                if modal_still_open or self._has_blocking_confirm_modal(driver):
                    hint = (
                        "；仍有未关闭的お届け日時弹窗（需「最短お届け日」+「決定する」）"
                    )
            except Exception:
                pass
            msg = (
                "乐天市场：超时未检测到成功页（需「ご注文ありがとうございます」或注文番号，"
                "且确认页「注文を確定する」已消失），可能 3DS、选项弹窗未消或页面异常。"
                "URL: %s%s" % ((driver.current_url or ""), hint)
            )
            self.logger.error(msg)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra="本单已跳过，调度将继续处理后续订单（非暂停）。",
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

        purchase_no = self._extract_purchase_no(driver)
        if not purchase_no:
            msg = "乐天市场：成功页未解析到注文番号"
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [msg],
                    user_id=order.get("user_id"),
                    extra=(
                        "乐天市场：已点注文確定但未解析到注文番号，请人工核对是否已出单。"
                        "订单ID=%s" % order_id
                    ),
                )
            except Exception:
                pass
            return False, self._make_summary(
                order,
                failure_reason=msg,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        shop_id = purchase_no.split("-", 1)[0] if purchase_no else ""
        tpl = (self.ri_cfg.get("purchase_url_template") or "").strip() or (
            (self.config.get("order_api") or {}).get("purchase_url_template") or ""
        ).strip()
        if not tpl:
            tpl = (
                "https://order.my.rakuten.co.jp/purchase-history/"
                "?shop_id={shop_id}&order_number={purchase_no}"
                "&act=detail_page_view&source=order_list_search"
            )
        detail_url = tpl.format(shop_id=shop_id, purchase_no=purchase_no)
        purchase_nobs = [{"no": purchase_no, "url": detail_url}]

        self.logger.info(
            "乐天市场：调用 addNoCallbackSimple OrderId=%s PurchaseNo=%s CreditCard=%s missing_gno=%s",
            order_id,
            purchase_no,
            self._credit_card_label(),
            missing_gno_notified,
        )
        ok_add, add_err, add_raw = send_add_no_callback(
            order,
            purchase_nobs,
            credit_card=self._credit_card_label(),
            config=self.config,
            use_curl=use_curl,
        )
        self.logger.info(
            "乐天市场：addNoCallbackSimple ok=%s err=%s body=%s",
            ok_add,
            add_err or "",
            (add_raw or "")[:500],
        )
        if not ok_add:
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [add_err or "addNoCallbackSimple 失败"],
                    user_id=order.get("user_id"),
                    extra=format_add_no_feishu_extra(
                        "乐天市场",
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
                check_cart_response="ok",
                add_no_requested=True,
                add_no_response=(add_raw or "")[:500],
            )
        if missing_gno_notified:
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [
                        "本单缺 GoodsNo，页面已下单成功。addNo 返回 ok，请人工核对代购订单是否已更新。"
                    ],
                    user_id=order.get("user_id"),
                    extra=(
                        "乐天市场：已点注文確定且拿到注文番号，但接口 List 无 GoodsNo。"
                        "订单ID=%s 注文番号=%s addNo body=%s"
                        % (order_id, purchase_no, (add_raw or "")[:240] or "—")
                    ),
                    purchase_no=purchase_no,
                )
            except Exception:
                pass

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
            goods_no_list = [{"no": purchase_no, "price": total or goods_fee, "num": 1}]
        try:
            self._navigate(driver, detail_url)
            time.sleep(float(self.ri_cfg.get("wait_after_detail_load_seconds", 3)))
            shot2 = take_full_page_screenshot(driver)
            uploaded2 = upload_screenshot_get_url(shot2, self.config)
            detail_shot_url, used_ph2 = screenshot_url_or_placeholder(
                uploaded2, self.config
            )
            if used_ph2:
                self.logger.warning(
                    "乐天市场：详情页截图上传失败，使用占位图继续 updateGoodsNo url=%s",
                    detail_shot_url,
                )
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [
                            "详情页截图上传失败，已用占位图继续 updateGoodsNoCallback。",
                            "占位图: %s" % detail_shot_url,
                        ],
                        user_id=order.get("user_id"),
                        extra="仅报警，不中断下单。",
                    )
                except Exception as e:
                    self.logger.warning("乐天市场：截图占位飞书提醒失败: %s", e)
            ok_u, uerr = send_update_goods_no_callback(
                order,
                purchase_no,
                goods_no_list,
                detail_shot_url,
                self._store_name(),
                self.config,
                use_curl=use_curl,
            )
            if not ok_u:
                update_errors.append(uerr or "updateGoodsNoCallback 失败")
        except Exception as e:
            self.logger.exception("乐天市场：分单回调阶段异常: %s", e)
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
                    update_errors,
                    user_id=order.get("user_id"),
                    extra=(
                        "乐天市场分单回调异常，请核对是否已出单。"
                        "订单ID=%s 注文番号=%s" % (order_id, purchase_no)
                    ),
                    purchase_no=purchase_no,
                )
            except Exception:
                pass

        return True, self._make_summary(
            order,
            success=True,
            payment_method="rakuten_creditcard",
            check_cart_requested=True,
            check_cart_response="ok",
            add_no_requested=True,
            add_no_response=(add_raw or "")[:500],
            update_errors=update_errors,
        )
