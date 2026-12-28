# -*- coding: utf-8 -*-
"""
用户工单：POST apiCreateWorkOrder。
接口约定与骏河屋一致。失败只返回原因，不打断下单主流程。
同一订单同一场景成功建单后记录到本地，避免重试时重复给用户发工单。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Tuple

from src.order.cancel_order import _post_with_curl
from src.utils.api_sign import (
    is_sign_failure,
    iter_sign_secrets,
    params_for_sign,
    remember_sign_strategy,
)
from src.utils.sign_generator import SignGenerator

DEFAULT_CREATE_WORK_ORDER_URL = (
    "https://edi.jpgoodbuy.com/service.php?func=apiCreateWorkOrder"
)
TICKET_TYPE = "purchase-order"
_ID_RE = re.compile(r"^\d{1,20}$")
_ORDER_NO_RE = re.compile(r"^[A-Za-z]+\d+$")
_records_lock = threading.Lock()


def _logger(config: Dict[str, Any]) -> logging.Logger:
    ns = str((config or {}).get("_log_namespace") or "").strip()
    return logging.getLogger("site.%s" % ns if ns else "site.work_order")


def create_work_order_url(api_config: Dict[str, Any]) -> str:
    api = api_config or {}
    url = str(api.get("create_work_order_url") or "").strip()
    if url:
        return url
    base = str(api.get("get_order_list_simple_url") or "").strip()
    if "getOrderListSimple" in base:
        return base.replace("getOrderListSimple", "apiCreateWorkOrder")
    return DEFAULT_CREATE_WORK_ORDER_URL


def work_order_title(order: Dict[str, Any], title: str) -> str:
    """标题后附订单号（如 RS26031211021），没有字母开头的订单号则保持原标题。"""
    order_no = str((order or {}).get("order_no") or "").strip()
    if _ORDER_NO_RE.match(order_no) and order_no not in title:
        return "%s（%s）" % (title, order_no)
    return title


def _records_path(config: Dict[str, Any]) -> str:
    api = (config or {}).get("order_api") or {}
    path = str(api.get("work_order_records_file") or "").strip() or "data/work_order_records.json"
    if not os.path.isabs(path):
        root = Path(__file__).resolve().parent.parent.parent
        path = str((root / path).resolve())
    return path


def _load_records(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _already_sent(path: str, key: str) -> bool:
    with _records_lock:
        return key in _load_records(path)


def _mark_sent(path: str, key: str, title: str) -> None:
    with _records_lock:
        data = _load_records(path)
        data[key] = {
            "title": title,
            "sent_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


def _is_api_success(data: Dict[str, Any]) -> bool:
    s = data.get("Success")
    return s is True or str(s).strip().lower() in ("true", "1", "yes")


def send_create_work_order(
    order: Dict[str, Any],
    title: str,
    content: str,
    config: Dict[str, Any],
    scene: str = "",
    use_curl: bool = True,
    timeout: int = 30,
) -> Tuple[bool, str]:
    """
    调用 apiCreateWorkOrder 给用户建工单。
    scene 非空时，同一订单同一场景只成功发送一次。
    返回 (ok, message)。
    """
    from src.utils.dev_test import skip_side_effects

    log = _logger(config)
    order = order or {}
    oid = str(order.get("order_id") or "").strip()
    uid = str(order.get("user_id") or "").strip()
    if not _ID_RE.match(oid):
        return False, "OrderId 无效"
    if not _ID_RE.match(uid):
        return False, "用户ID无效，无法建工单"
    title = str(title or "").strip()
    content = str(content or "").strip()
    if not title:
        return False, "工单标题为空"
    if not content:
        return False, "工单内容为空"

    if skip_side_effects(config):
        log.info("[工单] 测试模式，跳过 apiCreateWorkOrder DataId=%s", oid)
        return True, "dev_test_skip"

    api = config.get("order_api") or {}
    url = create_work_order_url(api)
    if "apiCreateWorkOrder" not in url:
        return False, "create_work_order_url 不是 apiCreateWorkOrder"
    pull = order.get("_pull_site") if isinstance(order.get("_pull_site"), dict) else {}
    pc_mark = str(pull.get("pc_mark") or "").strip() or str(api.get("pc_mark") or "").strip()
    try:
        raw_send = api.get("create_work_order_send_message")
        send_message = 1 if raw_send is None else (1 if int(raw_send) else 0)
    except Exception:
        send_message = 1
    secrets = list(iter_sign_secrets(order, api))
    if not pc_mark or not secrets:
        return False, "未配置 apiCreateWorkOrder secret / pc_mark"

    records = _records_path(config)
    key = "%s:%s:%s" % (pc_mark, oid, scene) if scene else ""
    if key and _already_sent(records, key):
        log.info("[工单] 已发送过，跳过重复工单 DataId=%s scene=%s", oid, scene)
        return True, "already_sent"

    base = {
        "DataId": oid,
        "ZyUserId": uid,
        "TicketType": TICKET_TYPE,
        "PcMark": pc_mark,
        "Title": title,
        "Content": content,
        "SendMessage": str(send_message),
    }
    last_err = ""
    for label, secret in secrets:
        params = dict(base)
        params["Sign"] = SignGenerator(secret).generate_sign(params_for_sign(params, "omit_empty"))
        log.info(
            "[工单] apiCreateWorkOrder URL=%s DataId=%s ZyUserId=%s PcMark=%s Title=%s secret=%s",
            url, oid, uid, pc_mark, title, label,
        )
        try:
            if use_curl:
                code, body = _post_with_curl(url, params, timeout=timeout)
            else:
                import requests

                resp = requests.post(url, data=params, timeout=timeout)
                code, body = resp.status_code, resp.text or ""
        except Exception as e:
            # 请求可能已被服务端受理，不换密钥重发，避免重复工单
            last_err = "请求异常: %s" % e
            log.warning("[工单] %s", last_err)
            return False, last_err

        log.info("[工单] HTTP=%s body=%s", code, (body or "")[:400])
        if int(code or 0) != 200:
            return False, "HTTP %s" % code
        try:
            data = json.loads(body or "{}")
        except Exception:
            return False, "响应非 JSON"
        if not isinstance(data, dict):
            return False, "响应格式错误"
        if _is_api_success(data):
            remember_sign_strategy(order, secret=secret)
            if key:
                try:
                    _mark_sent(records, key, title)
                except Exception as e:
                    log.warning("[工单] 记录已发送工单失败: %s", e)
            log.info("[工单] 创建成功 DataId=%s", oid)
            return True, "ok"
        last_err = str(data.get("Message") or "Success=false")
        if is_sign_failure(last_err):
            continue
        return False, last_err
    return False, last_err or "apiCreateWorkOrder 失败"
