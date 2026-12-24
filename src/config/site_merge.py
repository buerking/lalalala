# -*- coding: utf-8 -*-
"""将根配置与单站点覆盖合并，供多站点 Runner 使用。"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

_MERGE_KEYS = (
    "browser",
    "order_api",
    "scheduler",
    "logging",
    "payment",
    "feishu_webhook",
    "cart_page",
    "product_page",
    "order_page",
    "order_confirm_page",
    "cart_verification",
    "gui",
    "yahoo_fleamarket",
    "rakuten_books",
    "rakuten_ichiba",
    "login",
    "cloudflare",
    "dev_test",
)


def merge_site_config(global_cfg: Dict[str, Any], site: Dict[str, Any]) -> Dict[str, Any]:
    """
    深拷贝全局配置后应用站点覆盖；写入 _site、_log_namespace。
    不会在结果中保留顶层的 sites 列表。
    """
    out = copy.deepcopy(global_cfg)
    out.pop("sites", None)

    for key in _MERGE_KEYS:
        if key not in site or site[key] is None:
            continue
        patch = site[key]
        base = out.get(key)
        if isinstance(base, dict) and isinstance(patch, dict):
            merged = copy.deepcopy(base)
            merged.update(patch)
            out[key] = merged
        else:
            out[key] = copy.deepcopy(patch)

    site_id = (site.get("id") or "default").strip() or "default"
    adapter = (site.get("adapter") or "surugaya").strip()
    if site_id == "rakuma":
        adapter = "rakuma"
    out["_site"] = {
        "id": site_id,
        "adapter": adapter,
        "display_name": (site.get("display_name") or site_id).strip(),
        "manual_login_url": (site.get("manual_login_url") or "").strip(),
    }
    out["_log_namespace"] = site_id
    if adapter == "rakuma":
        _apply_rakuma_defaults(out, site)
        if not out["_site"].get("manual_login_url"):
            out["_site"]["manual_login_url"] = "https://fril.jp/"
        if not out["_site"].get("display_name") or out["_site"].get("display_name") == site_id:
            out["_site"]["display_name"] = str(site.get("display_name") or "rakuma").strip() or "rakuma"
        return out
    if adapter == "playbook":
        try:
            from src.config.playbook_path import ensure_playbook_importable

            ensure_playbook_importable()
            from playbook.loader import apply_playbook_to_merged

            apply_playbook_to_merged(out, site_id)
            pb = out.get("_playbook") if isinstance(out.get("_playbook"), dict) else {}
            if pb.get("display_name"):
                out["_site"]["display_name"] = str(pb.get("display_name")).strip() or site_id
            if pb.get("manual_login_url") and not out["_site"].get("manual_login_url"):
                out["_site"]["manual_login_url"] = str(pb.get("manual_login_url")).strip()
        except Exception as e:
            out["_playbook"] = {}
            out["_playbook_error"] = str(e)
    return out


def _apply_rakuma_defaults(out: Dict[str, Any], site: Dict[str, Any]) -> None:
    """rakuma 走写死处理器；身份和浏览器目录不沿用全局骏河屋/乐天配置。"""
    site_browser = site.get("browser") if isinstance(site.get("browser"), dict) else {}
    browser = dict(out.get("browser") or {})
    browser["user_data_dir"] = (
        str(site_browser.get("user_data_dir") or "").strip()
        or "data/chrome_user_data_rakuma"
    )
    out["browser"] = browser

    site_api = site.get("order_api") if isinstance(site.get("order_api"), dict) else {}
    api = dict(out.get("order_api") or {})
    api["pc_mark"] = str(site_api.get("pc_mark") or "rakuma").strip() or "rakuma"
    groups = site_api.get("get_order_list_group_ids")
    api["get_order_list_group_ids"] = groups or [225]
    out["order_api"] = api

    site_pay = site.get("payment") if isinstance(site.get("payment"), dict) else {}
    payment = dict(out.get("payment") or {})
    payment["add_no_credit_card"] = (
        str(site_pay.get("add_no_credit_card") or "").strip() or "GMO2167"
    )
    out["payment"] = payment


def list_site_entries(global_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """返回已启用站点：先 config.yaml 的 sites[]，再安全追加 main/sites 里尚未出现的 playbook 站。"""
    raw = global_cfg.get("sites")
    if not raw or not isinstance(raw, list):
        return []
    result: List[Dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        if entry.get("enabled", True) is False:
            continue
        result.append(entry)
    seen = {(e.get("id") or "").strip() for e in result}
    try:
        from src.config.playbook_path import ensure_playbook_importable

        ensure_playbook_importable()
        from playbook.loader import scan_playbook_tab_entries

        extras = scan_playbook_tab_entries()
    except Exception:
        extras = []
    for entry in extras:
        sid = (entry.get("id") or "").strip()
        if not sid or sid in seen:
            continue
        result.append(entry)
        seen.add(sid)
    return result


def is_multi_site_mode(global_cfg: Dict[str, Any]) -> bool:
    return bool(list_site_entries(global_cfg))
