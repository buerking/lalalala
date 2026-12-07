"""
售罄删单退款：POST cancelOrderSimple
雅虎闲置在订单开始前识别到 API status=SOLD 时调用，避免人工反查。
"""

import json
import subprocess
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from src.utils.sign_generator import SignGenerator
from src.utils.retry import call_api_with_retries, is_transient_http_error

DEFAULT_CANCEL_REASON = "整单商品均已售出"
LIMIT_CANCEL_REASON = "限购商品已达上限"
STOCK_QTY_CANCEL_REASON = "店铺库存/件数不足无法按订单数量购买"
BARGAIN_TIMEOUT_CANCEL_REASON = "议价超时未成交"
SELLER_RESTRICT_CANCEL_REASON = "卖家限制购买用户"
SELLER_RESTRICT_USER_LOG = "当前卖家拒绝与疯趣日淘JPGOODBUY交易，已为您删单退款。"
LIMIT_CANCEL_USER_LOG = (
    "当前商品超出卖家限购或店铺可买件数，无法按原数量购买。"
    "建议按实际可买数量下单，可尝试分多笔下单。"
)
LIMIT_CANCEL_TICKET = (
    "该商品当前无法按订单数量购买（店铺库存或限购件数不足）。"
    "建议按实际可买数量下单，可尝试分多笔下单。"
)
_REFUND_OK_SUFFIX = "已为您删单退款。"
_REFUND_FAIL_SUFFIX = "自动删单退款尚未成功，客服将尽快处理。"


def _post_with_curl(url: str, body: Dict[str, str], timeout: int = 30) -> Tuple[int, str]:
    """使用系统 curl 发送 POST（application/x-www-form-urlencoded）。返回 (status_code, response_text)。"""
    form_str = urlencode(body)
    cmd = [
        "curl", "-s", "-w", "\n%{http_code}",
        "-X", "POST",
        "--data", form_str,
        "--connect-timeout", "10",
        "--max-time", str(timeout),
        url,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 5,
            encoding="utf-8",
        )
        out = (result.stdout or "").strip()
        lines = out.split("\n")
        if lines and lines[-1].isdigit():
            code = int(lines[-1])
            body_text = "\n".join(lines[:-1]).strip()
        else:
            code = 0
            body_text = out or (result.stderr or "")
        return code, body_text
    except FileNotFoundError:
        raise RuntimeError("未找到 curl 命令")
    except subprocess.TimeoutExpired:
        raise RuntimeError("curl 请求超时")


def _cancel_order_url(api_config: Dict[str, Any]) -> str:
    url = (api_config.get("cancel_order_simple_url") or "").strip()
    if url:
        return url
    base = (api_config.get("get_order_list_simple_url") or "").strip()
    if "getOrderListSimple" in base:
        return base.replace("getOrderListSimple", "cancelOrderSimple")
    add_url = (api_config.get("add_no_callback_url") or "").strip()
    if "addNoCallbackSimple" in add_url:
        return add_url.replace("addNoCallbackSimple", "cancelOrderSimple")
    return "https://edi.jpgoodbuy.com/service.php?func=cancelOrderSimple"


