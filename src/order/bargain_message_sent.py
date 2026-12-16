# -*- coding: utf-8 -*-
"""
议价留言已发送回写：POST bargainMessageSentSimple

雅虎闲置在网站上给卖家留言成功后调用。只把「留言议价」增值服务改为已处理，
不改订单状态（仍是议价中）。签名与 addOrderLogSimple / cancelOrderSimple 相同，
用 order_api.secret，不用 getBargainOrderListSimple 专用密钥。
"""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlencode

from src.utils.retry import call_api_with_retries, is_transient_http_error
from src.utils.sign_generator import SignGenerator

DEFAULT_BARGAIN_MESSAGE_SENT_URL = (
    "https://edi.jpgoodbuy.com/service.php?func=bargainMessageSentSimple"
)
# 不挡盯价循环：网络失败短重试，业务失败留给下一轮
BARGAIN_MESSAGE_SENT_RETRY_WAITS = (0.0, 2.0, 5.0)
MAX_ORDER_IDS = 100

# 再调也不会成功，需人工看
_PERMANENT_HINTS = (
    "订单不存在",
    "不是议价订单",
    "没有留言议价增值服务",
    "不能改为已处理",
    "订单ID格式错误",
    "请传订单ID",
    "单次最多回写",
)


def _make_log(config: Optional[Dict[str, Any]] = None) -> Callable[..., None]:
    ns = ""
    if isinstance(config, dict):
        ns = str(config.get("_log_namespace") or "").strip()
    lg = logging.getLogger("site.%s" % ns if ns else "site.bargain_message_sent")

    def _log(msg: str, *args) -> None:
        try:
            lg.info("[议价留言回写] " + msg, *args)
        except Exception:
            pass

    return _log


