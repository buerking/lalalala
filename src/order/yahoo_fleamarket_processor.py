# -*- coding: utf-8 -*-
"""
雅虎闲置（paypayfleamarket）单商品下单：
无购物车，详情 → 下单页 → 「購入内容を確認する」→ 二次确认(#confirm_ok) → 完成页。
"""

from __future__ import annotations

import html
import json
import random
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from src.browser.browser_manager import BrowserManager
from src.notification.feishu_notifier import FeishuNotifier
from src.notification.ticket_creator import TicketCreator
from src.order.add_no_callback import send_add_no_callback
from src.order.add_order_log import send_add_order_log_simple
from src.order.cancel_order import (
    SELLER_RESTRICT_CANCEL_REASON,
    SELLER_RESTRICT_USER_LOG,
    send_cancel_order_simple,
)
from src.order.added_cart_callback import send_added_cart_callback
from src.order.update_goods_no_callback import send_update_goods_no_callback
from src.payment.confirm_page_verifier import (
    take_full_page_screenshot,
    upload_screenshot_get_url,
    check_cart_goods_simple,
    screenshot_url_or_placeholder,
)
from src.utils.logger import LoggerMixin
from src.utils.retry import is_network_outage_error
from src.order.yahoo_network_retry_queue import YahooNetworkRetryQueue
from src.order.yahoo_fleamarket_order_verify import (
    confirm_purchase_via_trade_buyer,
    describe_purchase_stall,
    item_id_from_url,
    page_indicates_completed_purchase,
    page_is_yahoo_not_found,
    page_suggests_purchase_failed,
    try_recover_after_success_page_timeout,
)


_ITEM_PATH_RE = re.compile(r"/item/(?P<id>[^/?#]+)", re.IGNORECASE)
# 金额数字须左边界，避免「下4桁 2167」+「20,000円」去空白后变成 216720,000円 → 误读 720000
_YEN_NUM = r"(?<![0-9,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
# 页面金额：17,300円 / 17300円；也匹配「クレジットカード：7,600円」
_YEN_AMOUNT_RE = re.compile(
    r"(?:クレジットカード[：:]\s*)?" + _YEN_NUM + r"\s*円"
)
_YEN_ONLY_RE = re.compile(r"^\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\s*円\s*$")
# 主价常被拆成 <span>14,000</span><span>円</span>，源码里数字和「円」中间夹标签
_YEN_SPLIT_SRC_RE = re.compile(
    _YEN_NUM + r"\s*(?:</?[^>]+>\s*){0,8}円"
)


def extract_yahoo_item_id(url: str) -> Optional[str]:
    if not url:
        return None
    m = _ITEM_PATH_RE.search(url)
    if m:
        return m.group("id")
    # 兜底：URL 末段
    parts = url.rstrip("/").split("/")
    if parts:
        last = parts[-1]
        if re.match(r"^[a-zA-Z0-9_-]+$", last):
            return last
    return None


