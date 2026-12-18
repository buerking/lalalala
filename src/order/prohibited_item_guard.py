# -*- coding: utf-8 -*-
"""
拉单后的禁售商品中间件：用标题 / URL / 货号 / 规格 / 备注做关键词匹配。

乐天 getOrderListSimple 的 name 经常是 GoodsNo，没有日文标题，
所以必须同时扫商品 URL 和店铺 slug（例如 item.rakuten.co.jp/iqos/7904）。
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

# 先从文本里挖掉这些，再匹配，减少「醤油」「ハイライター」误伤。
_DEFAULT_EXCLUDES = (
    "醤油",
    "醬油",
    "酒粕",
    "酒盗",
    "ハイライター",
    "蛍光ペン",
    "コピーライター",
    "ゴーストライター",
    "スクリーンライター",
    "消毒用アルコール",
    "アルコール消毒液",
    "除菌アルコール",
    "アルコールランプ",
    "イソプロピル",
    "エタノール",
)

# 分类 -> 关键词。大小写不敏感；日文按原文子串匹配。
_DEFAULT_CATEGORIES: Dict[str, Tuple[str, ...]] = {
    "电子烟/烟草": (
        "iqos",
        "IQOS",
        "吸える",
        "加熱式",
        "Fasoul Stellar",
        "Fasoul",
        "アイコス",
        "iluma",
        "イルマ",
        "glo",
        "グロー",
        "ploom",
        "プルーム",
        "プルームテック",
        "ploomtech",
        "加熱式タバコ",
        "加熱式たばこ",
        "加熱式煙草",
        "電子タバコ",
        "電子たばこ",
        "電子煙草",
        "電タバ",
        "vape",
        "ベイプ",
        "ニコチン",
        "nicotine",
        "terea",
        "テリア",
        "sentia",
        "センティア",
        "heets",
        "ヒーツ",
        "たばこスティック",
        "タバコスティック",
        "スティック",
        "紙巻きたばこ",
        "紙巻タバコ",
        "葉巻",
        "シガー",
        "cigar",
        "cigarette",
        "煙草",
        "タバコ",
        "たばこ",
        "喫煙具",
        "ニコチンリキッド",
        "ベイプリキッド",
        "シーシャ",
        "水タバコ",
        "水たばこ",
        "フレーバーポッド",
        "philipmorris",
        "フィリップモリス",
        "电子烟",
        "電子煙",
    ),
    "电池/充电宝": (
        "モバイルバッテリー",
        "充电宝",
        "移動電源",
        "移动电源",
        "powerbank",
        "power bank",
        "ポータブル電源",
        "リチウムイオン電池",
        "リチウムポリマー電池",
        "リチウムイオンバッテリー",
        "リチウム電池",
        "バッテリーパック",
        "補助バッテリー",
        "18650",
        "21700",
    ),
    "酒类": (
        "日本酒",
        "焼酎",
        "泡盛",
        "ウイスキー",
        "ウィスキー",
        "whisky",
        "whiskey",
        "ブランデー",
        "brandy",
        "ウォッカ",
        "vodka",
        "ワイン",
        "wine",
        "シャンパン",
        "champagne",
        "ビール",
        "beer",
        "梅酒",
        "果実酒",
        "リキュール",
        "liqueur",
        "清酒",
        "濁酒",
        "どぶろく",
        "紹興酒",
        "黄酒",
        "酒類",
        "お酒",
        "料理酒",
        "アルコール度数",
        "チューハイ",
        "ハイボール",
        "サワー缶",
        "alc.",
        "アルコール",
        "日本酒",
        "酒",
        # 拉单没有日文标题时，店铺/货号常是罗马字（sakematured）
        "sake",
    ),
    "打火机": (
        "zippo",
        "ジッポー",
        "ジッポ",
        "オイルライター",
        "ガスライター",
        "ターボライター",
        "バーナーライター",
        "ライターオイル",
        "着火石",
        "フリント",
        "ライター",
    ),
    "刀具": (
        "サバイバルナイフ",
        "フォールディングナイフ",
        "折りたたみナイフ",
        "シースナイフ",
        "カッターナイフ",
        "三徳包丁",
        "刺身包丁",
        "出刃包丁",
        "菜切包丁",
        "包丁",
        "日本刀",
        "模造刀",
        "居合刀",
        "脇差",
        "短刀",
        "刃物",
        "刃渡り",
        "dagger",
        "ナイフ",
        "出刃",
        "鉈",
        "剣",
    ),
}

# 黑名单词出现时，同一段文本里若同时有任一白名单，则放行该黑名单。
# 例：剣 + 仮面 → 通过（假面骑士剑）；只有剣 → 拦截。
_DEFAULT_KEYWORD_WHITELIST: Dict[str, Tuple[str, ...]] = {
    "剣": ("仮面",),
}

_lock = threading.Lock()


@dataclass(frozen=True)
class ProhibitedHit:
    category: str
    keyword: str
    field: str
    snippet: str


def _section(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    sec = config.get("prohibited_items")
    return sec if isinstance(sec, dict) else {}


def is_enabled(config: Optional[Dict[str, Any]]) -> bool:
    sec = _section(config)
    if "enabled" not in sec:
        return True
    return bool(sec.get("enabled"))


def _categories(config: Optional[Dict[str, Any]]) -> Dict[str, Tuple[str, ...]]:
    sec = _section(config)
    extra = sec.get("extra_keywords") if isinstance(sec.get("extra_keywords"), dict) else {}
    out: Dict[str, Tuple[str, ...]] = {}
    names = list(_DEFAULT_CATEGORIES.keys())
    for k in extra:
        if k not in names:
            names.append(str(k))
    for name in names:
        base = list(_DEFAULT_CATEGORIES.get(name) or ())
        more = extra.get(name) if isinstance(extra.get(name), list) else []
        merged: List[str] = []
        seen = set()
        for kw in list(base) + [str(x) for x in more]:
            s = str(kw or "").strip()
            if not s:
                continue
            key = s.casefold()
            if key in seen:
                continue
            seen.add(key)
            merged.append(s)
        disabled = sec.get("disabled_keywords") if isinstance(sec.get("disabled_keywords"), dict) else {}
        drop = {
            str(x).strip().casefold()
            for x in (disabled.get(name) or [])
            if str(x).strip()
        }
        if drop:
            merged = [k for k in merged if k.casefold() not in drop]
        if merged:
            out[name] = tuple(merged)
    return out


def _keyword_whitelist(
    config: Optional[Dict[str, Any]],
) -> Dict[str, Tuple[str, ...]]:
    sec = _section(config)
    has_yaml = "keyword_whitelist" in sec and isinstance(sec.get("keyword_whitelist"), dict)
    extra = sec.get("keyword_whitelist") if has_yaml else {}
    out: Dict[str, List[str]] = {}

    def _put(raw_kw: Any, raw_vals: Any, replace: bool) -> None:
        kw = str(raw_kw or "").strip().casefold()
        if not kw:
            return
        vals = raw_vals
        if isinstance(vals, str):
            vals = [vals]
        if not isinstance(vals, (list, tuple)):
            return
        bucket = [] if replace else list(out.get(kw) or [])
        seen = {x.casefold() for x in bucket}
        for item in vals:
            s = str(item or "").strip()
            if not s or s.casefold() in seen:
                continue
            seen.add(s.casefold())
            bucket.append(s)
        out[kw] = bucket

    if not has_yaml:
        for raw_kw, raw_vals in _DEFAULT_KEYWORD_WHITELIST.items():
            _put(raw_kw, raw_vals, False)
    elif isinstance(extra, dict):
        for raw_kw, raw_vals in extra.items():
            _put(raw_kw, raw_vals, True)
    return {k: tuple(v) for k, v in out.items() if v}


def _excludes(config: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
    sec = _section(config)
    extra = sec.get("extra_excludes") if isinstance(sec.get("extra_excludes"), list) else []
    merged: List[str] = []
    seen = set()
    for x in list(_DEFAULT_EXCLUDES) + [str(i) for i in extra]:
        s = str(x or "").strip()
        if not s:
            continue
        k = s.casefold()
        if k in seen:
            continue
        seen.add(k)
        merged.append(s)
    return tuple(merged)


def unwrap_rakuten_item_url(url: str) -> str:
    """联盟链接 hb.afl.rakuten.co.jp 的 pc= 才是商品直链。"""
    raw = html.unescape((url or "").strip())
    try:
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        if host == "hb.afl.rakuten.co.jp" or host.endswith(".afl.rakuten.co.jp"):
            pc = (parse_qs(parsed.query).get("pc") or [""])[0].strip()
            pc = html.unescape(unquote(pc)).strip()
            if pc.startswith(("http://", "https://")):
                return pc.split("#")[0]
    except Exception:
        pass
    return raw.split("#")[0]


def _rakuten_shop_slug(url: str) -> str:
    try:
        path = unquote(urlparse(url).path or "")
    except Exception:
        return ""
    parts = [p for p in path.split("/") if p]
    # /iqos/7904/ 或 /iqos/7904.html
    if len(parts) >= 1 and "rakuten.co.jp" in (urlparse(url).netloc or "").lower():
        return parts[0]
    return ""


def product_haystack(product: Dict[str, Any]) -> List[Tuple[str, str]]:
    """返回 (字段名, 原文) 供匹配与飞书展示。"""
    url = unwrap_rakuten_item_url(str(product.get("url") or "").strip())
    fields = [
        ("name", str(product.get("name") or "")),
        ("url", url),
        ("goods_no", str(product.get("goods_no") or "")),
        ("specification", str(product.get("specification") or "")),
        ("system_remark", str(product.get("system_remark") or "")),
    ]
    shop = _rakuten_shop_slug(url)
    if shop:
        fields.append(("shop", shop))
    return [(k, v) for k, v in fields if str(v).strip()]


def _scrub(text: str, excludes: Tuple[str, ...]) -> str:
    out = str(text or "")
    for ex in excludes:
        if not ex:
            continue
        out = re.sub(re.escape(ex), " ", out, flags=re.IGNORECASE)
    return out


def prohibited_notice_lines(hit: ProhibitedHit) -> List[str]:
    """飞书正文：禁运需人工确认，并带上命中的词。"""
    return [
        "该商品可能为禁运品，需要人工代购确认是否可发送后再处理",
        "分类：%s" % hit.category,
        "命中关键词：%s（字段 %s）" % (hit.keyword, hit.field),
        "文本：%s" % hit.snippet,
    ]


def prohibited_order_log_text(hit: ProhibitedHit) -> str:
    """用户端 / 后台订单日志。addOrderLogSimple 最多 500 字。"""
    text = "该商品可能为禁运品（%s：%s），需要人工代购确认是否可发送后再处理。" % (
        hit.category,
        hit.keyword,
    )
    snippet = " ".join(str(hit.snippet or "").split())
    if snippet:
        text += "商品：%s" % snippet
    return text


def write_prohibited_order_log(
    order: Dict[str, Any],
    hit: ProhibitedHit,
    config: Optional[Dict[str, Any]],
    logger,
) -> None:
    """禁运拦截时写 addOrderLogSimple。失败只记日志，不挡住飞书。"""
    from src.order.add_order_log import send_add_order_log_simple

    cfg = config or {}
    use_curl = (cfg.get("order_api") or {}).get("use_curl_for_order_api", True)
    content = prohibited_order_log_text(hit)
    oid = str((order or {}).get("order_id") or "")
    if _remembered(cfg, oid, "logged_ids"):
        if logger:
            logger.info("禁运订单日志已写过，跳过 order=%s", oid)
        return
    try:
        ok, err, _ = send_add_order_log_simple(
            order, content, cfg, use_curl=bool(use_curl)
        )
    except Exception as e:
        if logger:
            logger.warning("禁运订单日志异常 order=%s: %s", oid, e)
        return
    if logger:
        if ok:
            logger.info("已写入禁运订单日志 order=%s content=%s", oid, content)
        else:
            logger.warning("写入禁运订单日志失败 order=%s err=%s", oid, err or "")
    if ok:
        _remember(cfg, oid, "logged_ids")


class ProhibitedItemBlocked(Exception):
    """详情页标题命中禁售。调用方应停单并飞书，不要继续加购。"""

    def __init__(self, hit: ProhibitedHit):
        self.hit = hit
        super().__init__(
            "疑似禁运品 分类=%s 关键词=%s" % (hit.category, hit.keyword)
        )


def notify_prohibited_stop(
    notifier,
    order: Dict[str, Any],
    hit: ProhibitedHit,
    logger,
    site_label: str,
    config: Optional[Dict[str, Any]] = None,
) -> None:
    """停单飞书。同一订单只发一次。"""
    oid = str((order or {}).get("order_id") or "")
    logger.warning(
        "%s：疑似禁运品，停止自动下单 order=%s 分类=%s 关键词=%s 字段=%s",
        site_label,
        oid,
        hit.category,
        hit.keyword,
        hit.field,
    )
    write_prohibited_order_log(order, hit, config, logger)
    if was_notified(config, oid):
        logger.info("%s：禁运已通知过，不再发飞书 order=%s", site_label, oid)
        return
    try:
        notifier.notify_order_issue(
            oid,
            prohibited_notice_lines(hit),
            user_id=(order or {}).get("user_id"),
            extra="已停止自动下单，尚未付款。确认可发送后再人工处理。",
        )
        mark_notified(config, oid)
    except Exception as e:
        logger.warning("%s：禁运飞书失败 order=%s: %s", site_label, oid, e)


def match_visible_page(driver, config: Optional[Dict[str, Any]] = None) -> Optional[ProhibitedHit]:
    """只扫标题 / og:title / h1，不用整页 HTML，避免页脚和推荐商品误伤。"""
    if not is_enabled(config):
        return None
    chunks: List[str] = []
    try:
        title = str(getattr(driver, "title", "") or "").strip()
        if title:
            chunks.append(title)
    except Exception:
        pass
    try:
        extra = driver.execute_script(
            """
            var out = [];
            var og = document.querySelector('meta[property="og:title"]');
            if (og && og.content) out.push(String(og.content));
            var h = document.querySelector('h1');
            if (h) out.push(String(h.innerText || h.textContent || ''));
            return out;
            """
        )
        if isinstance(extra, list):
            chunks.extend(str(x).strip() for x in extra if str(x).strip())
    except Exception:
        pass
    text = "\n".join(chunks).strip()
    if not text:
        return None
    return match_text(text, config, field="page_title")


def match_text(
    text: str,
    config: Optional[Dict[str, Any]] = None,
    *,
    field: str = "text",
    whitelist_context: str = "",
) -> Optional[ProhibitedHit]:
    raw = str(text or "")
    if not raw.strip():
        return None
    excludes = _excludes(config)
    hay = _scrub(raw, excludes)
    hay_cf = hay.casefold()
    allow_cf = (raw + " " + str(whitelist_context or "")).casefold()
    whitelist = _keyword_whitelist(config)
    for category, keywords in _categories(config).items():
        for kw in keywords:
            needle = kw.casefold()
            if not needle or needle not in hay_cf:
                continue
            companions = whitelist.get(needle) or ()
            if companions and any(c.casefold() in allow_cf for c in companions if c):
                continue
            snippet = raw.replace("\n", " ").strip()
            if len(snippet) > 180:
                snippet = snippet[:180] + "…"
            return ProhibitedHit(category, kw, field, snippet)
    return None


def inspect_order(
    order: Optional[Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
) -> Optional[ProhibitedHit]:
    if not is_enabled(config):
        return None
    for product in (order or {}).get("products") or []:
        if not isinstance(product, dict):
            continue
        combined = " ".join(v for _, v in product_haystack(product))
        for field, text in product_haystack(product):
            hit = match_text(
                text, config, field=field, whitelist_context=combined
            )
            if hit:
                return hit
    return None


def split_orders(
    orders: List[Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], List[Tuple[Dict[str, Any], ProhibitedHit]]]:
    kept: List[Dict[str, Any]] = []
    blocked: List[Tuple[Dict[str, Any], ProhibitedHit]] = []
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        hit = inspect_order(order, config)
        if hit:
            blocked.append((order, hit))
        else:
            kept.append(order)
    return kept, blocked


def _memory_path(config: Optional[Dict[str, Any]]) -> str:
    sec = _section(config)
    path = str(sec.get("notified_file") or "").strip() or "data/prohibited_notified.json"
    root = Path(__file__).resolve().parent.parent.parent
    if not os.path.isabs(path):
        path = str((root / path).resolve())
    return path


def _load_memory(path: str) -> Dict[str, Any]:
    data: Dict[str, Any] = {"order_ids": [], "logged_ids": []}
    if not os.path.exists(path):
        return data
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f) or {}
    except Exception:
        return data
    if isinstance(loaded, dict):
        data.update(loaded)
    return data


def _remembered(config: Optional[Dict[str, Any]], order_id: str, key: str) -> bool:
    oid = str(order_id or "").strip()
    if not oid:
        return False
    path = _memory_path(config)
    ids = _load_memory(path).get(key) or []
    return oid in {str(x) for x in ids}


def _remember(config: Optional[Dict[str, Any]], order_id: str, key: str) -> None:
    oid = str(order_id or "").strip()
    if not oid:
        return
    path = _memory_path(config)
    with _lock:
        data = _load_memory(path)
        ids = [str(x) for x in (data.get(key) or []) if str(x).strip()]
        if oid not in ids:
            ids.append(oid)
        data[key] = ids[-500:]
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


def was_notified(config: Optional[Dict[str, Any]], order_id: str) -> bool:
    return _remembered(config, order_id, "order_ids")


def mark_notified(config: Optional[Dict[str, Any]], order_id: str) -> None:
    _remember(config, order_id, "order_ids")


def keyword_editor_state(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """网页编辑器用：合并后的分类关键词 + 白名单。"""
    cats = {name: list(kws) for name, kws in _categories(config).items()}
    wl = {k: list(v) for k, v in _keyword_whitelist(config).items()}
    return {"categories": cats, "whitelist": wl}


def prohibited_items_from_editor(
    categories: Dict[str, Any],
    whitelist: Dict[str, Any],
) -> Dict[str, Any]:
    """把编辑器提交的全量列表拆成 extra / disabled / whitelist，写回 config.yaml。"""
    extra: Dict[str, List[str]] = {}
    disabled: Dict[str, List[str]] = {}
    if not isinstance(categories, dict):
        categories = {}
    names = list(_DEFAULT_CATEGORIES.keys())
    for k in categories:
        if str(k) not in names:
            names.append(str(k))
    for name in names:
        wanted: List[str] = []
        seen = set()
        for x in categories.get(name) or []:
            s = str(x or "").strip()
            if not s or s.casefold() in seen:
                continue
            seen.add(s.casefold())
            wanted.append(s)
        base = list(_DEFAULT_CATEGORIES.get(name) or ())
        base_cf = {str(b).casefold(): str(b) for b in base}
        extra_list = [w for w in wanted if w.casefold() not in base_cf]
        disabled_list = [
            orig for cf, orig in base_cf.items() if cf not in seen
        ]
        if extra_list:
            extra[name] = extra_list
        if disabled_list:
            disabled[name] = disabled_list
    wl_out: Dict[str, List[str]] = {}
    if isinstance(whitelist, dict):
        for raw_kw, raw_vals in whitelist.items():
            kw = str(raw_kw or "").strip()
            if not kw:
                continue
            vals = raw_vals
            if isinstance(vals, str):
                vals = [vals]
            cleaned: List[str] = []
            seen_w = set()
            for item in vals or []:
                s = str(item or "").strip()
                if not s or s.casefold() in seen_w:
                    continue
                seen_w.add(s.casefold())
                cleaned.append(s)
            wl_out[kw] = cleaned
    return {
        "extra_keywords": extra,
        "disabled_keywords": disabled,
        "keyword_whitelist": wl_out,
    }
