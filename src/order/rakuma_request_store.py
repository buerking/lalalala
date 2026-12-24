# -*- coding: utf-8 -*-
"""rakuma 購入申請等待队列：本地 JSON 持久化，重启后继续回看商品页。"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ACTIVE_STATUSES = ("waiting",)
TERMINAL_STATUSES = ("ok", "sold", "lost")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _jsonable(obj: Any) -> Any:
    try:
        return json.loads(json.dumps(obj, ensure_ascii=False, default=str))
    except Exception:
        return None


class RakumaRequestStore:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config if isinstance(config, dict) else {}
        path = str((cfg.get("rakuma") or {}).get("request_records_file") or "").strip()
        if not path:
            path = "data/rakuma_request_records.json"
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

    def upsert_waiting(self, order: Dict[str, Any], *, item_id: str, product_url: str, note: str = "") -> None:
        oid = str(order.get("order_id") or "").strip()
        if not oid:
            return
        snapshot = _jsonable(order) or {}
        if not isinstance(snapshot, dict):
            snapshot = {}
        snapshot.pop("from_dev_test", None)
        with self._lock:
            data = self.load()
            orders: List[Dict[str, Any]] = data.get("orders") or []
            found = None
            for rec in orders:
                if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                    found = rec
                    break
            now = _now_iso()
            if found is None:
                found = {
                    "order_id": oid,
                    "created_at": now,
                }
                orders.append(found)
            found["status"] = "waiting"
            found["item_id"] = str(item_id or "").strip()
            found["product_url"] = str(product_url or "").strip()
            found["order"] = snapshot
            found["updated_at"] = now
            found["last_checked_at"] = now
            if note:
                found["note"] = note
            found.pop("consumed_at", None)
            data["orders"] = orders
            self._save(data)

    def remember_title(self, order_id: str, title: str) -> None:
        oid = str(order_id or "").strip()
        text = " ".join(str(title or "").split()).strip()
        if not oid or not text:
            return
        with self._lock:
            data = self.load()
            for rec in data.get("orders") or []:
                if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                    rec["item_title"] = text
                    rec["updated_at"] = _now_iso()
                    self._save(data)
                    return

    def touch(self, order_id: str, note: str = "") -> None:
        oid = str(order_id or "").strip()
        if not oid:
            return
        with self._lock:
            data = self.load()
            for rec in data.get("orders") or []:
                if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                    rec["last_checked_at"] = _now_iso()
                    if note:
                        rec["note"] = note
                    self._save(data)
                    return

    def list_waiting(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = []
            for rec in self.load().get("orders") or []:
                if isinstance(rec, dict) and str(rec.get("status") or "") in ACTIVE_STATUSES:
                    out.append(rec)
            return out

    def consume(self, order_id: str, status: str, note: str = "") -> Optional[Dict[str, Any]]:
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
