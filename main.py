"""VF300 Attendance Viewer & Cloud Sync Bridge - desktop GUI (CustomTkinter).

Run:  python main.py                 (desktop GUI, real device per config.json)
      python main.py --mock          (desktop GUI, simulated device)
      python main.py --daemon        (headless background sync loop, no GUI)
      python main.py --sync-once     (headless single pull + push cycle, no GUI)
"""
from __future__ import annotations

import argparse
import json
import queue
import sys
import threading
from dataclasses import replace
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Optional

import customtkinter as ctk

import records as rec
from cloud_sync import (CloudSyncEngine, SyncError, SyncRunResult, SyncStore,
                        build_payload, post_json)
from config import (AppSettings, default_config_path, default_sync_db_path,
                    load_settings, save_settings)
from zk_client import DeviceError, DeviceInfo, FetchResult, make_client
import tray as traymod
import updater
import adminlock

APP_TITLE = "VF300 Attendance Viewer"
APP_VERSION = "1.7.0"

PALETTE = {
    "Dark": dict(bg="#2b2b2b", fg="#e8e8e8", alt="#323232", head_bg="#1f1f1f", head_fg="#ffffff",
                 sel="#1f6aa5", border="#3a3a3a"),
    "Light": dict(bg="#ffffff", fg="#1a1a1a", alt="#f2f4f7", head_bg="#e3e6ea", head_fg="#1a1a1a",
                  sel="#3b8ed0", border="#d0d4d9"),
}


