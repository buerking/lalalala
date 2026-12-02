# -*- coding: utf-8 -*-
"""
雅虎闲置网络失败队列。

商品 API / 商品页因 DNS、HTTP 0、超时打不开时，不在同一轮连打，
写入本地 JSON，等下一轮定时任务且过了冷却后再试。
不落 Secret。拉单列表已无此单时自动清掉。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_LOCKS: Dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

DEFAULT_BACKOFF = (120, 180, 300, 600)
DEFAULT_MAX_ATTEMPTS = 10
DEFAULT_MIN_INTERVAL = 120


def _now() -> datetime:
    return datetime.now().astimezone()


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _parse_iso(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_now().tzinfo)
    return dt


def _lock_for(path: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(path)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[path] = lock
        return lock


class YahooNetworkRetryQueue:
    def __init__(self, config: Dict[str, Any]):
        y_cfg = config.get("yahoo_fleamarket") or {}
        self.enabled = y_cfg.get("network_retry_queue_enabled", True) is not False
        path = (
            (y_cfg.get("network_retry_queue_file") or "").strip()
            or "data/yahoo_network_retry_queue.json"
        )
        project_root = Path(__file__).resolve().parent.parent.parent
        if not os.path.isabs(path):
            path = str((project_root / path).resolve())
        self.path = path
        raw_backoff = y_cfg.get("network_retry_backoff_seconds") or DEFAULT_BACKOFF
        seq: List[int] = []
        if isinstance(raw_backoff, (list, tuple)):
            for x in raw_backoff:
                try:
                    n = int(x)
                except Exception:
                    continue
                if n > 0:
                    seq.append(n)
        self.backoff = tuple(seq) if seq else DEFAULT_BACKOFF
        try:
            self.max_attempts = max(
                1, int(y_cfg.get("network_retry_max_attempts") or DEFAULT_MAX_ATTEMPTS)
            )
        except Exception:
            self.max_attempts = DEFAULT_MAX_ATTEMPTS
        try:
            self.min_interval = max(
                0,
                int(
                    y_cfg.get("network_retry_min_interval_seconds")
                    or DEFAULT_MIN_INTERVAL
                ),
            )
        except Exception:
            self.min_interval = DEFAULT_MIN_INTERVAL
        try:
            from src.scheduler.task_scheduler import resolve_interval_seconds

            self.scheduler_interval = max(
                1, int(resolve_interval_seconds(config.get("scheduler") or {}))
            )
        except Exception:
            self.scheduler_interval = 15 * 60
        self._lock = _lock_for(self.path)

    def _empty(self) -> Dict[str, Any]:
        return {"updated_at": "", "site_cooldown_until": "", "orders": []}

    def _load(self) -> Dict[str, Any]:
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

    def _find(self, data: Dict[str, Any], order_id: str) -> Optional[Dict[str, Any]]:
        oid = str(order_id or "").strip()
        if not oid:
            return None
        for rec in data.get("orders") or []:
            if isinstance(rec, dict) and str(rec.get("order_id") or "") == oid:
                return rec
        return None

    def _backoff_seconds(self, attempts: int) -> int:
        if attempts <= 0:
            raw = int(self.backoff[0])
        else:
            idx = min(len(self.backoff) - 1, max(0, attempts - 1))
            raw = int(self.backoff[idx])
        return max(raw, int(self.min_interval or 0), int(self.scheduler_interval or 0))

    def begin_run(self) -> int:
        """新一轮定时任务开始：本轮内已失败的单不再打开。"""
        if not self.enabled:
            return 0
        with self._lock:
            data = self._load()
            try:
                run_id = int(data.get("run_id") or 0) + 1
            except Exception:
                run_id = 1
            data["run_id"] = run_id
            self._save(data)
            return run_id

    def get(self, order_id: str) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        with self._lock:
            return self._find(self._load(), order_id)

    def site_cooldown_until(self) -> Optional[datetime]:
        if not self.enabled:
            return None
        with self._lock:
            return _parse_iso(self._load().get("site_cooldown_until"))

    def should_wait(self, order_id: str = "") -> bool:
        """站点冷却或本单 next_retry_at 未到。"""
        if not self.enabled:
            return False
        now = _now()
        with self._lock:
            data = self._load()
            run_id = int(data.get("run_id") or 0)
            site_fail_run = int(data.get("site_failed_run_id") or 0)
            if site_fail_run and site_fail_run == run_id:
                return True
            site_until = _parse_iso(data.get("site_cooldown_until"))
            if site_until and site_until > now:
                return True
            rec = self._find(data, order_id)
            if not rec:
                return False
            if str(rec.get("status") or "") == "gave_up":
                return True
            try:
                failed_run = int(rec.get("failed_run_id") or 0)
            except Exception:
                failed_run = 0
            if failed_run and failed_run == run_id:
                return True
            nxt = _parse_iso(rec.get("next_retry_at"))
            return bool(nxt and nxt > now)

    def next_retry_label(self, order_id: str = "") -> str:
        with self._lock:
            data = self._load()
            rec = self._find(data, order_id)
            nxt = _parse_iso((rec or {}).get("next_retry_at")) if rec else None
            site = _parse_iso(data.get("site_cooldown_until"))
        cand = [x for x in (nxt, site) if x]
        if not cand:
            return ""
        return max(cand).isoformat(timespec="seconds")

    def soonest_retry_label(self) -> str:
        now = _now()
        with self._lock:
            data = self._load()
            times: List[datetime] = []
            site = _parse_iso(data.get("site_cooldown_until"))
            if site and site > now:
                times.append(site)
            for rec in data.get("orders") or []:
                if not isinstance(rec, dict):
                    continue
                if str(rec.get("status") or "") == "gave_up":
                    continue
                nxt = _parse_iso(rec.get("next_retry_at"))
                if nxt and nxt > now:
                    times.append(nxt)
        if not times:
            return ""
        return min(times).isoformat(timespec="seconds")

    def _compact_order(self, order: Dict[str, Any]) -> Dict[str, Any]:
        products = order.get("products") or []
        first = products[0] if products else {}
        url = str((first or {}).get("url") or "").strip()
        return {
            "order_id": str(order.get("order_id") or "").strip(),
            "order_no": str(order.get("order_no") or "").strip(),
            "user_id": str(order.get("user_id") or "").strip(),
            "url": url,
        }

    def note_waiting(self, order: Dict[str, Any], reason: str = "") -> Optional[Dict[str, Any]]:
        """冷却期内尚未实打：入队但不加失败次数。"""
        if not self.enabled:
            return None
        oid = str(order.get("order_id") or "").strip()
        if not oid:
            return None
        with self._lock:
            data = self._load()
            rec = self._find(data, oid)
            site_until = data.get("site_cooldown_until") or ""
            if rec is None:
                rec = {
                    **self._compact_order(order),
                    "status": "pending",
                    "attempts": 0,
                    "first_failed_at": _now_iso(),
                    "last_failed_at": _now_iso(),
                    "next_retry_at": site_until or _now_iso(),
                    "reason": (reason or "")[:300],
                }
                data.setdefault("orders", []).append(rec)
            else:
                rec["last_failed_at"] = _now_iso()
                if reason:
                    rec["reason"] = str(reason)[:300]
                if site_until and str(rec.get("status") or "") != "gave_up":
                    rec_nxt = _parse_iso(rec.get("next_retry_at"))
                    site_dt = _parse_iso(site_until)
                    if site_dt and (rec_nxt is None or rec_nxt < site_dt):
                        rec["next_retry_at"] = site_until
            self._save(data)
            return rec

    def mark_failed(self, order: Dict[str, Any], reason: str = "") -> Optional[Dict[str, Any]]:
        """实打失败：次数 +1，写入冷却，必要时放弃。"""
        if not self.enabled:
            return None
        oid = str(order.get("order_id") or "").strip()
        if not oid:
            return None
        now = _now()
        with self._lock:
            data = self._load()
            rec = self._find(data, oid)
            if rec is None:
                rec = {
                    **self._compact_order(order),
                    "status": "pending",
                    "attempts": 0,
                    "first_failed_at": _now_iso(),
                }
                data.setdefault("orders", []).append(rec)
            else:
                rec.update(self._compact_order(order))
            attempts = int(rec.get("attempts") or 0) + 1
            rec["attempts"] = attempts
            rec["last_failed_at"] = now.isoformat(timespec="seconds")
            rec["reason"] = str(reason or rec.get("reason") or "")[:300]
            wait = self._backoff_seconds(attempts)
            nxt = now + timedelta(seconds=wait)
            rec["next_retry_at"] = nxt.isoformat(timespec="seconds")
            try:
                rec["failed_run_id"] = int(data.get("run_id") or 0)
            except Exception:
                rec["failed_run_id"] = 0
            if attempts >= self.max_attempts:
                rec["status"] = "gave_up"
                rec["gave_up_at"] = rec["last_failed_at"]
            else:
                rec["status"] = "pending"
            data["site_cooldown_until"] = rec["next_retry_at"]
            data["site_failed_run_id"] = rec["failed_run_id"]
            self._save(data)
            return rec

    def mark_order_log_written(self, order_id: str) -> None:
        if not self.enabled:
            return
        oid = str(order_id or "").strip()
        if not oid:
            return
        with self._lock:
            data = self._load()
            rec = self._find(data, oid)
            if not rec:
                return
            rec["order_log_written"] = True
            self._save(data)

    def complete(self, order_id: str) -> None:
        self._remove(order_id)

    def drop(self, order_id: str) -> None:
        self._remove(order_id)

    def _remove(self, order_id: str) -> None:
        if not self.enabled:
            return
        oid = str(order_id or "").strip()
        if not oid:
            return
        with self._lock:
            data = self._load()
            before = data.get("orders") or []
            after = [
                rec
                for rec in before
                if not (isinstance(rec, dict) and str(rec.get("order_id") or "") == oid)
            ]
            if len(after) == len(before):
                return
            data["orders"] = after
            self._save(data)

    def reconcile_fetched(self, order_ids: List[str]) -> int:
        """拉单成功后：列表里已经没有的失败队列记录删掉（后台已处理/取消）。"""
        if not self.enabled:
            return 0
        keep = {str(x or "").strip() for x in order_ids if str(x or "").strip()}
        with self._lock:
            data = self._load()
            before = data.get("orders") or []
            after = [
                rec
                for rec in before
                if isinstance(rec, dict) and str(rec.get("order_id") or "") in keep
            ]
            removed = len(before) - len(after)
            if removed:
                data["orders"] = after
                self._save(data)
            return removed

    def partition_orders(
        self, orders: List[Dict[str, Any]]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Returns:
            (本轮可打, 冷却中, 已放弃)
        """
        if not self.enabled:
            return list(orders or []), [], []
        now = _now()
        due: List[Dict[str, Any]] = []
        cooling: List[Dict[str, Any]] = []
        gave_up: List[Dict[str, Any]] = []
        with self._lock:
            data = self._load()
            run_id = int(data.get("run_id") or 0)
            site_fail_run = int(data.get("site_failed_run_id") or 0)
            site_until = _parse_iso(data.get("site_cooldown_until"))
            site_cooling = bool(
                (site_fail_run and site_fail_run == run_id)
                or (site_until and site_until > now)
            )
            for order in orders or []:
                oid = str(order.get("order_id") or "").strip()
                rec = self._find(data, oid) if oid else None
                st = str((rec or {}).get("status") or "")
                if st == "gave_up":
                    gave_up.append(order)
                    continue
                nxt = _parse_iso((rec or {}).get("next_retry_at")) if rec else None
                try:
                    failed_run = int((rec or {}).get("failed_run_id") or 0)
                except Exception:
                    failed_run = 0
                same_run = bool(failed_run and failed_run == run_id)
                waiting = site_cooling or same_run or bool(nxt and nxt > now)
                if waiting:
                    cooling.append(order)
                else:
                    due.append(order)
        return due, cooling, gave_up