def _post_with_curl(url: str, body: Dict[str, str], timeout: int = 30) -> Tuple[int, str]:
    form_str = urlencode(body)
    cmd = [
        "curl",
        "-s",
        "-w",
        "\n%{http_code}",
        "-X",
        "POST",
        "--data",
        form_str,
        "--connect-timeout",
        "10",
        "--max-time",
        str(timeout),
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


def bargain_message_sent_url(api_config: Dict[str, Any]) -> str:
    url = str((api_config or {}).get("bargain_message_sent_url") or "").strip()
    if url:
        return url
    candidates = (
        str((api_config or {}).get("get_bargain_order_list_url") or "").strip(),
        str((api_config or {}).get("get_order_list_simple_url") or "").strip(),
        str((api_config or {}).get("cancel_order_simple_url") or "").strip(),
        str((api_config or {}).get("add_no_callback_url") or "").strip(),
    )
    for base in candidates:
        for old in (
            "getBargainOrderListSimple",
            "getOrderListSimple",
            "cancelOrderSimple",
            "addNoCallbackSimple",
            "addOrderLogSimple",
        ):
            if old in base:
                return base.replace(old, "bargainMessageSentSimple")
    return DEFAULT_BARGAIN_MESSAGE_SENT_URL


def normalize_order_ids(order_ids: Union[str, Sequence[Any], None]) -> List[str]:
    """去重、保持传入顺序。传字符串或列表都可以。"""
    if isinstance(order_ids, str):
        parts = order_ids.split(",")
    else:
        parts = list(order_ids or [])
    out: List[str] = []
    seen = set()
    for part in parts:
        text = str(part or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def is_permanent_bargain_message_sent_error(message: str) -> bool:
    text = str(message or "")
    return any(h in text for h in _PERMANENT_HINTS)


def _as_bool(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, (int, float)) and value == 1:
        return True
    if isinstance(value, str) and value.strip().lower() in ("true", "1"):
        return True
    return False


def _list_rows(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    payload = data.get("Data")
    if isinstance(payload, dict):
        rows = payload.get("list") or payload.get("List") or []
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = []
    return [row for row in rows if isinstance(row, dict)]


def send_bargain_message_sent_simple(
    order_ids: Union[str, Sequence[Any]],
    config: Dict[str, Any],
    order: Optional[Dict[str, Any]] = None,
    use_curl: bool = True,
    timeout: int = 30,
) -> Tuple[bool, str, str]:
    """
    留言发送成功后回写增值服务。

    OrderIds 传一个或多个代购订单 ID（逗号分隔，最多 100 个）。
    整体 Success 只表示验签和参数合法；每一单看 Data.list。
    全部 list.Success 为 true 才返回 ok=True。err 为失败原因或成功说明。
    """
    from src.utils.api_sign import pick_sign_secret
    from src.utils.dev_test import skip_side_effects

    _log = _make_log(config)
    ids = normalize_order_ids(order_ids)
    if skip_side_effects(config):
        _log("本地测试跳过 bargainMessageSentSimple ids=%s", ",".join(ids))
        return True, "dev_test_skip", "dev_test_skip"
    if not ids:
        return False, "请传订单ID", ""
    bad = [x for x in ids if not x.isdigit() or int(x) <= 0]
    if bad:
        return False, "订单ID格式错误：%s" % ",".join(bad), ""
    if len(ids) > MAX_ORDER_IDS:
        return False, "单次最多回写100个订单", ""

    api_config = (config or {}).get("order_api") or {}
    url = bargain_message_sent_url(api_config)
    # 与 cancelOrderSimple / addOrderLogSimple 同一密钥（默认 order_api.secret）
    secret = pick_sign_secret(order or {}, api_config)
    pull = {}
    if isinstance(order, dict) and isinstance(order.get("_pull_site"), dict):
        pull = order.get("_pull_site") or {}
    pc_mark = (
        str(pull.get("pc_mark") or "").strip()
        or str((api_config.get("pc_mark") or "")).strip()
    )
    if not url or not secret or not pc_mark:
        return False, "未配置 bargainMessageSentSimple URL / secret / pc_mark", ""

    params = {
        "OrderIds": ",".join(ids),
        "PcMark": pc_mark,
    }
    sign_gen = SignGenerator(secret)
    params["Sign"] = sign_gen.generate_sign(params)

    _log("========== bargainMessageSentSimple 开始 ==========")
    _log("URL=%s", url)
    _log(
        "参数 OrderIds=%s PcMark=%s Sign=%s secret_len=%s",
        params["OrderIds"],
        pc_mark,
        params["Sign"],
        len(secret),
    )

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

        _log("响应状态码: %s", code)
        _log("响应 body 全文: %s", (body_text or "")[:800])
        if code != 200:
            err = "HTTP %s" % code
            return False, is_transient_http_error(code, err), (False, err, body_text or "")
        try:
            data = json.loads(body_text) if (body_text or "").strip() else {}
        except Exception:
            err = "响应非 JSON"
            return False, True, (False, err, body_text or "")
        if not isinstance(data, dict):
            return False, True, (False, "响应非 JSON 对象", body_text or "")
        if not _as_bool(data.get("Success")):
            err = "Success=false: %s" % (data.get("Message") or "")
            _log("失败 %s", err)
            return False, False, (False, err, body_text or "")
        rows = _list_rows(data)
        by_id = {str(row.get("OrderId") or "").strip(): row for row in rows}
        fails: List[str] = []
        notes: List[str] = []
        for oid in ids:
            row = by_id.get(oid)
            if row is None:
                fails.append("%s: 响应 list 中没有该订单" % oid)
                continue
            msg = str(row.get("Message") or "").strip()
            if _as_bool(row.get("Success")):
                notes.append("%s: %s" % (oid, msg or "已改为已处理"))
            else:
                fails.append("%s: %s" % (oid, msg or "Success=false"))
        if fails:
            err = "; ".join(fails)
            _log("逐单失败 %s", err)
            return False, False, (False, err, body_text or "")
        detail = "; ".join(notes)
        _log("成功 %s", detail)
        return True, False, (True, detail, body_text or "")

    result = call_api_with_retries(
        "议价留言回写",
        _once,
        waits=BARGAIN_MESSAGE_SENT_RETRY_WAITS,
        log=_log,
    )
    if isinstance(result, tuple) and len(result) == 3:
        ok, err, raw = result
        _log(
            "========== bargainMessageSentSimple 结束 ok=%s err=%s ==========",
            ok,
            err or "",
        )
        return bool(ok), str(err or ""), str(raw or "")
    _log("========== bargainMessageSentSimple 结束 异常 %s ==========", result)
    return False, "请求异常: %s" % result, ""
