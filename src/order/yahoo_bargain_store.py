# -*- coding: utf-8 -*-
"""雅虎闲置议价队列：本地 JSON 持久化 Mark/Secret，重启后可继续盯价。"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ACTIVE_STATUSES = ("pending_submit", "watching")
TERMINAL_STATUSES = ("ok", "lost", "time_out")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class YahooBargainStore:
    def __init__(self, config: Dict[str, Any]):
        y_cfg = config.get("yahoo_fleamarket") or {}
        from src.utils.dev_test import bargain_records_path, is_enabled as _dev_on

        path = ""
        if _dev_on(config):
            path = bargain_records_path(config) or ""
        if not path:
            path = (
                (y_cfg.get("bargain_records_file") or "").strip()
                or "data/yahoo_bargain_records.json"
            )
        project_root = Path(__file__).resolve().parent.parent.parent
        if not os.path.isabs(path):
            path = str((project_root / path).resolve())
        self.path = path
        self._lock = threading.Lock()

    def _empty(self) -> Dict[str, Any]:
        return {"updated_at": "", "orders": []}

    def load(self) -> Dict[str, Any]:
        if not os.path.exists(self.path):
            return self._empty()
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:
            return self._empty()
        if not isinstance(data.get("orders"), list):
            data["orders"] = []
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        data["updated_at"] = _now_iso()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def get(self, order_id: str) -> Optional[Dict[str, Any]]:
        oid = str(order_id or "").strip()
        if not oid:
            return None
        with self._lock:
            for rec in self.load().get("orders") or []:
                if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                    return rec
        return None

    def upsert(self, record: Dict[str, Any]) -> None:
        oid = str(record.get("order_id") or "").strip()
        if not oid:
            return
        with self._lock:
            data = self.load()
            orders: List[Dict[str, Any]] = data.get("orders") or []
            found = False
            for i, rec in enumerate(orders):
                if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                    orders[i] = record
                    found = True
                    break
            if not found:
                orders.append(record)
            data["orders"] = orders
            self._save(data)

    def list_active(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = []
            for rec in self.load().get("orders") or []:
                if isinstance(rec, dict) and str(rec.get("status") or "") in ACTIVE_STATUSES:
                    out.append(rec)
            return out

    def consume(self, order_id: str, status: str, note: str = "") -> Optional[Dict[str, Any]]:
        """标记终态并保留记录（不再用 Mark/Secret）。"""
        oid = str(order_id or "").strip()
        st = str(status or "").strip()
        if not oid or st not in TERMINAL_STATUSES:
            return None
        with self._lock:
            data = self.load()
            updated = None
            for rec in data.get("orders") or []:
                if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                    rec["status"] = st
                    rec["consumed_at"] = _now_iso()
                    if note:
                        rec["note"] = note
                    updated = rec
                    break
            if updated is not None:
                self._save(data)
            return updated

    def reopen_watching(
        self, order_id: str, note: str = ""
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """
        把误标 lost/time_out 的单改回 watching。
        不改 Mark/Secret/快照/议价提交时间。
        返回 (记录, 说明)。
        """
        oid = str(order_id or "").strip()
        if not oid:
            return None, "缺少 order_id"
        with self._lock:
            data = self.load()
            found = None
            for rec in data.get("orders") or []:
                if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                    found = rec
                    break
            if found is None:
                return None, "文件中没有该订单"
            prev = str(found.get("status") or "")
            if prev in ACTIVE_STATUSES:
                return found, "已是 %s，无需恢复" % prev
            if prev == "ok":
                return found, "已是成交 ok，不能改回盯价"
            if prev not in ("lost", "time_out"):
                return found, "当前状态=%s，未改" % (prev or "empty")
            found["status"] = "watching"
            found.pop("consumed_at", None)
            found["restored_at"] = _now_iso()
            found["restored_from"] = prev
            found["note"] = (
                note
                or "人工恢复盯价（页面未打开完整被误判标题不一致）"
            )
            self._save(data)
            return found, "已从 %s 恢复为 watching" % prev