_NEXT_DATA_RE = re.compile(
    r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_CANONICAL_ITEM_RE = re.compile(
    r'<link[^>]*rel=["\']canonical["\'][^>]*href=["\'][^"\']*/item/([^"/?#]+)',
    re.IGNORECASE,
)
_PAGE_DATA_ID_RE = re.compile(r'["\']productID["\']\s*:\s*["\']([^"\']+)["\']')
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
# 主栏标价在「N円」后不远处有「送料無料」；避开 実質N円 / 推荐卡
# 允许数字与「円」被 span 拆开：14,000</span><span>円
_YEN_THEN_SHIP_RE = re.compile(
    _YEN_NUM + r"\s*(?:</?[^>]+>\s*){0,8}円.{0,400}?送料無料",
    re.DOTALL,
)
# 结算页商品卡是「送料無料」在金额前面
_SHIP_THEN_YEN_RE = re.compile(
    r"送料無料.{0,400}?" + _YEN_NUM + r"\s*(?:</?[^>]+>\s*){0,8}円",
    re.DOTALL,
)
# 信用卡行：下4桁 2167 紧挨 20,000円（去空白后是 216720,000円，要先吃掉尾号）
_LAST4_THEN_YEN_RE = re.compile(
    r"下4桁\s*\d{4}(?:\s|</?[^>]+>)*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
    r"\s*(?:</?[^>]+>\s*){0,8}円"
)

# 页面身份：同一 Chrome 连开多件商品时，#item_buy_button 在旧页也会命中。
_YAHOO_ITEM_IDENTITY_JS = r"""
return (function(expected) {
  function yenInt(v) {
    if (v == null || v === '') return null;
    var n = Number(String(v).replace(/,/g, '').trim());
    return (n > 0 && isFinite(n)) ? n : null;
  }
  function fromNext() {
    var el = document.getElementById('__NEXT_DATA__');
    if (!el || !el.textContent) return null;
    try {
      var data = JSON.parse(el.textContent);
      var st = data && data.props && data.props.initialState;
      var purchase = st && st.purchaseState && st.purchaseState.purchase
        && st.purchaseState.purchase.detail && st.purchaseState.purchase.detail.item;
      if (purchase && purchase.id) {
        return {
          id: String(purchase.id),
          title: String(purchase.title || ''),
          price: null
        };
      }
      var it = st && st.itemsState && st.itemsState.items && st.itemsState.items.item;
      if (!it || !it.id) return null;
      return {id: String(it.id), title: String(it.title || ''), price: yenInt(it.price)};
    } catch (e) { return null; }
  }
  function fromPageData() {
    try {
      var items = window.pageData && window.pageData.items;
      if (!items || !items.productID) return null;
      return {
        id: String(items.productID),
        title: String(items.productName || ''),
        price: yenInt(items.price)
      };
    } catch (e) { return null; }
  }
  function fromCanonical() {
    var a = document.querySelector('link[rel="canonical"]');
    var href = (a && (a.getAttribute('href') || a.href)) || '';
    var m = href.match(/\/item\/([^/?#]+)/);
    return m ? m[1] : '';
  }
  function fromJsonLd() {
    var scripts = document.querySelectorAll('script[type="application/ld+json"]');
    for (var i = 0; i < scripts.length; i++) {
      try {
        var j = JSON.parse(scripts[i].textContent || 'null');
        if (Array.isArray(j)) {
          j = j.filter(function(x){ return x && x['@type'] === 'Product'; })[0] || null;
        }
        if (j && j['@type'] === 'Product') {
          var offers = j.offers || {};
          return {title: String(j.name || ''), price: yenInt(offers.price)};
        }
      } catch (e) {}
    }
    return null;
  }
  function priceNearShipping() {
    var roots = [];
    var main = document.querySelector('main');
    var aside = document.querySelector('aside');
    if (main) roots.push(main);
    if (aside) roots.push(aside);
    if (!roots.length) roots.push(document.body);
    var best = null, bestLen = 9999;
    for (var r = 0; r < roots.length; r++) {
      var nodes = roots[r].querySelectorAll('span, div, p');
      for (var i = 0; i < nodes.length; i++) {
        var t = '';
        try { t = (nodes[i].innerText || '').replace(/[\s\u00a0]/g, ''); } catch (e) { continue; }
        if (t.indexOf('送料無料') < 0) continue;
        if (t.indexOf('実質') >= 0 || t.indexOf('最安') >= 0) continue;
        if (t.length > 80) continue;
        var m = t.match(/(^|[^0-9,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)円/);
        if (!m) continue;
        if (t.length < bestLen) {
          bestLen = t.length;
          best = m[2].replace(/,/g, '');
        }
      }
    }
    return yenInt(best);
  }
  function titleFromDom() {
    var h = document.querySelector('main h1') || document.querySelector('h1');
    if (h) {
      var t = (h.innerText || '').replace(/\s+/g, ' ').trim();
      if (t) return t;
    }
    var dt = (document.title || '').split('\uFF5C')[0].split('|')[0].trim();
    return dt;
  }
  var next = fromNext();
  var pd = fromPageData();
  var canonId = fromCanonical();
  var ld = fromJsonLd();
  var id = (next && next.id) || (pd && pd.id) || canonId || '';
  var title = (next && next.title) || (pd && pd.title) || (ld && ld.title) || titleFromDom();
  var price = (next && next.price) || (pd && pd.price) || (ld && ld.price) || null;
  if (!price) price = priceNearShipping();
  return {
    itemId: id,
    title: title || '',
    price: price,
    matched: !!(expected && id && id === expected)
  };
})(arguments[0]);
"""

# 结算页 / 商品页取价：只认页面可见金额，不用 JSON item.price（那是用户编辑价）。
# 拼回拆开的「20,000」+「円」；排除残高 / 実質；避免 下4桁2167 拼进 20,000円。
_YAHOO_PAGE_PRICE_JS = r"""
return (function() {
  function yenInt(v) {
    if (v == null || v === '') return null;
    var n = Number(String(v).replace(/,/g, '').trim());
    return (n > 0 && isFinite(n)) ? n : null;
  }
  function noisy(t) {
    var s = String(t || '');
    return s.indexOf('残高') >= 0 || s.indexOf('利用可能') >= 0
      || s.indexOf('チャージ') >= 0 || s.indexOf('ポイント') >= 0
      || s.indexOf('実質') >= 0 || s.indexOf('最安') >= 0
      || s.indexOf('失効') >= 0 || /[0-9,]+pt/i.test(s);
  }
  function yenFromText(t) {
    var um = String(t || '').match(/下4桁\s*\d{4}([0-9,]+)円/);
    if (um) return yenInt(String(um[1]).replace(/,/g, ''));
    var m = String(t || '').match(/(^|[^0-9,])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)円/);
    return m ? yenInt(String(m[2]).replace(/,/g, '')) : null;
  }
  var nodes = document.querySelectorAll('span,div,p,dd,td,strong,b,li,h1,h2,h3');
  var nearShip = null, nearShipLen = 9999;
  var nearCard = null, nearCardLen = 9999;
  var hits = [];
  for (var i = 0; i < nodes.length; i++) {
    var t = '';
    try { t = (nodes[i].innerText || '').replace(/[\s\u00a0]/g, ''); } catch (e) { continue; }
    if (!t || t.indexOf('円') < 0) continue;
    if (noisy(t)) continue;
    if (t.length > 48) continue;
    var n = yenFromText(t);
    if (!n) continue;
    if (t.indexOf('送料無料') >= 0 && t.length < nearShipLen) {
      nearShipLen = t.length;
      nearShip = n;
    }
    if (t.indexOf('下4桁') >= 0 && t.length < nearCardLen) {
      nearCardLen = t.length;
      nearCard = n;
    }
    if (t.length <= 32) hits.push(n);
  }
  if (nearShip) return nearShip;
  if (nearCard) return nearCard;
  var body = '';
  try { body = (document.body && document.body.innerText) || ''; } catch (e) {}
  var compact = body.replace(/[\s\u00a0]/g, '');
  var tot = compact.match(/お支払い金額(?:（合計）)?([0-9,]+)円/)
         || compact.match(/合計金額([0-9,]+)円/);
  if (tot) {
    var tv = yenInt(String(tot[1]).replace(/,/g, ''));
    if (tv) return tv;
  }
  if (!hits.length) return null;
  var counts = {};
  for (var j = 0; j < hits.length; j++) {
    counts[hits[j]] = (counts[hits[j]] || 0) + 1;
  }
  var best = null, bestC = 0;
  for (var k in counts) {
    var ck = counts[k], kv = Number(k);
    if (ck > bestC || (ck === bestC && (best == null || kv < best))) {
      bestC = ck;
      best = kv;
    }
  }
  return best;
})();
"""

# 结算页支付检测：默认只读 radio 状态。doClick=true 时才点不一致的项。
# 规则：クレジットカード + 尾号（GMO2167→2167），禁止留在 PayPay残高。
# 不依赖 styled-components 的 sc-* class；用 name=method / name=creditcard + 文案。
_YAHOO_LOCK_PAYMENT_JS = r"""
return (function(last4, doClick) {
  last4 = String(last4 || '');
  function vis(el) {
    if (!el || !el.getClientRects) return false;
    try { return el.getClientRects().length > 0; } catch (e) { return false; }
  }
  function txt(el) {
    try { return ((el && el.innerText) || '').replace(/\s+/g, ' ').trim(); } catch (e) { return ''; }
  }
  function nearText(el) {
    var n = el;
    for (var i = 0; i < 8 && n; i++) {
      var t = txt(n);
      if (t) return t;
      n = n.parentElement;
    }
    return '';
  }
  function last4From(text) {
    var t = String(text || '');
    var m = t.match(/(?:下4桁\s*|[*＊xX]{2,}\s*)(\d{4})/) || t.match(/(\d{4})/);
    return m ? m[1] : '';
  }
  function classifyMethod(text) {
    var t = String(text || '');
    if (t.indexOf('PayPay残高') >= 0) return 'balance';
    if (t.indexOf('PayPayクレジット') >= 0) return 'paypay_credit';
    if (t.indexOf('クレジットカード') >= 0) return 'card';
    return '';
  }
  function clickEl(el) {
    if (!el) return false;
    try { el.scrollIntoView({block: 'center', inline: 'nearest'}); } catch (e) {}
    try { el.click(); return true; } catch (e) {}
    return false;
  }
  var methods = Array.from(document.querySelectorAll('input[type=radio][name=method]'));
  var balance = null, cardMethod = null;
  for (var i = 0; i < methods.length; i++) {
    var lab = methods[i].closest('label') || methods[i];
    var kind = classifyMethod(txt(lab) || nearText(methods[i]));
    if (kind === 'balance') balance = methods[i];
    else if (kind === 'card') cardMethod = methods[i];
  }
  if (doClick && cardMethod && !cardMethod.disabled && !cardMethod.checked) {
    var clab = cardMethod.closest('label');
    if (clab && vis(clab)) clickEl(clab);
    if (!cardMethod.checked) clickEl(cardMethod);
  }
  var cards = Array.from(document.querySelectorAll('input[type=radio][name=creditcard]'));
  var target = null;
  var foundLast4s = [];
  for (var j = 0; j < cards.length; j++) {
    if (cards[j].disabled) continue;
    var ctext = txt(cards[j].closest('label')) || nearText(cards[j]);
    var l4 = last4From(ctext);
    if (l4 && foundLast4s.indexOf(l4) < 0) foundLast4s.push(l4);
    if (l4 !== last4) continue;
    if (!target) target = cards[j];
    if (cards[j].checked) target = cards[j];
  }
  if (doClick && target && !target.checked) {
    var tlab = target.closest('label');
    if (tlab && vis(tlab)) clickEl(tlab);
    if (!target.checked) clickEl(target);
  }
  var selectedLast4 = '';
  var selectedText = '';
  for (var k = 0; k < cards.length; k++) {
    if (!cards[k].checked) continue;
    selectedText = (txt(cards[k].closest('label')) || nearText(cards[k])).slice(0, 80);
    selectedLast4 = last4From(selectedText);
  }
  var methodKind = '';
  if (balance && balance.checked) methodKind = 'balance';
  else if (cardMethod && cardMethod.checked) methodKind = 'card';
  else {
    for (var p = 0; p < methods.length; p++) {
      if (!methods[p].checked) continue;
      methodKind = classifyMethod(txt(methods[p].closest('label')) || nearText(methods[p])) || 'other';
    }
  }
  var ok = !!(
    cardMethod && cardMethod.checked
    && !(balance && balance.checked)
    && selectedLast4 === last4
  );
  return {
    ok: ok,
    methodKind: methodKind,
    methodCardChecked: !!(cardMethod && cardMethod.checked),
    balanceChecked: !!(balance && balance.checked),
    foundCard: !!target,
    foundLast4s: foundLast4s,
    selectedLast4: selectedLast4,
    selectedText: selectedText,
    methodCount: methods.length,
    cardCount: cards.length
  };
})(arguments[0], arguments[1]);
"""


def parse_yahoo_item_identity_from_html(src: str) -> Dict[str, Any]:
    """从 HTML 解析当前商品身份（不依赖编译后的 sc-* class）。"""
    out: Dict[str, Any] = {"item_id": "", "title": "", "price": None}
    if not src:
        return out
    m = _NEXT_DATA_RE.search(src)
    if m:
        try:
            data = json.loads(m.group(1))
            st = (data.get("props") or {}).get("initialState") or {}
            item = (
                ((st.get("purchaseState") or {}).get("purchase") or {})
                .get("detail") or {}
            ).get("item")
            if not (isinstance(item, dict) and item.get("id")):
                item = ((st.get("itemsState") or {}).get("items") or {}).get("item")
            if isinstance(item, dict) and item.get("id"):
                out["item_id"] = str(item.get("id") or "")
                out["title"] = " ".join(str(item.get("title") or "").split())
        except Exception:
            pass
    if not out["item_id"]:
        cm = _CANONICAL_ITEM_RE.search(src)
        if cm:
            out["item_id"] = cm.group(1)
        else:
            pm = _PAGE_DATA_ID_RE.search(src)
            if pm:
                out["item_id"] = pm.group(1)
    if not out["title"]:
        tm = _TITLE_TAG_RE.search(src)
        if tm:
            t = re.sub(r"<[^>]+>", "", tm.group(1))
            t = " ".join(t.split()).split("｜")[0].split("|")[0].strip()
            out["title"] = t
    if not out["price"]:
        src_n = src.replace("\u00a0", " ")
        compact = re.sub(r"[\s\u00a0]+", "", src_n)
        lm = _LAST4_THEN_YEN_RE.search(compact)
        if lm:
            raw = lm.group(1).replace(",", "")
            if raw.isdigit() and int(raw) > 0:
                out["price"] = int(raw)
        if not out["price"]:
            for cre in (_SHIP_THEN_YEN_RE, _YEN_THEN_SHIP_RE):
                for sm in cre.finditer(src_n):
                    blob = sm.group(0)
                    if any(x in blob for x in ("実質", "最安", "残高", "利用可能")):
                        continue
                    raw = sm.group(1).replace(",", "")
                    if raw.isdigit():
                        n = int(raw)
                        if n > 0:
                            out["price"] = n
                            break
                if out["price"]:
                    break
    return out


class YahooFleaMarketOrderProcessor(LoggerMixin):
    def __init__(self, config: Dict[str, Any], browser_manager: BrowserManager):
        self.config = config
        self.browser_manager = browser_manager
        self.y_cfg = config.get("yahoo_fleamarket") or {}
        self.ticket_creator = TicketCreator(config)
        self.feishu_notifier = FeishuNotifier(config)
        self._network_retry_q = YahooNetworkRetryQueue(config)

    @staticmethod
    def _parse_float_range(v: Any, default_min: float, default_max: float) -> Tuple[float, float]:
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            try:
                a = float(v[0])
                b = float(v[1])
                return (min(a, b), max(a, b))
            except Exception:
                pass
        return (default_min, default_max)

    def _random_pre_click_wait(self, action: str) -> None:
        """
        关键点击前随机等待，降低机械节奏特征。
        优先读 yahoo_fleamarket.pre_click_wait_seconds_range，回退 payment.pre_click_wait_seconds_range。
        """
        pay_cfg = self.config.get("payment") or {}
        rng = self.y_cfg.get("pre_click_wait_seconds_range")
        if rng is None:
            rng = pay_cfg.get("pre_click_wait_seconds_range")
        mn, mx = self._parse_float_range(rng, 0.7, 1.8)
        if mx <= 0:
            return
        sec = random.uniform(max(0.0, mn), max(0.0, mx))
        self.logger.info("关键点击前随机等待 %.2f 秒（%s）", sec, action)
        time.sleep(sec)

    def _js_click_allow_timeout(self, driver, el, what: str) -> None:
        """点击可能触发整页跳转；page_load_timeout 时 stop 后继续，避免整单静默失败。"""
        try:
            driver.execute_script("arguments[0].click();", el)
        except TimeoutException:
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
            self.logger.warning(
                "雅虎闲置：点击%s后页面加载超时，已停止加载并继续", what
            )

    def _store_name(self) -> str:
        return str(self.y_cfg.get("store_name") or "雅虎闲置").strip()

    def _credit_card(self) -> str:
        return str(
            (self.config.get("payment") or {}).get("add_no_credit_card") or "GMO2167"
        ).strip()

    def _card_last4(self) -> str:
        """GMO2167 → 2167。结算页按卡尾号锁定，不是整段卡代号。"""
        digits = re.sub(r"\D", "", self._credit_card() or "")
        return digits[-4:] if len(digits) >= 4 else digits

    def _product_order_yen(self, product: Optional[Dict[str, Any]]) -> int:
        """订单 List.GoodsPrice（日元）。"""
        if not isinstance(product, dict):
            return 0
        try:
            n = int(round(float(product.get("price") or 0)))
        except (TypeError, ValueError):
            n = 0
        return n if n > 0 else 0

    def _price_looks_like_balance_mistake(
        self, page_yen: int, order_yen: int
    ) -> Optional[str]:
        """页面解析价远高于订单价时，多半是误取了 PayPay残高。"""
        if page_yen <= 0 or order_yen <= 0:
            return None
        if page_yen < order_yen * 5:
            return None
        return (
            "页面解析价 %s 円 远高于订单 GoodsPrice %s 円，"
            "疑似误把 PayPay残高 当成成交价，已中止以免按错误金额 checkCart"
            % (page_yen, order_yen)
        )

    @staticmethod
    def _yen_text_to_int(raw: str) -> Optional[int]:
        s = (raw or "").replace(",", "").replace("，", "").strip()
        if not s.isdigit():
            return None
        try:
            v = int(s)
        except Exception:
            return None
        return v if v > 0 else None

    def _extract_page_price_yen(self, driver) -> Optional[int]:
        """
        从当前页可见文案解析成交金额（日元整数），不用 JSON item.price。
        优先：商品卡「送料無料」旁、信用卡「下4桁」旁的金额；排除残高 / 実質。
        """

        def _mode(vals: List[int]) -> Optional[int]:
            if not vals:
                return None
            counts: Dict[int, int] = {}
            for v in vals:
                counts[v] = counts.get(v, 0) + 1
            # 票数优先；同票取较小值，避免 PayPay残高 那种大额偶然胜出
            return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]

        try:
            js_price = driver.execute_script(_YAHOO_PAGE_PRICE_JS)
            v = int(js_price) if js_price is not None else 0
            if v > 0:
                return v
        except Exception:
            pass

        texts: List[str] = []
        try:
            for el in driver.find_elements(By.XPATH, "//*[contains(text(),'円')]"):
                try:
                    t = (el.text or "").strip()
                except Exception:
                    t = ""
                if t:
                    texts.append(t)
        except Exception:
            pass

        ship_hits: List[int] = []
        last4_hits: List[int] = []
        pay_hits: List[int] = []
        only_hits: List[int] = []
        all_hits: List[int] = []

        for t in texts:
            if any(x in t for x in ("残高", "利用可能", "チャージ", "ポイント", "実質")):
                continue
            compact = t.replace("\u00a0", " ").replace(" ", "")
            lm = _LAST4_THEN_YEN_RE.search(compact)
            if lm:
                v = self._yen_text_to_int(lm.group(1))
                if v:
                    last4_hits.append(v)
            if "送料無料" in compact:
                m_ship = _YEN_AMOUNT_RE.search(compact)
                if m_ship:
                    v = self._yen_text_to_int(m_ship.group(1))
                    if v:
                        ship_hits.append(v)
            for m in re.finditer(r"クレジットカード[：:]([0-9,]+)円", compact):
                v = self._yen_text_to_int(m.group(1))
                if v:
                    pay_hits.append(v)
            if _YEN_ONLY_RE.match(t) or _YEN_ONLY_RE.match(compact):
                m2 = _YEN_AMOUNT_RE.search(compact)
                if m2:
                    v = self._yen_text_to_int(m2.group(1))
                    if v:
                        only_hits.append(v)
            for m3 in _YEN_AMOUNT_RE.finditer(compact):
                v = self._yen_text_to_int(m3.group(1))
                if v:
                    all_hits.append(v)

        for bucket in (ship_hits, last4_hits, pay_hits, only_hits, all_hits):
            picked = _mode(bucket)
            if picked:
                return picked

        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        src_n = src.replace("\u00a0", "")
        compact_src = re.sub(r"[\s\u00a0]+", "", src_n)
        lm = _LAST4_THEN_YEN_RE.search(compact_src)
        if lm:
            v = self._yen_text_to_int(lm.group(1))
            if v:
                return v
        for cre in (_SHIP_THEN_YEN_RE, _YEN_THEN_SHIP_RE):
            for sm in cre.finditer(src_n):
                ctx = src_n[max(0, sm.start() - 24) : sm.end() + 8]
                if any(x in ctx for x in ("残高", "利用可能", "チャージ", "実質")):
                    continue
                v = self._yen_text_to_int(sm.group(1))
                if v:
                    return v
        src_hits: List[int] = []
        for cre in (_YEN_AMOUNT_RE, _YEN_SPLIT_SRC_RE):
            for m in cre.finditer(src_n):
                ctx = src_n[max(0, m.start() - 48) : m.end() + 16]
                if any(x in ctx for x in ("残高", "利用可能", "チャージ", "実質")):
                    continue
                v = self._yen_text_to_int(m.group(1))
                if v and v < 100_000_000:
                    src_hits.append(v)
            picked = _mode(src_hits)
            if picked:
                return picked
        return None

    def _require_page_price(self, driver, stage: str) -> Tuple[Optional[int], str]:
        """
        在调用需传价的后端接口前，强制从当前页取真实价格。
        返回 (price_int, err_msg)；成功时 err_msg 为空。
        """
        price = self._extract_page_price_yen(driver)
        if price and price > 0:
            self.logger.info("雅虎闲置：页面真实价格 %s 円（阶段=%s）", price, stage)
            return price, ""
        try:
            cur = driver.current_url or ""
        except Exception:
            cur = ""
        self.logger.warning("雅虎闲置：未能解析价格 stage=%s url=%s", stage, cur)
        return None, "无法从当前页面解析真实价格（阶段=%s）" % stage

    def _read_yahoo_item_identity(
        self, driver, expected_id: str = ""
    ) -> Dict[str, Any]:
        """当前页商品 id/标题/标价。必须与 expect 一致才能当本单页面。"""
        ident: Dict[str, Any] = {
            "item_id": "",
            "title": "",
            "price": None,
            "matched": False,
        }
        raw = None
        try:
            raw = driver.execute_script(_YAHOO_ITEM_IDENTITY_JS, expected_id or "")
        except Exception:
            raw = None
        if isinstance(raw, dict):
            ident["item_id"] = str(raw.get("itemId") or "")
            ident["title"] = " ".join(str(raw.get("title") or "").split())
            try:
                p = raw.get("price")
                if p is not None and str(p).strip() != "":
                    n = int(round(float(p)))
                    if n > 0:
                        ident["price"] = n
            except (TypeError, ValueError):
                pass
            ident["matched"] = bool(raw.get("matched"))
        if expected_id and ident["item_id"] == expected_id:
            ident["matched"] = True
        need_html = (
            not ident["item_id"] or not ident["title"] or ident["price"] is None
        )
        if need_html:
            src = ""
            try:
                src = driver.page_source or ""
            except Exception:
                src = ""
            parsed = parse_yahoo_item_identity_from_html(src)
            if not ident["item_id"]:
                ident["item_id"] = str(parsed.get("item_id") or "")
            if not ident["title"]:
                ident["title"] = str(parsed.get("title") or "")
            if ident["price"] is None:
                ident["price"] = parsed.get("price")
            if expected_id and ident["item_id"] == expected_id:
                ident["matched"] = True
        try:
            cur_url = driver.current_url or ""
        except Exception:
            cur_url = ""
        url_id = (
            item_id_from_url(cur_url) or extract_yahoo_item_id(cur_url) or ""
        ).strip()
        parsed_id = str(ident.get("item_id") or "").strip()
        if url_id and not parsed_id:
            ident["item_id"] = url_id
        elif (
            expected_id
            and url_id
            and url_id.lower() == expected_id.lower()
            and parsed_id
            and parsed_id.lower() != expected_id.lower()
        ):
            self.logger.warning(
                "雅虎闲置：页面解析 id=%s 与 URL id=%s 不一致，以 URL 为准",
                parsed_id,
                url_id,
            )
            ident["item_id"] = url_id
        if expected_id and ident["item_id"] == expected_id:
            ident["matched"] = True
        # 标签页还是站点壳 / Chrome 打不开：URL 对上也算未就绪，不能当商品标题
        if self._is_generic_listing_title(ident.get("title") or ""):
            ident["title"] = ""
            ident["matched"] = False
        return ident

    def _yahoo_chrome_unreachable(self, driver) -> bool:
        try:
            title = driver.title or ""
        except Exception:
            title = ""
        blob = title
        try:
            blob += " " + ((driver.page_source or "")[:2500])
        except Exception:
            pass
        keys = (
            "このサイトにアクセスできません",
            "This site can’t be reached",
            "This site can't be reached",
            "ERR_CONNECTION",
            "ERR_NAME_NOT_RESOLVED",
            "ERR_INTERNET_DISCONNECTED",
            "ERR_CONNECTION_TIMED_OUT",
            "ERR_CONNECTION_RESET",
            "ERR_ADDRESS_UNREACHABLE",
            "网页无法访问",
            "无法访问此网站",
            "页面无法访问",
        )
        return any(k in blob for k in keys)

    def _yahoo_current_item_id(self, driver) -> str:
        try:
            cur = driver.current_url or ""
        except Exception:
            cur = ""
        return (item_id_from_url(cur) or extract_yahoo_item_id(cur) or "").strip()

    def _yahoo_focus_main_window(self, driver) -> None:
        try:
            handles = list(driver.window_handles or [])
        except Exception:
            return
        if not handles:
            return
        try:
            driver.switch_to.window(handles[0])
        except Exception:
            pass

    def _yahoo_page_unopened(self, driver) -> bool:
        try:
            cur = (driver.current_url or "").strip().lower()
        except Exception:
            cur = ""
        if (not cur) or cur.startswith("about:") or cur in ("data:,",):
            return True
        return self._yahoo_chrome_unreachable(driver)

    def _hard_goto_yahoo_item(self, driver, product_url: str, item_id: str) -> None:
        """
        打开本单商品页。仅当当前 URL 已是另一件商品时才 about:blank 卸旧页，
        避免网络差时卸页后跳不出去、一直停在空白页。
        """
        self._yahoo_focus_main_window(driver)
        target = (product_url or "").split("#")[0].strip()
        cur_id = self._yahoo_current_item_id(driver)
        leftover = bool(
            cur_id and item_id and cur_id.lower() != item_id.lower()
        )
        if leftover:
            self.logger.info(
                "雅虎闲置：当前停在其他商品 %s，先卸页再打开 %s",
                cur_id,
                item_id,
            )
            try:
                self.browser_manager.navigate("about:blank")
            except Exception:
                pass
            time.sleep(0.2)
        self.browser_manager.navigate(target)
        if item_id and self._yahoo_current_item_id(driver).lower() == item_id.lower():
            return
        if self._yahoo_page_unopened(driver):
            return
        deadline = time.time() + 8.0
        while time.time() < deadline:
            if item_id and self._yahoo_current_item_id(driver).lower() == item_id.lower():
                return
            if self._yahoo_chrome_unreachable(driver):
                return
            time.sleep(0.3)

    def _wait_yahoo_item_page(self, driver, item_id: str, wait_sec: int) -> bool:
        if not item_id:
            return False
        deadline = time.time() + max(1, int(wait_sec))
        wrong_url_hits = 0
        while time.time() < deadline:
            if self._yahoo_page_unopened(driver) or self._yahoo_chrome_unreachable(driver):
                try:
                    err_title = (driver.title or "").strip()[:80]
                except Exception:
                    err_title = ""
                self.logger.warning(
                    "雅虎闲置：商品页打不开（空白/错误页）item=%s title=%s",
                    item_id,
                    err_title,
                )
                return False
            try:
                if self._read_yahoo_item_identity(driver, item_id).get("matched"):
                    return True
            except Exception:
                pass
            url_id = self._yahoo_current_item_id(driver)
            if url_id and url_id.lower() != item_id.lower():
                wrong_url_hits += 1
                if wrong_url_hits >= 3:
                    self.logger.warning(
                        "雅虎闲置：URL 已是其他商品，停止等待 item=%s url_item=%s",
                        item_id,
                        url_id,
                    )
                    return False
            else:
                wrong_url_hits = 0
            time.sleep(0.4)
        return bool(self._read_yahoo_item_identity(driver, item_id).get("matched"))

    def _wait_yahoo_checkout_page(self, driver, item_id: str, wait_sec: int) -> bool:
        """点击購入手続きへ后，等到 /item/{id}/order（含 paypayfleamarket-sec）。"""
        expected = (item_id or "").strip().lower()

        def _ready(d) -> bool:
            try:
                cur = (d.current_url or "").lower()
            except Exception:
                return False
            if "/order" not in cur:
                return False
            uid = (
                item_id_from_url(cur) or extract_yahoo_item_id(cur) or ""
            ).strip().lower()
            if expected and uid and uid != expected:
                return False
            return True

        try:
            WebDriverWait(driver, max(1, int(wait_sec))).until(_ready)
            return True
        except TimeoutException:
            return _ready(driver)

    def _open_yahoo_item_page(
        self, driver, product_url: str, item_id: str, wait_sec: int
    ) -> Tuple[bool, str]:
        """打开本单商品页。网络打不开时返回「商品页打不开」，不要写成商品不符。"""
        last_err = "商品页未切到目标商品"
        ident_wait = min(12, max(4, int(wait_sec or 12)))
        leftover = ""
        max_attempts = max(2, int(self.y_cfg.get("open_item_retry", 2) or 2))
        for attempt in range(1, max_attempts + 1):
            try:
                self._hard_goto_yahoo_item(driver, product_url, item_id)
            except Exception as e:
                last_err = "打开商品页失败: %s" % e
                self.logger.warning("雅虎闲置：%s（%s/%s）", last_err, attempt, max_attempts)
                continue
            self._wait_yahoo_item_page(driver, item_id, ident_wait)
            extra = float(self.y_cfg.get("wait_after_product_load_seconds", 2))
            if extra > 0:
                time.sleep(extra)
            ident = self._read_yahoo_item_identity(driver, item_id)
            if ident.get("matched"):
                if leftover:
                    self.logger.info(
                        "雅虎闲置：卸旧页后已切到目标商品 leftover=%s item=%s attempt=%s",
                        leftover,
                        item_id,
                        attempt,
                    )
                return True, ""
            try:
                cur = driver.current_url or ""
            except Exception:
                cur = ""
            try:
                title = (driver.title or "").strip()[:80]
            except Exception:
                title = ""
            if self._yahoo_page_unopened(driver) or self._is_generic_listing_title(
                title
            ):
                last_err = (
                    "商品页打不开（网络超时/空白页）item=%s url=%s title=%s"
                    % (item_id, cur or "about:blank", title)
                )
                self.logger.warning(
                    "雅虎闲置：%s，本轮不再连打（%s/%s）",
                    last_err,
                    attempt,
                    max_attempts,
                )
                return False, last_err
            page_id = str(ident.get("item_id") or "").strip() or "empty"
            if page_id not in ("empty", item_id) and not leftover:
                leftover = page_id
            last_err = (
                "商品页未切到目标商品 item=%s 当前=%s leftover=%s url=%s title=%s"
                % (item_id, page_id, leftover or "-", cur, title)
            )
            if attempt < max_attempts:
                self.logger.warning(
                    "雅虎闲置：%s，再打开一次（%s/%s）",
                    last_err,
                    attempt,
                    max_attempts,
                )
        return False, last_err

    @staticmethod
    def _open_fail_is_network(err: str) -> bool:
        blob = str(err or "").lower()
        keys = (
            "about:blank",
            "商品页打不开",
            "网络超时",
            "空白页",
            "timed out",
            "timeout",
            "http 0",
            "getaddrinfo",
            "打不开或标题未就绪",
        )
        return any(k in blob for k in keys)

    def _yahoo_missing_buy_button_reason(
        self, driver, item_id: str, waited: int
    ) -> str:
        """购买按钮超时：区分已售出 / 登录 / 验证 / 页面异常。"""
        try:
            cur = driver.current_url or ""
        except Exception:
            cur = ""
        try:
            title = (driver.title or "").strip()[:80]
        except Exception:
            title = ""
        snap: Dict[str, Any] = {}
        try:
            snap = self.read_bargain_page_state(driver, item_id) or {}
        except Exception:
            snap = {}
        src = ""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        page_id = str(snap.get("page_item_id") or "")
        buy_kind = str(snap.get("buy_kind") or "none")
        if snap.get("sold"):
            return (
                "商品已售出或已删除，页面无购买按钮 item=%s page_id=%s url=%s title=%s"
                % (item_id, page_id or "empty", cur, title)
            )
        loc = (cur + " " + title).lower()
        if "login.yahoo" in loc or "/login" in loc:
            return (
                "商品页疑似未登录，未出现购买按钮 item=%s url=%s title=%s"
                % (item_id, cur, title)
            )
        if "認証" in src[:4000] or "captcha" in src[:4000].lower():
            return (
                "商品页疑似验证码/人机验证，未出现购买按钮 item=%s url=%s title=%s"
                % (item_id, cur, title)
            )
        return (
            "商品页在 %s 秒内未出现购买按钮 #item_buy_button item=%s page_id=%s "
            "buy_kind=%s sold=%s url=%s title=%s"
            % (
                waited,
                item_id,
                page_id or "empty",
                buy_kind,
                bool(snap.get("sold")),
                cur,
                title,
            )
        )

    @staticmethod
    def _listing_title_core(title: str) -> str:
        s = " ".join(html.unescape(title or "").split())
        for sep in ("｜", "|"):
            s = s.split(sep)[0].strip()
        return s

    @staticmethod
    def _is_generic_listing_title(title: str) -> bool:
        """站点壳 / Chrome 错误页 / 结算页标题，还不是商品名。"""
        raw = " ".join((title or "").split())
        if not raw:
            return True
        unready = (
            "このサイトにアクセスできません",
            "This site can’t be reached",
            "This site can't be reached",
            "ERR_CONNECTION",
            "ERR_NAME_NOT_RESOLVED",
            "ERR_INTERNET_DISCONNECTED",
            "ERR_CONNECTION_TIMED_OUT",
            "ERR_CONNECTION_RESET",
            "ERR_ADDRESS_UNREACHABLE",
            "网页无法访问",
            "无法访问此网站",
            "页面无法访问",
            "ページは動作していません",
            "about:blank",
        )
        low = raw.lower()
        if any(u.lower() in low for u in unready):
            return True
        core = YahooFleaMarketOrderProcessor._listing_title_core(raw)
        if not core:
            return True
        compact = re.sub(r"\s+", "", core)
        if compact in (
            "Yahoo!フリマ",
            "Yahooフリマ",
            "PayPayフリマ",
            "Yahoo!フリマ（旧PayPayフリマ）",
            "Yahoo!フリマ(旧PayPayフリマ)",
        ):
            return True
        if re.fullmatch(r"Yahoo!?[!！]?フリマ(（旧PayPayフリマ）|\(旧PayPayフリマ\))?", compact):
            return True
        generic = ("購入手続き", "購入が完了", "購入内容", "お支払い")
        return any(g in core for g in generic) and len(core) < 40

    @staticmethod
    def _title_looks_like_item_id(title: str, item_id: str = "", goods_no: str = "") -> bool:
        t = " ".join((title or "").split())
        if not t or t == "未知商品":
            return True
        tl = t.lower()
        if item_id and tl == item_id.strip().lower():
            return True
        if goods_no and tl == goods_no.strip().lower():
            return True
        return bool(re.match(r"^z[0-9a-z_-]+$", tl))

    @classmethod
    def _expected_listing_title(
        cls,
        product: Optional[Dict[str, Any]],
        api_data: Optional[dict],
        item_id: str,
    ) -> str:
        """期望标题：商品 API 标题优先；EDI 的 GoodsNo 不能当标题。"""
        if isinstance(api_data, dict):
            t = str(api_data.get("title") or "").strip()
            bag = api_data.get("item") if isinstance(api_data.get("item"), dict) else {}
            if not t:
                t = str(bag.get("title") or bag.get("name") or "").strip()
            t = " ".join(t.split())
            if t and not cls._title_looks_like_item_id(t, item_id):
                return t
        gno = str((product or {}).get("goods_no") or (product or {}).get("no") or "")
        for key in ("name", "title", "goods_name"):
            t = " ".join(str((product or {}).get(key) or "").split())
            if t and not cls._title_looks_like_item_id(t, item_id, gno):
                return t
        return ""

    def _wrong_item_reason(
        self,
        driver,
        expected_id: str,
        stage: str,
        expected_title: str = "",
    ) -> str:
        """当前页 URL / 页面身份 / 标题与订单不一致时返回原因，一致返回空串。"""
        expected = (expected_id or "").strip()
        if not expected:
            return ""
        try:
            cur = driver.current_url or ""
        except Exception:
            cur = ""
        url_id = (item_id_from_url(cur) or extract_yahoo_item_id(cur) or "").strip()
        ident = self._read_yahoo_item_identity(driver, expected)
        page_id = str(ident.get("item_id") or "").strip()
        if url_id and url_id.lower() != expected.lower():
            return (
                "雅虎闲置：%s商品ID与订单不符，已中止下单。订单item=%s 当前URL的item=%s URL=%s"
                % (stage, expected, url_id, cur)
            )
        if page_id and page_id.lower() != expected.lower():
            return (
                "雅虎闲置：%s页面商品ID与订单不符，已中止下单。订单item=%s 页面item=%s URL=%s"
                % (stage, expected, page_id, cur)
            )
        exp_title = self._listing_title_core(expected_title)
        page_title = self._listing_title_core(str(ident.get("title") or ""))
        if not exp_title:
            return ""
        require_title = stage in ("商品页", "点击购买前")
        if not page_title:
            if require_title:
                return (
                    "雅虎闲置：%s未能读取商品标题，已中止下单。订单item=%s 期望标题=%s URL=%s"
                    % (stage, expected, exp_title[:80], cur)
                )
            return ""
        if self._is_generic_listing_title(page_title):
            if require_title:
                return (
                    "雅虎闲置：%s页面标题不是商品名，已中止下单。订单item=%s 期望标题=%s 页面标题=%s URL=%s"
                    % (stage, expected, exp_title[:80], page_title[:80], cur)
                )
            return ""
        from src.order.yahoo_bargain_service import titles_equivalent

        if not titles_equivalent(exp_title, page_title):
            msg = (
                "雅虎闲置：%s标题与订单不符，已中止下单。订单item=%s 期望标题=%s 页面标题=%s URL=%s"
                % (stage, expected, exp_title[:80], page_title[:80], cur)
            )
            # 完成页商品ID已对上时已实际付款，标题实体差异不得阻断 addNo
            if stage == "完成页":
                self.logger.warning("%s（商品ID已一致，继续完成回调）", msg)
                return ""
            return msg
        return ""

    def _fail_wrong_item(
        self, order: Dict[str, Any], msg: str
    ) -> Tuple[bool, Dict[str, Any]]:
        self.logger.error(msg)
        try:
            self._handle_order_issue(
                order,
                [
                    msg,
                    "未继续加购/完成回调。请人工确认浏览器是否误开其他商品、购买履历是否已误下单。",
                ],
                reason="商品与订单不符",
            )
        except Exception:
            pass
        return False, self._make_summary(order, failure_reason=msg)

    def _extract_item_detail_listed_price(
        self, driver, expected_item_id: str = ""
    ) -> Optional[int]:
        """商品详情标价：优先本单 __NEXT_DATA__，再取「N円」且邻近「送料無料」的主栏。"""
        ident = self._read_yahoo_item_identity(driver, expected_item_id)
        if expected_item_id and ident.get("item_id") and ident["item_id"] != expected_item_id:
            return None
        if ident.get("price"):
            return ident["price"]
        src = ""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        parsed = parse_yahoo_item_identity_from_html(src)
        if expected_item_id and parsed.get("item_id") and parsed["item_id"] != expected_item_id:
            return None
        return parsed.get("price")

    def _find_item_buy_button(self, driver):
        """
        商品页购买入口。议价被卖家同意后文案是「相談した価格で購入手続きへ」，
        未登录/他人看到的是「購入手続きへ」；页面上常有两个相同 id。
        """
        try:
            links = driver.find_elements(By.CSS_SELECTOR, "a#item_buy_button")
        except Exception:
            links = []
        accepted_vis = []
        accepted_any = []
        normal_vis = []
        normal_any = []
        for a in links:
            txt = ""
            try:
                txt = "%s %s" % (a.text or "", a.get_attribute("innerText") or "")
            except Exception:
                pass
            displayed = False
            try:
                displayed = bool(a.is_displayed())
            except Exception:
                displayed = False
            if "相談した価格" in txt:
                (accepted_vis if displayed else accepted_any).append(a)
            else:
                (normal_vis if displayed else normal_any).append(a)
        for bucket in (accepted_vis, accepted_any, normal_vis, normal_any):
            if bucket:
                return bucket[0]
        return None

    def read_bargain_page_state(
        self, driver, expected_item_id: str = ""
    ) -> Dict[str, Any]:
        """
        从已打开的商品页读取议价专属态。
        卖家同意后的价格只出现在登录账号的页面上，商品 API 看不到。
        """
        ident = self._read_yahoo_item_identity(driver, expected_item_id)
        src = ""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        title = ident.get("title") or ""
        exclusive = None
        m = re.search(r"あなたが相談した価格\s*([0-9,]{1,9})\s*円", src)
        if m:
            exclusive = self._yen_text_to_int(m.group(1))
        accepted = bool(
            "あなたが相談した価格に出品者が同意しました" in src
            or "相談した価格で購入手続きへ" in src
            or exclusive
        )
        listed = ident.get("price")
        if listed is None:
            listed = self._extract_item_detail_listed_price(driver, expected_item_id)
        buy = self._find_item_buy_button(driver)
        buy_text = ""
        buy_kind = "none"
        if buy is not None:
            try:
                buy_text = " ".join((buy.text or "").split())
            except Exception:
                buy_text = ""
            if "相談した価格" in buy_text:
                buy_kind = "accepted"
                accepted = True
            elif "購入手続き" in buy_text:
                buy_kind = "normal"
        sold_hints = (
            "この商品は売り切れました",
            "売り切れました",
            "この商品は削除されました",
            "お探しのページは見つかりません",
        )
        sold = (not accepted) and buy_kind == "none" and any(h in src for h in sold_hints)
        if accepted:
            deal = exclusive or listed
        else:
            deal = listed
        return {
            "accepted": accepted,
            "exclusive_price": exclusive,
            "listed_price": listed,
            "deal_price": deal,
            "buy_kind": buy_kind,
            "buy_text": buy_text,
            "sold": sold,
            "title": title,
            "page_item_id": ident.get("item_id") or "",
            "page_matched": bool(ident.get("matched")),
        }

    def inspect_bargain_watch_page(
        self, product_url: str
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """打开商品页（需已登录会话）读取专属议价/标价。"""
        driver = self.browser_manager.get_driver()
        item_id = extract_yahoo_item_id(product_url) or ""
        wait_sec = int(
            self.y_cfg.get("bargain_watch_page_wait_seconds")
            or min(15, int(self.y_cfg.get("product_page_buy_button_wait_seconds", 45)))
        )
        self.logger.info(
            "雅虎闲置议价：打开商品页盯价 wait=%ss item=%s url=%s",
            wait_sec,
            item_id,
            product_url,
        )
        ok, err = self._open_yahoo_item_page(driver, product_url, item_id, wait_sec)
        if not ok:
            return None, err or "打开商品页失败"
        try:
            tab = (driver.title or "").strip()
        except Exception:
            tab = ""
        if self._yahoo_chrome_unreachable(driver) or self._is_generic_listing_title(tab):
            return None, "商品页打不开或标题未就绪 tab=%s" % (tab[:80] or "empty")
        state = self.read_bargain_page_state(driver, expected_item_id=item_id)
        got_id = str(state.get("page_item_id") or "")
        if item_id and got_id and got_id != item_id:
            return None, "商品页未切到目标商品 item=%s 当前=%s" % (item_id, got_id)
        page_title = str(state.get("title") or "").strip()
        if not page_title or self._is_generic_listing_title(page_title):
            try:
                tab = (driver.title or "").strip()[:80]
            except Exception:
                tab = ""
            return None, "商品页标题尚未加载 tab=%s" % (tab or page_title or "empty")
        self.logger.info(
            "雅虎闲置议价：商品页状态 item=%s accepted=%s exclusive=%s listed=%s "
            "deal=%s buy=%s sold=%s title=%s",
            got_id or item_id,
            state.get("accepted"),
            state.get("exclusive_price"),
            state.get("listed_price"),
            state.get("deal_price"),
            state.get("buy_text") or state.get("buy_kind"),
            state.get("sold"),
            (state.get("title") or "")[:80],
        )
        return state, ""

    def _item_api_url(self, item_id: str) -> str:
        tpl = (
            self.y_cfg.get("item_api_template")
            or "https://paypayfleamarket.yahoo.co.jp/api/item/v2/items/{item_id}"
        )
        return tpl.format(item_id=item_id)

    def _item_api_headers(self, item_id: str) -> Dict[str, str]:
        """与页面请求接近的头：部分环境裸 requests 会被拒或握手异常，需 Referer/User-Agent。"""
        ref_tpl = (
            self.y_cfg.get("item_api_referer_template")
            or "https://paypayfleamarket.yahoo.co.jp/item/{item_id}"
        )
        referer = ref_tpl.format(item_id=item_id)
        ua = self.y_cfg.get("item_api_user_agent") or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        return {
            "User-Agent": ua,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
            "Referer": referer,
            "Origin": "https://paypayfleamarket.yahoo.co.jp",
        }

    def _fetch_item_via_curl(
        self,
        full_url: str,
        headers: Dict[str, str],
        timeout: int,
        verify_ssl: bool,
    ) -> Tuple[Optional[dict], Optional[str]]:
        cmd: List[str] = [
            "curl",
            "-s",
            "-w",
            "\n%{http_code}",
            "--connect-timeout",
            "10",
            "--max-time",
            str(timeout),
        ]
        if not verify_ssl:
            cmd.append("-k")
        for k, v in headers.items():
            cmd.extend(["-H", "%s: %s" % (k, v)])
        cmd.append(full_url)
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout + 5,
                encoding="utf-8",
            )
        except FileNotFoundError:
            return None, "未找到 curl，无法拉取雅虎商品 API"
        except subprocess.TimeoutExpired:
            return None, "curl 请求超时"
        out = (result.stdout or "").strip()
        lines = out.split("\n")
        if not lines:
            return None, "curl 无输出"
        code_line = lines[-1].strip()
        body_text = "\n".join(lines[:-1]).strip()
        if not code_line.isdigit():
            return None, "curl 响应异常: %s" % (body_text[:200] or code_line)
        code = int(code_line)
        if code != 200:
            return None, "HTTP %s %s" % (code, (body_text or "")[:200])
        try:
            return (json.loads(body_text) if body_text else None), None
        except Exception:
            return None, "响应非 JSON: %s" % (body_text or "")[:200]

    def _fetch_item_via_requests(
        self,
        url: str,
        params: Dict[str, str],
        headers: Dict[str, str],
        timeout: int,
        verify: bool,
        use_tls12: bool,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if use_tls12:
                from requests import Session

                from src.order.order_fetcher import TLS12Adapter

                sess = Session()
                sess.mount("https://", TLS12Adapter())
                r = sess.get(url, params=params, headers=headers, timeout=timeout, verify=verify)
            else:
                r = requests.get(url, params=params, headers=headers, timeout=timeout, verify=verify)
            if r.status_code != 200:
                return None, "HTTP %s" % r.status_code
            return r.json(), None
        except Exception as e:
            return None, str(e)

    def _fetch_item_status(self, item_id: str) -> Tuple[Optional[dict], Optional[str]]:
        url = self._item_api_url(item_id).strip()
        api = self.config.get("order_api") or {}
        timeout = int(api.get("timeout", 30))
        verify = bool(api.get("verify_ssl", True))
        use_tls12 = bool(api.get("use_tls12", True))
        headers = self._item_api_headers(item_id)
        params = {
            "needCrumb": "true",
            "t": str(int(time.time() * 1000)),
        }
        full_url = "%s%s%s" % (
            url,
            "&" if "?" in url else "?",
            urlencode(params),
        )

        prefer_curl = self.y_cfg.get("item_api_use_curl")
        if prefer_curl is None:
            prefer_curl = bool(api.get("use_curl_for_order_api", False))

        if prefer_curl:
            data, err = self._fetch_item_via_curl(full_url, headers, timeout, verify)
            if data is not None:
                self.logger.debug("雅虎商品API：curl 成功 id=%s", item_id)
                return data, None
            if is_network_outage_error(error_message=err or ""):
                self.logger.warning(
                    "雅虎商品API：curl 网络失败 id=%s err=%s，不再改试 requests",
                    item_id,
                    err,
                )
                return None, err
            self.logger.warning("雅虎商品API：curl 失败 id=%s err=%s，改试 requests", item_id, err)

        data, err = self._fetch_item_via_requests(
            url, params, headers, timeout, verify, use_tls12
        )
        if data is not None:
            self.logger.debug("雅虎商品API：requests 成功 id=%s", item_id)
            return data, None
        self.logger.warning("雅虎商品API：requests 失败 id=%s err=%s", item_id, err)

        if not prefer_curl and self.y_cfg.get("item_api_fallback_curl", True):
            data2, err2 = self._fetch_item_via_curl(full_url, headers, timeout, verify)
            if data2 is not None:
                self.logger.info("雅虎商品API：requests 失败后 curl 成功 id=%s", item_id)
                return data2, None
            return None, err2 or err

        return None, err

    def _make_summary(
        self,
        order: Dict[str, Any],
        *,
        success: bool = False,
        failure_reason: str = "",
        payment_method: str = "yahoo_creditcard",
        check_cart_requested: bool = False,
        check_cart_response: str = "未请求",
        add_no_requested: bool = False,
        add_no_response: str = "未请求",
        update_errors: Optional[List[str]] = None,
        runner_pause_requested: bool = False,
        network_retry_queued: bool = False,
        network_retry_gave_up: bool = False,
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
        if network_retry_queued:
            d["network_retry_queued"] = True
        if network_retry_gave_up:
            d["network_retry_gave_up"] = True
        oid = str(order.get("order_id") or "").strip()
        try:
            if success:
                self._network_retry_q.complete(oid)
            elif not network_retry_queued and not network_retry_gave_up:
                self._network_retry_q.drop(oid)
        except Exception:
            pass
        return d

    NETWORK_RETRY_USER_LOG = "下单可能因网络故障尚未成功，稍后将会重试。"

    def _write_network_retry_order_log(self, order: Dict[str, Any], rec: Optional[Dict[str, Any]]) -> None:
        """用户可见订单日志：网络失败将重试。同一单只写一次。"""
        if rec and rec.get("order_log_written"):
            return
        use_curl = (self.config.get("order_api") or {}).get("use_curl_for_order_api", True)
        oid = order.get("order_id")
        try:
            log_ok, log_err, _ = send_add_order_log_simple(
                order,
                self.NETWORK_RETRY_USER_LOG,
                self.config,
                use_curl=bool(use_curl),
            )
            if log_ok:
                self._network_retry_q.mark_order_log_written(str(oid or ""))
                self.logger.info(
                    "雅虎闲置：已写入用户订单日志 order=%s content=%s",
                    oid,
                    self.NETWORK_RETRY_USER_LOG,
                )
            else:
                self.logger.warning(
                    "雅虎闲置：写入订单日志失败 order=%s err=%s",
                    oid,
                    log_err or "",
                )
        except Exception as e:
            self.logger.warning("雅虎闲置：写入订单日志异常 order=%s: %s", oid, e)

    def _defer_network_retry(
        self, order: Dict[str, Any], reason: str
    ) -> Tuple[bool, Dict[str, Any]]:
        rec = self._network_retry_q.mark_failed(order, reason)
        oid = order.get("order_id")
        attempts = int((rec or {}).get("attempts") or 0)
        nxt = str((rec or {}).get("next_retry_at") or "")
        if rec and rec.get("status") == "gave_up":
            self.logger.error(
                "雅虎闲置：失败队列超过上限，转人工 order=%s attempts=%s %s",
                oid,
                attempts,
                reason,
            )
            try:
                self._handle_order_issue(
                    order,
                    [
                        "商品页/接口多次网络打不开，已停止自动重试",
                        "失败次数=%s" % attempts,
                        reason,
                    ],
                    reason="网络反复失败",
                )
            except Exception:
                pass
            return False, self._make_summary(
                order,
                failure_reason=reason,
                network_retry_queued=True,
                network_retry_gave_up=True,
            )
        self.logger.warning(
            "雅虎闲置：已写入失败队列，等下一轮定时任务再试 "
            "order=%s attempt=%s next=%s %s",
            oid,
            attempts,
            nxt,
            reason,
        )
        self._write_network_retry_order_log(order, rec)
        return False, self._make_summary(
            order, failure_reason=reason, network_retry_queued=True
        )

    def _reject_if_prohibited_text(
        self,
        order: Dict[str, Any],
        text: str,
        *,
        field: str,
    ) -> Optional[Dict[str, Any]]:
        """标题等文本命中禁售关键词：飞书报警并返回失败 summary；未命中返回 None。"""
        from src.order.prohibited_item_guard import (
            is_enabled,
            match_text,
            mark_notified,
            was_notified,
        )

        if not is_enabled(self.config):
            return None
        hit = match_text(text, self.config, field=field)
        if not hit:
            return None
        order_id = str(order.get("order_id") or "未知")
        msg = "疑似禁售商品，已停止购买 分类=%s 关键词=%s" % (
            hit.category,
            hit.keyword,
        )
        self.logger.warning(
            "雅虎闲置：%s order=%s field=%s text=%s",
            msg,
            order_id,
            field,
            (text or "")[:80],
        )
        if not was_notified(self.config, order_id):
            try:
                self.feishu_notifier.notify_order_issue(
                    order_id,
                    [
                        "疑似禁售商品，已跳过自动下单，请人工确认",
                        "分类：%s" % hit.category,
                        "命中关键词：%s（字段 %s）" % (hit.keyword, hit.field),
                        "文本：%s" % hit.snippet,
                    ],
                    user_id=order.get("user_id"),
                    extra="购买前拦截，未点击购买。处理完后台订单后可忽略本条。",
                )
                mark_notified(self.config, order_id)
            except Exception as e:
                self.logger.warning("雅虎闲置：禁售飞书失败 order=%s: %s", order_id, e)
        return self._make_summary(
            order,
            failure_reason=msg,
            runner_pause_requested=False,
        )

    def _screenshot_url_for_callback(
        self,
        order: Dict[str, Any],
        uploaded_url: Optional[str],
        *,
        stage: str,
    ) -> str:
        """截图上传失败只飞书报警，用占位图继续提交接口，不中断下单。"""
        url, used_placeholder = screenshot_url_or_placeholder(uploaded_url, self.config)
        if not used_placeholder:
            return url
        order_id = order.get("order_id", "未知")
        msg = "雅虎闲置：%s截图上传失败，使用占位图继续提交接口 %s" % (stage, url)
        self.logger.warning(msg)
        try:
            self.feishu_notifier.notify_order_issue(
                str(order_id),
                [msg, "请人工核对当时页面；本单未因此中断。"],
                user_id=order.get("user_id"),
                extra="仅报警，截图接口已用占位图继续。",
            )
        except Exception as e:
            self.logger.warning("雅虎闲置：截图占位飞书提醒失败: %s", e)
        return url

    def _dismiss_ok_modal(self, driver, timeout: float = 5.0) -> None:
        """下单后可能出现的 React 弹窗（例：置き配说明），点 OK。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                btns = driver.find_elements(
                    By.XPATH,
                    "//div[@role='dialog']//button[.//div[normalize-space()='OK']]",
                )
                for b in btns:
                    if b.is_displayed():
                        self._random_pre_click_wait("置き配弹窗OK")
                        driver.execute_script("arguments[0].click();", b)
                        time.sleep(0.5)
                        return
            except Exception:
                pass
            time.sleep(0.3)

    def _inspect_yahoo_checkout_payment(self, driver, last4: str, do_click: bool = False):
        try:
            return driver.execute_script(_YAHOO_LOCK_PAYMENT_JS, last4, bool(do_click))
        except Exception as e:
            self.logger.warning("雅虎闲置：读取支付方式失败: %s", e)
            return None

    def _ensure_yahoo_checkout_credit_card(self, driver) -> Optional[str]:
        """
        先检测结算页支付方式。已是「クレジットカード」且尾号符合配置则不点击。
        仅在突发改成 PayPay残高 / 其它卡时才点回去；点不回则中止。
        """
        last4 = self._card_last4()
        if not last4:
            return "未配置信用卡尾号（payment.add_no_credit_card）"
        deadline = time.time() + 8.0
        st = None
        while time.time() < deadline:
            st = self._inspect_yahoo_checkout_payment(driver, last4, False)
            if isinstance(st, dict) and int(st.get("methodCount") or 0) > 0:
                break
            time.sleep(0.3)
        if not isinstance(st, dict) or int(st.get("methodCount") or 0) <= 0:
            return "结算页未出现支付方式选项（method radio）"
        if st.get("ok"):
            self.logger.info(
                "雅虎闲置：支付方式符合规则（クレジットカード 尾号 %s），不点击",
                last4,
            )
            return None
        self.logger.warning(
            "雅虎闲置：支付方式与规则不一致 method=%s balance=%s selected=%s found=%s，点击改回尾号 %s",
            st.get("methodKind"),
            st.get("balanceChecked"),
            st.get("selectedLast4") or "-",
            st.get("foundLast4s") or [],
            last4,
        )
        self._random_pre_click_wait("纠正支付方式%s" % last4)
        last = st
        for _ in range(3):
            self._inspect_yahoo_checkout_payment(driver, last4, True)
            time.sleep(0.4)
            last = self._inspect_yahoo_checkout_payment(driver, last4, False)
            if isinstance(last, dict) and last.get("ok"):
                self.logger.info(
                    "雅虎闲置：已纠正为 クレジットカード 尾号 %s", last4
                )
                return None
            time.sleep(0.35)
        last = last if isinstance(last, dict) else {}
        if last.get("balanceChecked"):
            return (
                "结算页仍选中 PayPay残高，无法改回信用卡尾号 %s（禁止用残高下单）"
                % last4
            )
        if not last.get("foundCard"):
            return (
                "结算页未找到尾号 %s 的信用卡（页面卡尾号=%s），禁止用 PayPay残高 继续"
                % (last4, last.get("foundLast4s") or "-")
            )
        return (
            "结算页支付方式与规则不一致且未能纠正（需要信用卡尾号 %s，method=%s selected=%s）"
            % (last4, last.get("methodKind") or "-", last.get("selectedLast4") or "-")
        )

    def _click_confirm_purchase(self, driver, timeout: int = 25) -> None:
        xp = self.y_cfg.get("confirm_purchase_button_xpath") or (
            "//button[.//div[normalize-space()='購入内容を確認する']]"
        )
        el = WebDriverWait(driver, timeout).until(
            EC.element_to_be_clickable((By.XPATH, xp))
        )
        self._random_pre_click_wait("購入内容を確認する")
        self._js_click_allow_timeout(driver, el, "購入内容を確認する")
        time.sleep(float(self.y_cfg.get("wait_after_confirm_click_seconds", 2)))

    def _click_confirm_ok(self, driver, timeout: int = 25) -> None:
        """第二次确认弹窗：点击 <a id='confirm_ok'>OK</a>。"""
        css = (self.y_cfg.get("confirm_ok_selector") or "a#confirm_ok").strip()
        el = WebDriverWait(driver, timeout).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, css))
        )
        self._random_pre_click_wait("confirm_ok")
        self._js_click_allow_timeout(driver, el, "confirm_ok")
        time.sleep(float(self.y_cfg.get("wait_after_confirm_ok_seconds", 2)))

    def _is_success_page(self, driver, item_id: str) -> bool:
        """成功判定逻辑见 yahoo_fleamarket_order_verify.page_indicates_completed_purchase。"""
        return page_indicates_completed_purchase(driver, item_id, self.y_cfg)

    def _wait_success_page(self, driver, item_id: str) -> Tuple[bool, str]:
        sec = int(self.y_cfg.get("post_confirm_wait_seconds", 120))
        try:
            WebDriverWait(driver, sec).until(lambda d: self._is_success_page(d, item_id))
            return True, driver.current_url
        except TimeoutException:
            return False, driver.current_url or ""

    def _detect_seller_restriction_modal(self, driver) -> str:
        """
        支付确认后出现「購入できません」且说明为出品者限制购买对象时，返回简短原因文案；否则返回空。
        与 3DS 无关，应跳过本单并继续后续调度。
        """
        try:
            dialogs = driver.find_elements(By.CSS_SELECTOR, "div[role='dialog']")
        except Exception:
            return ""
        for d in dialogs:
            try:
                if not d.is_displayed():
                    continue
            except Exception:
                continue
            try:
                h2_text = ""
                for h2 in d.find_elements(By.TAG_NAME, "h2"):
                    h2_text = (h2.text or "").strip()
                    if "購入できません" in h2_text:
                        break
                if "購入できません" not in h2_text:
                    continue
                body = ""
                for p in d.find_elements(By.TAG_NAME, "p"):
                    t = (p.text or "").strip()
                    if t:
                        body = t
                        break
                if "出品者" in body and "制限" in body:
                    return body or "出品者により購入可能ユーザーが制限されています"
            except Exception:
                continue
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        if "購入できません" in src and "出品者" in src and "制限" in src:
            return "この商品は出品者により「購入」ができるユーザーが制限されています"
        return ""

    def _dismiss_seller_restriction_modal(self, driver) -> None:
        """关闭「購入できません」弹窗内的 OK。"""
        try:
            for el in driver.find_elements(
                By.XPATH,
                "//div[@role='dialog']//a[.//div[normalize-space()='OK']]",
            ):
                try:
                    if el.is_displayed():
                        driver.execute_script("arguments[0].click();", el)
                        time.sleep(0.4)
                        return
                except Exception:
                    continue
        except Exception:
            pass

    def _detect_page_not_found(self, driver) -> bool:
        """
        最终确认后商品已被售出/删除时，常见跳转至 404：
        「ご指定のページが見つかりませんでした」
        """
        return page_is_yahoo_not_found(driver, self.y_cfg)

    def _notify_page_not_found_need_human(
        self,
        order: Dict[str, Any],
        item_id: str,
        product_url: str,
        current_url: str,
        *,
        submitted: bool,
        when: str,
        callback_done: bool = False,
    ) -> str:
        """
        完成页变成 Yahoo 404（常见：点确认后被别人买走）。
        submitted=True 表示已点 #confirm_ok，飞书按购买后，请人工确认是否已买。
        """
        order_id = str(order.get("order_id") or "未知")
        if submitted:
            gone_msg = (
                "雅虎闲置：二次确认后出现「ご指定のページが見つかりませんでした」，"
                "可能提交瞬间被他人买走，完成页打不开。"
            )
            if callback_done:
                extra = (
                    "请核对是否已出单。完成回调可能已发出，请立刻人工确认是否已购买："
                    "Yahoo 购买履历、信用卡是否扣款、商品是否由本账号成交。"
                )
            else:
                extra = (
                    "请核对是否已出单。请立刻人工确认是否已购买："
                    "Yahoo 购买履历、信用卡是否扣款、商品是否由本账号成交。"
                    "本单未按成功回调，调度继续。"
                )
        else:
            gone_msg = (
                "雅虎闲置：%s后进入 404 页面，商品可能已被售出或删除，下单可能未成功。"
                % when
            )
            extra = "雅虎闲置：尚未完成最终确认，本单按失败跳过。请人工看商品是否仍在售。"
        self.logger.error(
            "%s order=%s item=%s url=%s",
            gone_msg,
            order_id,
            item_id,
            current_url,
        )
        msgs = [
            gone_msg,
            "页面文案：ご指定のページが見つかりませんでした",
            "商品 item_id=%s url=%s" % (item_id, product_url),
            "当前页面 URL: %s" % (current_url or ""),
        ]
        if submitted:
            msgs.append(
                "请人工确认是否已购买（Yahoo 购买履历 / 信用卡扣款 / 是否本账号成交）。"
            )
        try:
            self.feishu_notifier.notify_order_issue(
                order_id,
                msgs,
                user_id=order.get("user_id"),
                extra=extra,
            )
        except Exception:
            pass
        return gone_msg

    def _wait_success_or_seller_restriction(
        self, driver, item_id: str
    ) -> Tuple[str, str]:
        """
        二次确认后：轮询直到成功页、卖家购限弹窗、商品页 404、或超时。

        Returns:
            ("success", current_url)
            ("seller_restricted", 原因摘要)
            ("payment_failed", 失败文案)
            ("page_not_found", 当前 URL)
            ("timeout", 当前 URL)
        """
        sec = int(self.y_cfg.get("post_confirm_wait_seconds", 120))
        poll = float(self.y_cfg.get("post_confirm_poll_seconds", 1.5))
        deadline = time.time() + max(5, sec)
        while time.time() < deadline:
            if self._detect_page_not_found(driver):
                return "page_not_found", driver.current_url or ""
            reason = self._detect_seller_restriction_modal(driver)
            if reason:
                self._dismiss_seller_restriction_modal(driver)
                return "seller_restricted", reason
            pay_fail = page_suggests_purchase_failed(driver)
            if pay_fail:
                return "payment_failed", pay_fail
            if self._is_success_page(driver, item_id):
                return "success", driver.current_url or ""
            time.sleep(max(0.3, poll))
        if self._detect_page_not_found(driver):
            return "page_not_found", driver.current_url or ""
        reason2 = self._detect_seller_restriction_modal(driver)
        if reason2:
            self._dismiss_seller_restriction_modal(driver)
            return "seller_restricted", reason2
        pay_fail2 = page_suggests_purchase_failed(driver)
        if pay_fail2:
            return "payment_failed", pay_fail2
        return "timeout", driver.current_url or ""

    def process_order(self, order: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        order_id = order.get("order_id", "未知")
        products: List[Dict[str, Any]] = order.get("products") or []
        self.logger.info("雅虎闲置：开始处理订单 %s，商品数 %s", order_id, len(products))

        if not products:
            return False, self._make_summary(order, failure_reason="订单无商品")

        if len(products) > 1:
            self.logger.warning("雅虎闲置当前按单商品处理，本单含 %s 个商品，仅处理第一个", len(products))

        product = products[0]
        product_url = (product.get("url") or "").strip()
        item_id = extract_yahoo_item_id(product_url)
        if not item_id:
            return False, self._make_summary(order, failure_reason="无法从商品 URL 解析 item id: %s" % product_url)

        if self._network_retry_q.should_wait(str(order_id)):
            nxt = self._network_retry_q.next_retry_label(str(order_id))
            self.logger.info(
                "雅虎闲置：失败队列冷却中，本轮不打开商品页 order=%s next=%s",
                order_id,
                nxt or "-",
            )
            self._network_retry_q.note_waiting(order, "失败队列冷却中")
            return False, self._make_summary(
                order,
                failure_reason="失败队列冷却中，下一轮再试 next=%s" % (nxt or "-"),
                network_retry_queued=True,
            )

        # 优先 API 校验可买
        data, err = self._fetch_item_status(item_id)
        if data and str(data.get("status", "")).upper() == "SOLD":
            msg = "商品已售出（API status=SOLD） item=%s url=%s" % (item_id, product_url)
            self.logger.warning(msg)
            self._handle_sold_cancel(order, msg)
            return False, self._make_summary(order, failure_reason=msg)
        if err:
            if is_network_outage_error(error_message=err) or self._open_fail_is_network(
                err
            ):
                return self._defer_network_retry(
                    order, "商品API网络失败（不打开页面）: %s" % err
                )
            self.logger.warning("雅虎闲置：商品 API 请求失败（将尝试页面兜底）: %s", err)
        if data:
            api_title = str(data.get("title") or "")
            item = data.get("item") if isinstance(data.get("item"), dict) else {}
            if not api_title:
                api_title = str(item.get("title") or item.get("name") or "")
            blocked = self._reject_if_prohibited_text(
                order, api_title, field="item_api_title"
            )
            if blocked:
                return False, blocked

        expected_title = self._expected_listing_title(
            product, data if isinstance(data, dict) else None, item_id
        )
        if expected_title:
            self.logger.info("雅虎闲置：本单期望标题 %s", expected_title[:80])
        else:
            self.logger.warning("雅虎闲置：无可用期望标题，本单仅核对商品ID")

        driver = self.browser_manager.get_driver()
        use_curl = (self.config.get("order_api") or {}).get("use_curl_for_order_api", True)

        buy_wait = int(self.y_cfg.get("product_page_buy_button_wait_seconds", 45))
        self.logger.info("雅虎闲置：打开商品页并核对商品ID与标题 %s", product_url)
        ok_open, open_err = self._open_yahoo_item_page(
            driver, product_url, item_id, buy_wait
        )
        if not ok_open:
            msg = open_err or "打开商品页失败"
            if self._open_fail_is_network(msg) or self._yahoo_page_unopened(driver):
                return self._defer_network_retry(order, msg)
            self.logger.error("雅虎闲置：%s order=%s", msg, order_id)
            try:
                self._handle_order_issue(
                    order,
                    [msg, "订单商品=%s url=%s" % (item_id, product_url)],
                    reason="商品页与订单不符",
                )
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        wrong = self._wrong_item_reason(
            driver, item_id, "商品页", expected_title=expected_title
        )
        if wrong:
            return self._fail_wrong_item(order, wrong)

        # 已确认是本单详情页后再等购买按钮（配置默认 45 秒）
        btn_wait = max(8, int(buy_wait or 45))
        try:
            WebDriverWait(driver, btn_wait).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "a#item_buy_button"))
            )
            self.logger.info(
                "雅虎闲置：商品页已出现购买按钮，当前 URL: %s",
                driver.current_url or "",
            )
        except TimeoutException:
            msg = self._yahoo_missing_buy_button_reason(driver, item_id, btn_wait)
            self.logger.warning(msg)
            try:
                self._handle_order_issue(order, [msg], reason="雅虎闲置不可购")
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        # 页面兜底：无购买按钮则视为不可买
        clickable = self._find_item_buy_button(driver)
        if clickable is None:
            msg = self._yahoo_missing_buy_button_reason(driver, item_id, 0)
            self.logger.warning(msg)
            try:
                self._handle_order_issue(order, [msg], reason="雅虎闲置不可购")
            except Exception:
                pass
            return False, self._make_summary(order, failure_reason=msg)

        ident = self._read_yahoo_item_identity(driver, item_id)
        wrong = self._wrong_item_reason(
            driver, item_id, "点击购买前", expected_title=expected_title
        )
        if wrong:
            return self._fail_wrong_item(order, wrong)
        blocked = self._reject_if_prohibited_text(
            order, str(ident.get("title") or ""), field="page_title"
        )
        if blocked:
            return False, blocked

        buy_label = ""
        try:
            buy_label = " ".join((clickable.text or "").split())
        except Exception:
            buy_label = ""
        if not buy_label:
            buy_label = "購入手続きへ"

        from src.utils.dev_test import stop_before_purchase as _dev_stop_buy

        if _dev_stop_buy(self.config):
            self.logger.warning(
                "本地测试：已找到购买按钮，按配置停在购买前 item=%s url=%s",
                item_id,
                product_url,
            )
            return True, self._make_summary(
                order,
                success=True,
                failure_reason="本地测试：停在购买前（未点击購入手続きへ）",
            )

        try:
            self._random_pre_click_wait("商品页%s" % buy_label)
            self._js_click_allow_timeout(driver, clickable, buy_label or "購入手続きへ")
            time.sleep(float(self.y_cfg.get("wait_after_buy_click_seconds", 3)))
        except Exception as e:
            self.logger.error("雅虎闲置：点击购买失败: %s", e)
            return False, self._make_summary(order, failure_reason="点击购买失败: %s" % e)

        checkout_wait = int(self.y_cfg.get("checkout_page_wait_seconds") or 20)
        if not self._wait_yahoo_checkout_page(driver, item_id, checkout_wait):
            try:
                cur = driver.current_url or ""
            except Exception:
                cur = ""
            msg = "雅虎闲置：点击購入手続きへ后未进入下单确认页 URL=%s" % cur
            self.logger.error(msg)
            return False, self._make_summary(order, failure_reason=msg)

        wrong = self._wrong_item_reason(
            driver, item_id, "下单确认页", expected_title=expected_title
        )
        if wrong:
            return self._fail_wrong_item(order, wrong)

        # 进入下单页后，若出现卖家限制购买用户（疑似拉黑）：删单退款 + 用户日志
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        seller_restrict_text = "この商品は出品者により「購入」ができるユーザーが制限されています"
        if seller_restrict_text in src:
            fail = self._handle_seller_restrict_cancel(
                order, item_id, product_url, seller_restrict_text
            )
            return False, self._make_summary(
                order,
                failure_reason=fail,
                runner_pause_requested=False,
            )

        self._dismiss_ok_modal(driver, timeout=float(self.y_cfg.get("modal_ok_seconds", 6)))

        # 检测支付方式；已是信用卡尾号则不点，仅突发不一致时纠正
        pay_err = self._ensure_yahoo_checkout_credit_card(driver)
        if pay_err:
            self.logger.error("雅虎闲置：%s order=%s item=%s", pay_err, order_id, item_id)
            self._handle_order_issue(order, [pay_err], reason="支付方式与规则不一致")
            return False, self._make_summary(order, failure_reason=pay_err)

        # 后端传价一律以当前页真实金额为准（不用订单接口价 / 商品 API 价）
        price_int, price_err = self._require_page_price(driver, "下单确认页-回调前")
        if not price_int:
            return False, self._make_summary(order, failure_reason=price_err)
        bad_price = self._price_looks_like_balance_mistake(
            price_int, self._product_order_yen(product)
        )
        if bad_price:
            self.logger.error("雅虎闲置：%s order=%s item=%s", bad_price, order_id, item_id)
            self._handle_order_issue(order, [bad_price], reason="页面价格异常")
            return False, self._make_summary(order, failure_reason=bad_price)

        # addedCartCallbackSimple 需要站点特定字段；不要复用骏河屋默认值
        callback_product = dict(product or {})
        callback_product["goods_no"] = (
            str(callback_product.get("goods_no") or callback_product.get("no") or "").strip() or item_id
        )
        callback_product["shop_id"] = self._store_name()
        callback_product["quantity"] = int(callback_product.get("quantity") or 1)
        callback_product["name"] = callback_product.get("name") or (data.get("title") if isinstance(data, dict) else "") or item_id
        callback_product["price"] = price_int

        # addedCartCallbackSimple：与骏河屋一致（单商品）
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
            return False, self._make_summary(order, failure_reason="加购回调异常: %s" % e)
        if not ok_cb:
            msgs = [
                "雅虎闲置：addedCartCallbackSimple 未成功（Message=%s）" % (cb_msg or "-")
            ]
            self._handle_order_issue(order, msgs, reason="加购回调失败")
            return False, self._make_summary(
                order,
                failure_reason="addedCartCallbackSimple 未成功: %s" % (cb_msg or "-"),
            )

        # 确认页：再次取当前页真实价 → 截图 + checkCartGoodsSimple
        price_int, price_err = self._require_page_price(driver, "下单确认页-checkCart前")
        if not price_int:
            return False, self._make_summary(order, failure_reason=price_err)
        bad_price2 = self._price_looks_like_balance_mistake(
            price_int, self._product_order_yen(product)
        )
        if bad_price2:
            self.logger.error("雅虎闲置：%s order=%s item=%s", bad_price2, order_id, item_id)
            self._handle_order_issue(order, [bad_price2], reason="页面价格异常")
            return False, self._make_summary(
                order,
                failure_reason=bad_price2,
                check_cart_requested=False,
            )
        callback_product["price"] = price_int
        goods_no_for_check = callback_product["goods_no"]
        goods_list = [
            {
                "No": goods_no_for_check,
                "Num": 1,
                "StoreName": self._store_name(),
                "Price": price_int,
            }
        ]
        shot_path = None
        ok_chk, chk_err, chk_raw = False, "", ""
        try:
            uploaded = ""
            try:
                shot_path = take_full_page_screenshot(driver)
                uploaded = upload_screenshot_get_url(shot_path, self.config) or ""
            except Exception as e:
                self.logger.warning("雅虎闲置：确认页截图/上传异常: %s", e)
            screen_url = self._screenshot_url_for_callback(
                order, uploaded, stage="确认页-checkCart"
            )
            ok_chk, chk_err, chk_raw = check_cart_goods_simple(
                order,
                total=price_int,
                goods_fee=price_int,
                operate_fee=0,
                screenshot_url=screen_url,
                config=self.config,
                goods_list_override=goods_list,
                use_curl=use_curl,
            )
        finally:
            if shot_path:
                try:
                    import os

                    os.remove(shot_path)
                except Exception:
                    pass

        if not ok_chk:
            msgs = ["checkCartGoodsSimple 失败: %s" % chk_err]
            self._handle_order_issue(order, msgs, reason="结算校验失败")
            return False, self._make_summary(
                order,
                failure_reason=chk_err or "checkCartGoodsSimple 失败",
                check_cart_requested=True,
                check_cart_response=(chk_raw or "")[:500],
            )

        # 点确认前再检测一次；一致则不点
        pay_err2 = self._ensure_yahoo_checkout_credit_card(driver)
        if pay_err2:
            self.logger.error("雅虎闲置：%s order=%s item=%s", pay_err2, order_id, item_id)
            self._handle_order_issue(order, [pay_err2], reason="支付方式与规则不一致")
            return False, self._make_summary(
                order,
                failure_reason=pay_err2,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        # 最终确认
        try:
            self._click_confirm_purchase(driver)
        except Exception as e:
            return False, self._make_summary(
                order,
                failure_reason="点击「購入内容を確認する」失败: %s" % e,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        # 「購入内容を確認する」后也可能直接跳到 404（售出/删除）
        if self._detect_page_not_found(driver):
            cur = ""
            try:
                cur = driver.current_url or ""
            except Exception:
                pass
            gone_msg = self._notify_page_not_found_need_human(
                order,
                item_id,
                product_url,
                cur,
                submitted=False,
                when="点击「購入内容を確認する」",
            )
            return False, self._make_summary(
                order,
                failure_reason=gone_msg,
                check_cart_requested=True,
                check_cart_response="ok",
                runner_pause_requested=False,
            )

        # 第二次确认：弹窗点击 OK 才会正式提交
        try:
            self._click_confirm_ok(driver)
        except Exception as e:
            # 弹窗未出现时，再扫一次是否已是 404
            if self._detect_page_not_found(driver):
                cur = ""
                try:
                    cur = driver.current_url or ""
                except Exception:
                    pass
                gone_msg = self._notify_page_not_found_need_human(
                    order,
                    item_id,
                    product_url,
                    cur,
                    submitted=False,
                    when="二次确认弹窗未出现",
                )
                return False, self._make_summary(
                    order,
                    failure_reason=gone_msg,
                    check_cart_requested=True,
                    check_cart_response="ok",
                    runner_pause_requested=False,
                )
            return False, self._make_summary(
                order,
                failure_reason="点击二次确认 #confirm_ok 失败: %s" % e,
                check_cart_requested=True,
                check_cart_response="ok",
            )

        outcome, info_after_confirm = self._wait_success_or_seller_restriction(driver, item_id)
        if outcome == "page_not_found":
            gone_msg = self._notify_page_not_found_need_human(
                order,
                item_id,
                product_url,
                info_after_confirm or "",
                submitted=True,
                when="最终确认后",
            )
            return False, self._make_summary(
                order,
                failure_reason=gone_msg,
                check_cart_requested=True,
                check_cart_response="ok",
                runner_pause_requested=False,
            )
        if outcome == "seller_restricted":
            fail = self._handle_seller_restrict_cancel(
                order, item_id, product_url, info_after_confirm or ""
            )
            return False, self._make_summary(
                order,
                failure_reason=fail,
                check_cart_requested=True,
                check_cart_response="ok",
                runner_pause_requested=False,
            )
        if outcome == "payment_failed":
            fail = (
                "雅虎闲置：购买未完成，支付信息被拒绝（%s）。未按成功回调。"
                % (info_after_confirm or "購入手続きが完了できませんでした")
            )
            self.logger.error("%s order=%s item=%s", fail, order_id, item_id)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [
                        fail,
                        "页面弹窗：購入できません / 購入手続きが完了できませんでした。"
                        "入力したお支払い情報をご確認ください",
                        "商品 item_id=%s url=%s" % (item_id, product_url),
                    ],
                    user_id=order.get("user_id"),
                    extra="未实际成交。请核对信用卡/PayPay 支付方式后重试。"
                    "本单未按成功回调，调度继续。",
                )
            except Exception:
                pass
            return False, self._make_summary(
                order,
                failure_reason=fail,
                check_cart_requested=True,
                check_cart_response="ok",
                runner_pause_requested=False,
            )

        ok_trade = outcome == "success"
        final_url = info_after_confirm
        stall_msg = ""
        if not ok_trade:
            stall_hint = ""
            try:
                stall_hint = describe_purchase_stall(driver, item_id)
            except Exception:
                stall_hint = ""
            # 勿写 /item/<id>/...：飞书 HTML 会把 <id> 吃掉变成 /item//order/done
            stall_msg = (
                "雅虎闲置：二次确认后未在 %s 秒内进入成功页（/item/%s/order/done 或成功文案），"
                "可能 3DS 或页面异常。当前 URL: %s"
                % (
                    int(self.y_cfg.get("post_confirm_wait_seconds", 120)),
                    item_id,
                    final_url,
                )
            )
            self.logger.error("%s %s", stall_msg, stall_hint)
            recovered, detail_url = try_recover_after_success_page_timeout(
                driver,
                item_id,
                self.y_cfg,
                self.logger,
                item_api_check=self._fetch_item_status,
            )
            if recovered:
                ok_trade = True
                final_url = detail_url or (driver.current_url or "")
                self.logger.info(
                    "雅虎闲置：完成页等待超时，经页面二次核验视为已成交，继续后续截图与回调"
                )
            elif not order.get("from_bargain"):
                # 页面核验未成功：不调 addNo，交给人工。议价达价单可能再试一次，此处先不飞书
                try:
                    self.feishu_notifier.notify_order_issue(
                        str(order_id),
                        [stall_msg, stall_hint] if stall_hint else [stall_msg],
                        user_id=order.get("user_id"),
                        extra="页面二次核验未确认成交，未调用 addNoCallbackSimple。"
                        "请人工核对支付/3DS/购买履历。本单按失败跳过，调度继续。",
                    )
                except Exception:
                    pass

        if not ok_trade:
            return False, self._make_summary(
                order,
                failure_reason=stall_msg,
                check_cart_requested=True,
                check_cart_response="ok",
                # runner_pause_requested=bool(
                #     self.y_cfg.get("pause_runner_on_order_stall", True)
                # ),
                runner_pause_requested=False,
            )

        if self._detect_page_not_found(driver):
            gone_msg = self._notify_page_not_found_need_human(
                order,
                item_id,
                product_url,
                (driver.current_url or final_url or ""),
                submitted=True,
                when="判定成功后复查",
            )
            return False, self._make_summary(
                order,
                failure_reason=gone_msg,
                check_cart_requested=True,
                check_cart_response="ok",
                runner_pause_requested=False,
            )

        wrong = self._wrong_item_reason(
            driver, item_id, "完成页", expected_title=expected_title
        )
        if not wrong:
            done_id = item_id_from_url(final_url or "")
            if done_id and done_id.lower() != item_id.lower():
                wrong = (
                    "雅虎闲置：完成页商品与订单不符，已中止回调。"
                    "订单item=%s 完成页item=%s URL=%s"
                    % (item_id, done_id, final_url or "")
                )
        if wrong:
            return self._fail_wrong_item(order, wrong)

        trade_status, trade_reason, trade_url = confirm_purchase_via_trade_buyer(
            driver, item_id, self.y_cfg, self.logger
        )
        if trade_status not in ("purchased", "skipped"):
            fail = (
                "雅虎闲置：买家交易页未确认已购买，未调用 addNoCallbackSimple。"
                " %s" % (trade_reason or "未知")
            )
            self.logger.error("%s order=%s item=%s url=%s", fail, order_id, item_id, trade_url)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [
                        fail,
                        "核验URL: %s" % (trade_url or "/item/%s/trade/buyer" % item_id),
                    ],
                    user_id=order.get("user_id"),
                    extra="出现「未購入商品の取引をすることはできません」或交易页无法确认时，"
                    "禁止把未购买当成已购买。请人工核对购买履历。本单未按成功回调，调度继续。",
                )
            except Exception:
                pass
            return False, self._make_summary(
                order,
                failure_reason=fail,
                check_cart_requested=True,
                check_cart_response="ok",
                runner_pause_requested=False,
            )

        purchase_url = final_url
        purchase_nobs = [{"no": item_id, "url": purchase_url}]
        credit = self._credit_card()

        ok_add, add_err, add_raw = send_add_no_callback(
            order,
            purchase_nobs,
            credit_card=credit,
            config=self.config,
            use_curl=use_curl,
        )
        if not ok_add:
            msgs = ["addNoCallbackSimple 失败: %s" % add_err]
            self._handle_order_issue(order, msgs, reason="完成回调失败")
            return False, self._make_summary(
                order,
                failure_reason=add_err or "addNoCallbackSimple 失败",
                check_cart_requested=True,
                check_cart_response="ok",
                add_no_requested=True,
                add_no_response=(add_raw or "")[:500],
            )

        # updateGoodsNo 传价：再从当前成功页取真实价；若页面无金额则沿用确认页已抓到的价
        page_price2, price_err2 = self._require_page_price(driver, "成功页-updateGoodsNo前")
        if page_price2:
            price_int = page_price2
        else:
            self.logger.warning(
                "雅虎闲置：%s；updateGoodsNo 沿用确认页价格 %s 円",
                price_err2,
                price_int,
            )
        goods_no_list = [{"no": goods_no_for_check, "price": price_int, "num": 1}]
        shot2 = None
        uploaded2 = ""
        try:
            # 第二张截图前：若详情/完成页实际是 404，仅告警，不中断后续上传与回调
            try:
                page_src = driver.page_source or ""
            except Exception:
                page_src = ""
            if self._detect_page_not_found(driver) or (
                "ご指定のページが見つかりませんでした" in page_src
            ):
                self._notify_page_not_found_need_human(
                    order,
                    item_id,
                    product_url,
                    getattr(driver, "current_url", "") or "",
                    submitted=True,
                    when="完成回调后截图页",
                    callback_done=True,
                )
            try:
                shot2 = take_full_page_screenshot(driver)
                uploaded2 = upload_screenshot_get_url(shot2, self.config) or ""
            except Exception as e:
                self.logger.warning("雅虎闲置：成功页截图/上传异常: %s", e)
                uploaded2 = ""
        finally:
            if shot2:
                try:
                    import os

                    os.remove(shot2)
                except Exception:
                    pass

        detail_shot_url = self._screenshot_url_for_callback(
            order, uploaded2, stage="成功页-updateGoodsNo"
        )
        update_errors: List[str] = []
        ok_u, uerr = send_update_goods_no_callback(
            order,
            item_id,
            goods_no_list,
            detail_shot_url,
            self._store_name(),
            self.config,
            use_curl=use_curl,
        )
        if not ok_u:
            update_errors.append(uerr or "updateGoodsNoCallback 失败")

        self.logger.info("雅虎闲置：订单 %s 处理完成，PurchaseNo=%s", order_id, item_id)
        return True, self._make_summary(
            order,
            success=True,
            check_cart_requested=True,
            check_cart_response="ok",
            add_no_requested=True,
            add_no_response=(add_raw or "")[:200],
            update_errors=update_errors,
        )

    def _has_bargain_widget(self, driver) -> bool:
        try:
            if driver.find_elements(By.CSS_SELECTOR, "#fltdscnt"):
                return True
        except Exception:
            pass
        try:
            if driver.find_elements(
                By.CSS_SELECTOR, 'input[placeholder="購入したい金額を入力"]'
            ):
                return True
        except Exception:
            pass
        return False

    def _page_says_no_bargain(self, driver) -> bool:
        src = ""
        try:
            src = driver.page_source or ""
        except Exception:
            src = ""
        hints = (
            "価格の相談を受け付けていません",
            "値下げ交渉を受け付けていません",
            "この商品は価格の相談対象外",
            "相談を受け付けていません",
        )
        return any(h in src for h in hints)

    def submit_price_consultation(
        self, product_url: str, bargain_yen: int, item_id: str
    ) -> Tuple[bool, str]:
        """
        打开商品页，检测 #fltdscnt 议价窗口，填入 BargainPrice 并提交。
        跳转到 /item/{id}/negotiate 视为提交完成。
        """
        driver = self.browser_manager.get_driver()
        wait_sec = int(self.y_cfg.get("bargain_widget_wait_seconds", 25))
        nego_sec = int(self.y_cfg.get("bargain_negotiate_wait_seconds", 20))
        yen_str = str(int(bargain_yen))
        self.logger.info(
            "雅虎闲置议价：打开商品页提交価格の相談 item=%s yen=%s url=%s",
            item_id,
            yen_str,
            product_url,
        )
        ok, err = self._open_yahoo_item_page(driver, product_url, item_id, wait_sec)
        if not ok:
            return False, err
        page_ready = False
        try:
            WebDriverWait(driver, wait_sec).until(
                lambda d: (
                    d.find_elements(By.CSS_SELECTOR, "#fltdscnt")
                    or d.find_elements(
                        By.CSS_SELECTOR, 'input[placeholder="購入したい金額を入力"]'
                    )
                    or d.find_elements(By.CSS_SELECTOR, "a#item_buy_button")
                )
            )
            page_ready = True
        except TimeoutException:
            page_ready = False
        page_state = self.read_bargain_page_state(driver, expected_item_id=item_id)
        got_id = str(page_state.get("page_item_id") or "")
        if item_id and got_id and got_id != item_id:
            return False, "商品页未切到目标商品 item=%s 当前=%s" % (item_id, got_id)
        if page_state.get("accepted"):
            self.logger.info(
                "雅虎闲置议价：商品页已是卖家同意专属价 exclusive=%s buy=%s",
                page_state.get("exclusive_price"),
                page_state.get("buy_text") or "",
            )
            return True, "卖家已同意议价"

        has_widget = self._has_bargain_widget(driver)
        if self._page_says_no_bargain(driver) or (
            not has_widget and (page_ready or page_state.get("buy_kind") != "none")
        ):
            self.logger.info(
                "雅虎闲置议价：商品不支持议价 item=%s buy=%s widget=%s",
                item_id,
                page_state.get("buy_text") or page_state.get("buy_kind"),
                has_widget,
            )
            return False, "商品不支持议价（无価格の相談窗口）"
        if not has_widget:
            return False, "打开商品页后未出现购买按钮/议价窗口"

        inp = None
        try:
            inp = driver.find_element(
                By.CSS_SELECTOR, "#fltdscnt input[type='tel']"
            )
        except Exception:
            try:
                inp = driver.find_element(
                    By.CSS_SELECTOR,
                    'input[placeholder="購入したい金額を入力"]',
                )
            except Exception:
                inp = None
        if inp is None:
            return False, "议价窗口内未找到金额输入框"

        try:
            driver.execute_script(
                """
                var el = arguments[0];
                var val = arguments[1];
                el.focus();
                var proto = Object.getOwnPropertyDescriptor(
                  window.HTMLInputElement.prototype, 'value'
                );
                if (proto && proto.set) { proto.set.call(el, val); }
                else { el.value = val; }
                el.dispatchEvent(new Event('input', {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                """,
                inp,
                yen_str,
            )
        except Exception as e:
            return False, "填写议价金额失败: %s" % e

        time.sleep(0.4)
        try:
            current = driver.execute_script("return arguments[0].value || '';", inp) or ""
        except Exception:
            current = ""
        if str(current).strip() != yen_str:
            try:
                inp.clear()
                inp.send_keys(yen_str)
            except Exception as e:
                return False, "议价金额未写入输入框: %s" % e

        send_btn = None
        try:
            send_btn = driver.find_element(
                By.CSS_SELECTOR, "#fltdscnt button[data-cl-params*='discount']"
            )
        except Exception:
            try:
                send_btn = driver.find_element(By.CSS_SELECTOR, "#fltdscnt button")
            except Exception:
                send_btn = None
        if send_btn is None:
            return False, "议价窗口内未找到提交按钮"

        from src.utils.dev_test import submit_bargain as _dev_submit_bargain

        if not _dev_submit_bargain(self.config):
            self.logger.warning(
                "本地测试：已填入议价金额 %s，按配置不点击发送 item=%s",
                yen_str,
                item_id,
            )
            return True, "本地测试：已填金额未点发送"

        deadline = time.time() + 8.0
        while time.time() < deadline:
            try:
                disabled = send_btn.get_attribute("disabled")
                if disabled in (None, "false", "0", ""):
                    break
            except Exception:
                break
            time.sleep(0.2)
        try:
            disabled = send_btn.get_attribute("disabled")
            if disabled not in (None, "false", "0", ""):
                return False, "议价提交按钮仍为 disabled，金额可能未生效"
        except Exception:
            pass

        try:
            self._random_pre_click_wait("価格の相談提交")
            driver.execute_script("arguments[0].click();", send_btn)
        except Exception as e:
            return False, "点击议价提交按钮失败: %s" % e

        from src.utils.dev_test import skip_bargain_submit_verify as _dev_skip_nego

        if _dev_skip_nego(self.config):
            self.logger.warning(
                "本地测试：不验证是否进入 /negotiate（未登录也会视为已提交）item=%s",
                item_id,
            )
            return True, "本地测试：跳过协商页校验"

        try:
            WebDriverWait(driver, nego_sec).until(
                lambda d: "/negotiate" in ((d.current_url or "").lower())
            )
        except TimeoutException:
            cur = ""
            try:
                cur = driver.current_url or ""
            except Exception:
                pass
            return False, "提交后未进入协商页 /negotiate 当前URL=%s" % cur

        self.logger.info(
            "雅虎闲置议价：已进入协商页 URL=%s",
            driver.current_url or "",
        )
        return True, ""

    def _handle_seller_restrict_cancel(
        self,
        order: Dict[str, Any],
        item_id: str,
        product_url: str,
        page_reason: str,
    ) -> str:
        """卖家限制购买：cancelOrderSimple 删单退款，成功后写用户可见订单日志。"""
        order_id = order.get("order_id", "未知")
        user_id = order.get("user_id")
        use_curl = (self.config.get("order_api") or {}).get("use_curl_for_order_api", True)
        page_reason = (page_reason or "").strip()
        self.logger.warning(
            "雅虎闲置：卖家限制购买，准备删单退款 order=%s item=%s reason=%s url=%s",
            order_id,
            item_id,
            page_reason[:200],
            product_url,
        )
        try:
            ok, err, raw = send_cancel_order_simple(
                order,
                self.config,
                reason=SELLER_RESTRICT_CANCEL_REASON,
                use_curl=bool(use_curl),
            )
        except Exception as e:
            ok, err, raw = False, "调用异常: %s" % e, ""

        if ok:
            self.logger.info(
                "雅虎闲置：卖家限制购买已删单退款 order=%s %s",
                order_id,
                SELLER_RESTRICT_USER_LOG,
            )
            try:
                log_ok, log_err, _ = send_add_order_log_simple(
                    order,
                    SELLER_RESTRICT_USER_LOG,
                    self.config,
                    use_curl=bool(use_curl),
                )
                if log_ok:
                    self.logger.info(
                        "雅虎闲置：已写入用户订单日志 order=%s content=%s",
                        order_id,
                        SELLER_RESTRICT_USER_LOG,
                    )
                else:
                    self.logger.warning(
                        "雅虎闲置：删单成功但写入订单日志失败 order=%s err=%s",
                        order_id,
                        log_err or "",
                    )
            except Exception as e:
                self.logger.warning("雅虎闲置：写入订单日志异常 order=%s: %s", order_id, e)
            try:
                self.feishu_notifier.notify_order_issue(
                    str(order_id),
                    [
                        "卖家限制购买用户，已自动删单退款",
                        SELLER_RESTRICT_USER_LOG,
                        "商品 item_id=%s url=%s" % (item_id, product_url),
                        "页面原因：%s" % (page_reason or "-"),
                    ],
                    user_id=user_id,
                    extra="已自动删单退款，无需人工；本消息仅作记录。",
                    use_record_webhook=True,
                )
            except Exception as e:
                self.logger.warning("飞书记录群提醒失败: %s", e)
            return "卖家限制购买用户，已删单退款"

        fail_msgs = [
            "雅虎闲置：卖家限制购买用户，无法下单，自动删单退款失败",
            "cancelOrderSimple 失败: %s" % (err or "未知"),
            "商品 item_id=%s url=%s" % (item_id, product_url),
        ]
        if page_reason:
            fail_msgs.append("页面原因：%s" % page_reason)
        if raw:
            fail_msgs.append("响应: %s" % str(raw)[:300])
        self.logger.warning(
            "雅虎闲置：卖家限制购买删单失败，仍通知人工 order=%s err=%s",
            order_id,
            err,
        )
        self._handle_order_issue(order, fail_msgs, reason="雅虎闲置卖家限制")
        return "卖家限制购买用户，删单退款失败: %s" % (err or "未知")

    def _handle_sold_cancel(self, order: Dict[str, Any], sold_msg: str) -> None:
        """API 售罄：调用 cancelOrderSimple；成功则只发记录群，失败仍走人工飞书。"""
        order_id = order.get("order_id", "未知")
        user_id = order.get("user_id")
        use_curl = (self.config.get("order_api") or {}).get("use_curl_for_order_api", True)
        try:
            ok, err, raw = send_cancel_order_simple(
                order, self.config, use_curl=bool(use_curl)
            )
        except Exception as e:
            ok, err, raw = False, "调用异常: %s" % e, ""
        if ok:
            self.logger.info("雅虎闲置：售罄已自动删单退款 order=%s", order_id)
            record_msgs = [sold_msg, "已调用 cancelOrderSimple 自动删单退款"]
            try:
                self.feishu_notifier.notify_order_issue(
                    order_id,
                    record_msgs,
                    user_id=user_id,
                    extra="已自动删单退款，无需人工；本消息仅作记录，供后期反向查询。",
                    use_record_webhook=True,
                )
            except Exception as e:
                self.logger.warning("飞书记录群提醒失败: %s", e)
            return
        fail_msgs = [sold_msg, "cancelOrderSimple 失败: %s" % (err or "未知")]
        if raw:
            fail_msgs.append("响应: %s" % str(raw)[:300])
        self.logger.warning("雅虎闲置：售罄删单失败，仍通知人工 order=%s err=%s", order_id, err)
        self._handle_order_issue(order, fail_msgs, reason="雅虎闲置库存")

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
