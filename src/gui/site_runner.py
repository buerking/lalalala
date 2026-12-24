# -*- coding: utf-8 -*-
"""单站点：浏览器、调度、订单处理、锁；可与 GUI 控件绑定。"""

from __future__ import annotations

import copy
import logging
import os
import random
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.browser.browser_manager import BrowserManager
from src.config.site_merge import merge_site_config
from src.order.order_fetcher import OrderFetcher
from src.order.order_processor import OrderProcessor
from src.scheduler.task_scheduler import (
    TaskScheduler,
    format_interval_label,
    resolve_interval_seconds,
)
from src.utils.retry import is_network_outage_error
from src.utils.site_logging import attach_site_file_logger, detach_site_handlers


def _subprocess_run_text_kw() -> Dict[str, Any]:
    """Windows 下 PowerShell 输出可能含非 UTF-8 字节，避免 decode 崩掉 reader 线程。"""
    return {"text": True, "encoding": "utf-8", "errors": "replace"}


class SiteRunner:
    def __init__(
        self,
        root,
        global_config: Dict[str, Any],
        site_definition: Optional[Dict[str, Any]] = None,
        *,
        legacy_single: bool = False,
    ):
        """
        Args:
            root: Tk root（用于 after 回调）
            global_config: 完整配置
            site_definition: 站点覆盖 dict；legacy_single=True 时忽略
            legacy_single: True 时使用 global_config 原样（不合并、不写 _site）
        """
        self.root = root
        self.global_config = global_config
        self.legacy_single = legacy_single
        if legacy_single:
            self.merged_config = global_config
            self.site_id = "default"
            self.adapter = "surugaya"
            self.display_name = "骏河屋"
            self.manual_login_url = "https://www.suruga-ya.jp/"
        else:
            self.merged_config = merge_site_config(global_config, site_definition or {})
            meta = self.merged_config.get("_site") or {}
            self.site_id = meta.get("id") or "site"
            self.adapter = meta.get("adapter") or "surugaya"
            self.display_name = meta.get("display_name") or self.site_id
            self.manual_login_url = (meta.get("manual_login_url") or "").strip()

        self.browser_manager: Optional[BrowserManager] = None
        self.scheduler: Optional[TaskScheduler] = None
        self.is_running: bool = False
        # 自动批处理 / 手动 PayPay 队列 互斥：
        # - 自动进行中：手动立即拒绝
        # - 手动进行中：到点的自动任务阻塞等待，结束后再跑本轮
        # - 上一轮自动仍在跑：下一轮自动跳过（避免堆积）
        self._processing_lock = threading.Lock()
        self._busy_state_lock = threading.Lock()
        self._busy_owner: Optional[str] = None  # "auto" | "manual" | None
        self._browser_lock = threading.Lock()
        # self._paused = False 取消掉暂停，保持继续调度执行
        self.ui_log: Optional[Callable[[str], None]] = None

    def _get_busy_owner(self) -> Optional[str]:
        with self._busy_state_lock:
            return self._busy_owner

    def _set_busy_owner(self, owner: Optional[str]) -> None:
        with self._busy_state_lock:
            self._busy_owner = owner

    def _begin_auto_batch(self) -> bool:
        """
        申请自动批处理锁。
        Returns:
            True 已持锁；False 应跳过本轮（上一轮自动尚未结束）。
        """
        if self._processing_lock.acquire(blocking=False):
            self._set_busy_owner("auto")
            return True

        owner = self._get_busy_owner()
        if owner == "auto":
            # 明确是上一轮自动未结束：跳过，避免定时任务堆积
            self._logger().warning("上一轮自动订单处理尚未结束，跳过本轮定时任务")
            return False

        # manual 占用，或 owner 与锁短暂不同步：阻塞等待，结束后再跑本轮
        if owner == "manual":
            self._logger().info(
                "手动 PayPay 队列处理中，自动定时任务等待其结束后再执行…"
            )
        else:
            self._logger().info("处理锁暂忙，自动定时任务等待…")
        self._processing_lock.acquire(blocking=True)
        self._set_busy_owner("auto")
        self._logger().info("已获得处理锁，开始执行本轮自动任务")
        return True

    def _begin_manual_batch(self, action: str = "手动处理 PayPay 队列") -> bool:
        """
        申请手动操作锁（非阻塞）。
        Returns:
            True 已持锁；False 当前自动/其他手动占用，应拒绝。
        """
        if self._processing_lock.acquire(blocking=False):
            self._set_busy_owner("manual")
            return True
        owner = self._get_busy_owner() or "订单处理"
        label = {
            "auto": "自动订单批处理",
            "manual": "另一轮手动操作",
        }.get(owner, owner)
        self._logger().warning(
            "当前正在%s，无法开始%s（请等待结束后再点）",
            label,
            action,
        )
        return False

    def _end_batch(self) -> None:
        self._set_busy_owner(None)
        try:
            self._processing_lock.release()
        except Exception:
            pass

    def _keep_browser_open_on_stop(self) -> bool:
        browser_cfg = self.merged_config.get("browser") or {}
        return bool(browser_cfg.get("keep_browser_open_on_stop", True))

    @staticmethod
    def _parse_float_range(v: Any, default_min: float, default_max: float) -> Tuple[float, float]:
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            try:
                a = float(v[0])
                b = float(v[1])
                return (min(a, b), max(a, b))
            except Exception:
                pass
        return (default_min, default_max)

    def _sleep_order_cooldown_if_needed(self) -> None:
        pay_cfg = self.merged_config.get("payment") or {}
        mn, mx = self._parse_float_range(
            pay_cfg.get("order_end_cooldown_seconds_range"),
            1.5,
            4.0,
        )
        if mx <= 0:
            return
        sec = random.uniform(max(0.0, mn), max(0.0, mx))
        self._logger().info("本单结束后随机冷却 %.2f 秒", sec)
        time.sleep(sec)

    @staticmethod
    def _normalize_profile_path(path: str) -> str:
        """规范化 profile 目录，便于跨斜杠/大小写精确比较。"""
        if not path:
            return ""
        p = path.strip().strip('"').strip("'")
        if not p:
            return ""
        return os.path.normcase(os.path.normpath(p)).rstrip("\\/")

    @classmethod
    def _extract_user_data_dirs_from_cmdline(cls, cmd: str) -> List[str]:
        """
        从进程命令行提取 --user-data-dir 的值。
        支持: --user-data-dir=PATH / --user-data-dir="PATH" / --user-data-dir PATH
        """
        if not cmd or "--user-data-dir" not in cmd.lower():
            return []
        import re

        out: List[str] = []
        patterns = (
            r'--user-data-dir=(?:"([^"]+)"|\'([^\']+)\'|([^\s"\']+))',
            r'--user-data-dir\s+(?:"([^"]+)"|\'([^\']+)\'|([^\s"\']+))',
        )
        for pat in patterns:
            for m in re.finditer(pat, cmd, flags=re.IGNORECASE):
                val = next((g for g in m.groups() if g), "")
                if val:
                    out.append(val)
        return out

    def _cmdline_references_profile(self, cmd: str, abs_profile_dir: str) -> bool:
        """
        判断进程命令行是否指向「同一」user-data-dir。

        必须用路径相等比较，不能用子串包含：
        chrome_user_data 会误匹配 chrome_user_data_rakuten /
        chrome_user_data_rakuten 会误匹配 chrome_user_data_rakuten_books。
        """
        if not cmd or not abs_profile_dir:
            return False
        target = self._normalize_profile_path(abs_profile_dir)
        if not target:
            return False
        extracted = self._extract_user_data_dirs_from_cmdline(cmd)
        if extracted:
            for raw in extracted:
                if self._normalize_profile_path(raw) == target:
                    return True
            return False
        # 回退：仅当无法解析 flag 时，要求「完整路径边界」匹配，避免前缀误伤
        c = cmd.lower().replace("/", "\\")
        needle = target.lower()
        idx = 0
        while True:
            pos = c.find(needle, idx)
            if pos < 0:
                return False
            end = pos + len(needle)
            # 后继若是路径续写字符（如 _rakuten），则不算同一目录
            if end < len(c):
                nxt = c[end]
                if nxt not in ('\\', '/', '"', "'", " ", "\t"):
                    idx = end
                    continue
            return True

    def _detect_same_profile_processes(self, user_data_dir: str) -> List[str]:
        """
        在 Windows 上检查是否已有进程命令行包含同一 --user-data-dir。
        返回命中的进程简要列表。
        """
        # 仅采集 chrome/chromedriver/msedge，避免扫描全部进程过慢
        ps_cmd = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -match 'chrome|chromedriver|msedge|msedgedriver' } | "
            "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                timeout=8,
                **_subprocess_run_text_kw(),
            )
            raw = (proc.stdout or "").strip()
            if not raw:
                return []
            import json

            data = json.loads(raw)
            items = data if isinstance(data, list) else [data]
            hits: List[str] = []
            for it in items:
                cmd = str((it or {}).get("CommandLine") or "")
                if not cmd:
                    continue
                if "--user-data-dir" not in cmd.lower():
                    continue
                if not self._cmdline_references_profile(cmd, user_data_dir):
                    continue
                hits.append(
                    f'PID={it.get("ProcessId")} Name={it.get("Name")}'
                )
            return hits
        except Exception:
            return []

    def _find_pids_using_profile_dir(self, user_data_dir: str) -> List[Tuple[int, str]]:
        """
        查找命令行中包含给定 user-data-dir 的 chrome.exe / chromedriver.exe 进程。
        用于在无头/多实例场景下精准结束「本项目」残留进程。
        """
        if not user_data_dir:
            return []
        ps_cmd = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -match '^(?i)(chrome|chromedriver|msedge|msedgedriver)\\.exe$' } | "
            "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                timeout=12,
                **_subprocess_run_text_kw(),
            )
            raw = (proc.stdout or "").strip()
            if not raw:
                return []
            import json

            data = json.loads(raw)
            items = data if isinstance(data, list) else [data]
            out: List[Tuple[int, str]] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                cmd = str(it.get("CommandLine") or "")
                if not self._cmdline_references_profile(cmd, user_data_dir):
                    continue
                try:
                    pid = int(it.get("ProcessId") or 0)
                except Exception:
                    continue
                if pid <= 0:
                    continue
                name = str(it.get("Name") or "")
                out.append((pid, name))
            return out
        except Exception:
            return []

    def _kill_orphan_profile_processes(self, user_data_dir: str) -> List[int]:
        """结束仍占用本 profile 的 chrome/chromedriver 进程（WebDriver 已退出后的残留）。"""
        killed: List[int] = []
        for pid, _name in self._find_pids_using_profile_dir(user_data_dir):
            try:
                r = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    timeout=15,
                    **_subprocess_run_text_kw(),
                )
                if r.returncode == 0:
                    killed.append(pid)
            except Exception:
                continue
        return killed

    def close_project_browser(self, *, kill_orphans: bool = True) -> Tuple[bool, str]:
        """
        关闭本站点通过 Selenium 打开的 Chrome（driver.quit），并可选择结束同 user-data-dir 的残留进程。
        不影响其他自动化任务使用的 Chrome（除非误配同一 user_data_dir）。
        """
        log = self._logger()
        user_dir_obj = BrowserManager.get_user_data_dir_path(self.merged_config)
        user_dir_str = str(user_dir_obj) if user_dir_obj else ""

        if self.browser_manager and self.browser_manager.is_running():
            try:
                self.browser_manager.stop()
                log.info("已关闭本站点 WebDriver 浏览器会话")
            except Exception as e:
                log.error("WebDriver 关闭浏览器失败: %s", e)
                return False, str(e)

        if kill_orphans and user_dir_str:
            killed = self._kill_orphan_profile_processes(user_dir_str)
            if killed:
                log.info(
                    "已结束占用本站点 profile 的残留进程 PID: %s（user_data_dir=%s）",
                    killed,
                    user_dir_str,
                )
            else:
                log.debug("未发现需清理的同 profile 残留 chrome/chromedriver 进程")

        return True, ""

    def preflight_check(self) -> Tuple[bool, List[str]]:
        """
        启动前检查：user_data_dir 配置、锁文件、同 profile 进程占用。
        返回 (ok, messages)。ok=False 时建议阻止启动。
        """
        if self.browser_manager and self.browser_manager.is_running():
            return True, []
        messages: List[str] = []
        user_dir_obj = BrowserManager.get_user_data_dir_path(self.merged_config)
        if not user_dir_obj:
            messages.append("未配置 browser.user_data_dir，无法做 profile 占用自检")
            return False, messages

        try:
            user_dir_obj.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            return False, [f"user_data_dir 目录不可用: {user_dir_obj} ({e})"]

        lock_info = BrowserManager.detect_profile_lock_markers(user_dir_obj)
        if lock_info.get("occupied"):
            messages.append(
                "检测到 profile 锁文件，占用风险较高: %s"
                % ", ".join(lock_info.get("markers") or [])
            )

        same_profile_pids = self._detect_same_profile_processes(str(user_dir_obj))
        if same_profile_pids:
            messages.append(
                "检测到已有进程使用同一 user_data_dir: %s"
                % "; ".join(same_profile_pids)
            )

        return len(messages) == 0, messages

    def set_ui_log(self, fn: Optional[Callable[[str], None]]) -> None:
        self.ui_log = fn

    # def pause(self) -> None: 取消掉暂停调度任务
    #     self._paused = True
    #
    # def resume(self) -> None:
    #     self._paused = False
    #
    # def is_paused(self) -> bool:
    #     return self._paused

    def _emit_ui(self, msg: str) -> None:
        if not self.ui_log:
            return
        try:
            self.root.after(0, lambda m=msg: self.ui_log(m))
        except Exception:
            pass

    def _logger(self) -> logging.Logger:
        if self.legacy_single:
            return logging.getLogger("OrderProcessor")
        return logging.getLogger(f"site.{self.site_id}")

    def _ensure_site_logger(self) -> None:
        if not self.legacy_single:
            attach_site_file_logger(self.site_id, self.merged_config)

    def _config_headless(self) -> bool:
        return bool((self.merged_config.get("browser") or {}).get("headless", False))

    def _ensure_browser_mode(
        self, *, force_headed: bool = False, reason: str = ""
    ) -> None:
        """
        确保浏览器以期望模式运行。
        - force_headed=True：强制有头（忽略配置 headless），用于骏河屋 PayPay 扫码 / 手动登录
        - force_headed=False：全自动，跟随 sites/browser.headless 配置
        若当前实例模式不符，会关闭并按同 user_data_dir 重建。
        """
        want_headless = False if force_headed else self._config_headless()
        with self._browser_lock:
            if self.browser_manager and self.browser_manager.is_running():
                if self.browser_manager.is_headless() == want_headless:
                    return
                why = reason or (
                    "PayPay 扫码强制有头" if force_headed else "恢复全自动配置"
                )
                self._logger().info(
                    "切换浏览器模式: headless %s → %s（%s）",
                    self.browser_manager.is_headless(),
                    want_headless,
                    why,
                )
                try:
                    self.browser_manager.stop()
                except Exception as e:
                    self._logger().warning("关闭旧浏览器实例失败: %s", e)
                self.browser_manager = None

            self._ensure_site_logger()
            cfg = copy.deepcopy(self.merged_config)
            cfg.setdefault("browser", {})["headless"] = want_headless
            self.browser_manager = BrowserManager(cfg)
            self.browser_manager.start()
            why = reason or ("强制有头" if force_headed else "按配置")
            self._logger().info(
                "浏览器已启动: headless=%s（%s）",
                want_headless,
                why,
            )

    def _new_order_processor(self) -> OrderProcessor:
        if not self.browser_manager or not self.browser_manager.is_running():
            raise RuntimeError("浏览器未就绪，无法创建 OrderProcessor")
        return OrderProcessor(self.merged_config, self.browser_manager)

    def start_browser_background(
        self,
        on_ready: Callable[[], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        """在后台线程启动 Chrome，并在同线程启动调度（不依赖 GUI after，避免界面卡顿时永远不拉单）。"""

        def work():
            try:
                self._ensure_site_logger()
                # 启动系统时按配置（全自动模式）；仅骏河屋 PayPay 队列处理时再强制有头
                self._ensure_browser_mode(
                    force_headed=False, reason="全自动启动"
                )
                # 调度器必须在后台线程直接启动；仅把 UI 回调丢回主线程
                self.start_scheduler()
                self.root.after(0, on_ready)
            except Exception as e:
                # 勿写 lambda: on_error(e)：Python 3.11+ 在 except 结束后会清除 e，延迟回调会 NameError
                self.root.after(0, lambda err=e: on_error(err))

        threading.Thread(target=work, daemon=True).start()

    def start_scheduler(self) -> None:
        """假定 browser_manager 已就绪。启动定时调度。"""
        if self.scheduler is not None:
            self._logger().warning("调度器已在运行，忽略重复启动")
            return
        if self._processing_lock.locked():
            owner = self._get_busy_owner() or "auto"
            self._logger().warning(
                "启动调度时上一轮仍占着处理锁（owner=%s），新轮次会跳过直到那一轮结束。"
                "若日志停在「[订单接口] 请求 URL」且长时间无响应，请退出 GUI 重开。",
                owner,
            )

        def run_batch() -> bool:
            if not self._begin_auto_batch():
                return True
            try:
                # 每轮新建 Fetcher/Processor，避免浏览器模式切换后仍引用旧 BrowserManager
                order_fetcher = OrderFetcher(self.merged_config)
                return self._run_order_batch(order_fetcher)
            finally:
                self._end_batch()

        sched_cfg = self.merged_config.get("scheduler", {}) or {}
        interval_seconds = resolve_interval_seconds(sched_cfg)
        delay = int(sched_cfg.get("start_delay_seconds", 5) or 5)
        self.scheduler = TaskScheduler(
            interval_seconds=interval_seconds,
            start_delay_seconds=delay,
            config=self.merged_config,
        )
        self.scheduler.set_task(run_batch)
        self.scheduler.start()
        self.is_running = True
        self._logger().info(
            "已启动定时拉单：每 %s 一轮（启动延迟 %s 秒）；无单时也会按该间隔继续轮询",
            format_interval_label(interval_seconds),
            delay,
        )
        bl = self._rakuten_books_list_cfg()
        if (
            self.adapter == "rakuten"
            and bl.get("enabled", True) is not False
            and str(bl.get("pc_mark") or "").strip()
        ):
            self._logger().info(
                "本站同一轮先拉乐天市场，再拉乐天书店（共用当前浏览器；书店单用书店回调身份）"
            )

    def _rakuten_books_list_cfg(self) -> Dict[str, Any]:
        ri = self.merged_config.get("rakuten_ichiba") or {}
        bl = ri.get("books_list") if isinstance(ri, dict) else None
        return bl if isinstance(bl, dict) else {}

    def _build_books_list_run_config(self, bl: Dict[str, Any]) -> Dict[str, Any]:
        """书店拉单/下单用配置副本：PcMark/店名走书店，卡号与市场同为 8828；不改市场 merged_config，也不走 handoff。"""
        cfg = copy.deepcopy(self.merged_config)
        api = dict(cfg.get("order_api") or {})
        pc_mark = str(bl.get("pc_mark") or "rakuten_books").strip() or "rakuten_books"
        api["pc_mark"] = pc_mark
        gids = bl.get("get_order_list_group_ids")
        if gids:
            api["get_order_list_group_ids"] = list(gids)
        tpl = str(bl.get("purchase_url_template") or "").strip()
        if tpl:
            api["purchase_url_template"] = tpl
        cfg["order_api"] = api
        store = str(bl.get("store_name") or "乐天书店").strip() or "乐天书店"
        card = str(
            bl.get("add_no_credit_card")
            or (cfg.get("payment") or {}).get("add_no_credit_card")
            or "8828"
        ).strip() or "8828"
        rb = dict(cfg.get("rakuten_books") or {})
        rb["store_name"] = store
        rb["add_no_credit_card"] = card
        rb["handoff_from_ichiba"] = False
        rb.pop("pull_pc_mark", None)
        rb.pop("pull_store_name", None)
        rb.pop("pull_credit_card", None)
        if tpl:
            rb["purchase_url_template"] = tpl
        cfg["rakuten_books"] = rb
        pay = dict(cfg.get("payment") or {})
        pay["add_no_credit_card"] = card
        cfg["payment"] = pay
        return cfg

    def _screen_prohibited_orders(
        self, orders: List[Dict[str, Any]], *, phase: str = ""
    ) -> List[Dict[str, Any]]:
        """拉单后、下单前：标题/URL 命中禁售关键词则跳过，飞书只发一次。"""
        from src.order.prohibited_item_guard import (
            is_enabled,
            notify_prohibited_stop,
            split_orders,
        )
        from src.notification.feishu_notifier import FeishuNotifier

        if not orders or not is_enabled(self.merged_config):
            return orders or []
        kept, blocked = split_orders(orders, self.merged_config)
        if not blocked:
            return kept
        tag = ("%s " % phase) if phase else ""
        self._logger().warning(
            "%s禁售商品拦截 %s/%s 单，本轮不自动下单",
            tag,
            len(blocked),
            len(orders),
        )
        notifier = FeishuNotifier(self.merged_config)
        for order, hit in blocked:
            oid = str(order.get("order_id") or order.get("order_no") or "")
            self._logger().warning(
                "%s禁售跳过 order=%s 分类=%s 关键词=%s 字段=%s",
                tag,
                oid,
                hit.category,
                hit.keyword,
                hit.field,
            )
            notify_prohibited_stop(
                notifier,
                order,
                hit,
                self._logger(),
                (tag or "禁售").strip(),
                self.merged_config,
            )
        return kept

    def _apply_yahoo_network_retry_queue(
        self, orders: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """冷却中/已放弃的网络失败单本轮不打开商品页，等下一轮定时任务。"""
        from src.order.yahoo_network_retry_queue import YahooNetworkRetryQueue

        q = YahooNetworkRetryQueue(self.merged_config)
        q.begin_run()
        ids = [str(o.get("order_id") or "").strip() for o in orders]
        removed = q.reconcile_fetched(ids)
        if removed:
            self._logger().info(
                "雅虎闲置：失败队列中 %s 单已不在拉单列表，已清除", removed
            )
        due, cooling, gave_up = q.partition_orders(orders)
        if cooling:
            self._logger().info(
                "雅虎闲置：失败队列冷却中跳过 %s 单，下次不早于 %s",
                len(cooling),
                q.soonest_retry_label() or "-",
            )
        if gave_up:
            self._logger().warning(
                "雅虎闲置：失败队列已放弃 %s 单（待后台订单消失）: %s",
                len(gave_up),
                ", ".join(
                    str(o.get("order_id") or "") for o in gave_up[:8]
                ),
            )
        return due

    def _process_order_list(
        self,
        orders: List[Dict[str, Any]],
        process_fn: Callable[[Dict[str, Any]], Tuple[bool, Dict[str, Any]]],
        summaries: list,
        *,
        phase: str = "",
        skip_rest_on_network_queue: bool = False,
    ) -> int:
        success_count = 0
        total = len(orders or [])
        if phase:
            self._logger().info("%s：开始处理 %s 单", phase, total)
        skip_rest = False
        skip_reason = ""
        for idx, order in enumerate(orders or []):
            if skip_rest:
                rest = list(orders[idx:])
                self._logger().info(
                    "雅虎闲置：本轮网络失败，其余 %s 单不打开商品页，留待下一轮定时任务",
                    len(rest),
                )
                try:
                    from src.order.yahoo_network_retry_queue import (
                        YahooNetworkRetryQueue,
                    )

                    q = YahooNetworkRetryQueue(self.merged_config)
                    for rest_order in rest:
                        q.note_waiting(
                            rest_order, skip_reason or "本轮站点网络失败，下一轮再试"
                        )
                except Exception:
                    pass
                break
            try:
                ok, summary = process_fn(order)
                summaries.append(summary)
                if ok:
                    success_count += 1
                    if order.get("from_dev_test"):
                        from src.utils.dev_test import mark_order_processed

                        mark_order_processed(
                            self.merged_config, order.get("order_id")
                        )
                else:
                    oid = order.get("order_id") or order.get("order_no") or "未知"
                    reason = (summary or {}).get("failure_reason") or "无失败原因"
                    if (summary or {}).get("network_retry_gave_up"):
                        self._logger().error(
                            "订单 %s 网络失败次数用尽，已转人工: %s", oid, reason
                        )
                    elif (summary or {}).get("network_retry_queued"):
                        self._logger().warning(
                            "订单 %s 已入失败队列，下一轮定时任务再试: %s",
                            oid,
                            reason,
                        )
                        if skip_rest_on_network_queue:
                            skip_rest = True
                            skip_reason = str(reason or "")
                    elif (summary or {}).get("request_waiting"):
                        self._logger().info(
                            "订单 %s 等待 rakuma 購入申請通过: %s", oid, reason
                        )
                    else:
                        self._logger().error("订单 %s 未成功: %s", oid, reason)
            except Exception as e:
                self._logger().error("处理订单异常: %s", e, exc_info=True)
                order_no = str(order.get("order_no") or order.get("order_id") or "未知")
                summaries.append(
                    {
                        "order_no": order_no,
                        "success": False,
                        "payment_method": "",
                        "failure_reason": "处理异常: %s" % e,
                        "check_cart_requested": False,
                        "check_cart_response": "未请求",
                        "add_no_requested": False,
                        "add_no_response": "未请求",
                        "update_errors": [],
                    }
                )
                try:
                    from src.notification.feishu_notifier import FeishuNotifier

                    extra = "若刚才已点注文確定/确认购买，请核对是否已出单。"
                    if phase:
                        extra = "%s。%s" % (phase, extra)
                    FeishuNotifier(self.merged_config).notify_order_issue(
                        str(order.get("order_id") or order_no),
                        ["处理订单未捕获异常: %s" % e],
                        user_id=order.get("user_id"),
                        extra=extra,
                    )
                except Exception:
                    pass
            finally:
                self._sleep_order_cooldown_if_needed()
        if phase:
            self._logger().info("%s：完成，成功 %s/%s", phase, success_count, total)
        return success_count

    def _run_rakuten_books_list_phase(self, summaries: list) -> Tuple[int, int]:
        """市场本轮结束后拉书店单，用同一浏览器；站点身份是书店，卡号默认 8828。"""
        if self.adapter != "rakuten":
            return 0, 0
        bl = self._rakuten_books_list_cfg()
        if bl.get("enabled", True) is False:
            return 0, 0
        if not str(bl.get("pc_mark") or "").strip():
            return 0, 0
        if not self.browser_manager or not self.browser_manager.is_running():
            try:
                self._ensure_browser_mode(
                    force_headed=False, reason="书店拉单前确保浏览器"
                )
            except Exception as e:
                self._logger().error("乐天书店阶段浏览器未就绪: %s", e, exc_info=True)
                return 0, 0
        cfg = self._build_books_list_run_config(bl)
        fetcher = OrderFetcher(cfg)
        try:
            orders = fetcher.fetch_orders()
        except Exception as e:
            self._logger().error("乐天书店拉单失败: %s", e, exc_info=True)
            return 0, 0
        if not orders:
            self._logger().info("乐天书店本轮没有符合条件的订单")
            return 0, 0
        self._logger().info("乐天书店拉单获取到 %s 个订单", len(orders))
        orders = self._screen_prohibited_orders(orders, phase="乐天书店")
        if not orders:
            self._logger().info("乐天书店本轮订单均为禁售已跳过")
            return 0, 0
        pull = {
            "pc_mark": str(bl.get("pc_mark") or "rakuten_books").strip(),
            "store_name": str(bl.get("store_name") or "乐天书店").strip(),
            "credit_card": str(
                bl.get("add_no_credit_card")
                or (cfg.get("payment") or {}).get("add_no_credit_card")
                or "8828"
            ).strip()
            or "8828",
        }
        for order in orders:
            order["_pull_site"] = dict(pull)
        from src.order.rakuten_books_processor import RakutenBooksOrderProcessor

        books_proc = RakutenBooksOrderProcessor(cfg, self.browser_manager)
        n_ok = self._process_order_list(
            orders,
            books_proc.process_order,
            summaries,
            phase="乐天书店",
        )
        return n_ok, len(orders)

    def _run_order_batch(self, order_fetcher: OrderFetcher) -> bool:
        summaries = []
        success_count = 0

        # 骏河屋：扫码时段内可先消费 PayPay 队列（强制有头）。乐天等站点完全跳过，避免误切浏览器。
        if self.adapter == "surugaya":
            pay_cfg = self.merged_config.get("payment") or {}
            auto_paypay = bool(pay_cfg.get("paypay_queue_auto_process", True))
            if auto_paypay:
                try:
                    from src.payment.payment_handler import PaymentHandler
                    from src.utils.paypay_queue import (
                        consume_all_paypay_orders,
                        get_paypay_queue_size,
                    )

                    in_window = PaymentHandler(
                        self.browser_manager, self.merged_config
                    )._is_in_paypay_scan_window()
                    queue_size = get_paypay_queue_size(self.merged_config) if in_window else 0
                    if in_window and queue_size > 0:
                        self._ensure_browser_mode(
                            force_headed=True, reason="骏河屋 PayPay 扫码"
                        )
                        order_processor = self._new_order_processor()
                        queued_orders, _ = consume_all_paypay_orders(
                            self.merged_config
                        )
                        self._logger().info(
                            "PayPay 队列：取出 %s 单（有头浏览器）", len(queued_orders)
                        )
                        for qo in queued_orders:
                            try:
                                ok, summary = order_processor.process_order(qo)
                                summaries.append(summary)
                                if ok:
                                    success_count += 1
                            except Exception as e:
                                self._logger().error(
                                    "PayPay 队列订单异常: %s", e, exc_info=True
                                )
                                order_no = str(
                                    qo.get("order_no") or qo.get("order_id") or "未知"
                                )
                                summaries.append(
                                    {
                                        "order_no": order_no,
                                        "success": False,
                                        "payment_method": "",
                                        "failure_reason": "处理异常: %s" % e,
                                        "check_cart_requested": False,
                                        "check_cart_response": "未请求",
                                        "add_no_requested": False,
                                        "add_no_response": "未请求",
                                        "update_errors": [],
                                    }
                                )
                        # 队列处理完后恢复全自动 headless 配置
                        self._ensure_browser_mode(
                            force_headed=False, reason="骏河屋恢复全自动"
                        )
                except Exception as q_err:
                    self._logger().warning("PayPay 队列处理失败（忽略）: %s", q_err)
                    try:
                        self._ensure_browser_mode(
                            force_headed=False, reason="骏河屋 PayPay 异常后恢复"
                        )
                    except Exception:
                        pass

        # 非骏河屋：不要调用 force_headed / 模式切换
        if not self.browser_manager or not self.browser_manager.is_running():
            try:
                self._ensure_browser_mode(
                    force_headed=False, reason="批处理前确保浏览器"
                )
            except Exception as e:
                self._logger().error("浏览器未就绪: %s", e, exc_info=True)
                if summaries:
                    self._flush_success_log(summaries)
                return False

        order_processor = self._new_order_processor()
        from src.utils.dev_test import is_enabled as _dev_test_on

        if _dev_test_on(self.merged_config):
            self._logger().warning(
                "======== 本地测试模式 ======== 使用假单，不请求正式拉单接口；购买前停止"
            )

        bargain = self._yahoo_bargain_service(order_processor)
        if bargain is not None:
            try:
                bargain.monitor_and_purchase()
            except Exception as e:
                self._logger().error("雅虎闲置议价盯价失败: %s", e, exc_info=True)

        rakuma_watched_ids = set()
        if self.adapter == "rakuma":
            rakuma_watched_ids, rakuma_watch_summaries = self._run_rakuma_request_watch(
                order_processor
            )
            for summary in rakuma_watch_summaries:
                summaries.append(summary)
                if (summary or {}).get("success"):
                    success_count += 1

        market_n = 0
        books_ok = 0
        books_n = 0
        market_fetch_ok = True
        network_skip = False
        try:
            orders = order_fetcher.fetch_orders()
        except Exception as e:
            network_skip = is_network_outage_error(e)
            if network_skip:
                self._logger().warning("拉单网络失败（DNS/断网/HTTP 0），本轮跳过: %s", e)
            else:
                self._logger().error("拉单失败: %s", e, exc_info=True)
            market_fetch_ok = False
            orders = []

        if orders:
            self._logger().info("获取到 %s 个订单", len(orders))
            market_phase = "乐天市场" if self.adapter == "rakuten" else ""
            orders = self._screen_prohibited_orders(orders, phase=market_phase)
            if self.adapter == "rakuma" and rakuma_watched_ids:
                before = len(orders)
                orders = [
                    o
                    for o in orders
                    if str(o.get("order_id") or "").strip() not in rakuma_watched_ids
                ]
                skipped = before - len(orders)
                if skipped:
                    self._logger().info(
                        "rakuma：本轮已回看 %s 单申请等待中的订单，拉单结果里跳过重复处理",
                        skipped,
                    )
            if not orders:
                if self.adapter == "rakuma" and rakuma_watched_ids:
                    self._logger().info("rakuma：本轮拉到的订单已在申請回看中处理")
                else:
                    self._logger().info("本轮订单均为禁售已跳过")
            else:
                if self.adapter == "yahoo_fleamarket":
                    orders = self._apply_yahoo_network_retry_queue(orders)
                if orders:
                    success_count += self._process_order_list(
                        orders,
                        order_processor.process_order,
                        summaries,
                        phase=market_phase,
                        skip_rest_on_network_queue=(
                            self.adapter == "yahoo_fleamarket"
                        ),
                    )
                    market_n = len(orders)
        elif market_fetch_ok:
            if summaries:
                self._logger().info("本轮仅处理 PayPay 队列")
            elif self.adapter != "rakuten":
                self._logger().info("没有符合条件的订单")

        if self.adapter == "rakuten":
            books_ok, books_n = self._run_rakuten_books_list_phase(summaries)
            success_count += books_ok
            if not market_fetch_ok and not books_n and not summaries:
                self._run_yahoo_bargain_submit(bargain)
                return True if network_skip else False
            if not market_n and not books_n and not summaries:
                self._logger().info("没有符合条件的订单")
                self._run_yahoo_bargain_submit(bargain)
                return True
            self._flush_success_log(summaries)
            self._logger().info(
                "任务完成，市场成功 %s/%s，书店成功 %s/%s",
                success_count - books_ok,
                market_n,
                books_ok,
                books_n,
            )
            self._run_yahoo_bargain_submit(bargain)
            return market_fetch_ok

        if not market_fetch_ok:
            if summaries:
                self._flush_success_log(summaries)
            self._run_yahoo_bargain_submit(bargain)
            return True if network_skip else False
        if not market_n:
            if summaries:
                self._flush_success_log(summaries)
            self._run_yahoo_bargain_submit(bargain)
            return True

        self._flush_success_log(summaries)
        self._logger().info("任务完成，成功 %s/%s", success_count, market_n)
        self._run_yahoo_bargain_submit(bargain)
        return True

    def _run_rakuma_request_watch(self, order_processor: OrderProcessor):
        watched = set()
        summaries = []
        try:
            from src.order.rakuma_processor import RakumaOrderProcessor
            from src.order.rakuma_request_store import RakumaRequestStore

            store = RakumaRequestStore(self.merged_config)
            waiting = store.list_waiting()
            if not waiting:
                return watched, summaries
            rp = RakumaOrderProcessor(self.merged_config, self.browser_manager)
            self._logger().info("rakuma：开始回看購入申請队列 %s 单", len(waiting))
            for rec in waiting:
                oid = str(rec.get("order_id") or "").strip()
                if oid:
                    watched.add(oid)
            summaries = rp.watch_waiting_orders()
            ok_n = sum(1 for s in summaries if (s or {}).get("success"))
            wait_n = sum(1 for s in summaries if (s or {}).get("request_waiting"))
            self._logger().info(
                "rakuma：申請回看结束 成功=%s 仍等待=%s 其他=%s",
                ok_n,
                wait_n,
                max(0, len(summaries) - ok_n - wait_n),
            )
        except Exception as e:
            self._logger().error("rakuma：購入申請回看失败: %s", e, exc_info=True)
        return watched, summaries

    def run_rakuma_prepay_test(
        self,
        product_url: str,
        on_done: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        """GUI：用输入的商品链接走到確定する前。不拉正式单，不点付款，不打正式回调。"""
        if self.adapter != "rakuma" and self.site_id != "rakuma":
            if on_done:
                self.root.after(0, lambda: on_done(False, "只有 rakuma 站点支持付款前测试"))
            return

        def finish(ok: bool, msg: str) -> None:
            if on_done:
                self.root.after(0, lambda: on_done(ok, msg))

        def run() -> None:
            if not self._begin_manual_batch("rakuma 付款前测试"):
                finish(False, "当前正在处理订单，请等这一轮结束后再测")
                return
            try:
                self._ensure_browser_mode(force_headed=True, reason="rakuma 付款前测试需可见窗口")
                cfg = copy.deepcopy(self.merged_config)
                cfg["_rakuma_dry_run"] = True
                cfg["_log_namespace"] = self.site_id
                dev = dict(cfg.get("dev_test") or {})
                dev["enabled"] = True
                dev["stop_before_purchase"] = True
                dev["skip_callbacks"] = True
                dev["skip_feishu"] = True
                cfg["dev_test"] = dev
                order = {
                    "order_id": "GUI-TEST",
                    "order_no": "GUI-TEST",
                    "user_id": "gui-test",
                    "mark": "gui-test",
                    "secret": "gui-test",
                    "products": [
                        {
                            "url": product_url,
                            "goods_id": "1",
                            "goods_no": "",
                            "quantity": 1,
                            "price": 0,
                            "name": "gui-test",
                        }
                    ],
                }
                from src.order.rakuma_processor import RakumaOrderProcessor

                processor = RakumaOrderProcessor(cfg, self.browser_manager)
                self._logger().info("rakuma：付款前测试开始 url=%s", product_url)
                ok, summary = processor.process_order(order)
                msg = str(
                    (summary or {}).get("failure_reason")
                    or ("已停在確定する前" if ok else "付款前测试失败")
                )
                self._logger().info("rakuma：付款前测试结束 ok=%s %s", ok, msg)
                self._emit_ui("付款前测试：%s" % msg)
                finish(bool(ok), msg)
            except Exception as e:
                self._logger().error("rakuma：付款前测试异常: %s", e, exc_info=True)
                finish(False, "付款前测试异常: %s" % e)
            finally:
                self._end_batch()
                if self.is_running:
                    try:
                        self._ensure_browser_mode(
                            force_headed=False, reason="rakuma 付款前测试后恢复全自动"
                        )
                    except Exception as e:
                        self._logger().warning("rakuma：测试后恢复浏览器模式失败: %s", e)

        threading.Thread(target=run, daemon=True).start()

    def _yahoo_bargain_service(self, order_processor: OrderProcessor):
        if self.adapter != "yahoo_fleamarket":
            return None
        from src.order.yahoo_bargain_service import YahooBargainService
        from src.order.yahoo_fleamarket_processor import YahooFleaMarketOrderProcessor

        yp = YahooFleaMarketOrderProcessor(self.merged_config, self.browser_manager)
        return YahooBargainService(
            self.merged_config,
            yp,
            order_processor.process_order,
            cooldown=self._sleep_order_cooldown_if_needed,
        )

    def _run_yahoo_bargain_submit(self, bargain) -> None:
        if bargain is None:
            return
        try:
            bargain.fetch_and_submit_new()
        except Exception as e:
            self._logger().error("雅虎闲置议价拉单/提交失败: %s", e, exc_info=True)

    def _flush_success_log(self, summaries: list) -> None:
        if not summaries:
            return
        try:
            from src.utils.is_success_logger import write_is_success_log

            write_is_success_log(self.merged_config, summaries)
        except Exception as log_err:
            self._logger().warning("写入 is_success.log 失败: %s", log_err)

    def stop(self) -> None:
        self.is_running = False
        # self._paused = False
        if self.scheduler:
            self.scheduler.stop()
            self.scheduler = None
        if self._processing_lock.locked():
            owner = self._get_busy_owner() or "auto"
            self._logger().warning(
                "停止调度时上一轮仍在执行（owner=%s）。点停止不会中断卡住的拉单/下单线程；"
                "若立刻再启动，会一直提示「上一轮自动订单处理尚未结束」。"
                "请完全退出本程序后再开，或等该轮超时返回。",
                owner,
            )
        if self.browser_manager:
            if self._keep_browser_open_on_stop():
                self._logger().info("按配置保留浏览器会话：停止系统时不关闭浏览器")
            else:
                try:
                    self.browser_manager.stop()
                except Exception:
                    pass
                self.browser_manager = None
        if not self.legacy_single:
            detach_site_handlers(self.site_id)

    def manual_login(self) -> None:
        if not self.manual_login_url:
            self._logger().warning("未配置 manual_login_url")
            return
        try:
            # 登录必须可见窗口
            if self.is_running and self.browser_manager is not None and (
                not self.browser_manager.is_running()
            ):
                raise RuntimeError(
                    "调度运行中但浏览器会话不可用；请先停止系统，关闭本站 Chrome 后重新启动"
                )
            self._ensure_browser_mode(
                force_headed=True, reason="手动登录需可见窗口"
            )
            self.browser_manager.get_driver().get(self.manual_login_url)
        except Exception as e:
            self._logger().error("打开登录页失败: %s", e)
            raise
        self._logger().info("已打开登录页: %s", self.manual_login_url)

    def process_paypay_manual(self) -> None:
        """
        仅骏河屋：手动消费 PayPay 队列（强制有头浏览器，便于人工扫码）。
        可与调度并行存在：若自动批处理正在跑，本方法立即拒绝；
        若本方法正在跑，到点的自动任务会等待本批结束后再执行。
        """
        if self.adapter != "surugaya":
            return

        def run():
            if not self._begin_manual_batch():
                return
            need_stop_browser = False
            try:
                was_running = bool(
                    self.browser_manager and self.browser_manager.is_running()
                )
                # 半自动扫码：强制有头
                self._ensure_browser_mode(
                    force_headed=True, reason="骏河屋 PayPay 手动扫码"
                )
                if not was_running:
                    need_stop_browser = True
                from src.utils.paypay_queue import consume_all_paypay_orders
                from src.utils.is_success_logger import write_is_success_log

                order_processor = self._new_order_processor()
                queued_orders, _ = consume_all_paypay_orders(self.merged_config)
                if not queued_orders:
                    self._logger().info("PayPay 队列为空")
                    return
                self._logger().info(
                    "手动 PayPay 队列：%s 单（有头浏览器）", len(queued_orders)
                )
                summaries = []
                for qo in queued_orders:
                    try:
                        ok, summary = order_processor.process_order(qo)
                        summaries.append(summary)
                    except Exception as e:
                        self._logger().error("队列订单异常: %s", e, exc_info=True)
                summaries and write_is_success_log(self.merged_config, summaries)
            finally:
                self._end_batch()
                # 若调度仍在跑，恢复全自动配置的 headless；否则按 keep_browser 决定是否关
                if self.is_running:
                    try:
                        self._ensure_browser_mode(
                            force_headed=False, reason="骏河屋手动扫码后恢复全自动"
                        )
                    except Exception as e:
                        self._logger().warning("手动队列结束后恢复浏览器模式失败: %s", e)
                elif need_stop_browser and self.browser_manager and (
                    not self._keep_browser_open_on_stop()
                ):
                    try:
                        self.browser_manager.stop()
                    except Exception:
                        pass
                    self.browser_manager = None

        threading.Thread(target=run, daemon=True).start()