def send_cancel_order_simple(
    order: Dict[str, Any],
    config: Dict[str, Any],
    reason: str = DEFAULT_CANCEL_REASON,
    use_curl: bool = True,
    timeout: int = 30,
) -> Tuple[bool, str, str]:
    """
    调用 cancelOrderSimple 删单退款。

    Args:
        order: 订单字典（需含 order_id）
        config: 全局/站点合并后的 config
        reason: 取消原因（默认「整单商品均已售出」）
        use_curl: 使用 curl 发送（建议 True，避免 SSL 问题）
    Returns:
        (ok, error_message, raw_response_body)
        成功判定：Success 与 Data 均为 true。
        网络类失败会按：立即重试 → 1 分钟 → 5 分钟 再试。
    """
    from src.utils.dev_test import skip_side_effects

    if skip_side_effects(config):
        return True, "", "dev_test_skip"

    api_config = config.get("order_api") or {}
    url = _cancel_order_url(api_config)
    from src.utils.api_sign import pick_sign_secret

    secret = pick_sign_secret(order, api_config)
    pull = order.get("_pull_site") if isinstance(order.get("_pull_site"), dict) else {}
    pc_mark = (
        str(pull.get("pc_mark") or "").strip()
        or (api_config.get("pc_mark") or "").strip()
    )
    if not url or not secret or not pc_mark:
        return False, "未配置 cancelOrderSimple URL / secret / pc_mark", ""

    order_id = str(order.get("order_id") or "").strip()
    if not order_id:
        return False, "订单缺少 OrderId", ""

    reason_str = (reason or DEFAULT_CANCEL_REASON).strip() or DEFAULT_CANCEL_REASON
    params = {
        "OrderId": order_id,
        "PcMark": pc_mark,
        "Reason": reason_str,
    }
    sign_gen = SignGenerator(secret)
    params["Sign"] = sign_gen.generate_sign(params)

    print("[删单退款] 请求 URL:", url)
    print("[删单退款] 参数: OrderId=%s PcMark=%s Reason=%s" % (order_id, pc_mark, reason_str))
    print("[删单退款] Sign:", params["Sign"])

    def _once(attempt_no: int):
        _ = attempt_no
        try:
            if use_curl:
                code, body_text = _post_with_curl(url, params, timeout=timeout)
            else:
                import requests
                resp = requests.post(url, data=params, timeout=timeout)
                code = resp.status_code
                body_text = resp.text or ""
        except Exception as e:
            err = "请求异常: %s" % e
            return False, is_transient_http_error(0, err), (False, err, "")

        print("[删单退款] 响应状态码:", code)
        print("[删单退款] 响应 body 前 300 字符:", (body_text or "")[:300])

        if code != 200:
            err = "HTTP %s" % code
            return False, is_transient_http_error(code, err), (False, err, body_text or "")

        try:
            data = json.loads(body_text) if body_text.strip() else {}
        except Exception:
            err = "响应非 JSON"
            return False, True, (False, err, body_text or "")

        if data.get("Success") is not True:
            err = "Success=false: %s" % (data.get("Message") or "")
            return False, False, (False, err, body_text or "")
        # 后端常见 Success=true 且 Data=true；也有 Data=[] / null 表示已处理
        payload = data.get("Data")
        if payload is False:
            err = "Data=false: %s" % (data.get("Message") or "")
            return False, False, (False, err, body_text or "")
        return True, False, (True, "", body_text or "")

    result = call_api_with_retries("删单退款", _once)
    if isinstance(result, tuple) and len(result) == 3:
        return result  # type: ignore[return-value]
    return False, "请求异常: %s" % result, ""


def _strip_refund_claim(text: str) -> str:
    s = str(text or "").strip()
    for old in (
        "已为您删单退款。",
        "已为您删单退款",
        "已退款。",
        "已退款",
    ):
        s = s.replace(old, "")
    return " ".join(s.split()).strip()


def _user_log_for_cancel_result(base: str, ok: bool) -> str:
    """用户可见说明：先写限购/库存事实，再按删单成败补一句，避免失败时仍写「已退款」。"""
    text = _strip_refund_claim(base)
    suffix = _REFUND_OK_SUFFIX if ok else _REFUND_FAIL_SUFFIX
    if not text:
        return suffix
    if suffix.rstrip("。") in text:
        return text
    return text.rstrip("。") + "。" + suffix


def _write_user_order_log(
    order: Dict[str, Any],
    config: Dict[str, Any],
    log_text: str,
    logger: Any,
    use_curl: bool,
) -> None:
    content = str(log_text or "").strip()
    if not content:
        return
    order_id = str((order or {}).get("order_id") or "未知")
    try:
        from src.order.add_order_log import send_add_order_log_simple

        log_ok, log_err, _ = send_add_order_log_simple(
            order, content, config, use_curl=bool(use_curl)
        )
        if logger:
            if log_ok:
                logger.info("已写入用户订单日志 order=%s content=%s", order_id, content)
            else:
                logger.warning(
                    "写入订单日志失败 order=%s err=%s",
                    order_id,
                    log_err or "",
                )
    except Exception as e:
        if logger:
            logger.warning("写入订单日志异常 order=%s: %s", order_id, e)


