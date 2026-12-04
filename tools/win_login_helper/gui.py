#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ChatGPT2API Windows 桌面原生批量登录助手 - GUI 图形界面版

特性：
1. 现代化桌面图形界面，无需命令行，双击即可操作；
2. 支持可视化配置多个 ChatGPT2API 服务器，自由选择单机或均匀轮流分发；
3. 自动探测服务端并排重，避免重复登录已正常入库的账号；
4. Windows 原生 Edge / Chrome 独立无痕环境，彻底避开 Cloudflare 质询拦截；
5. 支持一键重试失败账号、一键复制失败卡密、实时日志与表格动态进度。
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

from core import append_success_account, format_card_line, get_app_base_dir
from core.browser import parse_card_key_accounts, perform_windows_login
from core.dispatcher import MultiServerDispatcher
from core.proxy import derive_isolated_proxy

BASE_DIR = get_app_base_dir(__file__)
CONFIG_FILE = BASE_DIR / "config.json"
FAILED_FILE = BASE_DIR / "failed_accounts.txt"
SUCCESS_FILE = BASE_DIR / "success_accounts.txt"
MAX_LOG_LINES = 1500


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        example = BASE_DIR / "config.example.json"
        if example.exists():
            import shutil
            shutil.copy(example, CONFIG_FILE)
        else:
            return {
                "servers": [
                    {"name": "本地节点", "url": "http://127.0.0.1:3005", "auth_key": "your_auth_key", "enabled": True, "target_group_id": None}
                ],
                "import_strategy": "round_robin",
                "target_server": "本地节点",
                "base_proxy": "http://user@proxy-pool.local:2260",
                "browser": {"channel": "msedge", "headless": False, "timeout_seconds": 90, "slow_mo_ms": 50},
                "max_retries": 2,
            }
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


