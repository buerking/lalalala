# -*- coding: utf-8 -*-
"""
雅虎闲置：支付后未进入完成页时的二次核验（伪 3DS / 页面卡住）。

完成页超时会打开 /order/done、/order 看页面是否已成交。
addNo 前再打开 /item/<id>/trade/buyer 做保险：出现
「未購入商品の取引をすることはできません」则禁止回调，避免未购买被标成已购买。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from selenium.webdriver.common.by import By

from src.browser.browser_manager import BrowserManager

# item_id -> (api_json_or_None, err_or_None)
ItemApiCheck = Callable[[str], Tuple[Optional[dict], Optional[str]]]
_ITEM_ID_IN_URL_RE = re.compile(r"/item/([^/?#]+)", re.IGNORECASE)


def item_id_from_url(url: str) -> str:
    m = _ITEM_ID_IN_URL_RE.search(url or "")
    return (m.group(1) if m else "").strip()


def build_order_detail_candidate_urls(
    item_id: str, y_cfg: Dict[str, Any], current_url: str = ""
) -> List[str]:
    """
    按配置或当前域名生成待尝试的「订单/支付详情」URL 列表（同一 item 可能走 sec 主域）。
    """
    raw = y_cfg.get("order_detail_url_templates")
    if isinstance(raw, list) and raw:
        out: List[str] = []
        for t in raw:
            s = str(t).strip()
            if not s:
                continue
            try:
                out.append(s.format(item_id=item_id))
            except Exception:
                continue
        if out:
            return out

    cur = (current_url or "").lower()
    if "paypayfleamarket-sec" in cur:
        hosts = [
            "https://paypayfleamarket-sec.yahoo.co.jp",
            "https://paypayfleamarket.yahoo.co.jp",
        ]
    else:
        hosts = [
            "https://paypayfleamarket.yahoo.co.jp",
            "https://paypayfleamarket-sec.yahoo.co.jp",
        ]
    out: List[str] = []
    for h in hosts:
        out.append("%s/item/%s/order/done" % (h, item_id))
        out.append("%s/item/%s/order" % (h, item_id))
    return out


def page_is_yahoo_not_found(driver, y_cfg: Optional[Dict[str, Any]] = None) -> bool:
    """
    被他人抢先成交或商品删除后，完成页常变成 Yahoo フリマ 404：
    「ご指定のページが見つかりませんでした」。
    此时 URL 仍可能带 /item/<id>/order/done，不能当成已拍下。
    """
    cfg = y_cfg or {}
    markers = cfg.get("page_not_found_texts") or [
        "ご指定のページが見つかりませんでした",
        "指定のページが見つかりませんでした",
        "ページが見つかりませんでした",
    ]
    try:
        src = driver.page_source or ""
    except Exception:
        src = ""
    if any(str(m).strip() and str(m) in src for m in markers):
        return True
    try:
        title = (driver.title or "").strip()
    except Exception:
        title = ""
    if "見つかりません" in title or "404" in title:
        return True
    return False


# 确认页弹窗「購入できません」：支付信息被拒，并非成交。
# 失败文案「購入手続きが完了できませんでした」包含成功关键词「購入手続きが完了」，
# 且确认页 URL 也是 /item/<id>/order，旧逻辑会误判成功并提交 addNo。
_PURCHASE_FAILED_MARKERS = (
    "購入手続きが完了できませんでした",
    "入力したお支払い情報をご確認",
    "お支払い情報をご確認ください",
)

# 买家交易页 /item/<id>/trade/buyer：未买到会明确报错，比 /order/done 更可靠。
# 未购买：未購入商品の取引をすることはできません（API 2109-01-0115 / 403）
# 已购买：出品者の発送をお待ちください / tradeBuyer.order.isPaymentCompleted
_TRADE_NOT_PURCHASED_TEXT = "未購入商品の取引をすることはできません"
_TRADE_NOT_PURCHASED_CODES = ("2109-01-0115", "spbfe-2109-01-0115")
_TRADE_PURCHASED_MARKERS = (
    "出品者の発送をお待ちください",
    "支払い明細を見る",
    "WAIT_FOR_SELLER_SHIP",
)
_TRADE_PAID_PROGRESSES = (
    "WAIT_FOR_SELLER_SHIP",
    "WAIT_FOR_SHIP",
    "SHIPPED",
    "IN_DELIVERY",
    "WAIT_FOR_RECEIVE",
    "WAIT_FOR_RATING",
    "COMPLETED",
    "TRADE_COMPLETED",
)
_NEXT_DATA_RE = re.compile(
    r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


def html_suggests_purchase_failed(html: str) -> str:
    """页面 HTML 是否为支付失败弹窗；命中则返回匹配文案，否则空串。"""
    src = html or ""
    for m in _PURCHASE_FAILED_MARKERS:
        if m in src:
            return m
    return ""


def _flea_hosts(current_url: str = "") -> List[str]:
    cur = (current_url or "").lower()
    if "paypayfleamarket-sec" in cur:
        return [
            "https://paypayfleamarket-sec.yahoo.co.jp",
            "https://paypayfleamarket.yahoo.co.jp",
        ]
    return [
        "https://paypayfleamarket.yahoo.co.jp",
        "https://paypayfleamarket-sec.yahoo.co.jp",
    ]


def build_trade_buyer_urls(item_id: str, current_url: str = "") -> List[str]:
    iid = (item_id or "").strip()
    if not iid:
        return []
    return ["%s/item/%s/trade/buyer" % (h, iid) for h in _flea_hosts(current_url)]


def _parse_next_data(html: str) -> Optional[dict]:
    m = _NEXT_DATA_RE.search(html or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _trade_state(next_data: Optional[dict]) -> dict:
    if not isinstance(next_data, dict):
        return {}
    props = next_data.get("props")
    if not isinstance(props, dict):
        return {}
    initial = props.get("initialState")
    if not isinstance(initial, dict):
        return {}
    trade_state = initial.get("tradeState")
    if not isinstance(trade_state, dict):
        return {}
    trade = trade_state.get("trade")
    return trade if isinstance(trade, dict) else {}


def _trade_error_is_not_purchased(err: Any) -> bool:
    if not isinstance(err, dict):
        return False
    code = str(err.get("code") or "") + " " + str(err.get("codeV2") or "")
    if any(c in code for c in _TRADE_NOT_PURCHASED_CODES):
        return True
    msg = str(err.get("message") or "")
    return _TRADE_NOT_PURCHASED_TEXT in msg


def classify_trade_buyer_html(
    html: str, item_id: str, current_url: str = ""
) -> Tuple[str, str]:
    """
    根据买家交易页 HTML 判断是否已购买。

    Returns:
        (status, reason)  status 为 purchased / not_purchased / unknown
    """
    src = html or ""
    iid = (item_id or "").strip().lower()
    cur = (current_url or "").lower()
    url_iid = item_id_from_url(cur).lower()
    if iid and url_iid and url_iid != iid:
        return "unknown", "交易页商品ID与订单不符 url_item=%s" % url_iid

    next_data = _parse_next_data(src)
    page_item = ""
    if isinstance(next_data, dict):
        props = next_data.get("props")
        if isinstance(props, dict):
            page_props = props.get("pageProps")
            if isinstance(page_props, dict):
                page_item = str(page_props.get("itemId") or "").strip().lower()
            query = next_data.get("query")
            if not page_item and isinstance(query, dict):
                page_item = str(query.get("itemId") or "").strip().lower()
    if iid and page_item and page_item != iid:
        return "unknown", "交易页 pageProps.itemId 与订单不符"

    trade = _trade_state(next_data)
    if _trade_error_is_not_purchased(trade.get("error")):
        return "not_purchased", _TRADE_NOT_PURCHASED_TEXT
    if _TRADE_NOT_PURCHASED_TEXT in src or any(
        c in src for c in _TRADE_NOT_PURCHASED_CODES
    ):
        return "not_purchased", _TRADE_NOT_PURCHASED_TEXT

    buyer = trade.get("tradeBuyer")
    if isinstance(buyer, dict):
        order = buyer.get("order") if isinstance(buyer.get("order"), dict) else {}
        item = buyer.get("item") if isinstance(buyer.get("item"), dict) else {}
        buyer_item = str(item.get("id") or "").strip().lower()
        if iid and buyer_item and buyer_item != iid:
            return "unknown", "tradeBuyer.item.id 与订单不符"
        if order.get("isPaymentCompleted") is True:
            return "purchased", "tradeBuyer.order.isPaymentCompleted"
        progress = str(order.get("progress") or "").strip()
        if progress in _TRADE_PAID_PROGRESSES:
            return "purchased", "tradeBuyer.order.progress=%s" % progress

    if any(m in src for m in _TRADE_PURCHASED_MARKERS):
        if iid and ("/item/%s/trade/buyer" % iid) in cur:
            return "purchased", "交易页已购买文案"
        if "/trade/buyer" in cur:
            return "purchased", "交易页已购买文案"

    return "unknown", "交易页未能确认已购买"


def classify_trade_buyer_page(driver, item_id: str) -> Tuple[str, str]:
    try:
        src = driver.page_source or ""
    except Exception:
        src = ""
    try:
        cur = driver.current_url or ""
    except Exception:
        cur = ""
    return classify_trade_buyer_html(src, item_id, cur)


def confirm_purchase_via_trade_buyer(
    driver,
    item_id: str,
    y_cfg: Dict[str, Any],
    logger: Any,
) -> Tuple[str, str, str]:
    """
    打开 /item/<id>/trade/buyer 作为 addNo 前的保险核验。

    未購入商品の取引をすることはできません → not_purchased，禁止 addNo。
    已购买文案 / isPaymentCompleted → purchased。
    打不开或无法判断 → unknown，同样禁止 addNo。

    Returns:
        (status, reason, last_url)
    """
    if not y_cfg.get("trade_buyer_verify", True):
        return "skipped", "已关闭 trade_buyer_verify", ""

    iid = (item_id or "").strip()
    if not iid:
        return "unknown", "无 item_id，无法打开交易页", ""

    wait_sec = float(y_cfg.get("trade_buyer_verify_seconds", 8))
    last_url = ""
    last_reason = "交易页未能确认已购买"
    candidates: List[str] = []
    try:
        cur0 = driver.current_url or ""
    except Exception:
        cur0 = ""
    if ("/item/%s/trade/buyer" % iid.lower()) in (cur0 or "").lower():
        candidates.append(cur0)
    for u in build_trade_buyer_urls(iid, cur0):
        if u not in candidates:
            candidates.append(u)

    for url in candidates:
        try:
            already = (driver.current_url or "").lower()
        except Exception:
            already = ""
        if url.lower() not in already:
            try:
                logger.info("雅虎闲置：addNo 前打开买家交易页核验 %s", url)
                BrowserManager.navigate_allow_timeout(driver, url, logger)
            except Exception as e:
                logger.warning("打开买家交易页失败 %s: %s", url, e)
                last_reason = "打开交易页失败: %s" % e
                continue
        deadline = time.time() + max(wait_sec, 3.0)
        status, reason = "unknown", last_reason
        while time.time() < deadline:
            status, reason = classify_trade_buyer_page(driver, iid)
            try:
                last_url = driver.current_url or url
            except Exception:
                last_url = url
            last_reason = reason
            if status in ("purchased", "not_purchased"):
                logger.info(
                    "雅虎闲置：买家交易页核验 status=%s reason=%s url=%s",
                    status,
                    reason,
                    last_url,
                )
                return status, reason, last_url
            time.sleep(0.5)
        logger.info(
            "雅虎闲置：买家交易页暂无明确结果 reason=%s url=%s，尝试下一候选",
            reason,
            last_url or url,
        )

    return "unknown", last_reason, last_url


def page_suggests_purchase_failed(driver) -> str:
    """当前页是否为「購入できません / お支払い情報をご確認」支付失败。"""
    try:
        src = driver.page_source or ""
    except Exception:
        return ""
    return html_suggests_purchase_failed(src)


def page_suggests_incomplete_payment_or_3ds(driver) -> bool:
    """页面仍像在未完成认证/支付流程，不应判为已成单。"""
    try:
        src = driver.page_source or ""
    except Exception:
        return False
    if html_suggests_purchase_failed(src):
        return True
    needles = (
        "3Dセキュア",
        "本人認証サービス",
        "認証を完了してください",
        "決済を完了してください",
        "お支払い手続きを完了",
    )
    return any(n in src for n in needles)


def describe_purchase_stall(driver, item_id: str = "") -> str:
    """完成页等待超时后的短诊断，便于区分 DOM 漏判 vs 停在 /order 或 3DS。"""
    try:
        cur = driver.current_url or ""
    except Exception:
        cur = ""
    bits = ["url=%s" % (cur or "-")]
    iid = (item_id or "").strip().lower()
    cur_l = cur.lower()
    if iid and ("/item/%s/order/done" % iid) in cur_l:
        bits.append("已在/order/done")
    elif iid and ("/item/%s/order" % iid) in cur_l:
        bits.append("停在/order未到/done")
    fail_hit = page_suggests_purchase_failed(driver)
    if fail_hit:
        bits.append("支付失败弹窗:%s" % fail_hit)
    elif page_suggests_incomplete_payment_or_3ds(driver):
        bits.append("含3DS/未决済文案")
    else:
        bits.append("未见3DS文案")
    if page_is_yahoo_not_found(driver):
        bits.append("404")
    return " ".join(bits)


def item_api_status_text(data: Optional[dict]) -> str:
    if not isinstance(data, dict):
        return ""
    for bag in (data, data.get("item")):
        if isinstance(bag, dict):
            st = str(bag.get("status") or "").strip()
            if st:
                return st
    return ""


def page_indicates_completed_purchase(
    driver, item_id: str, y_cfg: Dict[str, Any]
) -> bool:
    """
    判定当前页面是否表现为「购买/支付已完成」（完成页或订单详情上的已付状态）。

    与主流程原 _is_success_page 逻辑对齐，并补充 /item/<id>/order 上可能出现的已决済文案。
    """
    if page_is_yahoo_not_found(driver, y_cfg):
        return False

    try:
        body_text = driver.page_source or ""
    except Exception:
        body_text = ""

    # 支付失败弹窗优先：即使 URL 含 /order 或文案含子串「購入手続きが完了」也不算成交
    if html_suggests_purchase_failed(body_text):
        return False

    iid = (item_id or "").strip().lower()
    cur = (driver.current_url or "").lower()
    url_iid = item_id_from_url(cur).lower()
    # 上一件残留页的完成页也会有「購入が完了しました」，必须是本单 item
    if iid and url_iid and url_iid != iid:
        return False
    done_path = "/item/%s/order/done" % iid
    if iid and done_path in cur:
        return True

    extra_markers = y_cfg.get("order_detail_completed_markers")
    if isinstance(extra_markers, list):
        for m in extra_markers:
            s = str(m).strip()
            if s and s in body_text:
                return True

    if "購入が完了" in body_text and "購入が完了できません" not in body_text:
        return True

    # 完成页常见区块（原逻辑）
    try:
        if driver.find_elements(
            By.XPATH, "//*[contains(text(),'お支払い金額（合計）')]"
        ):
            return True
        if driver.find_elements(
            By.XPATH, "//*[contains(text(),'支払い手続き完了のお知らせ')]"
        ):
            return True
    except Exception:
        pass

    # /order（非 done）上已支付、已截标等（伪 3DS 后可能停在此 URL）
    # 「購入手続きが完了」不可单独匹配：失败句「購入手続きが完了できませんでした」会命中
    tail_markers = (
        "支払い済み",
        "決済が完了",
        "お支払いが完了",
        "購入が完了しました",
        "購入手続きが完了しました",
    )
    if any(m in body_text for m in tail_markers):
        if iid and ("/item/%s/order" % iid) in cur:
            return True
        if "/order/done" in cur:
            return True

    return False


def try_recover_after_success_page_timeout(
    driver,
    item_id: str,
    y_cfg: Dict[str, Any],
    logger: Any,
    item_api_check: Optional[ItemApiCheck] = None,
) -> Tuple[bool, str]:
    """
    等待完成页超时后：打开 /order/done、/order，仅按页面内容判断是否已成交。

    商品 API status=SOLD 只记日志，不当成交：别人买走也会 SOLD，不能据此调 addNo。

    Returns:
        (是否恢复为成功, 当前/最后尝试的详情页 URL)
    """
    if not y_cfg.get("stall_order_detail_verify", True):
        return False, ""

    trade_status, trade_reason, trade_url = confirm_purchase_via_trade_buyer(
        driver, item_id, y_cfg, logger
    )
    if trade_status == "purchased":
        logger.info("雅虎闲置：二次核验买家交易页已确认成交，URL=%s", trade_url)
        return True, trade_url
    if trade_status == "not_purchased":
        logger.info(
            "二次核验：买家交易页明确未购买（%s），不视为成交、不调 addNo",
            trade_reason,
        )
        return False, trade_url or ""
    if trade_status == "skipped":
        trade_url = ""

    sec = float(y_cfg.get("stall_verify_page_load_seconds", 3))
    last_url = trade_url or ""
    candidates = build_order_detail_candidate_urls(
        item_id, y_cfg, driver.current_url or ""
    )

    for url in candidates:
        try:
            logger.info("雅虎闲置：完成页超时，二次核验打开订单详情 %s", url)
            BrowserManager.navigate_allow_timeout(driver, url, logger)
            time.sleep(sec)
        except Exception as e:
            logger.warning("二次核验打开 URL 失败 %s: %s", url, e)
            continue
        last_url = driver.current_url or url
        if page_is_yahoo_not_found(driver, y_cfg):
            logger.info("二次核验：候选页为 404（可能被他人买走），尝试下一 URL")
            continue
        if page_suggests_purchase_failed(driver):
            logger.info("二次核验：支付失败弹窗（未成交），尝试下一候选 URL")
            continue
        if page_suggests_incomplete_payment_or_3ds(driver):
            logger.info("二次核验：页面仍似未决済/3DS，尝试下一候选 URL")
            continue
        if page_indicates_completed_purchase(driver, item_id, y_cfg):
            logger.info("雅虎闲置：二次核验认为已成交，URL=%s", last_url)
            return True, last_url

    if item_api_check:
        try:
            data, api_err = item_api_check(item_id)
        except Exception as e:
            data, api_err = None, str(e)
        logger.info(
            "二次核验：页面未判成交，商品 API status=%s err=%s（SOLD 不视为成功、不调 addNo）",
            item_api_status_text(data) or "-",
            api_err or "",
        )

    return False, last_url