class App(ctk.CTk):
    def __init__(self, settings_path: Optional[Path] = None, force_mock: bool = False,
                 client_factory: Callable = make_client,
                 http_post: Callable = post_json,
                 tray_factory: Optional[Callable] = traymod.default_tray_factory,
                 start_minimized: bool = False,
                 update_check: Optional[Callable] = updater.check):
        super().__init__()
        self.settings_path = Path(settings_path) if settings_path else default_config_path()
        self.settings = load_settings(self.settings_path)
        if force_mock:
            self.settings.mock_mode = True
        self.client_factory = client_factory
        self.http_post = http_post
        self.sync_store = SyncStore(default_sync_db_path(self.settings_path))

        self.all_records: list = []
        self.filtered: list = []
        self._queue: queue.Queue = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._is_busy: bool = False
        self._filter_job = None
        self._auto_sync_job = None
        self._sort_state = {"col": None, "reverse": False}

        ctk.set_appearance_mode(self.settings.appearance)
        ctk.set_default_color_theme("blue")
        self.title(f"{APP_TITLE} v{APP_VERSION}")
        self.geometry("1240x740")
        self.minsize(1000, 580)

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_main()
        self._build_statusbar()
        self._build_dashboard()
        self._style_tree()
        self._update_summary()
        self._refresh_sync_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._unlocked = False
        self._idle_job = None
        self.bind_all("<Any-KeyPress>", self._touch, add="+")
        self.bind_all("<Any-ButtonPress>", self._touch, add="+")
        self.lock()
        self._poll_job = self.after(100, self._poll_queue)
        if self.settings.auto_sync_enabled and self.settings.webhook_url:
            self._schedule_auto_sync()
        self._update_check = update_check
        self._update_job = None
        if update_check and updater.supported():
            self._update_job = self.after(60_000, self._auto_update_tick)   # a minute after start, then every 6 hours
        self._told_tray = False
        self.tray = (tray_factory(APP_TITLE, lambda action: self._queue.put(("tray", action)))
                     if tray_factory else None)
        if start_minimized and self.tray:
            self.withdraw()
        mode = "MOCK MODE (simulated device)" if self.settings.mock_mode else "Ready"
        self.set_status(f"{mode}. Config: {self.settings_path}")

    # ------------------------------------------------------------------ UI build
    def _build_sidebar(self):
        sb = ctk.CTkFrame(self, width=295, corner_radius=0)
        sb.grid(row=0, column=0, sticky="nsw")
        sb.grid_propagate(False)
        sb.grid_columnconfigure(0, weight=1)
        sb.grid_rowconfigure(1, weight=1)
        self.sidebar = sb

        head = ctk.CTkFrame(sb, fg_color="transparent")
        head.grid(row=0, column=0, padx=16, pady=(14, 4), sticky="ew")
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text="VF300 Attendance", font=ctk.CTkFont(size=20, weight="bold")).grid(
            row=0, column=0, sticky="w")
        ctk.CTkButton(head, text="PIN", width=44, height=24, command=self.on_change_pin).grid(row=0, column=1, padx=(0, 4))
        ctk.CTkButton(head, text="Lock", width=52, height=24, command=self.lock).grid(row=0, column=2)

        self.tabs = ctk.CTkTabview(sb, height=480)
        self.tabs.grid(row=1, column=0, padx=12, pady=(0, 6), sticky="nsew")
        dev_tab = self.tabs.add("Device")
        sync_tab = self.tabs.add("Cloud Sync")
        dev_tab.grid_columnconfigure(0, weight=1)
        sync_tab.grid_columnconfigure(0, weight=1)

        self._build_device_tab(dev_tab)
        self._build_cloud_tab(sync_tab)

        # Shared bottom controls (Save Settings + Appearance)
        self.save_btn = ctk.CTkButton(sb, text="Save Settings", command=self.on_save_settings,
                                      fg_color="transparent", border_width=1,
                                      text_color=("gray10", "gray90"))
        self.save_btn.grid(row=2, column=0, padx=16, pady=(4, 6), sticky="ew")

        appear_row = ctk.CTkFrame(sb, fg_color="transparent")
        appear_row.grid(row=3, column=0, padx=16, pady=(0, 12), sticky="ew")
        appear_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(appear_row, text="Theme").grid(row=0, column=0, padx=(0, 10), sticky="w")
        self.appearance_menu = ctk.CTkOptionMenu(appear_row, values=["Dark", "Light", "System"],
                                                 command=self.on_appearance_change)
        self.appearance_menu.set(self.settings.appearance)
        self.appearance_menu.grid(row=0, column=1, sticky="ew")

    def _build_device_tab(self, tab):
        self.ip_var = tk.StringVar(value=self.settings.ip)
        self.port_var = tk.StringVar(value=str(self.settings.port))
        self.key_var = tk.StringVar(value=str(self.settings.password))
        self.timeout_var = tk.StringVar(value=str(self.settings.timeout))
        self.udp_var = tk.BooleanVar(value=self.settings.force_udp)
        self.ping_var = tk.BooleanVar(value=self.settings.ommit_ping)
        self.mock_var = tk.BooleanVar(value=self.settings.mock_mode)

        row = 0
        for label, var, show in (("Device IP", self.ip_var, ""), ("Port", self.port_var, ""),
                                 ("Comm Key / Password", self.key_var, "*"),
                                 ("Timeout (seconds)", self.timeout_var, "")):
            ctk.CTkLabel(tab, text=label, anchor="w").grid(row=row, column=0, padx=6, sticky="w")
            entry = ctk.CTkEntry(tab, textvariable=var, show=show, height=28)
            entry.grid(row=row + 1, column=0, padx=6, pady=(0, 6), sticky="ew")
            row += 2

        self.udp_cb = ctk.CTkCheckBox(tab, text="Force UDP (older firmware)", variable=self.udp_var)
        self.udp_cb.grid(row=row, column=0, padx=6, pady=3, sticky="w"); row += 1
        ctk.CTkCheckBox(tab, text="Skip ping check", variable=self.ping_var).grid(
            row=row, column=0, padx=6, pady=3, sticky="w"); row += 1
        ctk.CTkCheckBox(tab, text="Mock mode (no device)", variable=self.mock_var).grid(
            row=row, column=0, padx=6, pady=3, sticky="w"); row += 1

        self.test_btn = ctk.CTkButton(tab, text="Test Connection", command=self.on_test_connection)
        self.test_btn.grid(row=row, column=0, padx=6, pady=(8, 4), sticky="ew"); row += 1
        self.fetch_btn = ctk.CTkButton(tab, text="Fetch Logs", command=self.on_fetch_logs,
                                       fg_color="#2e8b57", hover_color="#246b43")
        self.fetch_btn.grid(row=row, column=0, padx=6, pady=3, sticky="ew"); row += 1

        ctk.CTkLabel(tab, text="Device Info", anchor="w", font=ctk.CTkFont(weight="bold")).grid(
            row=row, column=0, padx=6, pady=(8, 0), sticky="w"); row += 1
        self.info_box = ctk.CTkTextbox(tab, height=105, wrap="word", font=ctk.CTkFont(size=12))
        self.info_box.grid(row=row, column=0, padx=6, pady=(2, 4), sticky="nsew")
        tab.grid_rowconfigure(row, weight=1)
        self._set_info("Not connected.\nClick 'Test Connection'.")

    def _build_cloud_tab(self, tab):
        self.webhook_url_var = tk.StringVar(value=self.settings.webhook_url)
        self.api_token_var = tk.StringVar(value=self.settings.api_token)
        self.device_label_var = tk.StringVar(value=self.settings.device_label)
        self.sync_interval_var = tk.StringVar(value=str(self.settings.sync_interval_minutes))
        self.auto_sync_var = tk.BooleanVar(value=self.settings.auto_sync_enabled)
        self.sync_offset_var = tk.StringVar(value=str(self.settings.sync_offset_minutes))
        self.history_days_var = tk.StringVar(value=str(self.settings.history_days))
        self.close_to_tray_var = tk.BooleanVar(value=self.settings.close_to_tray)
        self.startup_var = tk.BooleanVar(value=traymod.is_startup_enabled())
        self.auto_update_var = tk.BooleanVar(value=self.settings.auto_update)

        row = 0
        ctk.CTkLabel(tab, text="NCCC Reports Webhook URL", anchor="w").grid(
            row=row, column=0, padx=6, sticky="w"); row += 1
        ctk.CTkEntry(tab, textvariable=self.webhook_url_var, height=28,
                     placeholder_text="https://reports.northeastcarcare.com/api/timesheets/vf300/webhook").grid(
            row=row, column=0, padx=6, pady=(0, 6), sticky="ew"); row += 1

        ctk.CTkLabel(tab, text="Bearer Token (from Settings > VF-300)", anchor="w").grid(
            row=row, column=0, padx=6, sticky="w"); row += 1
        ctk.CTkEntry(tab, textvariable=self.api_token_var, show="*", height=28,
                     placeholder_text="vf3_...").grid(
            row=row, column=0, padx=6, pady=(0, 6), sticky="ew"); row += 1

        split = ctk.CTkFrame(tab, fg_color="transparent")
        split.grid(row=row, column=0, padx=6, pady=(0, 6), sticky="ew"); row += 1
        split.grid_columnconfigure(0, weight=3)
        split.grid_columnconfigure(1, weight=2)
        split.grid_columnconfigure(2, weight=2)
        ctk.CTkLabel(split, text="Group / Label", anchor="w").grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(split, text="Every (min)", anchor="w").grid(row=0, column=1, padx=(8, 0), sticky="w")
        ctk.CTkLabel(split, text="At minute", anchor="w").grid(row=0, column=2, padx=(8, 0), sticky="w")
        ctk.CTkEntry(split, textvariable=self.sync_offset_var, height=28).grid(
            row=1, column=2, padx=(8, 0), sticky="ew")
        ctk.CTkComboBox(split, variable=self.device_label_var,
                        values=["RET2", "RET1", "OJT:UNP"], height=28).grid(
            row=1, column=0, sticky="ew")
        ctk.CTkEntry(split, textvariable=self.sync_interval_var, height=28).grid(
            row=1, column=1, padx=(8, 0), sticky="ew")

        self.auto_sync_switch = ctk.CTkSwitch(
            tab, text="Auto-Sync on Schedule", variable=self.auto_sync_var,
            command=self.on_toggle_auto_sync,
        )
        hist = ctk.CTkFrame(tab, fg_color="transparent")
        hist.grid(row=row, column=0, padx=6, pady=(0, 4), sticky="ew"); row += 1
        hist.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(hist, text="Send punches from the last (days, 0 = all)", anchor="w").grid(row=0, column=0, sticky="w")
        ctk.CTkEntry(hist, textvariable=self.history_days_var, width=60, height=28).grid(row=0, column=1, sticky="e")
        self.auto_sync_switch.grid(row=row, column=0, padx=6, pady=(4, 2), sticky="w"); row += 1

        self.close_to_tray_check = ctk.CTkCheckBox(
            tab, text="Keep running in the tray when closed", variable=self.close_to_tray_var)
        self.close_to_tray_check.grid(row=row, column=0, padx=6, pady=2, sticky="w"); row += 1
        self.startup_check = ctk.CTkCheckBox(
            tab, text="Start with Windows (in the tray)", variable=self.startup_var,
            command=self.on_toggle_startup)
        self.startup_check.grid(row=row, column=0, padx=6, pady=(2, 8), sticky="w"); row += 1
        if not traymod.startup_supported():
            self.startup_check.configure(state="disabled")
        upd = ctk.CTkFrame(tab, fg_color="transparent")
        upd.grid(row=row, column=0, padx=6, pady=(0, 8), sticky="ew"); row += 1
        upd.grid_columnconfigure(0, weight=1)
        ctk.CTkCheckBox(upd, text="Install updates automatically", variable=self.auto_update_var).grid(
            row=0, column=0, sticky="w")
        self.update_btn = ctk.CTkButton(upd, text="Check for updates", width=130, height=26,
                                        command=lambda: self.on_check_updates(manual=True))
        self.update_btn.grid(row=0, column=1, sticky="e")

        self.test_webhook_btn = ctk.CTkButton(tab, text="Test Webhook",
                                              command=self.on_test_webhook)
        self.test_webhook_btn.grid(row=row, column=0, padx=6, pady=3, sticky="ew"); row += 1

        self.sync_now_btn = ctk.CTkButton(tab, text="Sync Now (Pull & Push)",
                                          command=self.on_sync_now,
                                          fg_color="#2e8b57", hover_color="#246b43")
        self.sync_now_btn.grid(row=row, column=0, padx=6, pady=3, sticky="ew"); row += 1

        self.reset_sync_btn = ctk.CTkButton(
            tab, text="Reset Queue (Re-push All)", command=self.on_reset_sync_queue,
            fg_color="transparent", border_width=1, text_color=("gray10", "gray90"), height=26,
        )
        self.reset_sync_btn.grid(row=row, column=0, padx=6, pady=(3, 6), sticky="ew"); row += 1

        ctk.CTkLabel(tab, text="Sync Queue Status", anchor="w",
                     font=ctk.CTkFont(weight="bold")).grid(
            row=row, column=0, padx=6, pady=(4, 0), sticky="w"); row += 1
        self.sync_info_box = ctk.CTkTextbox(tab, height=110, wrap="word", font=ctk.CTkFont(size=12))
        self.sync_info_box.grid(row=row, column=0, padx=6, pady=(2, 4), sticky="nsew")
        tab.grid_rowconfigure(row, weight=1)

    def _build_main(self):
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew", padx=12, pady=(12, 0))
        self.main_frame = main
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)

        # Filters
        flt = ctk.CTkFrame(main)
        flt.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        flt.grid_columnconfigure(1, weight=1)
        self.search_var = tk.StringVar()
        self.start_var = tk.StringVar()
        self.end_var = tk.StringVar()
        ctk.CTkLabel(flt, text="Search").grid(row=0, column=0, padx=(12, 6), pady=10)
        self.search_entry = ctk.CTkEntry(flt, textvariable=self.search_var,
                                         placeholder_text="Employee name or ID")
        self.search_entry.grid(row=0, column=1, padx=4, pady=10, sticky="ew")
        ctk.CTkLabel(flt, text="Start Date").grid(row=0, column=2, padx=(12, 6))
        self.start_entry = ctk.CTkEntry(flt, textvariable=self.start_var, width=110,
                                        placeholder_text="YYYY-MM-DD")
        self.start_entry.grid(row=0, column=3, padx=4)
        ctk.CTkLabel(flt, text="End Date").grid(row=0, column=4, padx=(12, 6))
        self.end_entry = ctk.CTkEntry(flt, textvariable=self.end_var, width=110,
                                      placeholder_text="YYYY-MM-DD")
        self.end_entry.grid(row=0, column=5, padx=4)
        ctk.CTkButton(flt, text="Apply", width=70, command=self.apply_filters).grid(row=0, column=6, padx=(12, 4))
        ctk.CTkButton(flt, text="Clear", width=70, fg_color="gray40", hover_color="gray30",
                      command=self.clear_filters).grid(row=0, column=7, padx=(4, 12))
        for e in (self.search_entry, self.start_entry, self.end_entry):
            e.bind("<KeyRelease>", self._schedule_filter)
            e.bind("<Return>", lambda _e: self.apply_filters())

        # Table
        tf = ctk.CTkFrame(main)
        tf.grid(row=1, column=0, sticky="nsew")
        tf.grid_columnconfigure(0, weight=1)
        tf.grid_rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(tf, columns=rec.COLUMNS, show="headings", style="VF.Treeview",
                                 selectmode="extended")
        widths = {"User ID": 90, "Employee Name": 240, "Date": 120, "Time": 100,
                  "Punch Type": 140, "Status Code": 100}
        for col in rec.COLUMNS:
            self.tree.heading(col, text=col, command=lambda c=col: self.sort_by(c))
            anchor = "w" if col == "Employee Name" else "center"
            self.tree.column(col, width=widths[col], minwidth=60, anchor=anchor,
                             stretch=(col == "Employee Name"))
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        vsb = ctk.CTkScrollbar(tf, command=self.tree.yview)
        vsb.grid(row=0, column=1, sticky="ns", pady=6)
        hsb = ctk.CTkScrollbar(tf, orientation="horizontal", command=self.tree.xview)
        hsb.grid(row=1, column=0, sticky="ew", padx=6)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        # Summary + export
        bottom = ctk.CTkFrame(main, fg_color="transparent")
        bottom.grid(row=2, column=0, sticky="ew", pady=8)
        bottom.grid_columnconfigure(0, weight=1)
        self.summary_label = ctk.CTkLabel(bottom, text="", anchor="w",
                                          font=ctk.CTkFont(size=13, weight="bold"))
        self.summary_label.grid(row=0, column=0, sticky="w")
        self.export_xlsx_btn = ctk.CTkButton(bottom, text="Export to Excel (.xlsx)",
                                             command=lambda: self.on_export("xlsx"))
        self.export_xlsx_btn.grid(row=0, column=1, padx=4)
        self.export_csv_btn = ctk.CTkButton(bottom, text="Export to CSV (.csv)",
                                            command=lambda: self.on_export("csv"))
        self.export_csv_btn.grid(row=0, column=2, padx=(4, 0))

    # ------------------------------------------------------------------ admin lock and dashboard
    def _build_dashboard(self):
        d = ctk.CTkFrame(self, corner_radius=0)
        d.grid_columnconfigure(0, weight=1)
        self.dashboard = d
        ctk.CTkLabel(d, text="VF300 Attendance", font=ctk.CTkFont(size=24, weight="bold")).grid(
            row=0, column=0, padx=24, pady=(24, 2), sticky="w")
        ctk.CTkLabel(d, text=f"v{APP_VERSION} · sends punches from the terminal to NCCC Reports",
                     text_color=("gray30", "gray70")).grid(row=1, column=0, padx=24, sticky="w")
        self.dash_box = ctk.CTkTextbox(d, height=220, wrap="word", font=ctk.CTkFont(size=15))
        self.dash_box.grid(row=2, column=0, padx=24, pady=16, sticky="nsew")
        d.grid_rowconfigure(2, weight=1)
        btns = ctk.CTkFrame(d, fg_color="transparent")
        btns.grid(row=3, column=0, padx=24, pady=(0, 24), sticky="ew")
        btns.grid_columnconfigure(0, weight=1)
        self.dash_sync_btn = ctk.CTkButton(btns, text="Sync now", command=self._dash_sync,
                                           fg_color="#2e8b57", hover_color="#246b43")
        self.dash_sync_btn.grid(row=0, column=0, sticky="w")
        self.forgot_btn = ctk.CTkButton(btns, text="Forgot PIN", width=100, command=self.on_forgot_pin,
                                        fg_color="transparent", border_width=1, text_color=("gray20", "gray85"))
        self.forgot_btn.grid(row=0, column=1, padx=(0, 8), sticky="e")
        ctk.CTkButton(btns, text="Admin login", command=self.on_admin_login).grid(row=0, column=2, sticky="e")

    def _refresh_dashboard(self):
        if not hasattr(self, "dash_box"):
            return
        s = self.settings
        stats = self.sync_store.get_stats()
        auto = (f"ON, every {s.sync_interval_minutes} min at minute {s.sync_offset_minutes}"
                if s.auto_sync_enabled and s.webhook_url else "OFF")
        lines = [
            f"Terminal:        {s.ip}:{s.port}" + ("   (simulated)" if s.mock_mode else ""),
            f"Group / label:   {s.device_label}",
            f"Site:            {'connected' if s.webhook_url and s.api_token else 'not set up (needs an admin)'}",
            f"Auto-Sync:       {auto}",
            f"Last sync:       {stats.last_sync_at}",
            f"Last result:     {stats.last_message}",
            f"Waiting to send: {stats.pending_count:,} punch(es)",
            f"Sent so far:     {stats.synced_count:,}",
        ]
        self.dash_box.configure(state="normal")
        self.dash_box.delete("1.0", "end")
        self.dash_box.insert("1.0", "\n".join(lines))
        self.dash_box.configure(state="disabled")
        if s.admin_pin_hash:
            self.forgot_btn.grid()
        else:
            self.forgot_btn.grid_remove()

    def _dash_sync(self):
        if self.busy:
            self.set_status("A sync is already running.")
        elif not (self.settings.webhook_url and self.settings.api_token):
            self.set_status("The bridge is not set up yet. An admin must log in first.", error=True)
        else:
            self.on_sync_now()

    def lock(self):
        self._unlocked = False
        if self._idle_job:
            self.after_cancel(self._idle_job)
            self._idle_job = None
        self.sidebar.grid_remove()
        self.main_frame.grid_remove()
        self.dashboard.grid(row=0, column=0, columnspan=2, sticky="nsew")
        self._refresh_dashboard()

    def unlock(self):
        self._unlocked = True
        self.dashboard.grid_remove()
        self.sidebar.grid()
        self.main_frame.grid()
        self._touch()

    @property
    def unlocked(self) -> bool:
        return self._unlocked

    def _touch(self, _event=None):
        if not self._unlocked:
            return
        if self._idle_job:
            self.after_cancel(self._idle_job)
        self._idle_job = self.after(adminlock.IDLE_LOCK_MINUTES * 60_000, self._idle_lock)

    def _idle_lock(self):
        self._idle_job = None
        self.lock()
        self.set_status(f"Locked after {adminlock.IDLE_LOCK_MINUTES} minutes without use.")

    def _ask_pin(self, title: str, prompt: str) -> Optional[str]:
        dlg = ctk.CTkInputDialog(title=title, text=prompt)
        try:
            dlg._entry.configure(show="*")
        except Exception:
            pass
        return dlg.get_input()

    def _save_pin_hash(self, value: str):
        self.settings.admin_pin_hash = value
        save_settings(self.settings, self.settings_path)

    def _share_pin(self, pin: str):
        """Send the PIN to the site (https and Bearer token), where only an admin can look it up. Sent once per PIN;
        if it fails (offline, or an older site), the next login tries again. Runs beside a sync, not through the worker."""
        s = self.settings
        pin_hash = s.admin_pin_hash
        if not (s.api_token and s.webhook_url.lower().startswith("https://")) or s.pin_shared_hash == pin_hash:
            return
        payload = {**build_payload("bridge.pin", s, self.sync_store.get_cached_device_info(s.ip), []), "pin": pin.strip()}

        def run():
            try:
                _status, body = self.http_post(s.webhook_url, payload, s.api_token, max(s.timeout, 10))
                if json.loads(body).get("event") == "bridge.pin":
                    self._queue.put(("pin_shared", pin_hash))
            except Exception:
                pass                                       # not urgent: the next login sends it again

        threading.Thread(target=run, name="vf300-share-pin", daemon=True).start()

    def on_admin_login(self, pin: Optional[str] = None, new_pin: Optional[str] = None) -> bool:
        if not self.settings.admin_pin_hash:
            first = new_pin if new_pin is not None else self._ask_pin(
                "Create admin PIN", f"No admin PIN yet. Choose one (at least {adminlock.MIN_LEN} characters):")
            if first is None:
                return False
            again = new_pin if new_pin is not None else self._ask_pin("Create admin PIN", "Type the PIN again:")
            if first != again:
                self.set_status("The two PINs did not match; nothing was saved.", error=True)
                return False
            try:
                self._save_pin_hash(adminlock.hash_pin(first))
            except (ValueError, OSError) as exc:
                self.set_status(f"Could not set the PIN: {exc}", error=True)
                return False
            self._share_pin(first)
            self.unlock()
            self.set_status("Admin PIN created. The window locks after 5 minutes without use, or with Lock.")
            return True
        entered = pin if pin is not None else self._ask_pin("Admin login", "Admin PIN:")
        if entered is None:
            return False
        if not adminlock.check_pin(entered, self.settings.admin_pin_hash):
            self.set_status("Wrong PIN.", error=True)
            return False
        self._share_pin(entered)
        self.unlock()
        self.set_status("Admin unlocked.")
        return True

    def on_forgot_pin(self, token: Optional[str] = None):
        """Reset the PIN with a Bearer token the site accepts: only a site admin can make one (Settings, Timesheets:
        VF-300 terminal). The address is the saved one and must be https, so the answer really comes from the site."""
        if self.busy:
            self.set_status("The bridge is busy. Try again when the sync is done.")
            return
        if not self.settings.webhook_url.lower().startswith("https://"):
            self.set_status("The PIN cannot be reset here: the bridge has no https site address.", error=True)
            return
        if token is None:
            token = self._ask_pin("Forgot PIN", (
                "On NCCC Reports, sign in as an admin and open Settings, Timesheets: VF-300 terminal. "
                "Press Generate Bearer token, copy it, and paste it here (Ctrl+V):"))
        token = (token or "").strip()
        if not token:
            return

        def job(s: AppSettings, p: Callable):
            p("Checking the token with the site…")
            payload = build_payload("webhook.test", s, self.sync_store.get_cached_device_info(s.ip), [])
            _status, body = self.http_post(s.webhook_url, payload, token, max(s.timeout, 10))
            try:
                ok = json.loads(body).get("ok") is True
            except (ValueError, AttributeError):
                ok = False
            if not ok:
                raise SyncError("The site did not confirm the token; the PIN was not changed.")
            return token

        self._start_worker("pin_recovery", job)

    def _on_recovery_ok(self, token: str):
        """The site accepted the token: keep it (a new token replaces the old one there), then ask for a new PIN.
        The old PIN stays until a new one is saved."""
        self.api_token_var.set(token)
        self.settings.api_token = token
        try:
            save_settings(self.settings, self.settings_path)
        except (ValueError, OSError) as exc:
            self.set_status(f"Could not save the token: {exc}", error=True)
            return
        if self.on_change_pin():
            self.unlock()
            self.set_status("New admin PIN saved. The window locks after 5 minutes without use, or with Lock.")

    def on_change_pin(self) -> bool:
        new = self._ask_pin("Change admin PIN", f"New PIN (at least {adminlock.MIN_LEN} characters):")
        if new is None:
            self.set_status("The PIN was not changed.")
            return False
        if new != self._ask_pin("Change admin PIN", "Type the new PIN again:"):
            self.set_status("The two PINs did not match; the PIN was not changed.", error=True)
            return False
        try:
            self._save_pin_hash(adminlock.hash_pin(new))
            self._share_pin(new)
            self.set_status("Admin PIN changed.")
            return True
        except (ValueError, OSError) as exc:
            self.set_status(f"Could not change the PIN: {exc}", error=True)
            return False

    def _build_statusbar(self):
        bar = ctk.CTkFrame(self, height=30, corner_radius=0)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(bar, text="", anchor="w")
        self.status_label.grid(row=0, column=0, padx=12, pady=3, sticky="ew")
        self.sync_badge_label = ctk.CTkLabel(bar, text="", anchor="e",
                                             text_color=("gray30", "gray70"))
        self.sync_badge_label.grid(row=0, column=1, padx=12, pady=3)
        self.progress = ctk.CTkProgressBar(bar, width=140, mode="indeterminate")
        self.progress.grid(row=0, column=2, padx=(0, 12))
        self.progress.grid_remove()

    def _style_tree(self):
        mode = ctk.get_appearance_mode()
        p = PALETTE.get(mode, PALETTE["Dark"])
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("VF.Treeview", background=p["bg"], fieldbackground=p["bg"], foreground=p["fg"],
                        rowheight=26, borderwidth=0)
        style.map("VF.Treeview", background=[("selected", p["sel"])], foreground=[("selected", "#ffffff")])
        style.configure("VF.Treeview.Heading", background=p["head_bg"], foreground=p["head_fg"],
                        relief="flat", borderwidth=0, padding=(4, 6), font=("TkDefaultFont", 11, "bold"))
        style.map("VF.Treeview.Heading", background=[("active", p["sel"])])
        style.layout("VF.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        self.tree.tag_configure("odd", background=p["alt"])
        self.tree.tag_configure("even", background=p["bg"])

    # ------------------------------------------------------------------ helpers
    def set_status(self, text: str, error: bool = False):
        color = ("#c0392b", "#ff6b6b") if error else ("gray10", "gray90")
        self.status_label.configure(text=text, text_color=color)

    def _set_info(self, text: str):
        self.info_box.configure(state="normal")
        self.info_box.delete("1.0", "end")
        self.info_box.insert("1.0", text)
        self.info_box.configure(state="disabled")

    def _set_sync_info(self, text: str):
        self.sync_info_box.configure(state="normal")
        self.sync_info_box.delete("1.0", "end")
        self.sync_info_box.insert("1.0", text)
        self.sync_info_box.configure(state="disabled")

    def _refresh_sync_status(self):
        self._refresh_dashboard()
        stats = self.sync_store.get_stats()
        self._set_sync_info(stats.summary_lines(self.settings))
        if self.settings.auto_sync_enabled and self.settings.webhook_url:
            badge = f"Auto-Sync: ON ({self.settings.sync_interval_minutes}m) • Pending: {stats.pending_count:,}"
        elif self.settings.webhook_url:
            badge = f"Cloud Sync: Manual • Pending: {stats.pending_count:,}"
        else:
            badge = "Cloud Sync: Not configured"
        self.sync_badge_label.configure(text=badge)

    def _show_info(self, info: DeviceInfo):
        self._set_info(f"Device: {info.device_name}\nFirmware: {info.firmware}\nSerial: {info.serial}\n"
                       f"Platform: {info.platform}\nTotal Users: {info.users}\n"
                       f"Total Logs: {info.records}\nProtocol: {info.protocol}")

    def read_settings_from_ui(self) -> AppSettings:
        # replace() keeps settings that have no field on screen (lock_keypad, users_refresh_hours, batch_size)
        return replace(
            self.settings,
            ip=self.ip_var.get(),
            port=self.port_var.get(),
            password=self.key_var.get(),
            force_udp=self.udp_var.get(),
            timeout=self.timeout_var.get(),
            ommit_ping=self.ping_var.get(),
            appearance=self.appearance_menu.get(),
            mock_mode=self.mock_var.get(),
            webhook_url=self.webhook_url_var.get(),
            api_token=self.api_token_var.get(),
            device_label=self.device_label_var.get(),
            auto_sync_enabled=self.auto_sync_var.get(),
            sync_interval_minutes=self.sync_interval_var.get(),
            sync_offset_minutes=self.sync_offset_var.get(),
            history_days=self.history_days_var.get(),
            close_to_tray=self.close_to_tray_var.get(),
            auto_update=self.auto_update_var.get(),
        ).validate()

    # ------------------------------------------------------------------ updates
    def _auto_update_tick(self):
        self._update_job = self.after(updater.CHECK_EVERY_HOURS * 3_600_000, self._auto_update_tick)
        if self.settings.auto_update and not self.busy:
            self.on_check_updates(manual=False)

    def on_check_updates(self, manual: bool = True):
        if not self._update_check:
            return
        if self.busy:
            if manual:
                self.set_status("Busy with the terminal; try again in a moment.")
            return
        current, check = APP_VERSION, self._update_check

        def job(_settings, progress):
            progress("Checking for updates…")
            return check(current)
        self._update_manual = manual
        self._start_worker("update_check", job)

    def _on_update_found(self, rel):
        manual = getattr(self, "_update_manual", False)
        if rel is None:
            if manual:
                self.set_status(f"Up to date (v{APP_VERSION}).")
            return
        if not updater.supported():
            self.set_status(f"Version {rel.version} is available; updates install only in the Windows app.")
            return
        if manual and not messagebox.askyesno(
                APP_TITLE, f"Version {rel.version} is available (this is {APP_VERSION}). Install it now? "
                           "The app restarts in the tray.", parent=self):
            return
        if not manual and not self.settings.auto_update:
            return

        def job(_settings, progress):
            progress(f"Downloading version {rel.version}…")
            updater.install_and_relaunch(rel)
            return rel
        self._start_worker("update_install", job)

    def on_toggle_startup(self):
        want = bool(self.startup_var.get())
        try:
            traymod.set_startup(want)
        except Exception as exc:
            self.startup_var.set(traymod.is_startup_enabled())
            self.set_status(f"Could not change Start with Windows: {exc}", error=True)
            return
        self.set_status("Starts with Windows, in the tray." if want else "No longer starts with Windows.")

    def _set_busy(self, busy: bool):
        self._is_busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.test_btn, self.fetch_btn, self.save_btn,
                  self.test_webhook_btn, self.sync_now_btn, self.reset_sync_btn):
            b.configure(state=state)
        if busy:
            self.progress.grid()
            self.progress.start()
        else:
            self.progress.stop()
            self.progress.grid_remove()

    @property
    def busy(self) -> bool:
        return self._is_busy or (self._worker is not None and self._worker.is_alive())

    # ------------------------------------------------------------------ actions
    def on_save_settings(self):
        try:
            self.settings = self.read_settings_from_ui()
            path = save_settings(self.settings, self.settings_path)
            self._apply_auto_sync_schedule()
            self._refresh_sync_status()
            self.set_status(f"Settings saved to {path}")
        except (ValueError, OSError) as exc:
            self.set_status(f"Could not save settings: {exc}", error=True)

    def on_appearance_change(self, mode: str):
        ctk.set_appearance_mode(mode)
        self.after(50, self._style_tree)

    def on_toggle_auto_sync(self):
        try:
            self.settings = self.read_settings_from_ui()
        except ValueError as exc:
            self.auto_sync_var.set(False)
            self.settings.auto_sync_enabled = False
            self._cancel_auto_sync()
            self._refresh_sync_status()
            self.set_status(str(exc), error=True)
            return

        self._apply_auto_sync_schedule()
        self._refresh_sync_status()
        if self.settings.auto_sync_enabled:
            self.set_status(
                f"Auto-Sync enabled (every {self.settings.sync_interval_minutes} min). "
                "Click 'Save Settings' to persist."
            )
            if not self.busy:
                self.on_sync_now()
        else:
            self.set_status("Auto-Sync disabled.")

    def _cancel_auto_sync(self):
        if self._auto_sync_job is not None:
            try:
                self.after_cancel(self._auto_sync_job)
            except Exception:
                pass
            self._auto_sync_job = None

    def _schedule_auto_sync(self, delay_ms: Optional[int] = None):
        self._cancel_auto_sync()
        if not (self.settings.auto_sync_enabled and self.settings.webhook_url):
            return
        ms = delay_ms if delay_ms is not None else traymod.next_sync_delay_ms(
            datetime.now(), self.settings.sync_interval_minutes, self.settings.sync_offset_minutes)
        self._auto_sync_job = self.after(ms, self._on_auto_sync_tick)

    def _apply_auto_sync_schedule(self):
        if self.settings.auto_sync_enabled and self.settings.webhook_url:
            self._schedule_auto_sync()
        else:
            self._cancel_auto_sync()

    def _on_auto_sync_tick(self):
        self._auto_sync_job = None
        if not (self.settings.auto_sync_enabled and self.settings.webhook_url):
            return
        if self.busy:
            # Device transfer already running -> retry shortly
            self._schedule_auto_sync(delay_ms=15_000)
            return
        self.on_sync_now()
        self._schedule_auto_sync()

    def _start_worker(self, kind: str, job: Callable[[AppSettings, Callable], object]):
        if self.busy:
            return
        try:
            settings = self.read_settings_from_ui()
        except ValueError as exc:
            self.set_status(str(exc), error=True)
            return
        self.settings = settings
        progress = lambda msg: self._queue.put(("progress", msg))

        def run():
            try:
                self._queue.put(("done", kind, job(settings, progress)))
            except (DeviceError, SyncError) as exc:
                self._queue.put(("error", kind, str(exc)))
            except Exception as exc:  # never let the worker die silently
                self._queue.put(("error", kind, f"Unexpected error: {exc.__class__.__name__}: {exc}"))

        self._set_busy(True)
        self._worker = threading.Thread(target=run, name=f"vf300-{kind}", daemon=True)
        self._worker.start()

    def on_test_connection(self):
        self._start_worker("test", lambda s, p: self.client_factory(s).test_connection(p))

    def on_fetch_logs(self):
        self._start_worker("fetch", lambda s, p: self.client_factory(s).fetch_records(p))

    def on_test_webhook(self):
        def job(s: AppSettings, p: Callable):
            engine = CloudSyncEngine(s, store=self.sync_store,
                                     client_factory=self.client_factory,
                                     http_post=self.http_post)
            return engine.test_webhook(p)

        self._start_worker("test_webhook", job)

    def on_sync_now(self):
        def job(s: AppSettings, p: Callable):
            engine = CloudSyncEngine(s, store=self.sync_store,
                                     client_factory=self.client_factory,
                                     http_post=self.http_post)
            return engine.sync_once(p)

        self._start_worker("sync", job)

    def on_reset_sync_queue(self, confirm: bool = True):
        if confirm and not messagebox.askyesno(
            APP_TITLE,
            "Mark all previously synced records as pending so the next sync re-pushes them?",
            parent=self,
        ):
            return
        count = self.sync_store.reset_all_to_pending()
        self._refresh_sync_status()
        self.set_status(f"Reset {count:,} record(s) in local sync queue back to pending.")

    def _poll_queue(self):
        try:
            while True:
                item = self._queue.get_nowait()
                self._handle_message(item)
        except queue.Empty:
            pass
        self._poll_job = self.after(100, self._poll_queue)

    def _handle_message(self, item):
        kind = item[0]
        if kind == "tray":
            action = item[1]
            if action == "show":
                self.show_window()
            elif action == "sync":
                if not self.busy:
                    self.on_sync_now()
            elif action == "quit":
                self.quit_app()
            return
        if kind == "pin_shared":
            self.settings.pin_shared_hash = item[1]
            try:
                save_settings(self.settings, self.settings_path)
            except (ValueError, OSError):
                pass
            return
        if kind == "progress":
            self.set_status(item[1])
        elif kind == "error" and item[1] == "update_check" and not getattr(self, "_update_manual", False):
            self._set_busy(False)          # a background check that failed (offline): try again next time, quietly
        elif kind == "error":
            self._set_busy(False)
            self._refresh_sync_status()
            self.set_status(f"Error: {item[2]}", error=True)
            if item[1] == "test":
                self._set_info(f"Connection failed.\n\n{item[2]}")
        elif kind == "done":
            self._set_busy(False)
            op = item[1]
            if op == "test":
                info: DeviceInfo = item[2]
                self._show_info(info)
                self.set_status(f"Connection OK - {info.summary()}")
            elif op == "fetch":
                result: FetchResult = item[2]
                self._show_info(result.info)
                self.load_records(result.records)
                self.set_status(f"Fetched {len(result.records)} records for {result.user_count} "
                                f"users at {datetime.now():%H:%M:%S}. Device disconnected.")
            elif op == "update_check":
                self._on_update_found(item[2])
            elif op == "update_install":
                self.set_status(f"Installing version {item[2].version}; restarting…")
                self.after(500, self.destroy)
            elif op == "pin_recovery":
                self._on_recovery_ok(item[2])
            elif op == "test_webhook":
                self._refresh_sync_status()
                self.set_status(str(item[2]))
            elif op == "sync":
                sync_res: SyncRunResult = item[2]
                if sync_res.fetch_result is not None:
                    self._show_info(sync_res.fetch_result.info)
                    self.load_records(sync_res.fetch_result.records)
                self._refresh_sync_status()
                self.set_status(
                    f"Sync OK at {datetime.now():%H:%M:%S} — pushed {sync_res.pushed:,} new punch(es) "
                    f"({sync_res.fetched_from_device:,} total on device)."
                )
                if self.tray:
                    self.tray.set_title(f"VF300: last sync {datetime.now():%H:%M}, {sync_res.pushed:,} new")

    # ------------------------------------------------------------------ table/filter
    def load_records(self, records: list):
        self.all_records = list(records)
        self.apply_filters()

    def _schedule_filter(self, _event=None):
        if self._filter_job:
            self.after_cancel(self._filter_job)
        self._filter_job = self.after(300, self.apply_filters)

    def apply_filters(self) -> bool:
        self._filter_job = None
        try:
            start = rec.parse_date(self.start_var.get(), "Start Date")
            end = rec.parse_date(self.end_var.get(), "End Date")
            self.filtered = rec.filter_records(self.all_records, self.search_var.get(), start, end)
        except ValueError as exc:
            self.set_status(f"Filter error: {exc}", error=True)
            return False
        if self._sort_state["col"]:
            self._sort_filtered()
        self.render_table()
        return True

    def clear_filters(self):
        for v in (self.search_var, self.start_var, self.end_var):
            v.set("")
        self.apply_filters()
        self.set_status("Filters cleared.")

    # Drawing tens of thousands of rows froze the window after every fetch and sync, so the table shows at most
    # MAX_TABLE_ROWS: the latest ones (or the first ones in a chosen sort order). Filters, exports and syncing use every record.
    MAX_TABLE_ROWS = 1000

    def render_table(self):
        self.tree.delete(*self.tree.get_children())
        rows = self.filtered
        if len(rows) > self.MAX_TABLE_ROWS:
            rows = rows[:self.MAX_TABLE_ROWS] if self._sort_state["col"] else rows[-self.MAX_TABLE_ROWS:]
        for i, r in enumerate(rows):
            self.tree.insert("", "end", values=rec.to_row(r), tags=("odd" if i % 2 else "even",))
        self._update_summary()

    def _update_summary(self):
        total, unique = rec.summarize(self.filtered)
        self.summary_label.configure(
            text=f"Records: {total:,}  (of {len(self.all_records):,} fetched)   |   Unique employees: {unique}"
                 + (f"   |   Table shows {self.MAX_TABLE_ROWS:,}: filter by date or name to see others; Export has them all"
                    if total > self.MAX_TABLE_ROWS else ""))

    def sort_by(self, col: str):
        st = self._sort_state
        st["reverse"] = (not st["reverse"]) if st["col"] == col else False
        st["col"] = col
        self._sort_filtered()
        self.render_table()
        for c in rec.COLUMNS:
            arrow = (" ▼" if st["reverse"] else " ▲") if c == col else ""
            self.tree.heading(c, text=c + arrow)

    def _sort_filtered(self):
        col, rev = self._sort_state["col"], self._sort_state["reverse"]
        keys = {
            "User ID": lambda r: (0, int(r.user_id), "") if r.user_id.isdigit() else (1, 0, r.user_id),
            "Employee Name": lambda r: r.name.lower(),
            "Date": lambda r: r.timestamp, "Time": lambda r: (r.timestamp.time(), r.timestamp),
            "Punch Type": lambda r: r.punch, "Status Code": lambda r: r.status,
        }
        self.filtered.sort(key=keys[col], reverse=rev)

    # ------------------------------------------------------------------ export
    def on_export(self, ext: str):
        if not self.filtered:
            messagebox.showwarning(APP_TITLE, "There are no records to export.\nFetch logs or adjust filters.",
                                   parent=self)
            return
        types = [("Excel Workbook", "*.xlsx")] if ext == "xlsx" else [("CSV (Comma separated)", "*.csv")]
        path = filedialog.asksaveasfilename(parent=self, title=f"Export to {ext.upper()}",
                                            defaultextension=f".{ext}", filetypes=types,
                                            initialfile=rec.default_export_name(ext))
        if not path:
            self.set_status("Export cancelled.")
            return
        self.export_to(path, ext)

    def export_to(self, path, ext: str) -> bool:
        try:
            out = rec.export_excel(self.filtered, path) if ext == "xlsx" else rec.export_csv(self.filtered, path)
        except PermissionError:
            self.set_status(f"Cannot write '{path}'. Is the file open in another program?", error=True)
            return False
        except Exception as exc:
            self.set_status(f"Export failed: {exc}", error=True)
            return False
        self.set_status(f"Exported {len(self.filtered):,} records to {out}")
        return True

    def _on_close(self):
        # With the tray on, closing only hides the window: Auto-Sync keeps running. Quit is in the tray menu.
        if self.tray and self.settings.close_to_tray:
            self.lock()
            self.withdraw()
            if not self._told_tray:
                self._told_tray = True
                self.tray.notify("Still running in the tray. Right-click the icon to open, sync now or quit.")
            return
        self.quit_app()

    def show_window(self):
        self.deiconify()
        self.lift()
        try:
            self.focus_force()
        except Exception:
            pass

    def quit_app(self):
        if self.settings.admin_pin_hash and not self._unlocked and not self.on_admin_login():
            self.set_status("Only an admin can quit the bridge.")
            return
        if self.busy and not messagebox.askyesno(
                APP_TITLE, "A device transfer is in progress. Quit anyway?", parent=self):
            return
        self.destroy()

    def destroy(self):
        self._cancel_auto_sync()
        if getattr(self, "_update_job", None):
            try:
                self.after_cancel(self._update_job)
            except Exception:
                pass
        if getattr(self, "tray", None):
            self.tray.stop()
            self.tray = None
        try:
            self.after_cancel(self._poll_job)
            if self._filter_job:
                self.after_cancel(self._filter_job)
        except Exception:
            pass
        super().destroy()


def main():
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--mock", action="store_true", help="use a simulated VF300 (no hardware)")
    parser.add_argument("--config", type=Path, help="path to config.json")
    parser.add_argument("--daemon", action="store_true",
                        help="run headless scheduled sync loop without opening the GUI")
    parser.add_argument("--minimized", action="store_true",
                        help="start hidden in the tray (used by Start with Windows)")
    parser.add_argument("--sync-once", action="store_true",
                        help="run a single headless pull + push sync cycle and exit")
    args = parser.parse_args()

    if args.daemon or args.sync_once:
        from sync_agent import run_agent
        agent_args: list[str] = []
        if args.config:
            agent_args += ["--config", str(args.config)]
        if args.mock:
            agent_args.append("--mock")
        if args.sync_once:
            agent_args.append("--once")
        sys.exit(run_agent(agent_args))

    App(settings_path=args.config, force_mock=args.mock, start_minimized=args.minimized).mainloop()


if __name__ == "__main__":
    main()