class LoginHelperGUI(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("ChatGPT2API Windows 批量登录助手 v1.0")
        self.geometry("1020x720")
        self.minsize(860, 600)

        # 尝试设置 Windows 原生样式
        self.style = ttk.Style(self)
        try:
            if "vista" in self.style.theme_names():
                self.style.theme_use("vista")
            elif "clam" in self.style.theme_names():
                self.style.theme_use("clam")
        except Exception:
            pass

        self.config_data = load_config()
        self.ui_queue: queue.Queue = queue.Queue()
        self.is_running = False
        self.is_testing_servers = False
        self.stop_event = threading.Event()
        self.failed_items: list[dict] = []
        self.current_accounts: list[dict] = []
        self._stats_after_id: str | None = None

        self._build_ui()
        self._load_config_to_ui()
        self.after(100, self._process_ui_queue)

    def _build_ui(self) -> None:
        # 顶部导航选项卡
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # 选项卡 1：批量登录主控面板
        self.tab_main = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(self.tab_main, text=" 批量登录授权 ")

        # 选项卡 2：服务器节点管理
        self.tab_servers = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(self.tab_servers, text=" 服务器节点配置 ")

        self._build_main_tab()
        self._build_servers_tab()

    def _build_main_tab(self) -> None:
        # 主界面分为左右两列或上下两部分
        paned = ttk.PanedWindow(self.tab_main, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        # 左侧：配置与卡密输入
        left_frame = ttk.Frame(paned, padding=5)
        paned.add(left_frame, weight=1)

        # 1. 运行配置区
        cfg_group = ttk.LabelFrame(left_frame, text="分发与代理设置", padding=8)
        cfg_group.pack(fill=tk.X, pady=(0, 8))

        # 目标服务器策略
        strat_frame = ttk.Frame(cfg_group)
        strat_frame.pack(fill=tk.X, pady=2)
        ttk.Label(strat_frame, text="分发策略:").pack(side=tk.LEFT)
        self.var_strategy = tk.StringVar(value="round_robin")
        ttk.Radiobutton(strat_frame, text="均匀轮流分发", variable=self.var_strategy, value="round_robin", command=self._on_strategy_change).pack(side=tk.LEFT, padx=5)
        ttk.Radiobutton(strat_frame, text="指定单台服务器", variable=self.var_strategy, value="single", command=self._on_strategy_change).pack(side=tk.LEFT, padx=5)

        target_frame = ttk.Frame(cfg_group)
        target_frame.pack(fill=tk.X, pady=2)
        ttk.Label(target_frame, text="目标单机:").pack(side=tk.LEFT)
        self.combo_target_server = ttk.Combobox(target_frame, state="readonly", width=25)
        self.combo_target_server.pack(side=tk.LEFT, padx=5, fill=tk.X, expand=True)

        # 代理设置
        proxy_frame = ttk.Frame(cfg_group)
        proxy_frame.pack(fill=tk.X, pady=2)
        ttk.Label(proxy_frame, text="出口代理:").pack(side=tk.LEFT)
        self.var_proxy = tk.StringVar()
        entry_proxy = ttk.Entry(proxy_frame, textvariable=self.var_proxy, font=("Consolas", 9))
        entry_proxy.pack(side=tk.LEFT, padx=5, fill=tk.X, expand=True)

        # 选项：浏览器内核与运行参数
        opt_frame = ttk.Frame(cfg_group)
        opt_frame.pack(fill=tk.X, pady=3)
        ttk.Label(opt_frame, text="浏览器:").pack(side=tk.LEFT)
        self.var_channel = tk.StringVar(value="msedge")
        combo_browser = ttk.Combobox(opt_frame, textvariable=self.var_channel, state="readonly", width=9, values=["msedge", "chrome", "chromium"])
        combo_browser.pack(side=tk.LEFT, padx=3)

        ttk.Label(opt_frame, text="重试次数:").pack(side=tk.LEFT, padx=(6, 0))
        self.var_max_retries = tk.IntVar(value=2)
        spin_retries = ttk.Spinbox(opt_frame, from_=1, to=5, textvariable=self.var_max_retries, width=4)
        spin_retries.pack(side=tk.LEFT, padx=3)

        self.var_headless = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt_frame, text="后台静默", variable=self.var_headless).pack(side=tk.LEFT, padx=5)

        opt_frame2 = ttk.Frame(cfg_group)
        opt_frame2.pack(fill=tk.X, pady=2)
        self.var_force_relogin_rt = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt_frame2, text="强制登录换取永久RT(推荐自动续期)", variable=self.var_force_relogin_rt).pack(side=tk.LEFT, padx=(0, 8))

        self.var_filter_existing = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt_frame2, text="自动排重", variable=self.var_filter_existing).pack(side=tk.LEFT, padx=4)

        # 2. 卡密文本区
        card_group = ttk.LabelFrame(left_frame, text="待登录卡密（支持 账号----密码----2FA 或 账号----密码----2FA----AT）", padding=8)
        card_group.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        self.txt_accounts = scrolledtext.ScrolledText(card_group, wrap=tk.NONE, font=("Consolas", 9), height=10)
        self.txt_accounts.pack(fill=tk.BOTH, expand=True)
        self.txt_accounts.bind("<KeyRelease>", lambda e: self._schedule_update_account_stats())

        # 文本提示与按钮区
        btn_bar = ttk.Frame(left_frame)
        btn_bar.pack(fill=tk.X)

        self.lbl_card_stats = ttk.Label(btn_bar, text="待识别卡密: 0 个", foreground="#0066cc")
        self.lbl_card_stats.pack(side=tk.LEFT, pady=2)

        self.btn_paste = ttk.Button(btn_bar, text="从剪贴板粘贴", command=self._paste_clipboard)
        self.btn_paste.pack(side=tk.RIGHT, padx=4)

        self.btn_clear = ttk.Button(btn_bar, text="清空输入", command=self._clear_input)
        self.btn_clear.pack(side=tk.RIGHT, padx=4)

        # 控制操作栏
        act_frame = ttk.Frame(left_frame, padding=(0, 6))
        act_frame.pack(fill=tk.X)

        self.btn_start = ttk.Button(act_frame, text="▶ 开始批量登录授权", command=self._start_task, style="Accent.TButton")
        self.btn_start.pack(side=tk.LEFT, padx=(0, 6), ipady=3)

        self.btn_stop = ttk.Button(act_frame, text="⏹ 停止任务", command=self._stop_task, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=6, ipady=3)

        self.btn_retry_failed = ttk.Button(act_frame, text="↻ 重试失败账号", command=self._retry_failed, state=tk.DISABLED)
        self.btn_retry_failed.pack(side=tk.LEFT, padx=6, ipady=3)

        self.btn_copy_failed = ttk.Button(act_frame, text="复制失败卡密", command=self._copy_failed, state=tk.DISABLED)
        self.btn_copy_failed.pack(side=tk.LEFT, padx=4, ipady=3)

        self.btn_open_success = ttk.Button(act_frame, text="成功记录文件", command=self._open_success_file)
        self.btn_open_success.pack(side=tk.LEFT, padx=4, ipady=3)

        # 右侧：实时任务表格与日志
        right_frame = ttk.Frame(paned, padding=5)
        paned.add(right_frame, weight=2)

        # 进度条与指标看板
        metric_group = ttk.LabelFrame(right_frame, text="任务执行进度", padding=8)
        metric_group.pack(fill=tk.X, pady=(0, 8))

        self.progress_bar = ttk.Progressbar(metric_group, orient=tk.HORIZONTAL, mode="determinate")
        self.progress_bar.pack(fill=tk.X, pady=(0, 6))

        self.lbl_summary = ttk.Label(metric_group, text="总数: 0  |  已完成: 0  |  成功: 0  |  失败: 0  |  进度: 0%", font=("Segoe UI", 9, "bold"))
        self.lbl_summary.pack(fill=tk.X)

        # 表格区
        table_group = ttk.LabelFrame(right_frame, text="账号处理列表（双击任意行可查看完整错误信息）", padding=6)
        table_group.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        cols = ("idx", "email", "server", "status", "info")
        self.tree = ttk.Treeview(table_group, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("idx", text="#")
        self.tree.heading("email", text="账号邮箱")
        self.tree.heading("server", text="分发目标")
        self.tree.heading("status", text="状态")
        self.tree.heading("info", text="结果说明 / 错误信息")

        self.tree.column("idx", width=38, minwidth=35, anchor=tk.CENTER)
        self.tree.column("email", width=180, minwidth=120, anchor=tk.W)
        self.tree.column("server", width=110, minwidth=90, anchor=tk.CENTER)
        self.tree.column("status", width=72, minwidth=60, anchor=tk.CENTER)
        self.tree.column("info", width=260, minwidth=150, anchor=tk.W)
        self.tree.bind("<Double-1>", self._on_tree_double_click)

        tree_scroll = ttk.Scrollbar(table_group, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # 下方详细执行日志
        log_group = ttk.LabelFrame(right_frame, text="运行实时日志", padding=6)
        log_group.pack(fill=tk.BOTH, expand=True)

        self.txt_log = scrolledtext.ScrolledText(log_group, wrap=tk.WORD, font=("Consolas", 8), height=8)
        self.txt_log.pack(fill=tk.BOTH, expand=True)

    def _build_servers_tab(self) -> None:
        # 服务器管理选项卡
        srv_top = ttk.Frame(self.tab_servers)
        srv_top.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(srv_top, text="在此管理所有协同的 ChatGPT2API 服务端节点（支持配置多个服务器并自动负载均衡）：", font=("Segoe UI", 9)).pack(side=tk.LEFT)
        self.btn_test_servers = ttk.Button(srv_top, text="测试全部连通性", command=self._test_all_servers)
        self.btn_test_servers.pack(side=tk.RIGHT, padx=4)
        ttk.Button(srv_top, text="保存节点配置", command=self._save_servers_config).pack(side=tk.RIGHT, padx=4)

        # 服务器表格
        cols = ("enabled", "name", "url", "auth_key", "group", "status")
        self.srv_tree = ttk.Treeview(self.tab_servers, columns=cols, show="headings", height=8)
        self.srv_tree.heading("enabled", text="启用")
        self.srv_tree.heading("name", text="节点名称")
        self.srv_tree.heading("url", text="服务器地址")
        self.srv_tree.heading("auth_key", text="管理员密钥")
        self.srv_tree.heading("group", text="目标分组")
        self.srv_tree.heading("status", text="测试状态")

        self.srv_tree.column("enabled", width=50, anchor=tk.CENTER)
        self.srv_tree.column("name", width=110, anchor=tk.W)
        self.srv_tree.column("url", width=210, anchor=tk.W)
        self.srv_tree.column("auth_key", width=120, anchor=tk.W)
        self.srv_tree.column("group", width=90, anchor=tk.CENTER)
        self.srv_tree.column("status", width=140, anchor=tk.CENTER)
        self.srv_tree.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self.srv_tree.bind("<<TreeviewSelect>>", self._on_server_selected)

        # 表单编辑区
        form_frame = ttk.LabelFrame(self.tab_servers, text="新增 / 编辑服务器节点（点击上方表格行可自动回填）", padding=10)
        form_frame.pack(fill=tk.X)

        f_row1 = ttk.Frame(form_frame)
        f_row1.pack(fill=tk.X, pady=2)
        ttk.Label(f_row1, text="节点名称:", width=10).pack(side=tk.LEFT)
        self.var_srv_name = tk.StringVar(value="本地节点")
        ttk.Entry(f_row1, textvariable=self.var_srv_name, width=20).pack(side=tk.LEFT, padx=5)

        ttk.Label(f_row1, text="服务地址:", width=10).pack(side=tk.LEFT, padx=(10, 0))
        self.var_srv_url = tk.StringVar(value="http://127.0.0.1:3005")
        ttk.Entry(f_row1, textvariable=self.var_srv_url, width=35).pack(side=tk.LEFT, padx=5, fill=tk.X, expand=True)

        f_row2 = ttk.Frame(form_frame)
        f_row2.pack(fill=tk.X, pady=2)
        ttk.Label(f_row2, text="管理员密钥:", width=10).pack(side=tk.LEFT)
        self.var_srv_key = tk.StringVar(value="your_auth_key")
        ttk.Entry(f_row2, textvariable=self.var_srv_key, width=28).pack(side=tk.LEFT, padx=5, fill=tk.X, expand=True)

        ttk.Label(f_row2, text="目标分组ID:", width=11).pack(side=tk.LEFT, padx=(8, 0))
        self.var_srv_group = tk.StringVar(value="")
        ttk.Entry(f_row2, textvariable=self.var_srv_group, width=14).pack(side=tk.LEFT, padx=5)

        self.var_srv_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(f_row2, text="启用此节点", variable=self.var_srv_enabled).pack(side=tk.LEFT, padx=8)

        f_btn = ttk.Frame(form_frame)
        f_btn.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(f_btn, text="添加 / 更新到列表", command=self._add_or_update_server).pack(side=tk.LEFT, padx=4)
        ttk.Button(f_btn, text="删除选中节点", command=self._delete_selected_server).pack(side=tk.LEFT, padx=4)
        ttk.Button(f_btn, text="清空表单", command=self._clear_server_form).pack(side=tk.LEFT, padx=4)

    @staticmethod
    def _mask_key(key: str) -> str:
        raw = str(key or "").strip()
        if len(raw) <= 6:
            return "***" if raw else ""
        return f"{raw[:4]}***{raw[-2:]}"

    def _clear_server_form(self) -> None:
        for item in self.srv_tree.selection():
            self.srv_tree.selection_remove(item)
        self.var_srv_name.set("")
        self.var_srv_url.set("http://")
        self.var_srv_key.set("")
        self.var_srv_group.set("")
        self.var_srv_enabled.set(True)

    def _on_tree_double_click(self, _event: object = None) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        vals = self.tree.item(selected[0]).get("values") or []
        if len(vals) >= 5:
            messagebox.showinfo(
                f"账号详情 (#{vals[0]})",
                f"邮箱: {vals[1]}\n分发目标: {vals[2]}\n状态: {vals[3]}\n详细信息:\n{vals[4]}",
            )

    def _on_server_selected(self, _event: object = None) -> None:
        selected = self.srv_tree.selection()
        if not selected:
            return
        servers = self.config_data.get("servers", [])
        try:
            idx = int(selected[0])
        except Exception:
            idx = -1
        if 0 <= idx < len(servers):
            s = servers[idx]
            self.var_srv_name.set(str(s.get("name") or ""))
            self.var_srv_url.set(str(s.get("url") or ""))
            self.var_srv_key.set(str(s.get("auth_key") or ""))
            self.var_srv_group.set(str(s.get("target_group_id") or ""))
            self.var_srv_enabled.set(bool(s.get("enabled", True)))

    def _load_config_to_ui(self) -> None:
        cfg = self.config_data
        self.var_strategy.set(cfg.get("import_strategy", "round_robin"))
        self.var_proxy.set(cfg.get("base_proxy", ""))
        b_cfg = cfg.get("browser", {})
        self.var_channel.set(b_cfg.get("channel", "msedge"))
        self.var_headless.set(bool(b_cfg.get("headless", False)))
        self.var_force_relogin_rt.set(bool(cfg.get("force_relogin_rt", True)))
        self.var_filter_existing.set(bool(cfg.get("filter_existing", True)))
        self.var_max_retries.set(max(1, min(5, int(cfg.get("max_retries", 2)))))

        # 加载服务器列表
        self._refresh_servers_tree()
        self._on_strategy_change()

        # 加载 accounts.txt 示例
        acc_file = BASE_DIR / cfg.get("accounts_file", "accounts.txt")
        if acc_file.exists():
            try:
                with open(acc_file, "r", encoding="utf-8") as f:
                    self.txt_accounts.insert(tk.END, f.read())
            except Exception:
                pass
        self._update_account_stats()

    def _refresh_servers_tree(self) -> None:
        for item in self.srv_tree.get_children():
            self.srv_tree.delete(item)

        servers = self.config_data.get("servers", [])
        names = []
        for idx, s in enumerate(servers):
            name = str(s.get("name") if s.get("name") is not None else "未命名")
            s["name"] = name
            names.append(name)
            enabled = "✓ 是" if s.get("enabled", True) else "否"
            grp = str(s.get("target_group_id") or "默认")
            self.srv_tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(enabled, name, s.get("url", ""), self._mask_key(s.get("auth_key", "")), grp, "未测试"),
            )

        self.combo_target_server["values"] = names
        target_name = str(self.config_data.get("target_server") or "")
        if target_name in names:
            self.combo_target_server.set(target_name)
        elif names:
            self.combo_target_server.set(names[0])
        else:
            self.combo_target_server.set("")

    def _on_strategy_change(self) -> None:
        if self.var_strategy.get() == "single":
            self.combo_target_server.configure(state="readonly")
        else:
            self.combo_target_server.configure(state="disabled")

    def _paste_clipboard(self) -> None:
        try:
            clip = self.clipboard_get()
            if clip:
                self.txt_accounts.insert(tk.END, "\n" + clip.strip() + "\n")
                self._update_account_stats()
        except Exception:
            pass

    def _clear_input(self) -> None:
        self.txt_accounts.delete("1.0", tk.END)
        self._update_account_stats()

    def _schedule_update_account_stats(self) -> None:
        if self._stats_after_id is not None:
            try:
                self.after_cancel(self._stats_after_id)
            except Exception:
                pass
        self._stats_after_id = self.after(200, self._update_account_stats)

    def _update_account_stats(self) -> None:
        self._stats_after_id = None
        content = self.txt_accounts.get("1.0", tk.END).strip()
        parsed = parse_card_key_accounts(content)
        self.lbl_card_stats.config(text=f"已识别待登录卡密: {len(parsed)} 个")

    def _log(self, text: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.ui_queue.put(("log", f"[{ts}] {text}\n"))

    def _append_log_text(self, line: str) -> None:
        self.txt_log.insert(tk.END, line)
        line_count = int(self.txt_log.index("end-1c").split(".")[0])
        if line_count > MAX_LOG_LINES:
            self.txt_log.delete("1.0", f"{line_count - MAX_LOG_LINES + 1}.0")
        self.txt_log.see(tk.END)

    def _process_ui_queue(self) -> None:
        while not self.ui_queue.empty():
            action, data = self.ui_queue.get_nowait()
            if action == "log":
                self._append_log_text(data)
            elif action == "table_init":
                for item in self.tree.get_children():
                    self.tree.delete(item)
                for acc in data:
                    self.tree.insert("", tk.END, iid=acc["id"], values=(acc["idx"], acc["email"], acc["server"], "等待中", "排队中"))
            elif action == "table_update":
                iid, status, info = data[:3]
                server_name = data[3] if len(data) > 3 else None
                if self.tree.exists(iid):
                    item = self.tree.item(iid)
                    vals = list(item["values"])
                    if server_name:
                        vals[2] = server_name
                    vals[3] = status
                    vals[4] = info
                    self.tree.item(iid, values=vals)
                    self.tree.see(iid)
            elif action == "record_failed":
                self.failed_items.append(data)
            elif action == "progress":
                total, done, success, failed = data
                pct = int((done / total) * 100) if total else 0
                self.progress_bar["maximum"] = total
                self.progress_bar["value"] = done
                self.lbl_summary.config(text=f"总数: {total}  |  已完成: {done}  |  成功: {success}  |  失败: {failed}  |  进度: {pct}%")
            elif action == "server_test_done":
                self.is_testing_servers = False
                self.btn_test_servers.configure(state=tk.NORMAL, text="测试全部连通性")
                err_msg = data.get("error") if isinstance(data, dict) else None
                if err_msg:
                    messagebox.showerror("测试失败", f"服务器测试出错:\n{err_msg}")
                else:
                    rows = data.get("results", []) if isinstance(data, dict) else []
                    summary_lines = []
                    for idx, name, ok, msg in rows:
                        iid = str(idx)
                        if self.srv_tree.exists(iid):
                            vals = list(self.srv_tree.item(iid)["values"])
                            vals[5] = f"✓ {msg}" if ok else f"✗ {msg}"
                            self.srv_tree.item(iid, values=vals)
                        summary_lines.append(f"- {name}: {'✓' if ok else '✗'} {msg}")
                    detail = "\n".join(summary_lines) if summary_lines else "暂无配置的服务器节点"
                    messagebox.showinfo("测试结果", f"服务器节点连通性与鉴权测试结果：\n\n{detail}")
            elif action == "finish":
                self.is_running = False
                self.btn_start.configure(state=tk.NORMAL)
                self.btn_stop.configure(state=tk.DISABLED)
                if self.failed_items:
                    self.btn_retry_failed.configure(state=tk.NORMAL, text=f"↻ 重试失败账号 ({len(self.failed_items)})")
                    self.btn_copy_failed.configure(state=tk.NORMAL)
                else:
                    self.btn_retry_failed.configure(state=tk.DISABLED, text="↻ 重试失败账号")
                    self.btn_copy_failed.configure(state=tk.DISABLED)
                skipped = data.get("skipped", 0)
                extra = f"\n未执行跳过: {skipped} 个" if skipped else ""
                title = "任务已停止" if data.get("stopped") else "任务完成"
                messagebox.showinfo(title, f"批量登录授权结束！\n成功: {data['success']} 个\n失败: {data['failed']} 个{extra}")
        self.after(100, self._process_ui_queue)

    def _start_task(self, specific_items: list[dict] | None = None) -> None:
        if self.is_running:
            return

        # 在主线程采集完整配置快照，避免后台线程访问 Tkinter 变量
        try:
            max_retries = max(1, min(5, int(self.var_max_retries.get())))
        except Exception:
            max_retries = 2

        self.config_data["import_strategy"] = self.var_strategy.get()
        self.config_data["target_server"] = self.combo_target_server.get()
        self.config_data["base_proxy"] = self.var_proxy.get().strip()
        b_cfg = dict(self.config_data.get("browser", {}))
        b_cfg["channel"] = self.var_channel.get()
        b_cfg["headless"] = self.var_headless.get()
        self.config_data["browser"] = b_cfg
        self.config_data["force_relogin_rt"] = bool(self.var_force_relogin_rt.get())
        self.config_data["filter_existing"] = bool(self.var_filter_existing.get())
        self.config_data["max_retries"] = max_retries
        save_config(self.config_data)

        if specific_items is not None:
            accounts_to_run = [dict(it) for it in specific_items]
        else:
            content = self.txt_accounts.get("1.0", tk.END).strip()
            accounts_to_run = parse_card_key_accounts(content)

        if not accounts_to_run:
            messagebox.showwarning("提示", "请输入或粘贴有效卡密信息！")
            return

        if specific_items is None:
            try:
                acc_path = BASE_DIR / str(self.config_data.get("accounts_file") or "accounts.txt")
                acc_path.write_text(self.txt_accounts.get("1.0", tk.END).strip() + "\n", encoding="utf-8")
            except Exception:
                pass

        self.is_running = True
        self.stop_event.clear()
        self.btn_start.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL)
        self.btn_retry_failed.configure(state=tk.DISABLED)
        self.btn_copy_failed.configure(state=tk.DISABLED)
        self.failed_items = []

        if FAILED_FILE.exists():
            try:
                FAILED_FILE.unlink()
            except Exception:
                pass

        cfg_snapshot = json.loads(json.dumps(self.config_data))
        run_opts = {
            "force_relogin_rt": bool(self.var_force_relogin_rt.get()),
            "filter_existing": bool(self.var_filter_existing.get()),
            "max_retries": max_retries,
        }
        threading.Thread(
            target=self._worker_thread,
            args=(accounts_to_run, cfg_snapshot, run_opts),
            daemon=True,
        ).start()

    def _stop_task(self) -> None:
        if not self.is_running:
            return
        self.stop_event.set()
        self._log("用户点击了【停止任务】，正在优雅中止当前任务...")
        self.btn_stop.configure(state=tk.DISABLED)

    def _retry_failed(self) -> None:
        if not self.failed_items:
            messagebox.showinfo("提示", "暂无失败账号需要重试！")
            return
        items_to_retry = list(self.failed_items)
        self._log(f"用户触发重试：正在准备针对 {len(items_to_retry)} 个失败账号重新发起登录...")
        self._start_task(specific_items=items_to_retry)

    def _copy_failed(self) -> None:
        if not self.failed_items:
            messagebox.showinfo("提示", "暂无失败账号！")
            return
        lines = [format_card_line(it) for it in self.failed_items]
        text = "\n".join(lines)
        self.clipboard_clear()
        self.clipboard_append(text)
        messagebox.showinfo("成功", f"已复制 {len(self.failed_items)} 个失败账号卡密到剪贴板！")

    def _open_success_file(self) -> None:
        if not SUCCESS_FILE.exists():
            messagebox.showinfo("提示", f"暂未生成成功记录文件：\n{SUCCESS_FILE}\n\n有账号登录成功后会自动记录到此文件。")
            return
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(SUCCESS_FILE))
            else:
                messagebox.showinfo("成功记录路径", f"成功记录已保存至：\n{SUCCESS_FILE}")
        except Exception as exc:
            messagebox.showinfo("成功记录路径", f"成功记录已保存至：\n{SUCCESS_FILE}\n\n(打开失败: {exc})")

    @staticmethod
    def _append_failed_file(item: dict, reason: str) -> None:
        try:
            with open(FAILED_FILE, "a", encoding="utf-8") as f:
                f.write(f"{format_card_line(item)}  # 失败原因: {reason}\n")
        except Exception:
            pass

    def _worker_thread(self, accounts: list[dict], cfg_snapshot: dict, run_opts: dict) -> None:
        asyncio.run(self._async_worker(accounts, cfg_snapshot, run_opts))

    async def _async_worker(self, raw_accounts: list[dict], cfg_snapshot: dict, run_opts: dict) -> None:
        dispatcher = MultiServerDispatcher(cfg_snapshot)
        if not dispatcher.has_servers():
            self._log("错误：未配置任何启用的服务器节点！")
            self.ui_queue.put(("finish", {"success": 0, "failed": 0}))
            return

        self._log(">>> 1. 正在检查服务器连通性与鉴权...")
        results = await asyncio.to_thread(dispatcher.test_all_servers)
        for client, ok, msg in results:
            tag = "正常" if ok else "不可用"
            self._log(f"  节点 [{client.name}]: {tag} ({msg})")

        if not dispatcher.active_clients():
            self._log("错误：没有任何在线且鉴权通过的服务器节点，任务终止！")
            self.ui_queue.put(("finish", {"success": 0, "failed": 0}))
            return

        if dispatcher.strategy == "single" and dispatcher.target_server_name:
            if not any(c.name == dispatcher.target_server_name for c in dispatcher.active_clients()):
                self._log(f"错误：指定的目标节点 [{dispatcher.target_server_name}] 当前离线或密钥无效，任务终止！")
                self.ui_queue.put(("finish", {"success": 0, "failed": 0}))
                return

        # 自动排重检查与 RT 状态智能核验
        pending_list: list[dict] = []
        force_rt_mode = bool(run_opts.get("force_relogin_rt", True))
        if run_opts.get("filter_existing", True):
            self._log(">>> 2. 正在向在线服务器拉取已有账号，智能核验排重与 RT 状态...")
            existing_map, fetch_errors = await asyncio.to_thread(dispatcher.get_global_existing_accounts_with_errors)
            for err in fetch_errors:
                self._log(f"  [警告] 拉取已有账号失败 -> {err}")
            self._log(f"  各服务器当前共记录已有账号: {len(existing_map)} 个")
            for acc in raw_accounts:
                email_lower = acc["email"].lower()
                acc_info = existing_map.get(email_lower)
                if acc_info:
                    rt_status = acc_info.get("refresh_token_status")
                    can_refresh = acc_info.get("can_refresh")
                    need_rt = (rt_status in ("missing", "invalid", None)) or (not can_refresh)
                    if need_rt and force_rt_mode:
                        self._log(f"  [检测到账号已存在但 RT 缺失/失效，纳入重登换取永久 RT 队列]: {acc['email']}")
                        pending_list.append(acc)
                    else:
                        self._log(f"  [自动跳过已有且 RT 正常的账号]: {acc['email']}")
                else:
                    pending_list.append(acc)
        else:
            pending_list = raw_accounts

        if not pending_list:
            self._log("全部账号均已在系统中正常存在且具备有效 RT，无需重复登录！")
            self.ui_queue.put(("finish", {"success": 0, "failed": 0}))
            return

        self._log(f">>> 3. 筛选完成，本次待执行登录入库: {len(pending_list)} 个账号")

        # 初始化前端表格
        table_init_data = []
        for idx, it in enumerate(pending_list, 1):
            it["id"] = f"acc_{idx}"
            it["idx"] = idx
            it["server"] = "待分配"
            table_init_data.append(it)

        self.ui_queue.put(("table_init", table_init_data))
        self.ui_queue.put(("progress", (len(pending_list), 0, 0, 0)))

        # 循环登录
        from playwright.async_api import async_playwright

        base_proxy = str(cfg_snapshot.get("base_proxy") or "").strip()
        browser_cfg = cfg_snapshot.get("browser", {})
        max_retries = max(1, int(run_opts.get("max_retries", 2)))

        success_count = 0
        failed_count = 0
        processed_count = 0

        async with async_playwright() as playwright:
            for idx, item in enumerate(pending_list, 1):
                if self.stop_event.is_set():
                    self._log("任务已手动停止！剩余账号已被跳过。")
                    break

                processed_count += 1
                email = item["email"]
                pwd = item["password"]
                secret = item.get("two_factor_secret", "")
                target_server = dispatcher.pick_next_server()
                iid = item["id"]

                # 若用户未勾选“强制换取永久 RT”，且卡密自带 Access Token，执行 0 秒极速直入
                if item.get("access_token") and not force_rt_mode:
                    self.ui_queue.put(("table_update", (iid, "极速入库", "免开浏览器直接上传自带 AT (无RT)...", target_server.name)))
                    self._log(f"[{idx}/{len(pending_list)}] {email} -> 目标: [{target_server.name}] (未勾选强制换取RT，使用卡密自带 AT 极速入库...)")
                    direct_payload = {
                        "email": email,
                        "password": pwd,
                        "two_factor_secret": secret,
                        "access_token": item["access_token"],
                        "source_type": "web",
                        "registration_engine": "card_at_direct",
                    }
                    ok, push_msg = await asyncio.to_thread(target_server.push_account, direct_payload)
                    if ok:
                        append_success_account(SUCCESS_FILE, direct_payload, server_name=target_server.name, note="自带AT直入(无RT)")
                        self._log(f"  ✓ 自带 AT 极速入库成功 (0 秒) -> [{target_server.name}] (注: 无 RT 无法自动续期)")
                        self.ui_queue.put(("table_update", (iid, "✓ 成功", "自带 AT 入库 (无RT)", target_server.name)))
                        success_count += 1
                        self.ui_queue.put(("progress", (len(pending_list), processed_count, success_count, failed_count)))
                        await asyncio.sleep(0.1)
                        continue
                    self._log(f"  [提示] 自带 AT 入库未通过 ({push_msg})，自动转入浏览器登录授权...")

                self.ui_queue.put(("table_update", (iid, "登录中", f"正在使用 {browser_cfg.get('channel', 'msedge')} 登录...", target_server.name)))
                self._log(f"[{idx}/{len(pending_list)}] 正在执行浏览器登录: {email} -> 目标: [{target_server.name}]")

                logged_payload = None
                fallback_payload = None
                last_err = ""

                for attempt in range(1, max_retries + 1):
                    if self.stop_event.is_set():
                        break
                    salt = f"r{attempt}_{int(time.time()) % 1000}"
                    acc_proxy = derive_isolated_proxy(base_proxy, email, salt=salt)
                    if attempt > 1:
                        self.ui_queue.put(("table_update", (iid, "重试中", f"第 {attempt} 次重试，已切全新代理...", target_server.name)))
                        self._log(f"  重试 [{attempt}/{max_retries}] 更换全新代理出口并在 2 秒后拉起窗口...")
                        await asyncio.sleep(2)

                    try:
                        payload = await perform_windows_login(
                            playwright=playwright,
                            email=email,
                            password=pwd,
                            two_factor_secret=secret,
                            proxy=acc_proxy,
                            browser_config=browser_cfg,
                            log_cb=self._log,
                        )
                        if force_rt_mode and not payload.get("refresh_token") and attempt < max_retries:
                            fallback_payload = payload
                            last_err = payload.get("_rt_error") or "未获取到永久 RT"
                            self._log(f"  [RT 重试] 已拿到 AT 但未拿到永久 RT ({last_err})，尝试切换代理再试一次...")
                            continue
                        logged_payload = payload
                        break
                    except Exception as exc:
                        last_err = str(exc)
                        self._log(f"  尝试 [{attempt}/{max_retries}] 失败: {last_err}")

                if logged_payload is None and fallback_payload is not None and not self.stop_event.is_set():
                    self._log("  [保底入库] 重试仍未换出 RT，使用已获取的 Web AT 先行入库...")
                    logged_payload = fallback_payload

                if logged_payload is not None:
                    self.ui_queue.put(("table_update", (iid, "上传中", "授权成功，正在推送至服务端...", target_server.name)))
                    ok, push_msg = await asyncio.to_thread(target_server.push_account, logged_payload)
                    if ok:
                        has_rt = bool(logged_payload.get("refresh_token"))
                        rt_tag = "永久 RT 已激活 (可自动续期)" if has_rt else f"未获取到 RT (仅 AT: {logged_payload.get('_rt_error') or '原因未知'})"
                        append_success_account(
                            SUCCESS_FILE,
                            logged_payload,
                            server_name=target_server.name,
                            note=f"{'永久RT有效' if has_rt else '仅AT'} | 套餐: {logged_payload.get('plan_type') or 'free'}",
                        )
                        self._log(f"  ✓ 账号 {email} 成功入库至 [{target_server.name}] | {rt_tag} (Plan: {logged_payload.get('plan_type')})")
                        self.ui_queue.put(("table_update", (iid, "✓ 成功", f"入库成功 ({'永久 RT 已激活' if has_rt else '仅 AT'})", target_server.name)))
                        success_count += 1
                    else:
                        self._log(f"  ✗ 服务端入库报错: {push_msg}")
                        self.ui_queue.put(("table_update", (iid, "✗ 失败", f"上传服务端失败: {push_msg}", target_server.name)))
                        failed_item = dict(item)
                        failed_item["error"] = push_msg
                        self.ui_queue.put(("record_failed", failed_item))
                        self._append_failed_file(failed_item, push_msg)
                        failed_count += 1
                elif not self.stop_event.is_set():
                    self._log(f"  ✗ 账号 {email} 登录全部重试失败: {last_err}")
                    self.ui_queue.put(("table_update", (iid, "✗ 失败", last_err, target_server.name)))
                    failed_item = dict(item)
                    failed_item["error"] = last_err
                    self.ui_queue.put(("record_failed", failed_item))
                    self._append_failed_file(failed_item, last_err)
                    failed_count += 1
                else:
                    self.ui_queue.put(("table_update", (iid, "已停止", "任务手动中止", target_server.name)))

                self.ui_queue.put(("progress", (len(pending_list), processed_count, success_count, failed_count)))
                await asyncio.sleep(1)

        skipped_count = max(0, len(pending_list) - success_count - failed_count)
        self._log(f"=== 全部批次执行结束：成功 {success_count} 个，失败 {failed_count} 个，跳过 {skipped_count} 个 ===")
        self.ui_queue.put((
            "finish",
            {
                "success": success_count,
                "failed": failed_count,
                "skipped": skipped_count,
                "stopped": self.stop_event.is_set(),
            },
        ))

    def _test_all_servers(self) -> None:
        if self.is_testing_servers:
            return
        servers = list(self.config_data.get("servers", []))
        if not servers:
            messagebox.showwarning("提示", "当前还没有配置任何服务器节点，请先添加节点！")
            return

        self.is_testing_servers = True
        self.btn_test_servers.configure(state=tk.DISABLED, text="正在测试...")
        for iid in self.srv_tree.get_children():
            vals = list(self.srv_tree.item(iid)["values"])
            vals[5] = "测试中..."
            self.srv_tree.item(iid, values=vals)

        cfg_snapshot = json.loads(json.dumps(self.config_data))

        def _run_test() -> None:
            try:
                from core.client import ChatGPT2APIClient

                results = []
                for idx, s in enumerate(cfg_snapshot.get("servers", [])):
                    name = str(s.get("name") or s.get("url") or f"节点{idx + 1}")
                    if not s.get("enabled", True):
                        results.append((idx, name, False, "已禁用"))
                        continue
                    client = ChatGPT2APIClient(
                        name=name,
                        url=str(s.get("url") or ""),
                        auth_key=str(s.get("auth_key") or ""),
                        target_group_id=s.get("target_group_id"),
                    )
                    ok, msg = client.test_connection()
                    results.append((idx, name, ok, msg))
                self.ui_queue.put(("server_test_done", {"results": results}))
            except Exception as exc:
                self.ui_queue.put(("server_test_done", {"error": str(exc)}))

        threading.Thread(target=_run_test, daemon=True).start()

    def _add_or_update_server(self) -> None:
        name = self.var_srv_name.get().strip()
        url = self.var_srv_url.get().strip().rstrip("/")
        key = self.var_srv_key.get().strip()
        grp_raw = self.var_srv_group.get().strip()
        target_group_id = grp_raw if grp_raw else None
        enabled = bool(self.var_srv_enabled.get())

        if not name or not url or url in ("http:", "https:"):
            messagebox.showwarning("提示", "节点名称和服务地址不能为空！")
            return
        if not url.startswith(("http://", "https://")):
            url = f"http://{url}"
            self.var_srv_url.set(url)

        servers = list(self.config_data.get("servers", []))
        target_idx = -1

        # 如果当前选中了一行且名称一致，或配置中存在同名节点，执行原地更新；否则新增
        selected = self.srv_tree.selection()
        if selected:
            try:
                sel_idx = int(selected[0])
                if 0 <= sel_idx < len(servers) and str(servers[sel_idx].get("name") or "").strip() == name:
                    target_idx = sel_idx
            except Exception:
                pass

        if target_idx == -1:
            for idx, s in enumerate(servers):
                if str(s.get("name") or "").strip() == name:
                    target_idx = idx
                    break

        entry = {
            "name": name,
            "url": url,
            "auth_key": key,
            "enabled": enabled,
            "target_group_id": target_group_id,
        }
        if target_idx >= 0:
            servers[target_idx] = entry
        else:
            servers.append(entry)
            target_idx = len(servers) - 1

        self.config_data["servers"] = servers
        save_config(self.config_data)
        self._refresh_servers_tree()
        if self.srv_tree.exists(str(target_idx)):
            self.srv_tree.selection_set(str(target_idx))
        messagebox.showinfo("成功", f"节点 [{name}] 已保存！")

    def _delete_selected_server(self) -> None:
        selected = self.srv_tree.selection()
        if not selected:
            messagebox.showwarning("提示", "请先在上方表格中点击选中要删除的节点！")
            return
        servers = list(self.config_data.get("servers", []))
        try:
            idx = int(selected[0])
        except Exception:
            idx = -1

        if not (0 <= idx < len(servers)):
            messagebox.showwarning("提示", "未找到对应的节点记录，请刷新后重试！")
            return

        removed = servers.pop(idx)
        name = str(removed.get("name") or "未命名")
        self.config_data["servers"] = servers
        save_config(self.config_data)
        self._refresh_servers_tree()
        messagebox.showinfo("成功", f"节点 [{name}] 已删除！")

    def _save_servers_config(self) -> None:
        save_config(self.config_data)
        messagebox.showinfo("成功", "服务器配置已保存！")


if __name__ == "__main__":
    app = LoginHelperGUI()
    app.mainloop()
