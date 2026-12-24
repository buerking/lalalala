# -*- coding: utf-8 -*-
"""配置后台 dry-run：真开浏览器，走到付款关键按钮前停止。"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger("playbook.dry_run")
_lock = threading.Lock()
_browsers: Dict[str, Any] = {}


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _ensure_src_importable() -> None:
    root = str(_project_root())
    if root not in sys.path:
        sys.path.insert(0, root)


def build_dry_run_order(site_data: Dict[str, Any], overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    dr = site_data.get("dry_run") if isinstance(site_data.get("dry_run"), dict) else {}
    raw = dict(dr.get("order") or {}) if isinstance(dr.get("order"), dict) else {}
    if overrides and isinstance(overrides, dict):
        raw.update({k: v for k, v in overrides.items() if v not in (None, "")})
    url = str(raw.get("url") or raw.get("goods_url") or "").strip()
    if not url:
        raise ValueError("请先填写测试订单的商品 URL（dry_run.order.url）")
    try:
        qty = max(1, int(raw.get("quantity") or raw.get("goods_number") or 1))
    except Exception:
        qty = 1
    try:
        price = float(raw.get("price") or raw.get("goods_price") or 0)
    except Exception:
        price = 0.0
    order_id = str(raw.get("order_id") or "DRYRUN").strip() or "DRYRUN"
    goods_id = str(raw.get("goods_id") or "1").strip() or "1"
    goods_no = str(raw.get("goods_no") or "").strip()
    return {
        "order_id": order_id,
        "order_no": str(raw.get("order_no") or order_id),
        "user_id": str(raw.get("user_id") or "dryrun"),
        "mark": str(raw.get("mark") or "dryrun-mark"),
        "secret": str(raw.get("secret") or "dryrun-secret"),
        "products": [
            {
                "url": url,
                "goods_id": goods_id,
                "goods_no": goods_no,
                "quantity": qty,
                "price": price,
                "name": str(raw.get("name") or "dry-run"),
            }
        ],
    }


def _site_entry(global_cfg: Dict[str, Any], site_id: str) -> Dict[str, Any]:
    for entry in global_cfg.get("sites") or []:
        if isinstance(entry, dict) and str(entry.get("id") or "").strip() == site_id:
            return dict(entry)
    return {
        "id": site_id,
        "adapter": "playbook",
        "enabled": True,
        "display_name": site_id,
    }


def _prepare_config(site_id: str) -> Dict[str, Any]:
    _ensure_src_importable()
    from src.config.config_loader import ConfigLoader
    from src.config.site_merge import merge_site_config

    global_cfg = ConfigLoader.load_config()
    merged = merge_site_config(global_cfg, _site_entry(global_cfg, site_id))
    browser = dict(merged.get("browser") or {})
    browser["headless"] = False
    merged["browser"] = browser
    merged["_playbook_dry_run"] = True
    merged["_dry_run_mock"] = True
    merged["_log_namespace"] = site_id
    dev = dict(merged.get("dev_test") or {})
    dev["enabled"] = True
    dev["stop_before_purchase"] = True
    dev["skip_callbacks"] = True
    dev["skip_feishu"] = True
    merged["dev_test"] = dev
    return merged


def _dry_run_logger(config: Dict[str, Any]) -> logging.Logger:
    """与正常下单相同：有 _log_namespace 时写入 site.{id}。"""
    from src.utils.logger import LoggerMixin

    class _Holder(LoggerMixin):
        pass

    holder = _Holder()
    holder.config = config
    return holder.logger


def _log_loaded_rules(logger: logging.Logger, site_id: str, data: Dict[str, Any]) -> None:
    check_pages = ((data.get("check_cart") or {}).get("pages") or []) if isinstance(data.get("check_cart"), dict) else []
    pay_pages = ((data.get("confirm_pay") or {}).get("pages") or []) if isinstance(data.get("confirm_pay"), dict) else []
    logger.info("dry-run：已加载 site=%s check_cart页数=%s confirm_pay页数=%s", site_id, len(check_pages), len(pay_pages))
    for stage, pages in (("checkCart", check_pages), ("确认支付", pay_pages)):
        for i, page in enumerate(pages):
            if not isinstance(page, dict):
                continue
            arr = page.get("arrived") if isinstance(page.get("arrived"), dict) else {}
            logger.info(
                "dry-run：%s/%s 到达规则 url=%s title=%s texts=%s purchase=%s",
                stage,
                page.get("title") or page.get("id") or (i + 1),
                arr.get("url_contains") or [],
                arr.get("title_contains") or [],
                arr.get("texts") or [],
                bool(page.get("is_purchase")),
            )


def _browser_alive(manager) -> bool:
    if manager is None:
        return False
    try:
        driver = manager.get_driver()
        return bool(driver.window_handles)
    except Exception:
        return False


def stop_dry_run_browser(site_id: str) -> str:
    with _lock:
        bm = _browsers.pop(site_id, None)
    if bm is None:
        return "没有正在运行的试运行浏览器"
    try:
        bm.stop()
    except Exception as e:
        return "关闭浏览器失败: %s" % e
    return "已关闭试运行浏览器"


def read_dry_run_logs(site_id: str, max_lines: int = 400) -> Dict[str, Any]:
    _ensure_src_importable()
    from src.utils.site_logging import read_site_log_tail

    merged = _prepare_config(site_id)
    return read_site_log_tail(site_id, merged, max_lines=max_lines)


def run_playbook_dry_run(
    site_id: str, order_overrides: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    from playbook.loader import load_site_yaml
    from playbook.processor import PlaybookOrderProcessor

    data, err = load_site_yaml(site_id)
    if err:
        raise ValueError(err)
    if site_id == "rakuma" and not ((data.get("dry_run") or {}).get("order") or {}).get("url"):
        data = dict(data)
        data["dry_run"] = {
            "order": {
                "url": "https://item.fril.jp/7db58d40e9815b58c6a65dea0af83640",
                "goods_id": "1",
                "goods_no": "",
                "quantity": 1,
                "price": 300,
            }
        }
    order = build_dry_run_order(data, order_overrides)
    url = ""
    summary: Dict[str, Any] = {}
    log_file = ""
    ok = False
    message = "试运行失败"
    logger = _log
    try:
        merged = _prepare_config(site_id)
        _ensure_src_importable()
        from src.browser.browser_manager import BrowserManager
        from src.utils.site_logging import attach_site_file_logger, site_log_path

        attach_site_file_logger(site_id, merged)
        log_file = site_log_path(site_id, merged)
        logger = _dry_run_logger(merged)
        logger.setLevel(logging.INFO)
        logger.info("dry-run：开始 site=%s 日志文件=%s", site_id, log_file)
        if site_id == "rakuma":
            logger.info("dry-run：rakuma 使用写死流程，不读 playbook 页面配置")
        else:
            _log_loaded_rules(logger, site_id, data)

        with _lock:
            bm = _browsers.get(site_id)
            if not _browser_alive(bm):
                if bm is not None:
                    try:
                        bm.stop()
                    except Exception:
                        pass
                bm = BrowserManager(merged)
                try:
                    bm.start()
                except Exception as e:
                    raise RuntimeError(
                        "无法启动浏览器（该站 Chrome 用户目录可能被 GUI Tab 占用，请先停止对应站点）: %s"
                        % e
                    )
                _browsers[site_id] = bm
        if site_id == "rakuma":
            from src.order.rakuma_processor import RakumaOrderProcessor

            merged["_rakuma_dry_run"] = True
            processor = RakumaOrderProcessor(merged, bm)
        else:
            processor = PlaybookOrderProcessor(merged, bm)
        ok, summary = processor.process_order(order)
        try:
            url = bm.get_driver().current_url or ""
        except Exception:
            url = ""
        message = str((summary or {}).get("failure_reason") or ("试运行完成" if ok else "试运行失败"))
    except Exception as e:
        ok = False
        message = str(e)
        logger.exception("dry-run 异常 site=%s", site_id)
        summary = {"failure_reason": message}
    finally:
        logger.info("dry-run 结束 site=%s ok=%s url=%s message=%s", site_id, ok, url or "-", message)

    logs: List[str] = []
    try:
        tail = read_dry_run_logs(site_id)
        log_file = str(tail.get("log_file") or log_file)
        logs = list(tail.get("logs") or [])
    except Exception as e:
        logs = ["读取站点日志失败: %s" % e]
    if not logs:
        logs = [
            "dry-run 结果：%s" % message,
            "站点日志文件尚未生成：%s" % (log_file or "-"),
        ]
    return {
        "ok": bool(ok),
        "message": message,
        "url": url,
        "summary": summary,
        "order": {
            "order_id": order.get("order_id"),
            "url": (order.get("products") or [{}])[0].get("url"),
        },
        "logs": logs,
        "log_file": log_file,
        "site_log_file": log_file,
    }
