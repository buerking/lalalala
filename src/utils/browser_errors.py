# -*- coding: utf-8 -*-
"""把 Selenium/WebDriver 异常收成可读短句，避免飞书被无符号堆栈淹没。"""

from __future__ import annotations

import re
from typing import Any, Optional

_NOISE_CUTS = (
    "Stacktrace:",
    "Symbols not available",
    "Dumping unresolved backtrace",
)


def format_browser_error(exc: Any, driver: Any = None, limit: int = 280) -> str:
    name = type(exc).__name__ if exc is not None else "Error"
    raw = str(exc or "").strip()
    for cut in _NOISE_CUTS:
        idx = raw.find(cut)
        if idx >= 0:
            raw = raw[:idx]
    raw = re.sub(r"\s+", " ", raw).strip()
    compact = raw.lower().rstrip(":")
    if compact in ("", "message", "message:", "message: none", "none"):
        raw = "无文字说明（驱动瞬时失效或页面跳转中）"
    if len(raw) > max(40, int(limit)):
        raw = raw[: int(limit)] + "…"
    extra = _driver_where(driver)
    if extra:
        return "%s: %s %s" % (name, raw, extra)
    return "%s: %s" % (name, raw)


def _driver_where(driver: Optional[Any]) -> str:
    if driver is None:
        return ""
    bits = []
    try:
        bits.append("url=%s" % (driver.current_url or ""))
    except Exception:
        bits.append("url=?")
    try:
        title = (driver.title or "").strip()
        if title:
            bits.append("title=%s" % title[:80])
    except Exception:
        pass
    return " ".join(bits)