def looks_like_purchase_limit(text: str) -> bool:
    blob = str(text or "")
    keys = (
        "限购商品已达上限",
        "购物车限购",
        "购物车数量上限",
        "属库存/店铺限购",
        "二次加购不叠加",
        "商品已在购物车但数量不足",
        "enablePurchase=false",
        "購入可能",
        "注文個数",
        "個数に制限",
        "個数を超えて",
        "購入手続き」不可点击",
    )
    return any(k in blob for k in keys)


def auto_cancel_and_notify(
    order: Dict[str, Any],
    config: Dict[str, Any],
    messages: List[str],
    *,
    reason: str = LIMIT_CANCEL_REASON,
    feishu_notifier: Any,
    logger: Any,
    ticket_creator: Any = None,
    human_reason: str = "",
    user_log: Optional[str] = None,
    ticket_on_success: bool = False,
) -> bool:
    """
    调用 cancelOrderSimple。
    无论成败都写用户可见订单日志（成功才说已退款，失败则说明客服跟进）。
    成功：记录群；ticket_on_success 时给用户开说明工单。
    失败：用户工单（不含接口原文）+ 人工飞书（含接口明细）。
    """
    order_id = str((order or {}).get("order_id") or "未知")
    user_id = (order or {}).get("user_id")
    use_curl = (config.get("order_api") or {}).get("use_curl_for_order_api", True)
    msgs = [str(m) for m in (messages or []) if str(m).strip()]
    if not msgs:
        msgs = [reason]
    try:
        ok, err, raw = send_cancel_order_simple(
            order, config, reason=reason, use_curl=bool(use_curl)
        )
    except Exception as e:
        ok, err, raw = False, "调用异常: %s" % e, ""
    base_log = str(user_log or "").strip() or str(msgs[0] if msgs else reason).strip()
    log_text = _user_log_for_cancel_result(base_log, ok)
    ticket_base = str(msgs[0] if msgs else "").strip() or base_log
    ticket_text = _user_log_for_cancel_result(ticket_base, ok)
    _write_user_order_log(order, config, log_text, logger, bool(use_curl))
    if ok:
        if logger:
            logger.info("售罄/限购已自动删单退款 order=%s reason=%s", order_id, reason)
        record_msgs = list(msgs) + ["已调用 cancelOrderSimple 自动删单退款"]
        if log_text:
            record_msgs.append(log_text)
        if ticket_on_success and ticket_creator is not None:
            try:
                ticket_creator.create_ticket(
                    order_id, [ticket_text], user_id=user_id
                )
            except Exception as e:
                if logger:
                    logger.error("删单成功但创建说明工单失败: %s", e)
        try:
            feishu_notifier.notify_order_issue(
                order_id,
                record_msgs,
                user_id=user_id,
                extra="已自动删单退款，无需人工；本消息仅作记录，供后期反向查询。",
                use_record_webhook=True,
            )
        except Exception as e:
            if logger:
                logger.warning("飞书记录群提醒失败: %s", e)
        return True
    fail_msgs = list(msgs) + ["cancelOrderSimple 失败: %s" % (err or "未知")]
    if raw:
        fail_msgs.append("响应: %s" % str(raw)[:300])
    if logger:
        logger.warning("自动删单失败，仍通知人工 order=%s err=%s", order_id, err)
    extra = (human_reason or "自动删单失败，请人工处理。")
    if ticket_creator is not None:
        extra = extra.rstrip("。") + "，已创建工单。"
        try:
            ticket_creator.create_ticket(order_id, [ticket_text], user_id=user_id)
        except Exception as e:
            if logger:
                logger.error("创建工单失败: %s", e)
    try:
        feishu_notifier.notify_order_issue(
            order_id,
            fail_msgs,
            user_id=user_id,
            extra=extra,
        )
    except Exception as e:
        if logger:
            logger.warning("飞书提醒失败: %s", e)
    return False
