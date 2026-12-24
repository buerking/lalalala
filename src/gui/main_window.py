"""
主窗口 GUI：支持单站点（兼容旧版）与多站点 Notebook（每站点独立 Runner、日志、调度）。
"""

import logging
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk, scrolledtext
from typing import Any, Callable, Dict, List, Optional, Union

from src.config.config_loader import ConfigLoader
from src.config.site_merge import is_multi_site_mode, list_site_entries
from src.gui.settings_window import SettingsWindow
from src.gui.site_runner import SiteRunner


def _exc_info_for_log(exc: Optional[BaseException]) -> Union[bool, tuple]:
    """
    在 root.after 主线程回调里记录「后台线程捕获的异常」时，不能使用 exc_info=True：
    此时主线程无活动异常，会误记成 NoneType: None。
    应传入 (type, value, traceback) 元组。
    """
    if exc is None:
        return False
    return (type(exc), exc, exc.__traceback__)


class MainWindow:
    """主窗口类"""

    def __init__(self, root: tk.Tk, config: Dict[str, Any], logger: logging.Logger):
        self.root = root
        self.config = config
        self.logger = logger
        self.multi_mode = is_multi_site_mode(config)

        self.runners: List[SiteRunner] = []
        self._site_tabs: List[Dict[str, Any]] = []

        # 兼容旧布局：单面板时的控件引用
        self.status_label: Optional[ttk.Label] = None
        self.start_button: Optional[ttk.Button] = None
        self.stop_button: Optional[ttk.Button] = None
        self.process_paypay_button: Optional[ttk.Button] = None
        self.next_time_label: Optional[ttk.Label] = None
        self.last_time_label: Optional[ttk.Label] = None
        self.log_text: Optional[scrolledtext.ScrolledText] = None
        self.progress_text: Optional[scrolledtext.ScrolledText] = None
        self._dev_test_var: Optional[tk.BooleanVar] = None

        if self.multi_mode:
            entries = list_site_entries(config)
            self.runners = [SiteRunner(root, config, e, legacy_single=False) for e in entries]
        else:
            self.runners = [SiteRunner(root, config, legacy_single=True)]

        self._create_widgets()

        self.root.protocol("WM_DELETE_WINDOW", self._on_closing)

        gui_config = config.get("gui", {})
        self.root.title(gui_config.get("window_title", "订单自动化处理系统"))
        window_width = gui_config.get("window_width", 1200)
        window_height = gui_config.get("window_height", 800)
        self.root.geometry(f"{window_width}x{window_height}")

        if gui_config.get("show_logs", True):
            self._setup_gui_log_handlers()

        self._start_monitor_web()
        self._update_status()

    def _create_widgets(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        if self.multi_mode:
            self._create_multi_site_layout()
        else:
            self._create_legacy_layout()

    def _create_legacy_layout(self) -> None:
        main_frame = ttk.Frame(self.root, padding="10")
        main_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        main_frame.columnconfigure(1, weight=1)
        main_frame.rowconfigure(1, weight=1)

        control_frame = ttk.LabelFrame(main_frame, text="控制面板", padding="10")
        control_frame.grid(row=0, column=0, rowspan=2, sticky=(tk.W, tk.E, tk.N, tk.S), padx=(0, 10))

        status_frame = ttk.Frame(control_frame)
        status_frame.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(status_frame, text="系统状态:").pack(anchor=tk.W)
        self.status_label = ttk.Label(status_frame, text="未启动", foreground="red")
        self.status_label.pack(anchor=tk.W)

        info_frame = ttk.LabelFrame(control_frame, text="任务信息", padding="5")
        info_frame.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(info_frame, text="下次执行时间:").pack(anchor=tk.W)
        self.next_time_label = ttk.Label(info_frame, text="--")
        self.next_time_label.pack(anchor=tk.W)
        ttk.Label(info_frame, text="上次成功时间:").pack(anchor=tk.W, pady=(5, 0))
        self.last_time_label = ttk.Label(info_frame, text="--")
        self.last_time_label.pack(anchor=tk.W)

        button_frame = ttk.Frame(control_frame)
        button_frame.pack(fill=tk.X, pady=(10, 0))
        self.start_button = ttk.Button(
            button_frame, text="启动系统", command=self._legacy_start, width=20
        )
        self.start_button.pack(fill=tk.X, pady=(0, 5))
        self.stop_button = ttk.Button(
            button_frame,
            text="停止系统",
            command=self._legacy_stop,
            width=20,
            state=tk.DISABLED,
        )
        self.stop_button.pack(fill=tk.X)
        ttk.Button(button_frame, text="手动登录（打开站点）", command=self._legacy_manual_login, width=20).pack(
            fill=tk.X, pady=(10, 0)
        )
        ttk.Button(
            button_frame,
            text="关闭本项目浏览器",
            command=self._legacy_close_project_browser,
            width=20,
        ).pack(fill=tk.X, pady=(10, 0))
        ttk.Button(button_frame, text="配置", command=self._open_settings, width=20).pack(
            fill=tk.X, pady=(10, 0)
        )
        ttk.Button(
            button_frame, text="打开网页后台", command=self._open_monitor_web, width=20
        ).pack(fill=tk.X, pady=(10, 0))
        ttk.Button(
            button_frame, text="打开流程编辑", command=self._open_playbook_admin, width=20
        ).pack(fill=tk.X, pady=(4, 0))
        ttk.Button(
            button_frame, text="复制网页链接", command=self._copy_monitor_url, width=20
        ).pack(fill=tk.X, pady=(4, 0))
        self.process_paypay_button = ttk.Button(
            button_frame,
            text="处理PayPay队列（手动）",
            command=self._legacy_paypay_manual,
            width=20,
            state=tk.NORMAL,
        )
        self.process_paypay_button.pack(fill=tk.X, pady=(10, 0))
        self._add_dev_test_toggle(button_frame)

        log_frame = ttk.LabelFrame(main_frame, text="日志", padding="10")
        log_frame.grid(row=0, column=1, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 10))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = scrolledtext.ScrolledText(
            log_frame, wrap=tk.WORD, width=80, height=30, state=tk.DISABLED
        )
        self.log_text.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        progress_frame = ttk.LabelFrame(main_frame, text="任务进度", padding="10")
        progress_frame.grid(row=1, column=1, sticky=(tk.W, tk.E, tk.N, tk.S))
        progress_frame.columnconfigure(0, weight=1)
        self.progress_text = scrolledtext.ScrolledText(
            progress_frame, wrap=tk.WORD, width=80, height=10, state=tk.DISABLED
        )
        self.progress_text.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        r0 = self.runners[0]

        def append_progress(msg: str) -> None:
            if not self.progress_text:
                return
            self.progress_text.config(state=tk.NORMAL)
            self.progress_text.insert(tk.END, msg + "\n")
            self.progress_text.see(tk.END)
            self.progress_text.config(state=tk.DISABLED)

        r0.set_ui_log(append_progress)

    def _create_multi_site_layout(self) -> None:
        outer = ttk.Frame(self.root, padding="8")
        outer.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        top = ttk.Frame(outer)
        top.grid(row=0, column=0, sticky=(tk.W, tk.E), pady=(0, 8))
        ttk.Button(top, text="全局：打开配置", command=self._open_settings).pack(side=tk.LEFT)
        ttk.Button(top, text="打开网页后台", command=self._open_monitor_web).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(top, text="打开流程编辑", command=self._open_playbook_admin).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(top, text="复制网页链接", command=self._copy_monitor_url).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        self._add_dev_test_toggle(top, inline=True)

        nb = ttk.Notebook(outer)
        nb.grid(row=1, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        for runner in self.runners:
            tab = ttk.Frame(nb, padding=6)
            nb.add(tab, text=runner.display_name)
            tab.columnconfigure(0, weight=1)
            tab.columnconfigure(1, weight=2)
            tab.rowconfigure(2, weight=1)

            left = ttk.LabelFrame(tab, text="控制", padding=8)
            left.grid(row=0, column=0, rowspan=1, sticky=(tk.W, tk.N), padx=(0, 8))

            st = ttk.Label(left, text="未启动", foreground="red")
            st.pack(anchor=tk.W)
            nt = ttk.Label(left, text="下次: --")
            nt.pack(anchor=tk.W)
            lt = ttk.Label(left, text="上次: --")
            lt.pack(anchor=tk.W)

            bf = ttk.Frame(left)
            bf.pack(fill=tk.X, pady=(8, 0))
            sb = ttk.Button(bf, text="启动", width=18)
            xb = ttk.Button(bf, text="停止", width=18, state=tk.DISABLED)
            sb.pack(fill=tk.X, pady=2)
            xb.pack(fill=tk.X, pady=2)
            lb = ttk.Button(bf, text="手动登录", width=18)
            lb.pack(fill=tk.X, pady=2)
            cb = ttk.Button(bf, text="关闭本站浏览器", width=18)
            cb.pack(fill=tk.X, pady=2)

            pay_btn: Optional[ttk.Button] = None
            if runner.adapter == "surugaya":
                pay_btn = ttk.Button(
                    bf, text="处理 PayPay 队列（手动）", width=18, state=tk.NORMAL
                )
                pay_btn.pack(fill=tk.X, pady=(8, 0))
            test_btn: Optional[ttk.Button] = None
            if runner.adapter == "rakuma" or runner.site_id == "rakuma":
                test_btn = ttk.Button(bf, text="付款前测试", width=18)
                test_btn.pack(fill=tk.X, pady=(8, 0))

            log_fr = ttk.LabelFrame(tab, text="日志", padding=6)
            log_fr.grid(row=0, column=1, rowspan=3, sticky=(tk.W, tk.E, tk.N, tk.S))
            log_fr.columnconfigure(0, weight=1)
            log_fr.rowconfigure(0, weight=1)
            log_tx = scrolledtext.ScrolledText(
                log_fr, wrap=tk.WORD, width=56, height=22, state=tk.DISABLED
            )
            log_tx.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

            prog_fr = ttk.LabelFrame(tab, text="任务进度", padding=6)
            prog_fr.grid(row=2, column=0, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(8, 0))
            prog_fr.columnconfigure(0, weight=1)
            prog_fr.rowconfigure(0, weight=1)
            prog_tx = scrolledtext.ScrolledText(
                prog_fr, wrap=tk.WORD, width=56, height=10, state=tk.DISABLED
            )
            prog_tx.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

            def make_append_text(widget: scrolledtext.ScrolledText) -> Callable[[str], None]:
                def fn(msg: str) -> None:
                    widget.config(state=tk.NORMAL)
                    widget.insert(tk.END, msg + "\n")
                    widget.see(tk.END)
                    widget.config(state=tk.DISABLED)

                return fn

            runner.set_ui_log(make_append_text(prog_tx))

            ctx = {
                "runner": runner,
                "status_label": st,
                "next_time_label": nt,
                "last_time_label": lt,
                "start_btn": sb,
                "stop_btn": xb,
                "login_btn": lb,
                "close_browser_btn": cb,
                "paypay_btn": pay_btn,
                "prepay_btn": test_btn,
                "log_text": log_tx,
            }
            self._site_tabs.append(ctx)

            sb.config(command=lambda c=ctx: self._site_start(c))
            xb.config(command=lambda c=ctx: self._site_stop(c))
            lb.config(command=lambda c=ctx: self._site_manual_login(c))
            cb.config(command=lambda c=ctx: self._site_close_project_browser(c))
            if pay_btn is not None:
                pay_btn.config(command=lambda c=ctx: self._site_paypay_manual(c))
            if test_btn is not None:
                test_btn.config(command=lambda c=ctx: self._site_rakuma_prepay_test(c))

        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

    def _add_dev_test_toggle(self, parent, *, inline: bool = False) -> None:
        from src.utils.dev_test import is_enabled

        if not hasattr(self, "_dev_test_var") or self._dev_test_var is None:
            self._dev_test_var = tk.BooleanVar(value=is_enabled(self.config))
        box = ttk.Checkbutton(
            parent,
            text="本地测试（假单，购买前停止）",
            variable=self._dev_test_var,
            command=self._on_dev_test_toggle,
        )
        hint = ttk.Label(parent, text="仅开发机勾选；生产勿开", foreground="#a15c00")
        if inline:
            box.pack(side=tk.LEFT, padx=(16, 0))
            hint.pack(side=tk.LEFT, padx=(8, 0))
        else:
            box.pack(fill=tk.X, pady=(10, 0))
            hint.pack(anchor=tk.W)

    def _on_dev_test_toggle(self) -> None:
        from src.utils.dev_test import set_enabled

        want = bool(self._dev_test_var.get())
        if want:
            ok = messagebox.askokcancel(
                "开启本地测试？",
                "将使用 tools/dev_test_fixtures 里的假单，不请求正式拉单接口，"
                "也不会完成购买（议价提交仍可能点发送，除非把 submit_bargain 设为 false）。\n\n"
                "普通假单处理成功后会记入 data/dev_test_processed_orders.json，"
                "次轮不再重放；议价队列在 data/dev_test_yahoo_bargain_records.json。"
                "要从头测，删这两个文件。\n\n"
                "生产电脑请不要开启。",
            )
            if not ok:
                self._dev_test_var.set(False)
                return
        set_enabled(self.config, want)
        for r in self.runners:
            set_enabled(r.merged_config, want)
        self.logger.warning("本地测试模式已%s", "开启" if want else "关闭")

    def _setup_gui_log_handlers(self) -> None:
        gui_config = self.config.get("gui", {})
        auto_scroll = gui_config.get("auto_scroll_logs", True)

        class GuiLogHandler(logging.Handler):
            def __init__(self, text_widget: scrolledtext.ScrolledText, auto_scroll_enabled: bool):
                super().__init__()
                self.text_widget = text_widget
                self.auto_scroll_enabled = auto_scroll_enabled

            def emit(self, record: logging.LogRecord) -> None:
                msg = self.format(record)
                widget = self.text_widget
                auto_scroll = self.auto_scroll_enabled

                def apply() -> None:
                    try:
                        widget.config(state=tk.NORMAL)
                        widget.insert(tk.END, msg + "\n")
                        if auto_scroll:
                            widget.see(tk.END)
                        widget.config(state=tk.DISABLED)
                    except tk.TclError:
                        pass

                try:
                    widget.after(0, apply)
                except Exception:
                    apply()

        fmt = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        if self.multi_mode:
            for tab in self._site_tabs:
                r = tab["runner"]
                h = GuiLogHandler(tab["log_text"], auto_scroll)
                h.setFormatter(fmt)
                h.setLevel(logging.INFO)
                site_logger = logging.getLogger(f"site.{r.site_id}")
                site_logger.setLevel(logging.INFO)
                site_logger.addHandler(h)
        else:
            if self.log_text is None:
                return
            gui_handler = GuiLogHandler(self.log_text, auto_scroll)
            gui_handler.setFormatter(fmt)
            self.logger.addHandler(gui_handler)

    def _legacy_start(self) -> None:
        r = self.runners[0]
        if r.is_running:
            return
        ok, msgs = r.preflight_check()
        if not ok:
            err = "\n".join(f"- {m}" for m in msgs)
            self.logger.error("启动前自检未通过:\n%s", err)
            if self.status_label:
                self.status_label.config(text="启动前自检失败", foreground="red")
            messagebox.showerror("启动前自检失败", err)
            return
        if self.start_button:
            self.start_button.config(state=tk.DISABLED)
        if self.status_label:
            self.status_label.config(text="正在启动浏览器…", foreground="orange")

        def on_ready() -> None:
            # 调度器已在浏览器后台线程中启动；此处仅更新 UI
            if self.stop_button:
                self.stop_button.config(state=tk.NORMAL)
            if self.status_label:
                self.status_label.config(text="运行中", foreground="green")
            if self.process_paypay_button:
                self.process_paypay_button.config(state=tk.DISABLED)
            self.logger.info("系统已启动（调度器运行中）")

        def on_error(exc: Exception) -> None:
            try:
                self.logger.error(
                    "启动浏览器失败: %s",
                    exc if exc is not None else "(异常对象为空)",
                    exc_info=_exc_info_for_log(exc),
                )
            finally:
                if self.start_button:
                    self.start_button.config(state=tk.NORMAL)
                if self.status_label:
                    self.status_label.config(text="未启动", foreground="red")

        r.start_browser_background(on_ready, on_error)

    def _legacy_stop(self) -> None:
        r = self.runners[0]
        if not r.is_running:
            return
        try:
            r.stop()
            if self.start_button:
                self.start_button.config(state=tk.NORMAL)
            if self.stop_button:
                self.stop_button.config(state=tk.DISABLED)
            if self.status_label:
                self.status_label.config(text="已停止", foreground="red")
            if self.process_paypay_button:
                self.process_paypay_button.config(state=tk.NORMAL)
            self.logger.info("系统已停止")
        except Exception as e:
            self.logger.error("停止失败: %s", e, exc_info=True)

    def _legacy_manual_login(self) -> None:
        def work() -> None:
            try:
                self.runners[0].manual_login()
            except Exception as e:
                self.logger.error("手动登录失败: %s", e, exc_info=True)

        threading.Thread(target=work, daemon=True).start()

    def _legacy_close_project_browser(self) -> None:
        """仅结束本配置对应的 WebDriver Chrome / 同 user-data-dir 残留进程，不误杀其他自动化。"""
        r = self.runners[0]
        if r.is_running:
            if not messagebox.askyesno(
                "确认关闭浏览器",
                "调度任务正在运行中。\n关闭本项目浏览器后，下一轮自动任务可能失败，需重新「启动系统」。\n\n仍要关闭当前项目（本站点 user_data_dir）对应的 Chrome / chromedriver 吗？",
                icon="warning",
            ):
                return

        def work() -> None:
            try:
                ok, err = r.close_project_browser(kill_orphans=True)
                if not ok:
                    self.logger.error("关闭本项目浏览器失败: %s", err)
                else:
                    self.logger.info("已关闭本项目浏览器会话（并尝试清理同 profile 残留进程）")
            except Exception as e:
                self.logger.error("关闭本项目浏览器异常: %s", e, exc_info=True)

        threading.Thread(target=work, daemon=True).start()

    def _legacy_paypay_manual(self) -> None:
        r = self.runners[0]
        # 允许调度运行中点击：若自动批处理正占用，SiteRunner 内会拒绝并打日志
        r.process_paypay_manual()

    def _site_start(self, ctx: Dict[str, Any]) -> None:
        r: SiteRunner = ctx["runner"]
        if r.is_running:
            return
        ok, msgs = r.preflight_check()
        if not ok:
            err = "\n".join(f"- {m}" for m in msgs)
            logging.getLogger(f"site.{r.site_id}").error("启动前自检未通过:\n%s", err)
            ctx["status_label"].config(text="启动前自检失败", foreground="red")
            messagebox.showerror(f"{r.display_name} 启动前自检失败", err)
            return
        ctx["start_btn"].config(state=tk.DISABLED)
        ctx["status_label"].config(text="正在启动浏览器…", foreground="orange")

        def on_ready() -> None:
            # 调度器已在浏览器后台线程中启动；此处仅更新 UI
            ctx["stop_btn"].config(state=tk.NORMAL)
            ctx["status_label"].config(text="运行中", foreground="green")
            if ctx.get("paypay_btn"):
                ctx["paypay_btn"].config(state=tk.DISABLED)
            logging.getLogger(f"site.{r.site_id}").info(
                "系统已启动（调度器运行中）"
            )

        def on_error(exc: Exception) -> None:
            try:
                logging.getLogger(f"site.{r.site_id}").error(
                    "启动浏览器失败: %s",
                    exc if exc is not None else "(异常对象为空)",
                    exc_info=_exc_info_for_log(exc),
                )
            finally:
                ctx["start_btn"].config(state=tk.NORMAL)
                ctx["status_label"].config(text="未启动", foreground="red")

        r.start_browser_background(on_ready, on_error)

    def _site_stop(self, ctx: Dict[str, Any]) -> None:
        r: SiteRunner = ctx["runner"]
        if not r.is_running:
            return
        try:
            r.stop()
            ctx["start_btn"].config(state=tk.NORMAL)
            ctx["stop_btn"].config(state=tk.DISABLED)
            ctx["status_label"].config(text="已停止", foreground="red")
            if ctx.get("paypay_btn"):
                ctx["paypay_btn"].config(state=tk.NORMAL)
        except Exception as e:
            logging.getLogger(f"site.{r.site_id}").error("停止失败: %s", e, exc_info=True)

    def _site_manual_login(self, ctx: Dict[str, Any]) -> None:
        r: SiteRunner = ctx["runner"]

        def work() -> None:
            try:
                r.manual_login()
            except Exception as e:
                logging.getLogger(f"site.{r.site_id}").error("手动登录失败: %s", e, exc_info=True)

        threading.Thread(target=work, daemon=True).start()

    def _site_close_project_browser(self, ctx: Dict[str, Any]) -> None:
        r: SiteRunner = ctx["runner"]
        if r.is_running:
            if not messagebox.askyesno(
                "确认关闭浏览器",
                f"「{r.display_name}」调度正在运行中。\n关闭本站浏览器后，下一轮任务可能失败，需重新点「启动」。\n\n仍要关闭本站（本标签 user_data_dir）对应的 Chrome / chromedriver 吗？",
                icon="warning",
            ):
                return

        def work() -> None:
            log = logging.getLogger(f"site.{r.site_id}")
            try:
                ok, err = r.close_project_browser(kill_orphans=True)
                if not ok:
                    log.error("关闭本站浏览器失败: %s", err)
                else:
                    log.info("已关闭本站浏览器会话（并尝试清理同 profile 残留进程）")
            except Exception as e:
                log.error("关闭本站浏览器异常: %s", e, exc_info=True)

        threading.Thread(target=work, daemon=True).start()

    def _site_paypay_manual(self, ctx: Dict[str, Any]) -> None:
        r: SiteRunner = ctx["runner"]
        # 允许调度运行中点击：互斥由 SiteRunner._begin_manual_batch 保证
        r.process_paypay_manual()

    def _site_rakuma_prepay_test(self, ctx: Dict[str, Any]) -> None:
        r: SiteRunner = ctx["runner"]
        url = simpledialog.askstring(
            "rakuma 付款前测试",
            "请输入商品链接。\n程序会打开该商品，走到「確定する」前停止，不会真正付款。\n"
            "需要購入申請的商品只会打开申请页，不会提交申请。",
            parent=self.root,
        )
        if url is None:
            return
        url = str(url).strip()
        if not url:
            messagebox.showwarning("付款前测试", "请输入商品链接")
            return
        if "fril.jp" not in url and "item.fril.jp" not in url:
            messagebox.showwarning("付款前测试", "请输入 rakuma 商品链接")
            return
        btn = ctx.get("prepay_btn")
        if btn is not None:
            btn.config(state=tk.DISABLED)

        def on_done(ok: bool, msg: str) -> None:
            if btn is not None:
                btn.config(state=tk.NORMAL)
            if ok:
                messagebox.showinfo("付款前测试完成", msg)
            else:
                messagebox.showwarning("付款前测试未完成", msg)

        r.run_rakuma_prepay_test(url, on_done=on_done)

    def _update_status(self) -> None:
        if self.multi_mode:
            for ctx in self._site_tabs:
                r = ctx["runner"]
                if r.scheduler and r.is_running:
                    status = r.scheduler.get_status()
                    nt = status.get("next_execution_time")
                    if nt:
                        try:
                            from datetime import datetime

                            nd = datetime.fromisoformat(nt)
                            ctx["next_time_label"].config(text="下次: " + nd.strftime("%Y-%m-%d %H:%M:%S"))
                        except Exception:
                            ctx["next_time_label"].config(text="下次: " + str(nt))
                    else:
                        ctx["next_time_label"].config(text="下次: --")
                    lst = status.get("last_success_time")
                    if lst:
                        try:
                            from datetime import datetime

                            ld = datetime.fromisoformat(lst)
                            ctx["last_time_label"].config(text="上次: " + ld.strftime("%Y-%m-%d %H:%M:%S"))
                        except Exception:
                            ctx["last_time_label"].config(text="上次: " + str(lst))
                    else:
                        ctx["last_time_label"].config(text="上次: --")
                    # if r.is_paused():
                    #     ctx["status_label"].config(text="已暂停（需人工）", foreground="orange")
                else:
                    ctx["next_time_label"].config(text="下次: --")
                    ctx["last_time_label"].config(text="上次: --")
        else:
            r = self.runners[0]
            if self.next_time_label and self.last_time_label and r.scheduler and r.is_running:
                status = r.scheduler.get_status()
                next_time = status.get("next_execution_time")
                if next_time:
                    try:
                        from datetime import datetime

                        nd = datetime.fromisoformat(next_time)
                        self.next_time_label.config(text=nd.strftime("%Y-%m-%d %H:%M:%S"))
                    except Exception:
                        self.next_time_label.config(text=str(next_time))
                else:
                    self.next_time_label.config(text="--")
                last_time = status.get("last_success_time")
                if last_time:
                    try:
                        from datetime import datetime

                        ld = datetime.fromisoformat(last_time)
                        self.last_time_label.config(text=ld.strftime("%Y-%m-%d %H:%M:%S"))
                    except Exception:
                        self.last_time_label.config(text=str(last_time))
                else:
                    self.last_time_label.config(text="--")

        self.root.after(5000, self._update_status)

    def _open_settings(self) -> None:
        def on_save() -> None:
            try:
                self.config = ConfigLoader.reload_config()
            except Exception:
                pass

        SettingsWindow(self.root, self.config, on_save_callback=on_save).open()

    def _open_playbook_admin(self) -> None:
        try:
            from src.config.playbook_path import ensure_playbook_importable

            ensure_playbook_importable()
            from playbook.admin_server import start as admin_start
        except Exception as e:
            messagebox.showerror("流程编辑", "无法打开流程编辑: %s" % e)
            return
        ok, msg = admin_start(open_browser=True)
        self.logger.info(msg)
        if ok:
            messagebox.showinfo(
                "流程编辑",
                msg + "\n\n已与局域网监控合并为同一地址（端口 8790）。同事用「复制网页链接」即可，点顶部「自动下单流程」。",
            )
        else:
            messagebox.showerror("流程编辑", msg)

    def _start_monitor_web(self) -> None:
        try:
            from src.monitor import hub
            from src.monitor.server import start as monitor_start

            hub.attach(self)
            ok, msg = monitor_start(self.config, open_browser=False)
            if ok:
                self.logger.info(msg)
            else:
                self.logger.warning(msg)
        except Exception as e:
            self.logger.warning("局域网监控页启动失败: %s", e, exc_info=True)

    def _open_monitor_web(self) -> None:
        try:
            from src.monitor import hub
            from src.monitor.server import start as monitor_start

            hub.attach(self)
            ok, msg = monitor_start(self.config, open_browser=True)
        except Exception as e:
            messagebox.showerror("网页后台", "无法打开监控页: %s" % e)
            return
        self.logger.info(msg)
        if ok:
            messagebox.showinfo(
                "网页后台",
                msg + "\n\n同一页：「监控」「乐天店铺规则」「自动下单流程」。同事请用 ZeroTier 网卡那条地址，不要用 127.0.0.1。",
            )
        else:
            messagebox.showerror("网页后台", msg)

    def _copy_monitor_url(self) -> None:
        try:
            from src.monitor.server import base_urls, current_token, is_running, start as monitor_start
            from src.monitor import hub

            if not is_running():
                hub.attach(self)
                ok, msg = monitor_start(self.config, open_browser=False)
                if not ok:
                    messagebox.showerror("网页后台", msg)
                    return
            urls = base_urls()
            token = current_token()
            lan = urls[1] if len(urls) > 1 else urls[0]
            text = lan.rstrip("/") + "/?token=" + token
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            extra = "\n".join(urls)
            messagebox.showinfo(
                "网页链接已复制",
                "已复制（含口令，发给 ZeroTier 同事即可）:\n%s\n\n本机可发现的地址:\n%s\n\n"
                "同一页：「监控」改关键词/启停，「乐天店铺规则」按店改地址换卡，「自动下单流程」改 playbook。\n"
                "生产机需保持本窗口运行。若打不开，检查 Windows 防火墙是否放行 TCP 8790。"
                % (text, extra),
            )
        except Exception as e:
            messagebox.showerror("网页后台", str(e))

    def _find_site_ctx(self, site_id: str) -> Optional[Dict[str, Any]]:
        want = str(site_id or "").strip()
        if self.multi_mode:
            for ctx in self._site_tabs:
                if str(ctx["runner"].site_id) == want:
                    return ctx
            return None
        if want in ("default", "", self.runners[0].site_id):
            return None
        return None

    def monitor_site_rows(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for r in self.runners:
            status = "运行中" if r.is_running else "未启动"
            next_t = "--"
            last_t = "--"
            if r.scheduler and r.is_running:
                try:
                    st = r.scheduler.get_status() or {}
                    next_t = str(st.get("next_execution_time") or "--")
                    last_t = str(st.get("last_success_time") or "--")
                    try:
                        from datetime import datetime

                        if st.get("next_execution_time"):
                            next_t = datetime.fromisoformat(st["next_execution_time"]).strftime(
                                "%Y-%m-%d %H:%M:%S"
                            )
                        if st.get("last_success_time"):
                            last_t = datetime.fromisoformat(st["last_success_time"]).strftime(
                                "%Y-%m-%d %H:%M:%S"
                            )
                    except Exception:
                        pass
                except Exception:
                    pass
            rows.append(
                {
                    "id": r.site_id,
                    "name": r.display_name,
                    "adapter": r.adapter,
                    "running": bool(r.is_running),
                    "status": status,
                    "next": next_t,
                    "last": last_t,
                }
            )
        return rows

    def monitor_start_site(self, site_id: str) -> str:
        site_id = str(site_id or "").strip()
        if site_id in ("all", "*"):
            return "；".join(self.monitor_start_site(r.site_id) for r in self.runners)
        if self.multi_mode:
            ctx = self._find_site_ctx(site_id)
            if ctx is None:
                raise RuntimeError("未知站点: %s" % site_id)
            r: SiteRunner = ctx["runner"]
            if r.is_running:
                return "%s 已在运行" % r.display_name
            ok, msgs = r.preflight_check()
            if not ok:
                err = "; ".join(msgs)
                ctx["status_label"].config(text="启动前自检失败", foreground="red")
                raise RuntimeError("%s 启动前自检失败: %s" % (r.display_name, err))
            ctx["start_btn"].config(state=tk.DISABLED)
            ctx["status_label"].config(text="正在启动浏览器…", foreground="orange")

            def on_ready() -> None:
                ctx["stop_btn"].config(state=tk.NORMAL)
                ctx["status_label"].config(text="运行中", foreground="green")
                if ctx.get("paypay_btn"):
                    ctx["paypay_btn"].config(state=tk.DISABLED)
                logging.getLogger("site.%s" % r.site_id).info("远程启动：系统已启动")

            def on_error(exc: Exception) -> None:
                logging.getLogger("site.%s" % r.site_id).error(
                    "远程启动失败: %s",
                    exc if exc is not None else "(异常对象为空)",
                    exc_info=_exc_info_for_log(exc),
                )
                ctx["start_btn"].config(state=tk.NORMAL)
                ctx["status_label"].config(text="未启动", foreground="red")

            r.start_browser_background(on_ready, on_error)
            return "%s 正在启动" % r.display_name

        r = self.runners[0]
        if site_id not in ("", "default", "all", "*", r.site_id):
            raise RuntimeError("未知站点: %s" % site_id)
        if r.is_running:
            return "已在运行"
        ok, msgs = r.preflight_check()
        if not ok:
            raise RuntimeError("启动前自检失败: %s" % "; ".join(msgs))
        if self.start_button:
            self.start_button.config(state=tk.DISABLED)
        if self.status_label:
            self.status_label.config(text="正在启动浏览器…", foreground="orange")

        def on_ready_legacy() -> None:
            if self.stop_button:
                self.stop_button.config(state=tk.NORMAL)
            if self.status_label:
                self.status_label.config(text="运行中", foreground="green")
            if self.process_paypay_button:
                self.process_paypay_button.config(state=tk.DISABLED)
            self.logger.info("远程启动：系统已启动")

        def on_error_legacy(exc: Exception) -> None:
            self.logger.error(
                "远程启动失败: %s",
                exc if exc is not None else "(异常对象为空)",
                exc_info=_exc_info_for_log(exc),
            )
            if self.start_button:
                self.start_button.config(state=tk.NORMAL)
            if self.status_label:
                self.status_label.config(text="未启动", foreground="red")

        r.start_browser_background(on_ready_legacy, on_error_legacy)
        return "正在启动"

    def monitor_stop_site(self, site_id: str) -> str:
        site_id = str(site_id or "").strip()
        if site_id in ("all", "*"):
            return "；".join(self.monitor_stop_site(r.site_id) for r in self.runners)
        if self.multi_mode:
            ctx = self._find_site_ctx(site_id)
            if ctx is None:
                raise RuntimeError("未知站点: %s" % site_id)
            r: SiteRunner = ctx["runner"]
            if not r.is_running:
                return "%s 未在运行" % r.display_name
            r.stop()
            ctx["start_btn"].config(state=tk.NORMAL)
            ctx["stop_btn"].config(state=tk.DISABLED)
            ctx["status_label"].config(text="已停止", foreground="red")
            if ctx.get("paypay_btn"):
                ctx["paypay_btn"].config(state=tk.NORMAL)
            logging.getLogger("site.%s" % r.site_id).info("远程停止：已停止")
            return "%s 已停止" % r.display_name

        r = self.runners[0]
        if site_id not in ("", "default", "all", "*", r.site_id):
            raise RuntimeError("未知站点: %s" % site_id)
        if not r.is_running:
            return "未在运行"
        r.stop()
        if self.start_button:
            self.start_button.config(state=tk.NORMAL)
        if self.stop_button:
            self.stop_button.config(state=tk.DISABLED)
        if self.status_label:
            self.status_label.config(text="已停止", foreground="red")
        if self.process_paypay_button:
            self.process_paypay_button.config(state=tk.NORMAL)
        self.logger.info("远程停止：已停止")
        return "已停止"

    def monitor_apply_prohibited(self, section: Dict[str, Any]) -> None:
        cfg = ConfigLoader.get_config()
        self.config = cfg
        cur = cfg.get("prohibited_items")
        if not isinstance(cur, dict):
            cfg["prohibited_items"] = dict(section)
        else:
            cur.update(section)
        for r in self.runners:
            r.global_config = cfg
            if r.legacy_single:
                r.merged_config = cfg
                continue
            pi = r.merged_config.get("prohibited_items")
            if not isinstance(pi, dict):
                r.merged_config["prohibited_items"] = dict(section)
            else:
                pi.update(section)
        self.logger.info("禁售关键词已由监控页热更新")

    def _on_closing(self) -> None:
        for r in self.runners:
            if r.is_running:
                try:
                    r.stop()
                except Exception:
                    pass
        try:
            from src.config.playbook_path import ensure_playbook_importable

            ensure_playbook_importable()
            from playbook.admin_server import stop as admin_stop

            admin_stop()
        except Exception:
            pass
        try:
            from src.monitor import hub
            from src.monitor.server import stop as monitor_stop

            hub.detach(self)
            monitor_stop()
        except Exception:
            pass
        self.root.destroy()


def _bootstrap_path_for_direct_run() -> None:
    """从 IDE 直接运行本文件时，把项目根目录加入 sys.path。"""
    import os
    import sys

    here = os.path.dirname(os.path.abspath(__file__))
    # main_window.py 位于 <根>/src/gui/
    root = os.path.abspath(os.path.join(here, "..", ".."))
    if root not in sys.path:
        sys.path.insert(0, root)


if __name__ == "__main__":
    _bootstrap_path_for_direct_run()
    import tkinter as tk

    from src.config.config_loader import ConfigLoader
    from src.utils.logger import setup_logger

    try:
        config = ConfigLoader.load_config()
        logger = setup_logger(config)
        logger.info("通过 main_window.py 直接启动（建议日常使用项目根目录的 main.py）")
        root = tk.Tk()
        MainWindow(root, config, logger)
        root.mainloop()
    except Exception as e:
        print("程序启动失败: %s" % e)
        import traceback

        traceback.print_exc()
        raise SystemExit(1) from e
