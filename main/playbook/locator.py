# -*- coding: utf-8 -*-
"""选择器库：primary → fallback；不使用哈希 sc-* class 作为定位依据。"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement

# styled-components / CSS-in-JS 哈希 class，intake 明确要求不要当关键信息
_HASH_CLASS_RE = re.compile(r"(?:^|[.\s\[])sc-[0-9a-f]{4,}(?:-\d+)?", re.I)


def is_hashed_class_locator(loc: Dict[str, Any]) -> bool:
    by = str(loc.get("by") or "css").strip().lower()
    value = str(loc.get("value") or "")
    if by in ("css", "css_selector", "class"):
        return bool(_HASH_CLASS_RE.search(value))
    if by == "xpath" and _HASH_CLASS_RE.search(value):
        return True
    return False


def _as_list(group: Any) -> List[Dict[str, Any]]:
    if not group:
        return []
    if isinstance(group, dict) and ("primary" in group or "fallback" in group):
        out: List[Dict[str, Any]] = []
        for key in ("primary", "fallback"):
            items = group.get(key) or []
            if isinstance(items, dict):
                items = [items]
            for it in items:
                if isinstance(it, dict):
                    row = dict(it)
                    row["_src"] = key
                    out.append(row)
                elif isinstance(it, str) and it.strip():
                    out.append({"by": "css", "value": it.strip(), "_src": key})
        return out
    if isinstance(group, dict) and group.get("by"):
        return [dict(group)]
    if isinstance(group, list):
        rows: List[Dict[str, Any]] = []
        for it in group:
            if isinstance(it, dict):
                rows.append(dict(it))
            elif isinstance(it, str) and it.strip():
                rows.append({"by": "css", "value": it.strip()})
        return rows
    if isinstance(group, str) and group.strip():
        return [{"by": "css", "value": group.strip()}]
    return []


def iter_locators(group: Any) -> Iterable[Dict[str, Any]]:
    for loc in _as_list(group):
        yield loc


def to_selenium(loc: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    by = str(loc.get("by") or "css").strip().lower()
    value = str(loc.get("value") or "").strip()
    exact = bool(loc.get("exact", False))
    if not value:
        return None
    if by in ("css", "css_selector"):
        return By.CSS_SELECTOR, value
    if by == "id":
        return By.ID, value
    if by == "name":
        return By.NAME, value
    if by == "xpath":
        return By.XPATH, value
    if by in ("text", "link_text", "partial_text"):
        if by == "link_text" or (by == "text" and loc.get("tag") == "a" and exact):
            return By.LINK_TEXT, value
        if exact:
            xp = (
                "//*[normalize-space()=%s] | //*[@value=%s] | //*[@aria-label=%s]"
                % (_xp_lit(value), _xp_lit(value), _xp_lit(value))
            )
        else:
            lit = _xp_lit(value)
            xp = (
                "//*[contains(normalize-space(), %s) and not(.//*[contains(normalize-space(), %s)])] | "
                "//*[contains(@value, %s)] | //*[contains(@aria-label, %s)]"
                % (lit, lit, lit, lit)
            )
        return By.XPATH, xp
    if by in ("aria", "aria_label"):
        if exact:
            return By.CSS_SELECTOR, '[aria-label="%s"]' % value.replace('"', '\\"')
        return By.CSS_SELECTOR, '[aria-label*="%s"]' % value.replace('"', '\\"')
    if by == "href":
        return By.CSS_SELECTOR, 'a[href*="%s"]' % value.replace('"', '\\"')
    if by == "placeholder":
        return By.CSS_SELECTOR, '[placeholder*="%s"]' % value.replace('"', '\\"')
    if by == "role":
        return By.CSS_SELECTOR, '[role="%s"]' % value.replace('"', '\\"')
    return By.CSS_SELECTOR, value


def _xp_lit(s: str) -> str:
    if "'" not in s:
        return "'%s'" % s
    if '"' not in s:
        return '"%s"' % s
    parts = s.split("'")
    return "concat(%s)" % ", \"'\", ".join("'%s'" % p for p in parts)


def describe_locator(loc: Dict[str, Any]) -> str:
    src = str(loc.get("_src") or "primary")
    by = str(loc.get("by") or "css")
    value = str(loc.get("value") or "")
    exact = " exact" if loc.get("exact") else ""
    return "%s %s=%s%s" % (src, by, value, exact)


def describe_group(group: Any) -> str:
    locs = [describe_locator(x) for x in iter_locators(group)]
    return " | ".join(locs) if locs else "(未配置选择器)"


def _page_brief(driver) -> str:
    try:
        return "url=%s title=%s" % ((driver.current_url or "").strip(), (driver.title or "").strip())
    except Exception:
        return "url=- title=-"


def _el_brief(el: WebElement) -> str:
    try:
        tag = el.tag_name or ""
    except Exception:
        tag = ""
    try:
        text = " ".join((el.text or "").split())[:40]
    except Exception:
        text = ""
    try:
        displayed = el.is_displayed()
    except Exception:
        displayed = "?"
    try:
        enabled = el.is_enabled()
    except Exception:
        enabled = "?"
    return "tag=%s text=%s displayed=%s enabled=%s" % (tag or "-", text or "-", displayed, enabled)


def _log(logger, level: str, msg: str, *args) -> None:
    if not logger:
        return
    try:
        getattr(logger, level)(msg, *args)
    except Exception:
        pass


def find_first(
    driver,
    group: Any,
    *,
    timeout: float = 6.0,
    logger=None,
    clickable: bool = False,
    root=None,
    what: str = "",
) -> Optional[WebElement]:
    """按 primary → fallback 依次找，超时均分到各条。哈希 class 直接跳过。"""
    locs = [x for x in iter_locators(group)]
    label = what or "元素"
    if not locs:
        _log(logger, "warning", "playbook：查找%s 失败，未配置选择器 %s", label, _page_brief(driver))
        return None
    ctx = root if root is not None else driver
    deadline = time.time() + max(0.2, float(timeout))
    _log(
        logger,
        "info",
        "playbook：开始查找%s timeout=%.1fs clickable=%s 选择器=[%s] %s",
        label,
        float(timeout),
        clickable,
        describe_group(group),
        _page_brief(driver),
    )
    seen = {}
    while time.time() < deadline:
        for loc in locs:
            key = describe_locator(loc)
            if is_hashed_class_locator(loc):
                seen[key] = "跳过哈希 class"
                continue
            pair = to_selenium(loc)
            if not pair:
                seen[key] = "选择器无法转换"
                continue
            by, value = pair
            try:
                els = ctx.find_elements(by, value)
            except Exception as e:
                seen[key] = "查找异常 %s" % e
                continue
            if not els:
                seen[key] = "匹配 0 个"
                continue
            usable = 0
            for el in els:
                try:
                    tag = (el.tag_name or "").strip().lower()
                    if tag in ("html", "body"):
                        continue
                    displayed = bool(el.is_displayed())
                    enabled = bool(el.is_enabled())
                    if clickable and not enabled:
                        continue
                    if displayed or clickable or root is not None:
                        usable += 1
                        _log(
                            logger,
                            "info",
                            "playbook：找到%s 选择器=[%s] 匹配=%s %s %s",
                            label,
                            key,
                            len(els),
                            _el_brief(el),
                            _page_brief(driver),
                        )
                        return el
                except Exception:
                    continue
            seen[key] = "匹配 %s 个，但没有可点/可见元素 usable=%s" % (len(els), usable)
        time.sleep(0.25)
    for key, note in seen.items():
        _log(logger, "warning", "playbook：未找到%s 选择器=[%s] 结果=%s", label, key, note)
    _log(logger, "error", "playbook：查找%s 超时 %s", label, _page_brief(driver))
    return None


def find_all(driver, group: Any, *, timeout: float = 3.0, logger=None, root=None) -> List[WebElement]:
    locs = [x for x in iter_locators(group)]
    if not locs:
        return []
    ctx = root if root is not None else driver
    deadline = time.time() + max(0.1, float(timeout))
    found: List[WebElement] = []
    while time.time() < deadline:
        found = []
        for loc in locs:
            if is_hashed_class_locator(loc):
                continue
            pair = to_selenium(loc)
            if not pair:
                continue
            by, value = pair
            try:
                els = ctx.find_elements(by, value)
            except Exception:
                continue
            for el in els:
                try:
                    found.append(el)
                except Exception:
                    continue
            if found:
                return found
        time.sleep(0.2)
    return found


def read_element(el: WebElement, *, source: str = "text", attr: str = "") -> str:
    try:
        src = (source or "text").strip().lower()
        if src in ("href",):
            return (el.get_attribute("href") or "").strip()
        if src in ("value",):
            return (el.get_attribute("value") or "").strip()
        if src in ("attr", "attribute") and attr:
            return (el.get_attribute(attr) or "").strip()
        return " ".join((el.text or "").split())
    except Exception:
        return ""


def accept_browser_alert(driver, logger=None) -> bool:
    """点掉浏览器自己的确认框（window.confirm 的 OK）。页面里没有这个按钮。"""
    try:
        alert = driver.switch_to.alert
    except Exception:
        return False
    text = ""
    try:
        text = " ".join((alert.text or "").split())[:80]
    except Exception:
        text = ""
    try:
        alert.accept()
    except Exception as e:
        _log(logger, "warning", "playbook：浏览器确认框点 OK 失败: %s", e)
        return False
    _log(logger, "info", "playbook：浏览器确认框已点 OK text=%s", text or "-")
    return True


def click_first(
    driver,
    group: Any,
    *,
    timeout: float = 6.0,
    logger=None,
    root=None,
    what: str = "",
    accept_browser_confirm: bool = False,
) -> bool:
    label = what or "元素"
    el = find_first(
        driver, group, timeout=timeout, logger=logger, clickable=True, root=root, what=label
    )
    if el is None:
        if accept_browser_confirm and accept_browser_alert(driver, logger):
            return False
        _log(logger, "error", "playbook：点击%s 失败，按钮未找到 %s", label, _page_brief(driver))
        return False
    if accept_browser_confirm:
        accept_browser_alert(driver, logger)
        try:
            driver.execute_script(
                "window.confirm=function(){return true;};"
                "var el=arguments[0];"
                "setTimeout(function(){ el.click(); }, 0);",
                el,
            )
            time.sleep(0.5)
            accept_browser_alert(driver, logger)
            _log(
                logger,
                "info",
                "playbook：已点击%s 方式=浏览器确认框OK %s",
                label,
                _page_brief(driver),
            )
            return True
        except Exception as e:
            if accept_browser_alert(driver, logger):
                _log(logger, "warning", "playbook：点击%s 时确认框已点 OK: %s", label, e)
                return True
            _log(logger, "error", "playbook：点击%s 并确认失败: %s", label, e)
            return False
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
    except Exception:
        pass
    try:
        el.click()
        _log(logger, "info", "playbook：已点击%s 方式=element.click %s %s", label, _el_brief(el), _page_brief(driver))
        return True
    except Exception as e:
        _log(logger, "warning", "playbook：点击%s 的 element.click 失败，改用 JS click：%s", label, e)
        try:
            driver.execute_script("arguments[0].click();", el)
            _log(logger, "info", "playbook：已点击%s 方式=js.click %s", label, _page_brief(driver))
            return True
        except Exception as e2:
            _log(logger, "error", "playbook：点击%s 失败 JS click 也失败：%s %s", label, e2, _page_brief(driver))
            return False


def ensure_checked(driver, group: Any, *, timeout: float = 4.0, logger=None) -> bool:
    """勾选 checkbox/radio；已勾选则跳过。"""
    el = find_first(driver, group, timeout=timeout, logger=logger)
    if el is None:
        return False
    try:
        if el.is_selected():
            return True
    except Exception:
        pass
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
    except Exception:
        pass
    try:
        el.click()
        return True
    except Exception:
        try:
            driver.execute_script("arguments[0].click();", el)
            return True
        except Exception:
            return False


def fill_first(driver, group: Any, text: str, *, timeout: float = 6.0, logger=None) -> bool:
    el = find_first(driver, group, timeout=timeout, logger=logger)
    if el is None:
        return False
    try:
        el.clear()
    except Exception:
        pass
    try:
        el.send_keys(text)
        return True
    except Exception:
        try:
            driver.execute_script(
                "arguments[0].value = arguments[1];"
                "arguments[0].dispatchEvent(new Event('input', {bubbles:true}));",
                el,
                text,
            )
            return True
        except Exception:
            return False


def page_has_any_text(driver, needles: List[str]) -> bool:
    if not needles:
        return False
    try:
        src = (driver.page_source or "") + " " + (driver.current_url or "")
    except Exception:
        src = ""
    return any(n and n in src for n in needles)
