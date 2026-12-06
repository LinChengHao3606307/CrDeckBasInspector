"""CrDeckBasInspector: live phone preview, embedded virtual browser and browser controls.

Layout (left to right):
  * live  - RTMP stream from the phone's SplitCam Live, decoded and previewed;
  * middle- the QtWebEngine virtual browser, embedded as a child window;
  * right - browser navigation, API service control and the traffic log.

The live stream and the browser are intentionally not linked yet.
"""

from __future__ import annotations

import os

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

import json
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from tkinter import filedialog, ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

from quick_view import QuickViewServer
import dns_forwarder
import exit_node
import tailscale_dns
import vpn_tun
from browser_auto_api.config import load_config, save_config

# Surface 端常驻验证器（deploy_surface_verifier.ps1 一次性部署到
# 100.86.130.121）：ON 闸门要求它代表另一台真机高频访问常见外网、
# 全部打通，pill 才允许变绿。
SURFACE_VERIFIER_URL = "http://100.86.130.121:8442"

from rtmp_server import (
    DEFAULT_STREAM_KEY,
    RTMP_PORT,
    RTSP_PORT,
    WEBRTC_PORT,
    MediaMtxServer,
    active_paths,
    default_route_ip,
    ensure_firewall_rule,
    firewall_rule_exists,
    lan_ips,
)

BG = "#0d1117"
PANEL = "#161b22"
PANEL_2 = "#21262d"
FG = "#e6edf3"
MUTED = "#8b949e"
GREEN = "#3fb950"
YELLOW = "#d29922"
RED = "#f85149"
BLUE = "#4fa8ff"
PURPLE = "#b48cff"
FONT = "Segoe UI"

# 浏览器视口恒为 1920x1080（browser_auto_api/window.py 的 VIEW_WIDTH/VIEW_HEIGHT）。
# 中间浏览器窗格的 (高*1920)/(宽*1080) 落在 [1/SLACK, SLACK] 内时页面几乎占满，
# traffic log 留在右侧栏；窗格偏扁（比例 <= 1/SLACK）→ 浏览器靠左，右边留白条放
# traffic log；窗格偏高（比例 >= SLACK）→ 浏览器靠上，下方留白条放 traffic log。
# 调节搬家阈值只需改这一个变量。
BROWSER_FIT_SLACK = 1.1
BROWSER_VIEW_W = 1920
BROWSER_VIEW_H = 1080

STATUS_COLORS = {"wait": YELLOW, "live": GREEN, "error": RED}

ROOT = Path(__file__).resolve().parent
BROWSER_READY = "@@READY@@"


class PillToggle(tk.Canvas):
    """Square toggle button in the app palette (matches the other flat
    buttons): green body reading 网络代理：已开启 with the knob on the
    right when on; gray body reading 网络代理：已关闭 with the knob on
    the left when off. While a toggle is in flight the body dims to gray,
    the knob disappears, the label reads 开启中 / 关闭中 and clicks are
    ignored (cursor turns to the busy watch).

    Third look, waiting: ON is promised but no chain exists yet because
    the proxy backend is not answering. The body reads 网络代理：等待代理 in
    yellow with the knob off, and it stays clickable - the click cancels
    the promise. An inert pill stuck on 开启中 for minutes (proxy not
    started yet) looked exactly like a broken switch.
    """

    ON_FILL = GREEN
    ON_TEXT = "#0d1117"
    OFF_FILL = PANEL_2
    OFF_TEXT = MUTED
    KNOB_FILL = FG
    BUSY_FILL = "#2d333b"
    BUSY_TEXT = MUTED
    WAIT_FILL = "#2d333b"
    WAIT_TEXT = YELLOW

    def __init__(self, master, command, width=200, height=36):
        super().__init__(
            master, width=width, height=height, bg=PANEL,
            highlightthickness=0, bd=0, cursor="hand2",
        )
        self._command = command
        self._on = False
        self._busy = False
        self._busy_on = False
        self._waiting = False
        # NOTE: do not use self._w/_h — tkinter reserves them for the widget path.
        self._pw = width
        self._ph = height
        self.bind("<Button-1>", self._click)
        self.set_state(False)

    def state(self) -> bool:
        return self._on

    def set_state(self, on: bool) -> None:
        """Final state; also clears any in-flight or waiting look."""
        self._on = bool(on)
        self._busy = False
        self._waiting = False
        self._draw()

    def set_busy(self, busy: bool, turning_on: bool) -> None:
        """In-flight look while the worker runs: no knob, 开启中/关闭中."""
        self._busy = bool(busy)
        self._busy_on = bool(turning_on)
        self._waiting = False
        self._draw()

    def set_waiting(self, waiting: bool) -> None:
        """Promised ON with no chain yet: no knob, 等待代理, still clickable."""
        self._busy = False
        self._waiting = bool(waiting)
        self._draw()

    def _draw(self) -> None:
        self.configure(cursor="watch" if self._busy else "hand2")
        self.delete("all")
        if self._busy:
            fill, tfg = self.BUSY_FILL, self.BUSY_TEXT
            label = "网络代理：开启中" if self._busy_on else "网络代理：关闭中"
        elif self._waiting:
            fill, tfg = self.WAIT_FILL, self.WAIT_TEXT
            label = "网络代理：等待代理"
        else:
            fill = self.ON_FILL if self._on else self.OFF_FILL
            tfg = self.ON_TEXT if self._on else self.OFF_TEXT
            label = "网络代理：已开启" if self._on else "网络代理：已关闭"
        # Square body and square knob: everything stays rectangular to
        # match the rest of the toolbar.
        self.create_rectangle(2, 2, self._pw - 2, self._ph - 2,
                              fill=fill, outline="")
        if not self._busy and not self._waiting:
            kw = 13
            kh = self._ph - 8
            kx = self._pw - 6 - kw if self._on else 6
            self.create_rectangle(kx, 4, kx + kw, 4 + kh,
                                  fill=self.KNOB_FILL, outline="")
        self.create_text(
            self._pw / 2, self._ph / 2,
            text=label,
            fill=tfg, font=(FONT, 10, "bold"),
        )

    def _click(self, _event=None) -> None:
        if self._busy:
            return  # a toggle is in flight; the pill is inert until it settles
        if self._command:
            self._command()
EVENT_PREFIX = "@@EV@@"
STATE_PREFIX = "@@STATE@@"
LOG_TAGS = {
    "request": ("req", BLUE),
    "response": ("resp", GREEN),
    "error": ("err", RED),
    "console": ("err", RED),
    "ws": ("ws", PURPLE),
    "info": ("info", MUTED),
}


def _shorten(text: str, limit: int = 150) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "\u2026"


def _human_size(size) -> str:
    try:
        n = int(size)
    except (TypeError, ValueError):
        return ""
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / 1048576.0)


def format_event(entry: dict) -> tuple[str, str]:
    """Return (text, tag) for one browser traffic entry."""
    kind = entry.get("type")
    if kind == "request":
        text = "\u2192 %s %s [%s]" % (
            entry.get("method", "GET"),
            _shorten(entry.get("url", "")),
            entry.get("resource", ""),
        )
        return text, "req"
    if kind == "response":
        source = entry.get("source", "")
        if entry.get("error"):
            return "\u2190 ERR %s %s [%s]" % (
                _shorten(entry.get("url", "")), entry.get("error"), source), "err"
        status = entry.get("status", 0)
        bits = []
        size = _human_size(entry.get("size"))
        if size:
            bits.append(size)
        if entry.get("ms") is not None:
            bits.append("%s ms" % entry.get("ms"))
        if entry.get("contentType"):
            bits.append(str(entry["contentType"]).split(";")[0])
        if source:
            bits.append(source)
        tag = "resp" if 200 <= int(status or 0) < 400 else "err"
        return "\u2190 %s %s (%s)" % (
            status, _shorten(entry.get("url", "")), " \u00b7 ".join(bits)), tag
    if kind == "ws-open":
        return "\u21c6 WS OPEN %s" % _shorten(entry.get("url", "")), "ws"
    if kind == "ws-message":
        return "\u21c6 WS MSG %s %s" % (
            _shorten(entry.get("url", "")), _shorten(entry.get("data", ""))), "ws"
    if kind == "ws-close":
        return "\u21c6 WS CLOSE %s %s %s" % (
            _shorten(entry.get("url", "")), entry.get("code", ""), entry.get("reason", "")), "ws"
    if kind == "console":
        return "[console %s] %s (%s:%s)" % (
            entry.get("level", ""), _shorten(entry.get("message", "")),
            _shorten(entry.get("source", ""), 60), entry.get("line", "")), "err"
    if kind == "nav":
        return "[page] %s %s" % (entry.get("url", ""), entry.get("note", "")), "info"
    if kind == "api":
        return "[api] %s %s %s" % (
            entry.get("method", ""), entry.get("path", ""), entry.get("note", "")), "info"
    if kind == "info":
        return "[info] %s" % entry.get("message", ""), "info"
    return _shorten(json.dumps(entry, ensure_ascii=False), 220), "info"


class CrDeckInspectorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.server = MediaMtxServer(log=self._server_log)
        self.frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=2)
        self.stop_event = threading.Event()

        self._pending_status: tuple[str, str] | None = None
        self._pending_hint: bool | None = None
        self._pending_ips: list[str] | None = None
        self._pending_firewall: bool | None = None
        self._status_text = ""
        self._hint_visible = True
        self._booted = False
        self._firewall_ok = True
        self._ips: list[str] = []
        self._url = ""
        self._fps = 0.0
        self._fps_count = 0
        self._fps_since = time.time()
        self._resolution = ""

        self._browser: subprocess.Popen | None = None
        self._browser_events: queue.Queue[tuple[str, object]] = queue.Queue()
        self._browser_ready = False
        self._server_running = False
        self._sash_placed = False
        self._url_dirty = False
        self._annotating = False
        self._annotate_events: queue.Queue[tuple[str, str, str]] = queue.Queue()

        # 网络代理总开关（pill 开关）：出口节点通告 + 虚拟网卡一起切。
        # The pill may never lie, so the flags below are the whole truth:
        #  _net_on       what is settled and proven; the pill is green only here.
        #  _net_intent   ON is promised (the user clicked ON). Never persisted.
        #  _net_waiting  promised, but no chain exists: no proxy backend answers.
        #  _net_busy     a worker is running (direction: _net_busy_on). Exactly
        #                one at a time - every worker is started through
        #                _net_launch_worker, guard included.
        self._net_on = False
        self._net_sync_pending = True
        self._net_busy = False
        self._net_busy_on = True
        self._net_waiting = False
        # Pacing: after a failed attempt the guard waits before trying again;
        # a green pill is re-proven periodically so it can never silently
        # lie about a dead transit path.
        self._net_retry_after = 0.0
        self._net_next_proof = 0.0
        # OFF residue sweep: off once Tailscale has answered "nothing left".
        self._net_sweep_done = False
        self._net_sweep_after = 0.0
        # Consecutive failed ON attempts (grows the retry wait).
        self._net_fail_streak = 0
        # ON is a promise, not a one-shot: while True, the guard loop keeps
        # rebuilding the chain (proxy backend missing at click time, killed
        # later) until reality matches it. Per spec the app NEVER enables
        # itself at launch: after a reboot the pill starts OFF and the user
        # clicks ON — no auto-restore, no persisted intent.
        self._net_intent = False

        # Live battle OCR: sample the live frames and look up the opponent deck
        # in the embedded browser once per battle.
        self._battle_active = False
        self._battle_hits = 0
        self._idle_hits = 0
        self._ocr_frame_lock = threading.Lock()
        self._ocr_frame: np.ndarray | None = None
        self._ocr_wake = threading.Event()
        self._ocr_events: queue.Queue[tuple[str, str]] = queue.Queue()
        self._last_ocr_at = 0.0
        self._lookup_busy = False
        self._card_name_traps = self._load_card_name_traps()
        # Most recent name/clan boxes, drawn on the live preview as bboxes.
        self._live_pair: dict | None = None
        self._live_pair_at = 0.0
        # Frame recording for offline debugging (frames saved without bbox).
        self._recording = False
        self._rec_dir = None
        self._rec_count = 0
        self.quick_view = None

        self._build_ui()
        self._restart_quick_view()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(15, self._pump)
        self.root.after(100, self._boot_async)
        self.root.after(400, self._start_browser)
        threading.Thread(target=self._ocr_loop, daemon=True).start()

    # ---------------- UI ----------------

    def _build_ui(self) -> None:
        self.root.title("CrDeckBasInspector - Live + Virtual Browser")
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        win_w = min(1560, int(screen_w * 0.94))
        win_h = min(900, int(screen_h * 0.90))
        self.root.geometry(
            "%dx%d+%d+%d" % (win_w, win_h, max(0, (screen_w - win_w) // 2),
                             max(0, (screen_h - win_h) // 2))
        )
        self.root.minsize(1180, 700)
        self.root.configure(bg=BG)

        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "Dark.TCombobox",
            fieldbackground=PANEL_2,
            background=PANEL_2,
            foreground=FG,
            arrowcolor=FG,
            bordercolor=PANEL_2,
        )
        style.map("Dark.TCombobox", fieldbackground=[("readonly", PANEL_2)])
        style.configure("Dark.TPanedwindow", background=BG)
        style.configure("Dark.Vertical.TScrollbar", background=PANEL_2,
                        troughcolor=BG, arrowcolor=FG, bordercolor=BG)

        header = tk.Frame(self.root, bg=PANEL, padx=18, pady=12)
        header.pack(side=tk.TOP, fill=tk.X)
        tk.Label(
            header, text="CrDeckBasInspector", bg=PANEL, fg=FG, font=(FONT, 15, "bold")
        ).pack(side=tk.LEFT)
        tk.Label(
            header,
            text="Phone Live  |  Virtual Browser  |  Browser Control & Traffic Log",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 10),
        ).pack(side=tk.LEFT, padx=(12, 0))

        self.status_label = tk.Label(
            header, text="\u25cf Initializing...", bg=PANEL, fg=YELLOW, font=(FONT, 10, "bold")
        )
        self.status_label.pack(side=tk.RIGHT)

        footer = tk.Frame(self.root, bg=PANEL, padx=18, pady=12)
        footer.pack(side=tk.BOTTOM, fill=tk.X)

        title_row = tk.Frame(footer, bg=PANEL)
        title_row.pack(fill=tk.X)
        tk.Label(
            title_row,
            text="Phone setup (SplitCam Live -> Edit Channel -> Platform: Custom)",
            bg=PANEL,
            fg=FG,
            font=(FONT, 10, "bold"),
        ).pack(side=tk.LEFT)

        self.ip_box = ttk.Combobox(
            title_row, width=16, state="readonly", style="Dark.TCombobox", font=(FONT, 9)
        )
        self.ip_box.pack(side=tk.RIGHT)
        self.ip_box.bind("<<ComboboxSelected>>", lambda _event: self._update_url())
        tk.Label(title_row, text="PC address", bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(
            side=tk.RIGHT, padx=(0, 8)
        )

        grid = tk.Frame(footer, bg=PANEL)
        grid.pack(fill=tk.X, pady=(8, 0))
        grid.columnconfigure(1, weight=1)

        tk.Label(grid, text="STREAM URL", bg=PANEL, fg=MUTED, font=(FONT, 9)).grid(
            row=0, column=0, sticky="w", padx=(0, 10)
        )
        self.url_entry = tk.Entry(
            grid, bg=PANEL_2, fg=FG, readonlybackground=PANEL_2, insertbackground=FG,
            selectbackground="#264f78", relief=tk.FLAT, highlightthickness=0,
            font=("Consolas", 11),
        )
        self.url_entry.grid(row=0, column=1, sticky="ew", ipady=5)
        self._make_button(grid, "Copy", self._copy_url).grid(row=0, column=2, padx=(8, 0))

        tk.Label(grid, text="STREAM KEY", bg=PANEL, fg=MUTED, font=(FONT, 9)).grid(
            row=1, column=0, sticky="w", padx=(0, 10), pady=(8, 0)
        )
        self.key_entry = tk.Entry(
            grid, bg=PANEL_2, fg=FG, readonlybackground=PANEL_2, insertbackground=FG,
            selectbackground="#264f78", relief=tk.FLAT, highlightthickness=0,
            font=("Consolas", 11),
        )
        self.key_entry.grid(row=1, column=1, sticky="ew", ipady=5, pady=(8, 0))
        self._make_button(grid, "Copy", self._copy_key).grid(
            row=1, column=2, padx=(8, 0), pady=(8, 0)
        )

        actions = tk.Frame(footer, bg=PANEL)
        actions.pack(fill=tk.X, pady=(12, 0))
        self._make_button(
            actions, "Open Low-Latency Browser Preview", self._open_browser, primary=True
        ).pack(side=tk.LEFT)
        self._make_button(actions, "Restart Receiver", self._restart_server).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        self.annotate_button = self._make_button(
            actions, "视频标注", self._pick_videos_for_annotation
        )
        self.annotate_button.pack(side=tk.LEFT, padx=(8, 0))
        self.record_button = self._make_button(actions, "录制", self._toggle_recording)
        self.record_button.pack(side=tk.LEFT, padx=(8, 0))
        self.net_toggle = PillToggle(actions, self._toggle_network_proxy)
        self.net_toggle.pack(side=tk.LEFT, padx=(8, 0))
        threading.Thread(target=self._chain_guard_loop, daemon=True).start()
        threading.Thread(target=self._net_startup_truth, daemon=True).start()
        tk.Label(actions, text="VPN端口", bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(
            side=tk.LEFT, padx=(10, 2)
        )
        self.vpn_port_var = tk.StringVar(
            value=str(
                (load_config() or {}).get("vpn_proxy_port")
                or vpn_tun.DEFAULT_PROXY_PORT
            )
        )
        tk.Entry(
            actions, textvariable=self.vpn_port_var, width=6, bg=PANEL_2, fg=FG,
            insertbackground=FG, relief=tk.FLAT, highlightthickness=0,
            font=("Consolas", 10),
        ).pack(side=tk.LEFT, ipady=3)

        self.firewall_label = tk.Label(actions, text="", bg=PANEL, fg=YELLOW, font=(FONT, 9))
        self.firewall_label.pack(side=tk.RIGHT)
        self.firewall_button = self._make_button(actions, "Allow Port (Admin)", self._elevate_firewall)

        # ---- three panes: live | browser | controls + log ----
        body = tk.Frame(self.root, bg=BG)
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        self.panes = ttk.Panedwindow(body, orient=tk.HORIZONTAL, style="Dark.TPanedwindow")
        self.panes.pack(fill=tk.BOTH, expand=True)
        self.panes.bind("<Configure>", self._place_sashes)

        live_pane = tk.Frame(self.panes, bg="#000000")
        self.panes.add(live_pane, weight=3)

        self.video_label = tk.Label(live_pane, bg="#000000")
        self.video_label.pack(fill=tk.BOTH, expand=True)

        self.stats_label = tk.Label(
            live_pane, text="", bg="#000000", fg=MUTED, font=(FONT, 9), padx=10, pady=6
        )
        self.stats_label.place(relx=1.0, rely=1.0, anchor="se")

        self.hint_label = tk.Label(
            live_pane, text="", bg="#000000", fg=MUTED, font=(FONT, 12),
            justify=tk.CENTER, wraplength=520,
        )
        self.hint_label.place(relx=0.5, rely=0.5, anchor="center")

        self.browser_pane = tk.Frame(self.panes, bg="#05070a")
        self.panes.add(self.browser_pane, weight=4)
        self.browser_placeholder = tk.Label(
            self.browser_pane, text="Starting virtual browser...", bg="#05070a",
            fg=MUTED, font=(FONT, 11),
        )
        self.browser_placeholder.place(relx=0.5, rely=0.5, anchor="center")

        side = tk.Frame(self.panes, bg=PANEL, width=330)
        self.panes.add(side, weight=2)
        self._build_side_panel(side)

        self._refresh_ips()
        self._render_hint()

    def _build_side_panel(self, side: tk.Frame) -> None:
        pad = {"padx": 12}

        tk.Label(side, text="BROWSER", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold")).pack(
            anchor="w", pady=(12, 4), **pad
        )

        self.url_var = tk.StringVar()
        self.browser_url_entry = tk.Entry(
            side, textvariable=self.url_var, bg=PANEL_2, fg=FG, insertbackground=FG,
            selectbackground="#264f78", relief=tk.FLAT, highlightthickness=0,
            font=("Consolas", 9),
        )
        self.browser_url_entry.pack(fill=tk.X, ipady=5, **pad)
        self.browser_url_entry.bind("<Return>", lambda _event: self._browser_nav())
        self.browser_url_entry.bind("<Key>", lambda _event: self._mark_url_dirty())

        nav = tk.Frame(side, bg=PANEL)
        nav.pack(fill=tk.X, pady=(8, 0), **pad)
        self._mini_button(nav, "Back", lambda: self._browser_send("BACK")).pack(side=tk.LEFT)
        self._mini_button(nav, "Forward", lambda: self._browser_send("FORWARD")).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        self._mini_button(nav, "Reload", lambda: self._browser_send("RELOAD")).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        self._mini_button(nav, "Go", self._browser_nav, primary=True).pack(side=tk.RIGHT)

        tk.Frame(side, bg=PANEL_2, height=1).pack(fill=tk.X, pady=(14, 0), **pad)

        tk.Label(side, text="API SERVICE", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold")).pack(
            anchor="w", pady=(12, 4), **pad
        )
        svc = tk.Frame(side, bg=PANEL)
        svc.pack(fill=tk.X, **pad)
        tk.Label(svc, text="Port", bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(side=tk.LEFT)
        self.port_var = tk.StringVar(value="8765")
        tk.Entry(
            svc, textvariable=self.port_var, width=7, bg=PANEL_2, fg=FG,
            insertbackground=FG, relief=tk.FLAT, highlightthickness=0,
            font=("Consolas", 10),
        ).pack(side=tk.LEFT, padx=(8, 8), ipady=3)
        self.service_button = self._mini_button(svc, "Start", self._toggle_service)
        self.service_button.pack(side=tk.LEFT)

        self.service_status = tk.Label(
            side, text="\u25cf not started", bg=PANEL, fg=MUTED, font=(FONT, 9)
        )
        self.service_status.pack(anchor="w", pady=(6, 0), **pad)

        self.direct_lookup_var = tk.BooleanVar(value=self._load_direct_lookup())
        tk.Checkbutton(
            side, text="Token \u76f4\u67e5\uff08\u4e0d\u6a21\u62df\u4eba\u5de5\uff09",
            variable=self.direct_lookup_var, command=self._save_direct_lookup, bg=PANEL, fg=MUTED,
            activebackground=PANEL, activeforeground=FG, selectcolor=PANEL_2,
            highlightthickness=0, bd=0, font=(FONT, 9),
        ).pack(anchor="w", pady=(6, 0), **pad)

        tk.Label(side, text="LAN QUICK VIEW", bg=PANEL, fg=MUTED,
                 font=(FONT, 9, "bold")).pack(anchor="w", pady=(12, 4), **pad)
        quick = tk.Frame(side, bg=PANEL)
        quick.pack(fill=tk.X, **pad)
        tk.Label(quick, text="Port", bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(side=tk.LEFT)
        self.quick_port_var = tk.StringVar(value=str(self._load_quick_view_port()))
        tk.Entry(
            quick, textvariable=self.quick_port_var, width=7, bg=PANEL_2, fg=FG,
            insertbackground=FG, relief=tk.FLAT, highlightthickness=0,
            font=("Consolas", 10),
        ).pack(side=tk.LEFT, padx=(8, 8), ipady=3)
        self._mini_button(quick, "Apply", self._restart_quick_view).pack(side=tk.LEFT)
        self.quick_status = tk.Label(
            side, text="● not started", bg=PANEL, fg=MUTED, font=(FONT, 9))
        self.quick_status.pack(anchor="w", pady=(6, 0), **pad)

        tk.Frame(side, bg=PANEL_2, height=1).pack(fill=tk.X, pady=(14, 0), **pad)

        tk.Label(side, text="VIRTUAL POINTER", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold")).pack(
            anchor="w", pady=(12, 4), **pad
        )
        ptr_row = tk.Frame(side, bg=PANEL)
        ptr_row.pack(fill=tk.X, **pad)
        self.pointer_var = tk.BooleanVar(value=True)
        self.pointer_trail_var = tk.BooleanVar(value=False)
        for text, var, flag in (("Position ring", self.pointer_var, "POS"),
                                ("Trail", self.pointer_trail_var, "TRAIL")):
            tk.Checkbutton(
                ptr_row, text=text, variable=var, bg=PANEL, fg=MUTED,
                activebackground=PANEL, activeforeground=FG, selectcolor=PANEL_2,
                highlightthickness=0, bd=0, font=(FONT, 9),
                command=lambda f=flag, v=var: self._set_pointer_flag(f, v),
            ).pack(side=tk.LEFT, padx=(0, 12))

        tk.Frame(side, bg=PANEL_2, height=1).pack(fill=tk.X, pady=(14, 0), **pad)

        # traffic log 整块挂在 root 下，用 place(in_=...) 在侧栏槽位与浏览器
        # 留白条槽位之间搬家（内容不重建、不丢）。
        self.log_slot = tk.Frame(side, bg=PANEL)
        self.log_slot.pack(fill=tk.BOTH, expand=True, pady=(0, 12), **pad)

        self.log_holder = tk.Frame(self.root, bg=PANEL)
        log_head = tk.Frame(self.log_holder, bg=PANEL)
        log_head.pack(fill=tk.X, padx=12, pady=(12, 4))
        tk.Label(log_head, text="TRAFFIC LOG", bg=PANEL, fg=MUTED, font=(FONT, 9, "bold")).pack(
            side=tk.LEFT
        )
        self.pause_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            log_head, text="Pause", variable=self.pause_var, bg=PANEL, fg=MUTED,
            activebackground=PANEL, activeforeground=FG, selectcolor=PANEL_2,
            highlightthickness=0, bd=0, font=(FONT, 8),
        ).pack(side=tk.RIGHT)
        self._mini_button(log_head, "Clear", self._clear_log).pack(side=tk.RIGHT, padx=(0, 6))

        log_wrap = tk.Frame(self.log_holder, bg=PANEL)
        log_wrap.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 12))
        self.log_text = tk.Text(
            log_wrap, bg="#0b1016", fg="#c3d0dd", insertbackground=FG, relief=tk.FLAT,
            wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED, height=10,
            padx=6, pady=4,
        )
        scroll = ttk.Scrollbar(log_wrap, command=self.log_text.yview, style="Dark.Vertical.TScrollbar")
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        for tag, color in (("req", BLUE), ("resp", GREEN), ("err", RED),
                           ("ws", PURPLE), ("info", MUTED)):
            self.log_text.tag_configure(tag, foreground=color)

        self.log_holder.place(in_=self.log_slot, x=0, y=0, relwidth=1, relheight=1)
        self.log_holder.lift()

        # 浏览器窗格里的留白条槽位，几何由 _update_log_layout 按需摆放。
        self.log_strip_slot = tk.Frame(self.browser_pane, bg=PANEL)
        self._log_mode = "side"
        self._log_strip_rect = None
        self._browser_anchor_mode = "center"
        self.browser_pane.bind("<Configure>", lambda _event: self._update_log_layout())

    def _make_button(self, parent, text: str, command, primary: bool = False) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=GREEN if primary else PANEL_2,
            fg="#04260f" if primary else FG,
            activebackground="#2ea043" if primary else "#30363d",
            activeforeground="#04260f" if primary else FG,
            relief=tk.FLAT,
            bd=0,
            padx=14,
            pady=5,
            cursor="hand2",
            font=(FONT, 9, "bold" if primary else "normal"),
        )

    def _mini_button(self, parent, text: str, command, primary: bool = False) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=GREEN if primary else PANEL_2,
            fg="#04260f" if primary else FG,
            activebackground="#2ea043" if primary else "#30363d",
            activeforeground="#04260f" if primary else FG,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
            font=(FONT, 8, "bold" if primary else "normal"),
        )

    def _place_sashes(self, event=None) -> None:
        if self._sash_placed:
            return
        total = self.panes.winfo_width()
        if total < 600:
            return
        self._sash_placed = True
        try:
            self.panes.sashpos(0, 430)
            self.panes.sashpos(1, total - 340)
        except tk.TclError:
            pass

    def _update_log_layout(self) -> None:
        """按浏览器窗格与 1920x1080 视口的比例决定 traffic log 放哪。

        比例 = (高*1920)/(宽*1080)：在 [1/SLACK, SLACK] 内页面几乎占满，
        log 留在右侧栏；窗格偏扁（<= 1/SLACK）→ 浏览器靠左，log 搬到右边
        留白条；窗格偏高（>= SLACK）→ 浏览器靠上，log 搬到下方留白条。
        """
        w = self.browser_pane.winfo_width()
        h = self.browser_pane.winfo_height()
        if w < 80 or h < 60:
            return
        slack = BROWSER_FIT_SLACK
        ratio = (h * BROWSER_VIEW_W) / (w * BROWSER_VIEW_H)
        if 1.0 / slack < ratio < slack:
            mode, anchor, rect = "side", "center", None
        else:
            # 与 BrowserHost._fit 同一套取整，留白条才和视图边对齐。
            k = min(BROWSER_VIEW_H, h, (w * BROWSER_VIEW_H) // BROWSER_VIEW_W)
            k = (k // 9) * 9
            if ratio <= 1.0 / slack:
                vw = k * BROWSER_VIEW_W // BROWSER_VIEW_H
                mode, anchor, rect = "right", "left", (vw, 0, w - vw, h)
            else:
                mode, anchor, rect = "bottom", "top", (0, k, w, h - k)
            x, y, sw, sh = rect
            if min(sw, sh) < 120:  # 留白条太窄，log 放不下就回侧栏
                mode, anchor, rect = "side", "center", None
        if mode == "side":
            if self._log_strip_rect is not None:
                self._log_strip_rect = None
                self.log_strip_slot.place_forget()
            if self._log_mode != "side":
                self._log_mode = "side"
                self.log_holder.place(in_=self.log_slot, x=0, y=0,
                                      relwidth=1, relheight=1)
            self._browser_anchor("center")
            return
        x, y, sw, sh = rect
        if (x, y, sw, sh) != self._log_strip_rect:
            self._log_strip_rect = (x, y, sw, sh)
            self.log_strip_slot.place(x=x, y=y, width=sw, height=sh)
        self.log_strip_slot.lift()
        if self._log_mode != mode:
            self._log_mode = mode
            self.log_holder.place(in_=self.log_strip_slot, x=0, y=0,
                                  relwidth=1, relheight=1)
        self._browser_anchor(anchor)

    def _browser_anchor(self, mode: str) -> None:
        if self._browser_anchor_mode != mode:
            self._browser_anchor_mode = mode
            self._browser_send("ANCHOR " + mode)

    # ---------------- Browser process ----------------

    def _start_browser(self) -> None:
        self.browser_pane.update_idletasks()
        hwnd = self.browser_pane.winfo_id()
        command = [
            sys.executable,
            str(ROOT / "browser_embed.py"),
            "--parent-hwnd",
            str(hwnd),
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # Tk does not follow the system DPI scale, so keep the embedded Qt window
        # at 1:1 pixels to make both panes agree on sizes.
        env = dict(
            os.environ,
            PYTHONIOENCODING="utf-8",
            QT_ENABLE_HIGHDPI_SCALING="0",
            QT_AUTO_SCREEN_SCALE_FACTOR="0",
            QT_SCALE_FACTOR="1",
        )
        try:
            self._browser = subprocess.Popen(
                command,
                cwd=str(ROOT),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=flags,
            )
        except Exception as exc:
            self._set_browser_placeholder("Browser failed to start: %r" % (exc,))
            self._append_log("[error] browser failed to start: %r" % (exc,), "err")
            return
        threading.Thread(target=self._browser_reader, args=(self._browser,), daemon=True).start()
        # 新的 Qt 进程从居中锚点开始；稍后按当前几何重算并把锚点补发过去。
        self._browser_anchor_mode = "center"
        self.root.after(1500, self._update_log_layout)

    def _browser_reader(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                if line.startswith(EVENT_PREFIX):
                    try:
                        self._browser_events.put(("event", json.loads(line[len(EVENT_PREFIX):])))
                    except ValueError:
                        pass
                elif line.startswith(STATE_PREFIX):
                    try:
                        self._browser_events.put(("state", json.loads(line[len(STATE_PREFIX):])))
                    except ValueError:
                        pass
                elif line == BROWSER_READY:
                    self._browser_events.put(("ready", None))
        except (OSError, ValueError):
            pass
        self._browser_events.put(("exit", proc.poll()))

    def _browser_send(self, line: str) -> bool:
        proc = self._browser
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _mark_url_dirty(self) -> None:
        self._url_dirty = True

    def _load_direct_lookup(self) -> bool:
        try:
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            return bool(cfg.get("direct_lookup", True))
        except Exception:
            return True

    def _save_direct_lookup(self) -> None:
        try:
            path = ROOT / "config.json"
            try:
                cfg = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
            cfg["direct_lookup"] = bool(self.direct_lookup_var.get())
            path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _load_quick_view_port(self) -> int:
        try:
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            port = int(cfg.get("quick_view_port", 8766))
            if 1 <= port <= 65535:
                return port
        except Exception:
            pass
        return 8766

    def _save_quick_view_port(self, port: int) -> None:
        try:
            path = ROOT / "config.json"
            try:
                cfg = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
            cfg["quick_view_port"] = int(port)
            path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _restart_quick_view(self) -> None:
        try:
            port = int(self.quick_port_var.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError
        except ValueError:
            self.quick_status.configure(text="● invalid port", fg=RED)
            return
        if self.quick_view is not None and self.quick_view.running:
            if self.quick_view.port == port:
                self.quick_status.configure(text="● 0.0.0.0:%d" % port, fg=GREEN)
                return
            self.quick_view.stop()
            self.quick_view = None
        server = QuickViewServer(port)
        try:
            server.start()
        except OSError as exc:
            self.quick_status.configure(text="● %s" % exc, fg=RED)
            return
        self.quick_view = server
        self._save_quick_view_port(port)
        self.quick_status.configure(text="● 0.0.0.0:%d" % port, fg=GREEN)
        self._append_log("[quick] listening on 0.0.0.0:%d" % port, "resp")

    def _set_pointer_flag(self, flag: str, var: tk.BooleanVar) -> None:
        value = "on" if var.get() else "off"
        self._browser_send("POINTER %s %s" % (flag, value))

    def _browser_nav(self) -> None:
        url = self.url_var.get().strip()
        if url:
            self._url_dirty = False
            self._browser_send("NAV " + url)

    def _toggle_service(self) -> None:
        if self._server_running:
            self._browser_send("SERVER STOP")
        else:
            port = self.port_var.get().strip() or "8765"
            self._browser_send("SERVER START " + port)

    def _set_browser_placeholder(self, text: str) -> None:
        self.browser_placeholder.configure(text=text)
        self.browser_placeholder.place(relx=0.5, rely=0.5, anchor="center")
        self.browser_placeholder.lift()

    def _drain_browser_events(self) -> None:
        while True:
            try:
                kind, payload = self._browser_events.get_nowait()
            except queue.Empty:
                return
            if kind == "ready":
                self._browser_ready = True
                self.browser_placeholder.place_forget()
            elif kind == "event":
                text, tag = format_event(payload)
                self._append_log(text, tag)
            elif kind == "state":
                self._apply_browser_state(payload)
            elif kind == "exit":
                self._browser_ready = False
                self._server_running = False
                self.service_status.configure(text="\u25cf browser stopped", fg=RED)
                self.service_button.configure(text="Start")
                self._set_browser_placeholder("Virtual browser stopped")
                self._append_log("[info] virtual browser stopped", "info")

    def _apply_browser_state(self, payload: dict) -> None:
        kind = payload.get("type")
        if kind == "url":
            url = payload.get("url", "")
            if not self._url_dirty:
                self.url_var.set(url)
        elif kind == "server":
            running = bool(payload.get("running"))
            self._server_running = running
            text = payload.get("text") or ("running" if running else "stopped")
            self.service_status.configure(
                text="\u25cf " + text, fg=GREEN if running else MUTED
            )
            self.service_button.configure(text="Stop" if running else "Start")
        elif kind == "pointer":
            var = getattr(self, "pointer_var", None)
            if var is not None:
                var.set(bool(payload.get("pos", True)))
                self.pointer_trail_var.set(bool(payload.get("trail", False)))

    def _append_log(self, text: str, tag: str = "info") -> None:
        if self.pause_var.get():
            return
        widget = self.log_text
        stamp = time.strftime("%H:%M:%S")
        widget.configure(state=tk.NORMAL)
        widget.insert(tk.END, "%s  %s\n" % (stamp, text), tag)
        lines = int(widget.index("end-1c").split(".")[0])
        if lines > 1500:
            widget.delete("1.0", "%d.0" % (lines - 1200))
        widget.see(tk.END)
        widget.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    # ---------------- Startup ----------------

    def _boot_async(self) -> None:
        threading.Thread(target=self._boot, daemon=True).start()

    def _boot(self) -> None:
        self._set_pending_status("Preparing receiver...", "wait")
        try:
            self.server.ensure_ready(progress=self._on_download_progress)
        except Exception as exc:
            self._set_pending_status(f"Receiver setup failed: {exc}", "error")
            return

        self._firewall_ok = ensure_firewall_rule()
        self._pending_firewall = self._firewall_ok
        try:
            self.server.start()
        except Exception as exc:
            self._set_pending_status(f"Failed to start receiver: {exc}", "error")
            return

        for _ in range(20):
            if self.server.alive:
                break
            time.sleep(0.25)
        if not self.server.alive:
            self._set_pending_status(
                f"Failed to start receiver: {self.server.last_error or 'see tools/mediamtx.log'}", "error"
            )
            return

        self._booted = True
        self._pending_ips = lan_ips()
        self._set_pending_status("Waiting for phone stream...", "wait")
        threading.Thread(target=self._viewer_loop, daemon=True).start()

    def _on_download_progress(self, ratio: float) -> None:
        self._set_pending_status(
            f"First run: downloading receiver component {ratio * 100:.0f}%", "wait"
        )

    def _set_pending_status(self, text: str, kind: str = "wait") -> None:
        self._pending_status = (text, kind)

    def _server_log(self, line: str) -> None:
        # Called from a background thread; UI refresh is handled by _pump.
        if "is publishing" in line or "stream is" in line:
            self._pending_hint = False

    # ---------------- Viewer ----------------

    def _viewer_loop(self) -> None:
        cap: cv2.VideoCapture | None = None
        current_path = ""
        last_probe = 0.0
        opened_at = 0.0

        while not self.stop_event.is_set():
            if cap is None:
                now = time.time()
                if now - last_probe > 1.0:
                    last_probe = now
                    paths = active_paths()
                    current_path = paths[0] if paths else ""
                if not current_path:
                    self._set_pending_status(
                        "Waiting for phone stream... (tap Start Live in SplitCam)", "wait"
                    )
                    self._pending_hint = True
                    time.sleep(0.8)
                    continue

                cap = cv2.VideoCapture(f"rtsp://127.0.0.1:{RTSP_PORT}/{current_path}")
                try:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                except Exception:
                    pass
                if not cap.isOpened():
                    cap.release()
                    cap = None
                    self._set_pending_status("Stream detected, connecting to video...", "wait")
                    time.sleep(1.0)
                    continue
                opened_at = time.time()
                self._set_pending_status(f"Receiving: {current_path}", "live")
                self._pending_hint = False

            ok, frame = cap.read()
            if not ok or frame is None:
                # Just after connecting, the decoder may still be waiting for a keyframe.
                if time.time() - opened_at < 8:
                    time.sleep(0.05)
                    continue
                cap.release()
                cap = None
                current_path = ""
                self._set_pending_status("Video interrupted, waiting to reconnect...", "wait")
                self._pending_hint = True
                time.sleep(1.0)
                continue

            self._push_frame(frame)
            self._offer_ocr_frame(frame)

    def _push_frame(self, frame: np.ndarray) -> None:
        if self.frames.full():
            try:
                self.frames.get_nowait()
            except queue.Empty:
                pass
        try:
            self.frames.put_nowait(frame)
        except queue.Full:
            pass

    # ---------------- UI refresh ----------------

    def _pump(self) -> None:
        if self._pending_status is not None:
            text, kind = self._pending_status
            self._pending_status = None
            self._apply_status(text, kind)

        if self._pending_ips is not None:
            self._ips = self._pending_ips
            self._pending_ips = None
            self.ip_box["values"] = self._ips
            if self._ips:
                self.ip_box.set(self._ips[0])
            self._update_url()

        if self._pending_firewall is not None:
            self._firewall_ok = self._pending_firewall
            self._pending_firewall = None
            self._apply_firewall_state()

        frame = None
        try:
            while True:
                frame = self.frames.get_nowait()
        except queue.Empty:
            pass
        if frame is not None:
            self._show_frame(frame)

        if self._pending_hint is not None:
            self._hint_visible = self._pending_hint
            self._pending_hint = None
            if self._hint_visible:
                self.hint_label.place(relx=0.5, rely=0.5, anchor="center")
                self.hint_label.lift()
            else:
                self.hint_label.place_forget()

        if self._booted and not self.server.alive:
            self._apply_status('Receiver stopped, click "Restart Receiver"', "error")

        if self._net_sync_pending:
            self._net_sync_pending = False
            self._sync_net_pill()

        self._drain_browser_events()
        self._drain_annotation_events()
        self._drain_ocr_events()
        self.root.after(15, self._pump)

    def _sync_net_pill(self) -> None:
        """Tk thread only: draw the pill from the flags, never from a guess."""
        if self._net_busy:
            self.net_toggle.set_busy(True, bool(self._net_busy_on))
        elif self._net_waiting:
            self.net_toggle.set_waiting(True)
        else:
            self.net_toggle.set_state(self._net_on)

    def _apply_status(self, text: str, kind: str) -> None:
        self._status_text = text
        self.status_label.configure(text=f"\u25cf {text}", fg=STATUS_COLORS.get(kind, MUTED))

    def _draw_live_boxes(self, frame: np.ndarray) -> None:
        """Overlay the most recent name/clan boxes on the live preview."""
        pair = self._live_pair
        if not pair or time.time() - self._live_pair_at > 3.0:
            return
        height, width = frame.shape[:2]
        thickness = max(2, round(width / 400))
        pad = max(3, round(width / 320))
        for key, color in (("name", (80, 220, 80)), ("clan", (70, 70, 235))):
            box = (pair.get(key) or {}).get("box") or []
            if len(box) != 4:
                continue
            x1, y1, x2, y2 = (int(v) for v in box)
            cv2.rectangle(
                frame,
                (max(0, x1 - pad), max(0, y1 - pad)),
                (min(width - 1, x2 + pad), min(height - 1, y2 + pad)),
                color, thickness, cv2.LINE_AA,
            )

    def _show_frame(self, frame: np.ndarray) -> None:
        self._draw_live_boxes(frame)
        width = self.video_label.winfo_width()
        height = self.video_label.winfo_height()
        if width < 20 or height < 20:
            return

        frame_h, frame_w = frame.shape[:2]
        scale = min(width / frame_w, height / frame_h)
        target = (max(1, int(frame_w * scale)), max(1, int(frame_h * scale)))
        resized = cv2.resize(frame, target, interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        photo = ImageTk.PhotoImage(Image.fromarray(rgb))
        self.video_label.configure(image=photo)
        self.video_label.image = photo

        self._fps_count += 1
        now = time.time()
        if now - self._fps_since >= 1.0:
            self._fps = self._fps_count / (now - self._fps_since)
            self._fps_count = 0
            self._fps_since = now
        if self._resolution != f"{frame_w}x{frame_h}":
            self._resolution = f"{frame_w}x{frame_h}"
        self.stats_label.configure(text=f"{self._resolution}  |  {self._fps:.1f} fps")
        self._fit_live_width(frame_w, frame_h, height)

    def _fit_live_width(self, frame_w: int, frame_h: int, pane_h: int) -> None:
        """Pin the live pane width to what the video needs when it fills the
        pane height, so leftover black bars go to the browser pane instead."""
        if not self._sash_placed:
            return
        desired = int(round(frame_w * pane_h / max(1, frame_h)))
        total = self.panes.winfo_width()
        if total > 640:
            desired = min(desired, total - 640)
        desired = max(160, desired)
        try:
            if abs(self.panes.sashpos(0) - desired) <= 2:
                return
            self.panes.sashpos(0, desired)
        except tk.TclError:
            pass

    def _render_hint(self) -> None:
        ip = self._ips[0] if self._ips else "PC_IP"
        self.hint_label.configure(
            text=(
                "Waiting for phone stream...\n\n"
                "SplitCam Live -> Edit Channel\n"
                "PLATFORM: Custom\n"
                f"STREAM URL: rtmp://{ip}:{RTMP_PORT}/live\n"
                f"STREAM KEY: {DEFAULT_STREAM_KEY}\n\n"
                "Tap Start Live after filling in the fields"
            )
        )

    # ---------------- Actions ----------------

    def _refresh_ips(self) -> None:
        ips = lan_ips()
        if not ips:
            primary = default_route_ip()
            ips = [primary] if primary else []
        self._ips = ips
        self.ip_box["values"] = ips
        if ips:
            self.ip_box.set(ips[0])
        self._update_url()
        self._render_hint()

    def _apply_firewall_state(self) -> None:
        if self._firewall_ok:
            self.firewall_label.configure(text="")
            self.firewall_button.pack_forget()
        else:
            self.firewall_label.configure(
                text="Port 1935 is not allowed, the phone may fail to connect ->"
            )
            self.firewall_button.pack(side=tk.RIGHT, padx=(0, 10))

    def _elevate_firewall(self) -> None:
        script = ROOT / "allow_firewall.ps1"
        command = (
            "Start-Process powershell -Verb RunAs -ArgumentList "
            f"'-NoProfile','-ExecutionPolicy','Bypass','-File','{script}'"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", command],
                capture_output=True,
                timeout=20,
            )
        except Exception as exc:
            self._apply_status(f"Cannot request administrator rights: {exc}", "error")
            return
        self._apply_status('Click "Yes" in the UAC prompt to allow port 1935', "wait")
        threading.Thread(target=self._watch_firewall, daemon=True).start()

    def _watch_firewall(self) -> None:
        for _ in range(60):
            if firewall_rule_exists():
                self._pending_firewall = True
                self._set_pending_status("Port allowed", "live")
                return
            time.sleep(1.0)

    def _update_url(self) -> None:
        ip = self.ip_box.get() or (self._ips[0] if self._ips else "PC_IP")
        self._url = f"rtmp://{ip}:{RTMP_PORT}/live"
        self.url_entry.configure(state=tk.NORMAL)
        self.url_entry.delete(0, tk.END)
        self.url_entry.insert(0, self._url)
        self.url_entry.configure(state="readonly")
        self.key_entry.configure(state=tk.NORMAL)
        self.key_entry.delete(0, tk.END)
        self.key_entry.insert(0, DEFAULT_STREAM_KEY)
        self.key_entry.configure(state="readonly")
        self._render_hint()

    def _copy_url(self) -> None:
        self._copy(self._url)

    def _copy_key(self) -> None:
        self._copy(DEFAULT_STREAM_KEY)

    def _copy(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._apply_status(f"Copied: {text}", "live")

    def _open_browser(self) -> None:
        paths = active_paths(timeout=1.0)
        path = paths[0] if paths else "live/" + DEFAULT_STREAM_KEY
        webbrowser.open(f"http://127.0.0.1:{WEBRTC_PORT}/{path}")

    def _pick_videos_for_annotation(self) -> None:
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="选择要标注的对战视频",
            filetypes=[("MP4 video", "*.mp4"), ("All files", "*.*")],
        )
        if not paths:
            return
        if self._annotating:
            self._append_log("[annotate] a job is already running", "info")
            return
        self._annotating = True
        self.annotate_button.configure(state=tk.DISABLED)
        self._append_log(
            "[annotate] queued %d video(s), output -> %s" % (len(paths), ROOT), "info"
        )
        threading.Thread(
            target=self._annotate_worker, args=(list(paths),), daemon=True
        ).start()

    def _annotate_worker(self, paths: list[str]) -> None:
        def emit(line: str, tag: str = "info") -> None:
            self._annotate_events.put(("line", line, tag))

        try:
            import battle_annotator

            battle_annotator.annotate_videos(
                paths, out_dir=ROOT, log=emit
            )
        except Exception as exc:
            emit("[annotate] failed: %s" % (exc,), "err")
        else:
            emit("[annotate] all videos finished", "resp")
        finally:
            self._annotate_events.put(("done", "", ""))

    def _drain_annotation_events(self) -> None:
        while True:
            try:
                kind, text, tag = self._annotate_events.get_nowait()
            except queue.Empty:
                return
            if kind == "done":
                self._annotating = False
                self.annotate_button.configure(state=tk.NORMAL)
                continue
            self._append_log(text, tag)

    # ---------------- Live battle OCR ----------------

    def _offer_ocr_frame(self, frame: np.ndarray) -> None:
        # Called from the viewer thread; keep at most one frame per second.
        now = time.time()
        if now - self._last_ocr_at < 1.0:
            return
        self._last_ocr_at = now
        if self._recording:
            # Save the exact frame the OCR pipeline samples, without bbox.
            self._rec_count += 1
            try:
                cv2.imwrite(
                    str(self._rec_dir / ("frame_%04d.png" % self._rec_count)), frame
                )
            except Exception:
                pass
        with self._ocr_frame_lock:
            self._ocr_frame = frame.copy()
        self._ocr_wake.set()

    def _toggle_recording(self) -> None:
        if self._recording:
            self._recording = False
            self.record_button.configure(
                text="录制", bg=PANEL_2, fg=FG,
                activebackground="#30363d", activeforeground=FG,
            )
            self._append_log(
                "[record] stopped, %d frame(s) -> %s" % (self._rec_count, self._rec_dir),
                "info",
            )
            return
        stamp = time.strftime("%Y%m%d_%H%M%S")
        out = ROOT / "recordings" / stamp
        try:
            out.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self._append_log("[record] cannot create folder: %r" % (exc,), "err")
            return
        self._rec_dir = out
        self._rec_count = 0
        self._recording = True
        self.record_button.configure(
            text="停止录制", bg=RED, fg="#ffffff",
            activebackground="#c0392b", activeforeground="#ffffff",
        )
        self._append_log("[record] saving frames (no bbox, 1 fps) -> %s" % out, "resp")

    # ---------------- 网络代理总开关（出口节点 + 虚拟网卡） ----------------

    def _chain_guard_loop(self) -> None:
        """Keep the promised chain state true without touching the proxy.

        The elevated watcher tears the whole chain down the moment the
        SOCKS backend disappears (loop protection — required). When the
        backend port answers again, this loop rebuilds the chain on its
        own, so restarting the proxy never strands the phone behind a
        stale green pill. Port-level checks only: no controller API, no
        binding, no proxy-specific calls anywhere.
        """
        while not self.stop_event.is_set():
            self.stop_event.wait(timeout=5.0)
            try:
                if self._net_busy:
                    continue
                if not self._net_intent:
                    self._off_residue_sweep()
                    continue
                port = self._find_proxy_port()
                now = time.time()
                if vpn_tun.conductor_running():
                    # Chain alive. Two honest re-checks; neither needs a UAC
                    # while the chain stays up (setup answers "already up"):
                    #  - pill gray but the promise is ON (a gate failed;
                    #    maybe the watcher just repaired transit) -> prove
                    #    again after a short cooldown;
                    #  - pill green -> re-prove it periodically so it can
                    #    never silently lie about a dead transit path.
                    # Without a backend port there is nothing to prove
                    # against (the watcher tears the chain down moments
                    # after the backend dies) — wait this tick out.
                    if port is None:
                        continue
                    now = time.time()
                    if self._net_on:
                        if now < self._net_next_proof:
                            continue
                        self._net_next_proof = now + 600.0
                    else:
                        if now < self._net_retry_after:
                            continue
                        self._net_retry_after = now + 180.0
                    self._net_launch_worker(True, port)
                    continue
                # Promised ON, chain down (the backend quit and the watcher
                # cleaned up). Show that truth while waiting, and rebuild as
                # soon as a backend answers - unless an attempt just failed,
                # in which case its back-off applies.
                if not self._net_waiting:
                    self._net_waiting = True
                    self._net_on = False
                    self._net_sync_pending = True
                    self._set_pending_status(
                        "Network proxy: waiting for the proxy backend "
                        "(click the switch to cancel)", "wait")
                    self._ocr_events.put((
                        "[net-proxy] the chain is down while the switch is on "
                        "- waiting for the proxy backend (click the switch to "
                        "cancel)", "wait"))
                if port is None or now < self._net_retry_after:
                    continue
                self._net_retry_after = now + 180.0
                self._ocr_events.put((
                    "[net-proxy] proxy backend is back - rebuilding the "
                    "chain automatically (approve the UAC prompt)", "info"))
                self._net_launch_worker(True, port)
            except Exception:  # noqa: BLE001 - the guard must never die
                continue

    def _net_startup_truth(self) -> None:
        """Set the switch from what is actually running, never from an intent.

        The app never turns the switch on by itself: after a reboot nothing
        of the chain survives, so the pill starts OFF. Two other launch
        states exist and are both told as they are:
          - the chain is still running (an earlier app window was closed
            without OFF; closing the app never tears the chain down): shown
            busy and re-proven right away, then guarded like any ON;
          - nothing runs, but a shutdown while ON left the Tailscale side
            behind (exit-node advertisement, split-DNS entries pointing at
            a resolver that no longer exists): shown OFF, and the guard's
            residue sweep removes what is left.
        The advertisement alone used to turn the pill green at launch - a
        shutdown while ON keeps it in the saved prefs across the reboot.
        """
        if exit_node.cli_path() is None:
            self._ocr_events.put(("[exit-node] tailscale CLI not found", "err"))
        chain_up = vpn_tun.tools_present() and vpn_tun.is_up()
        if not chain_up:
            return  # the default: OFF, residue (if any) is the sweep's job
        self._ocr_events.put((
            "[net-proxy] the chain is already running (left by an earlier "
            "app session) - proving it now", "info"))
        self._net_intent = True
        self._net_launch_worker(True, self._find_proxy_port())

    def _find_proxy_port(self) -> int | None:
        """SOCKS port of a live proxy backend: the saved port first, then
        the common ones. None when nothing answers."""
        saved = 0
        try:
            saved = int((load_config() or {}).get("vpn_proxy_port") or 0)
        except (TypeError, ValueError):
            saved = 0
        for candidate in ([saved] if saved else []) + list(
                vpn_tun.COMMON_PROXY_PORTS):
            if vpn_tun.proxy_alive(candidate) and vpn_tun.proxy_pid(candidate):
                return candidate
        return None

    def _net_launch_worker(self, on: bool, port: int | None) -> None:
        """Start the toggle worker; the pill is busy until it settles.

        The one and only way a worker starts. The guard used to start one
        without marking the pill busy, so its next pass five seconds later
        started another on top - a pile of workers, each asking for UAC.
        """
        self._net_busy = True
        self._net_busy_on = bool(on)
        self._net_waiting = False
        self._net_sync_pending = True
        threading.Thread(
            target=self._network_proxy_worker, args=(on, port), daemon=True
        ).start()

    def _off_residue_sweep(self) -> None:
        """While the switch is OFF, nothing of the chain may stay advertised.

        A shutdown while ON leaves no process, route or firewall rule
        behind (all session-scoped), but the Tailscale side survives the
        reboot: the exit-node advertisement sits in the client's saved
        prefs and the split-DNS entries in the tailnet keep pointing the
        phone at a PC that neither forwards nor resolves. Unelevated, and
        it stops once Tailscale has answered with everything clean.
        """
        if self._net_sweep_done or time.time() < self._net_sweep_after:
            return
        self._net_sweep_after = time.time() + 15.0
        if exit_node.cli_path() is None:
            self._net_sweep_done = True
            return
        if exit_node.device_id() is None:
            return  # Tailscale not answering yet (still starting): later
        if vpn_tun.conductor_running() or vpn_tun.legacy_tun2socks_running():
            return  # a chain is alive: not this sweep's business
        advertised = exit_node.advertising()
        ours, _msg = self._split_dns_ours()
        if ours is None:
            return  # tailnet DNS config unreadable right now: later
        if not advertised and not ours:
            self._net_sweep_done = True
            if not dns_forwarder.process_running():
                vpn_tun.clear_stale_session_files()  # bookkeeping only
            return
        if self._net_intent or self._net_busy:
            return  # the user clicked meanwhile
        # Residue found: clear it, with the pill saying so.
        self._net_busy = True
        self._net_busy_on = False
        self._net_sync_pending = True
        try:
            if advertised:
                self._ocr_events.put((
                    "[net-proxy] removing the exit-node advertisement left "
                    "over from before the last shutdown", "info"))
                ok, msg = exit_node.disable()
                self._ocr_events.put(("[exit-node] %s" % msg,
                                      "resp" if ok else "err"))
            if ours:
                self._ocr_events.put((
                    "[dns-split] removing the restricted resolvers left "
                    "over from before the last shutdown", "info"))
                self._split_dns_remove(None)
            if (not vpn_tun.conductor_running()
                    and not vpn_tun.legacy_tun2socks_running()
                    and not dns_forwarder.process_running()):
                vpn_tun.clear_stale_session_files()
        finally:
            self._net_on = False
            self._net_waiting = False
            self._net_sync_pending = True
            self._net_busy = False

    def _toggle_network_proxy(self) -> None:
        if self._net_busy:
            self._set_pending_status("Network proxy switch busy...", "wait")
            return
        if self._net_waiting:
            target = False  # promised ON with nothing to run on: this click cancels
        else:
            target = not self._net_on
        port = None
        if target:
            self._net_intent = True
            port = self._vpn_port()
            if port is None or not vpn_tun.proxy_alive(port):
                # The entry's port is dead (or empty): probe the usual
                # suspects before declaring "waiting" - the backend may
                # just have moved (clash Verge mixes in 7897).
                moved = self._find_proxy_port()
                if moved is not None:
                    self.vpn_port_var.set(str(moved))
                    save_config({"vpn_proxy_port": moved})
                    port = moved
            listening = bool(
                port is not None and vpn_tun.proxy_alive(port))
            if not listening:
                # The proxy backend is not up yet — that is fine. The
                # switch is a promise: park the pill in the waiting look and
                # let the guard loop wire the whole chain up the moment a
                # SOCKS port answers. A click meanwhile cancels it.
                self._net_waiting = True
                self._net_on = False
                self._net_sync_pending = True
                self._ocr_events.put((
                    "[net-proxy] no proxy backend listening yet - waiting; "
                    "the chain will connect automatically once it appears "
                    "(click the switch to cancel)", "info"))
                self._set_pending_status(
                    "Network proxy: waiting for the proxy backend "
                    "(click the switch to cancel)", "wait")
                return
        else:
            self._net_intent = False
        self._set_pending_status(
            "Network proxy: enabling..." if target else "Network proxy: disabling...",
            "wait")
        self._net_launch_worker(target, port)

    def _vpn_port(self) -> int | None:
        """读取输入框端口；无效时按常见端口探测本地代理并回填保存。"""
        raw = self.vpn_port_var.get().strip()
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                save_config({"vpn_proxy_port": port})
                return port
        except ValueError:
            pass
        for candidate in vpn_tun.COMMON_PROXY_PORTS:
            if vpn_tun.proxy_alive(candidate) and vpn_tun.proxy_pid(candidate):
                self.vpn_port_var.set(str(candidate))
                save_config({"vpn_proxy_port": candidate})
                return candidate
        return None

    def _tunnel_direct_domains(self) -> list[str]:
        """直连排除清单（config.json 的 tunnel_direct_domains）。

        ON 期间清单域名的解析 IP 保持物理网卡直连：进隧道的流量会丢掉
        域名，代理只能按 IP 匹配规则，把国内目标送进它的 DIRECT 规则，
        而 DIRECT 拨号按被劫持的默认路由走进虚拟网卡、被防环规则拦死
        （2026-12-06 实测：本地推理网关的国内上游全灭，会话断连）。
        """
        try:
            raw = (load_config() or {}).get("tunnel_direct_domains") or []
        except Exception:
            raw = []
        if isinstance(raw, str):
            raw = [raw]
        return [str(x).strip() for x in raw if str(x).strip()]

    def _network_proxy_worker(self, on: bool, port: int | None) -> None:
        """总开关后台线程：出口节点通告 + 虚拟网卡一起切；结果交回 _pump 主线程。"""
        errors = []
        adapter_msg = ""   # the adapter step's own verdict, for the back-off
        declined = False   # the user answered No to a UAC prompt
        direct_domains = self._tunnel_direct_domains()
        direct_pins: list[str] = []
        t0 = time.perf_counter()
        steps: list[str] = []

        def _mark(name: str, since: float) -> None:
            steps.append("%s %.1fs" % (name, time.perf_counter() - since))

        try:
            # ---- 虚拟网卡：把路由流量经分类 conductor 灌进本地 VPN 端口 ----
            if on:
                ta = time.perf_counter()
                # 直连排除清单：点击时刻新鲜解析写入 pin 文件（guard 的周期
                # re-prove 会再走一遍这里，CDN 轮换由此自然刷新；watcher
                # ~70 s 内把新 pin 补上路由）。
                direct_pins, pin_fails = vpn_tun.resolve_direct_pins(
                    direct_domains)
                if not vpn_tun.write_direct_pins_file(direct_pins):
                    self._ocr_events.put((
                        "[direct-pins] cannot write the pin file - the "
                        "watcher refresh is disabled for this session",
                        "wait"))
                if pin_fails:
                    self._ocr_events.put((
                        "[direct-pins] unresolved: %s"
                        % "; ".join(pin_fails[:4]), "wait"))
                self._ocr_events.put((
                    "[vpn-tun] requesting elevation — click Yes on the UAC "
                    "prompt (the pill stays busy until the adapter is up)",
                    "wait"))
                ok, msg = vpn_tun.setup(port or vpn_tun.DEFAULT_PROXY_PORT)
                _mark("adapter", ta)
                adapter_msg = str(msg)
                if ok:
                    self._ocr_events.put(("[vpn-tun] %s" % msg, "resp"))
                    # 手机侧 DNS：tailnet 加受限解析器（split DNS）指向本
                    # 机 Tailscale IP；无 token 则提示一次性手动步骤。
                    # split DNS 与出口节点批准互不依赖：并行跑，省掉串行
                    # 的几秒 API/CLI 往返。
                    td = time.perf_counter()

                    def _dns_side() -> None:
                        self._split_dns_apply(port or vpn_tun.DEFAULT_PROXY_PORT)

                    def _exit_side() -> None:
                        if exit_node.cli_path() is None:
                            self._ocr_events.put(
                                ("[exit-node] refused: tailscale CLI not found in PATH",
                                 "err"))
                            errors.append("exit-node: tailscale not installed")
                            return
                        ok3, msg3 = self._exit_node_enable_full()
                        if not ok3:
                            errors.append("exit-node: %s" % str(msg3)[:120])

                    workers = [
                        threading.Thread(target=_dns_side, daemon=True),
                        threading.Thread(target=_exit_side, daemon=True),
                    ]
                    for th in workers:
                        th.start()
                    # Either side may wait on a UAC prompt of its own (the
                    # IP-forwarding fallback elevates hidden, up to 90 s
                    # launcher budget) plus its own polling; join with a
                    # budget that covers a prompt the user thinks about.
                    deadline = time.time() + 150.0
                    for th in workers:
                        th.join(timeout=max(0.0, deadline - time.time()))
                    _mark("dns+exit", td)
                else:
                    # No adapter, no exit node. Advertising it anyway (the
                    # old fallback) black-holed the phone: its traffic
                    # arrived here with nothing to carry it, and the
                    # split-DNS names had no resolver. The pill stays off
                    # and says why.
                    errors.append("adapter: %s" % adapter_msg[:120])
                    declined = "UAC prompt declined" in adapter_msg
            else:
                td = time.perf_counter()
                self._split_dns_remove(port)
                ok, msg = vpn_tun.teardown()
                adapter_msg = str(msg)
                self._ocr_events.put(("[vpn-tun] %s" % msg, "resp" if ok else "err"))
                if not ok:
                    errors.append("adapter: %s" % str(msg)[:120])
                _mark("adapter", td)
                if exit_node.cli_path() is not None:
                    te = time.perf_counter()
                    ok, msg = exit_node.disable()
                    self._ocr_events.put(
                        ("[exit-node] %s" % msg, "resp" if ok else "err"))
                    if not ok:
                        errors.append("exit-node: %s" % str(msg)[:120])
                    _mark("exit-node", te)
            # ---- 验证闸门：逐项证实才算数，pill 才归位 ----
            tv = time.perf_counter()
            gate_bad: list[str] = []
            if on:
                # 本机组件逐项验活（conductor/网卡/路由/53 真应答）
                for name, ok2, detail in vpn_tun.verify_up():
                    if not ok2:
                        gate_bad.append("local:%s %s" % (name, detail))
                # 一层没过就不再往下测：后面的结果注定失败，只会把真正的
                # 原因（最靠前的那一项）淹在一串衍生噪音里。
                if not gate_bad:
                    # 出口通告 + tailnet 批准 + 本机转发
                    if exit_node.cli_path() is None:
                        gate_bad.append("exit-node: tailscale CLI not found")
                    else:
                        token = str((load_config() or {}).get(
                            "tailscale_api_token") or "").strip()
                        if not exit_node.advertising():
                            gate_bad.append("exit-node: not advertised")
                        elif not (exit_node.approved()
                                  or exit_node.enabled_via_api(token)):
                            gate_bad.append(
                                "exit-node: advertised but tailnet approval "
                                "missing")
                        if not exit_node.forwarding_enabled():
                            # An advertised exit node that carries nothing
                            # is worse than none: the phone's packets arrive
                            # here and die.
                            gate_bad.append(
                                "exit-node: IP forwarding off on the "
                                "Tailscale adapter")
                if not gate_bad:
                    # split DNS 确实在 tailnet 里
                    sd_ok, sd_msg = self._split_dns_present_check()
                    if not sd_ok:
                        gate_bad.append("split-dns: %s" % sd_msg)
                if not gate_bad:
                    # 直连排除清单：配置了域名却一条 IP 都没解析出来，或
                    # 路由表里一条 pin 都不在位 → 清单内目标在 ON 下必死，
                    # pill 不得变绿。部分在位是 CDN 轮换后的正常中间态
                    # （watcher ~70 s 补齐），如实记录、不打断。
                    if direct_domains:
                        if not direct_pins:
                            gate_bad.append(
                                "direct-pins: none resolved from %d "
                                "configured domains" % len(direct_domains))
                        else:
                            present, total, pin_note = (
                                vpn_tun.direct_pin_status(direct_pins))
                            if present == 0:
                                gate_bad.append("direct-pins: %s" % pin_note)
                            elif present < total:
                                self._ocr_events.put((
                                    "[direct-pins] partial: %s" % pin_note,
                                    "wait"))
                # Surface 真机高频访问常见外网，全 OK 才算通过；本机
                # 没起齐时跳过远测（结果注定失败，白等几分钟）。
                if gate_bad:
                    self._ocr_events.put((
                        "[net-proxy] skipping the Surface test - the local "
                        "chain is not fully up yet", "info"))
                else:
                    surf_ok, surf_msg = self._surface_verify()
                    if not surf_ok:
                        gate_bad.append("surface: %s" % surf_msg)
            else:
                # 本机残留逐项验尸；有残留 → 提权强杀一轮 → 复验
                time.sleep(2.0)  # let the killed processes actually die
                local_bad = [name for name, ok2, _ in vpn_tun.verify_down()
                             if not ok2]
                forwarding_on = (exit_node.cli_path() is not None
                                 and exit_node.forwarding_enabled())
                if local_bad or forwarding_on:
                    # Including "everything is gone except IP forwarding":
                    # the force-clean script resets it, so OFF ends exactly
                    # like a reboot (where the adapter comes up Disabled).
                    okf, msgf = vpn_tun.force_clean()
                    self._ocr_events.put((
                        "[net-proxy] force-clean: %s" % msgf,
                        "resp" if okf else "err"))
                    local_bad = [name for name, ok2, _ in
                                 vpn_tun.verify_down() if not ok2]
                gate_bad.extend("left:%s" % name for name in local_bad)
                if forwarding_on and exit_node.forwarding_enabled():
                    gate_bad.append("left:forwarding still enabled on the "
                                    "Tailscale adapter")
                # 出口通告确认摘净（最多再试两次）
                if exit_node.cli_path() is not None:
                    for _ in range(2):
                        if not exit_node.advertising():
                            break
                        ok2, msg2 = exit_node.disable()
                        self._ocr_events.put(
                            ("[exit-node] %s" % msg2,
                             "resp" if ok2 else "err"))
                    if exit_node.advertising():
                        gate_bad.append("left:exit-node still advertised")
                # split DNS 确认摘净
                dc_ok, dc_msg = self._split_dns_clean_check()
                if not dc_ok:
                    gate_bad.append("left:split-dns %s" % dc_msg)
            # ON: 每项都绿才算开。OFF: 有任何残留 pill 保持「已开启」
            # （确实还有东西活着）；全净才是真·关。
            self._net_on = (not gate_bad) if on else bool(gate_bad)
            for line in gate_bad[:4]:
                self._ocr_events.put(("[net-proxy] gate: %s" % line, "err"))
            if gate_bad:
                errors.append("gate: %s" % "; ".join(gate_bad)[:110])
            _mark("verify", tv)
            summary = "[net-proxy] %s in %.1fs (%s)" % (
                "ON" if on else "OFF", time.perf_counter() - t0,
                ", ".join(steps) or "no steps")
            self._ocr_events.put((summary, "resp"))
            # Also land the timing breakdown on disk for later analysis.
            try:
                log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "net_proxy_timing.log")
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write("%s %s | %s\n" % (
                        time.strftime("%Y-%m-%d %H:%M:%S"),
                        "ON" if on else "OFF", summary))
            except OSError:
                pass
        except Exception as exc:  # noqa: BLE001 - worker must never wedge the toggle
            self._ocr_events.put(("[net-proxy] worker crash: %r" % (exc,), "err"))
            errors.append("worker crash: %r" % (exc,))
            # Unproven either way. An ON that crashed is not on; an OFF that
            # crashed is off only if nothing of the chain is left running.
            self._net_on = (not on) and bool(
                vpn_tun.tools_present() and vpn_tun.is_up())
        finally:
            self._net_settle(on, errors, adapter_msg, declined)

    def _net_settle(self, on: bool, errors: list[str], adapter_msg: str,
                    declined: bool) -> None:
        """Worker end state: status line, guard pacing, then release the pill.

        Order matters. Every flag is written BEFORE _net_busy drops and
        _net_sync_pending rises last: the Tk thread redraws from the flags
        once it sees the pending mark, so a flag written after it would be
        a redraw nobody triggers.
        """
        now = time.time()
        declined = declined or any(
            "UAC prompt declined" in str(e) for e in errors)
        if declined:
            # An explicit No ends the promise. It used to live on and the
            # guard re-asked every three minutes until the user clicked OFF.
            self._net_intent = False
            self._ocr_events.put((
                "[net-proxy] the UAC prompt was declined - the switch "
                "returns to OFF (click the switch again to retry)", "wait"))
        if on and self._net_intent and not vpn_tun.conductor_running():
            # Promised ON, but no chain exists: wait for the proxy backend,
            # visibly, instead of showing a switch that claims nothing.
            self._net_waiting = True
            self._net_on = False
        else:
            self._net_waiting = False
        if errors:
            self._set_pending_status(
                "Network proxy: %s" % "; ".join(errors)[:140], "error")
        elif self._net_on:
            self._set_pending_status("Network proxy on", "live")
        elif self._net_waiting:
            self._set_pending_status(
                "Network proxy: waiting for the proxy backend "
                "(click the switch to cancel)", "wait")
        else:
            self._set_pending_status("Network proxy off", "info")
        if not self._net_on:
            # Off (or only waiting): whatever is still advertised is residue
            # once the intent is gone - let the guard look again.
            self._net_sweep_done = False
            self._net_sweep_after = now + 20.0
        # Pace the guard: after a failed attempt wait before the next one,
        # and re-prove a green pill periodically so it can never silently
        # lie about a dead transit path.
        self._net_retry_after = now + self._next_retry_delay(
            on, bool(errors), adapter_msg)
        self._net_next_proof = now + 600.0
        self._net_busy = False
        self._net_sync_pending = True

    def _next_retry_delay(self, on: bool, failed: bool,
                          adapter_msg: str) -> float:
        """Seconds the guard must wait before it may act after a worker.

        Zero whenever there is nothing to back off from (OFF, success, a
        declined prompt). Otherwise by cause: a proxy that answers the port
        check but cannot carry a request gets short, growing waits (it may
        just be starting up); anything else gets three minutes, so a
        persistent failure costs one UAC prompt per three minutes at most.
        """
        if not on or not failed or "UAC prompt declined" in adapter_msg:
            self._net_fail_streak = 0
            return 0.0
        self._net_fail_streak += 1
        if adapter_msg.startswith("refused:"):
            return min(30.0 * self._net_fail_streak, 180.0)
        return 180.0

    def _split_dns_apply(self, port: int | None) -> None:
        """开启侧：把受限解析器写进 tailnet（有 token 走 API）。"""
        token = str((load_config() or {}).get("tailscale_api_token") or "").strip()
        resolver_ip = dns_forwarder.tailscale_ipv4()
        if not token:
            self._ocr_events.put((
                "[dns-split] no API token — phone YouTube needs the one-time "
                "admin-console step (DNS_SETUP.md): restricted nameserver "
                f"{resolver_ip or '100.x.y.z (tailscale ip -4)'} for the "
                "Google/YouTube domains, Use with exit node ON", "err"))
            return
        ok, msg = tailscale_dns.apply_split_dns(
            token, dns_forwarder.proxy_dns_domains(), resolver_ip or "", port)
        self._ocr_events.put(("[dns-split] %s" % msg, "resp" if ok else "err"))

    def _split_dns_remove(self, port: int | None) -> None:
        """关闭侧：摘掉本机添加的受限解析器，手机回落自身 DNS。"""
        token = str((load_config() or {}).get("tailscale_api_token") or "").strip()
        if not token:
            self._ocr_events.put((
                "[dns-split] note: if you added the restricted nameserver "
                "manually, remove it in the admin console (see DNS_SETUP.md)",
                "info"))
            return
        ok, msg = tailscale_dns.remove_split_dns(
            token, dns_forwarder.proxy_dns_domains(),
            dns_forwarder.tailscale_ipv4() or "", port)
        self._ocr_events.put(("[dns-split] %s" % msg, "resp" if ok else "err"))

    def _surface_verify(self) -> tuple[bool, str]:
        """让 Surface 真机高频访问常见外网；全打通才返回 True。

        验证器是部署在 Surface 上的常驻小服务（开机自启），它先把
        exit node 指到本机再真实发起 HTTP 请求——所以这个闸门测的就
        是手机/平板实际走的那条链路，不是本机自测。
        """
        base = str((load_config() or {}).get("surface_verifier_url")
                   or SURFACE_VERIFIER_URL).rstrip("/")
        # 直连验证器：显式清空代理（系统代理是 CFW 时，100.x 目标走
        # 7890 会死——CFW 转不进 Tailscale 网段）。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # 等验证器活着（Surface 可能刚开机，计划任务启动要几秒）
        ping_ok = False
        deadline = time.time() + 30.0
        while time.time() < deadline:
            try:
                with opener.open(base + "/ping", timeout=4) as resp:
                    if resp.status == 200:
                        ping_ok = True
                        break
            except Exception:  # noqa: BLE001 - unreachable until it is not
                time.sleep(2.0)
        if not ping_ok:
            return False, ("verifier unreachable (is the Surface on? did "
                           "the ChainVerifier task deploy?)")
        # /check 立即返回，浏览在验证器后台跑，结果从 /result 轮询拉。
        kick_epoch = int(time.time())
        try:
            with opener.open(base + "/check?rounds=2", timeout=10) as resp:
                json.loads(resp.read(4096).decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            return False, "check kick failed: %r" % (str(exc)[:80],)
        data = None
        deadline = time.time() + 300.0
        while time.time() < deadline:
            time.sleep(3.0)
            try:
                with opener.open(base + "/result", timeout=6) as resp:
                    data = json.loads(
                        resp.read(262144).decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001 - transient, keep polling
                continue
            if (isinstance(data, dict) and data.get("ok") is not None
                    and int(data.get("epoch") or 0) >= kick_epoch - 2):
                break
            data = None
        if not isinstance(data, dict):
            return False, "no verifier result within 300s"
        results = data.get("results") or []
        bad = [r for r in results if not r.get("ok")]
        # 打通=每个请求都拿到了 HTTP 状态（链路全通）；4xx/5xx 是站点
        # 拒绝节点共享 IP（机器人盾），单独标注不算链路失败。
        blocked = sorted({str(r.get("site")) for r in results
                          if r.get("ok") and int(r.get("status") or 0) >= 400})
        if data.get("ok") and not bad:
            if blocked:
                return True, ("%d requests all answered; content-blocked "
                              "by site: %s" % (len(results),
                                               ", ".join(blocked)[:70]))
            return True, "%d requests all ok" % len(results)
        names = sorted({str(r.get("site")) for r in bad})
        return False, "%d/%d unreachable: %s" % (
            len(bad), len(results), ", ".join(names)[:110])

    def _split_dns_ours(self) -> tuple[list[str] | None, str]:
        """Split-DNS entries that point at this PC's Tailscale IP.

        Returns (list of domain keys, message); the list is None when the
        tailnet config could not be read at all (API down, token bad) — the
        caller must treat that as "unknown", never as "clean".
        """
        token = str((load_config() or {}).get(
            "tailscale_api_token") or "").strip()
        if not token:
            return [], "no token — entries unmanaged"
        resolver_ip = (dns_forwarder.tailscale_ipv4() or "").lower()
        cfg, msg = tailscale_dns.get_dns_configuration(token)
        if cfg is None:
            return None, "config unreadable (%s)" % msg[:60]
        split = cfg.get("splitDNS") or {}
        ours = [
            str(key) for key, value in split.items()
            if isinstance(value, list) and value and resolver_ip and all(
                isinstance(r, dict)
                and str(r.get("address", "")).lower() == resolver_ip
                for r in value)
        ]
        return ours, ("%d entries" % len(ours)) if ours else "clean"

    def _split_dns_present_check(self) -> tuple[bool, str]:
        """开启侧：确认 tailnet 里有指向本机的受限解析器条目。"""
        ours, msg = self._split_dns_ours()
        if ours is None:
            return False, msg
        if not ours:
            return False, "no restricted entries point at this PC"
        return True, msg

    def _split_dns_clean_check(self) -> tuple[bool, str]:
        """关闭侧：确认 tailnet 里已经没有指向本机的受限解析器条目。"""
        ours, msg = self._split_dns_ours()
        if ours is None:
            return False, msg
        if ours:
            return False, "%d entries remain" % len(ours)
        return True, msg

    def _exit_node_enable_full(self) -> tuple[bool, str]:
        """开启出口通告并补齐转发/批准（原出口节点按钮的完整流程）。"""
        ok, msg = exit_node.enable()
        if not ok:
            self._ocr_events.put(("[exit-node] %s" % msg, "err"))
            return False, msg
        self._ocr_events.put(("[exit-node] %s" % msg, "resp"))

        # Fallback only: the pill's elevated setup script already turns
        # forwarding on (one UAC covers both). This covers the chain being
        # up while the Tailscale adapter was re-created with forwarding off
        # (Tailscale restarted mid-session). Same structured elevation
        # markers as every other UAC: a declined prompt is known at once,
        # whatever language Windows speaks.
        forwarding_note = ""
        if not exit_node.forwarding_enabled():
            script = exit_node.write_forwarding_script()
            if script:
                okf, outf = vpn_tun._elevate_nowait(script, [])
                if vpn_tun._elevation_refused(outf):
                    forwarding_note = "UAC prompt declined"
                else:
                    deadline = time.time() + 30
                    while time.time() < deadline:
                        if exit_node.forwarding_enabled():
                            break
                        time.sleep(1.0)
                    if not exit_node.forwarding_enabled():
                        forwarding_note = (
                            "elevated helper ran but Forwarding still reads "
                            "Disabled")
            else:
                forwarding_note = "cannot write elevation script"
        if forwarding_note:
            self._ocr_events.put(
                ("[exit-node] IP forwarding not confirmed: %s" % forwarding_note, "err"))
            return False, "forwarding: %s" % forwarding_note

        token = str((load_config() or {}).get("tailscale_api_token") or "").strip()
        if token:
            # PrimaryRoutes is always empty for exit-node devices (Tailscale
            # quirk), so the old CLI-only check returned False forever and
            # burned an approve POST plus an 8x1s poll on every ON. Ask the
            # API's enabled-routes instead; both helpers cache on success.
            already = exit_node.approved() or exit_node.enabled_via_api(token)
            if not already:
                ok2, msg2 = exit_node.approve_via_api(token)
                self._ocr_events.put(("[exit-node] %s" % msg2, "resp" if ok2 else "err"))
                if not exit_node.approved():
                    exit_node.enabled_via_api(token)
                    if not exit_node.approved():
                        time.sleep(2.0)
                        exit_node.enabled_via_api(token)

        if exit_node.approved():
            self._ocr_events.put(
                ("[exit-node] approved — R machines can select this PC", "resp"))
        else:
            self._ocr_events.put(
                ("[exit-node] advertised — awaiting admin-console approval", "wait"))
        return True, "exit node advertised"

    def _ocr_loop(self) -> None:
        recognizer = None
        # detect() 是全核 CPU OCR（RapidOCR det+rec），逐帧全速跑会把整台
        # 机器吃满，Tk 预览和浏览器 CF 求解器都会被饿死。战斗检测只需要
        # 秒级节奏，限制两次检测的最小间隔。
        min_interval = 0.7
        last = 0.0
        while not self.stop_event.is_set():
            remaining = min_interval - (time.time() - last)
            if remaining > 0:
                self._ocr_wake.wait(timeout=remaining)
            self._ocr_wake.clear()
            with self._ocr_frame_lock:
                frame = self._ocr_frame
                self._ocr_frame = None
            if frame is None:
                self._ocr_wake.wait(timeout=0.5)
                self._ocr_wake.clear()
                continue
            last = time.time()
            try:
                if recognizer is None:
                    from battle_annotator import BattleRecognizer

                    recognizer = BattleRecognizer(log=lambda _line: None)
                result = recognizer.detect(frame)
            except Exception as exc:
                self._ocr_events.put(("[ocr] recognition failed: %r" % (exc,), "err"))
                time.sleep(1.0)
                continue
            self._update_battle_state(result)

    def _update_battle_state(self, result: dict) -> None:
        if result.get("battle"):
            self._battle_hits += 1
            self._idle_hits = 0
            if (result.get("name") or {}).get("box") and (result.get("clan") or {}).get("box"):
                self._live_pair = {"name": result["name"], "clan": result["clan"]}
                self._live_pair_at = time.time()
        else:
            self._idle_hits += 1
            self._battle_hits = 0

        if not self._battle_active and self._battle_hits >= 2:
            self._battle_active = True
            name = ((result.get("name") or {}).get("text") or "").strip()
            clan = ((result.get("clan") or {}).get("text") or "").strip()
            split = " [split-screen]" if result.get("split_offset") else ""
            self._ocr_events.put(
                ("[battle] opponent: %s / %s%s" % (name or "?", clan or "-", split), "resp")
            )
            if name:
                self._start_deck_lookup(name, clan)
            else:
                self._ocr_events.put(
                    ("[battle] opponent name not recognised, deck lookup skipped", "err")
                )
        elif self._battle_active and self._idle_hits >= 2:
            self._battle_active = False
            self._live_pair = None
            self._ocr_events.put(("[battle] finished", "info"))

    @staticmethod
    def _player_tag(text: str) -> str:
        value = (text or "").strip().upper().replace(" ", "")
        has_hash = value.startswith("#")
        if has_hash:
            value = value[1:]
        if not 3 <= len(value) <= 12:
            return ""
        if not set(value) <= set("0289PYLQGRJCUV"):
            return ""
        # Without "#" a short string is more likely an OCR name than a tag.
        if not has_hash and len(value) < 6:
            return ""
        return "#" + value

    @staticmethod
    def _usable_clan(clan: str) -> str:
        value = (clan or "").strip()
        if value in {"", "无部落", "無部落", "无", "無", "-"}:
            return ""
        return value

    # OCR 偶尔把对手打出的卡名读成对手名字（放蝙蝠时把"蝙蝠"当成名字），
    # 这些名字不发起查询。主表是 card_names_i18n.json（RoyaleAPI 官方多语言
    # 卡名，全量 120 张 × 游戏全部 21 种语言，2338 个名字）。全等匹配，真名
    # 带后缀（如"蝙蝠侠"）不受影响；代价是真名恰好撞上某种语言卡名的对手
    # 会被跳过（比如英文玩家叫 Knight）。
    # 数据文件加载失败时用下面这份中文兜底表。
    _CARD_NAME_TRAPS = frozenset({
        "蝙蝠", "亡灵", "骷髅", "哥布林", "投矛手", "哥布林飞桶", "弓箭手",
        "火枪手", "迷你皮卡", "皮卡超人", "骑士", "巨人", "女武神", "飞龙宝宝",
        "法师", "女巫", "骷髅军团", "炸弹人", "火球", "箭矢", "小闪电",
        "闪电", "滚木", "雪球", "火箭", "冰冻", "气球兵", "野猪骑士",
        "熔岩猎犬", "矿工", "渔夫", "猎人", "皇家幽灵", "超级骑士",
        "皇家巨人", "戈仑石人", "王子", "黑暗王子", "骷髅飞龙", "凤凰",
        "亡灵大军", "哥布林小屋", "骷髅墓碑", "加农炮", "特斯拉",
        "地狱之塔", "炸弹塔", "烈焰精灵", "冰雪精灵", "电击法术",
    })

    # card_names_i18n.json 里每个卡条目的语言字段（游戏支持的全部语言）。
    _TRAP_LANG_FIELDS = (
        "en", "fr", "de", "es", "it", "nl", "no", "tr", "jp", "kr", "ru",
        "ar", "pt", "cn", "cnt", "fa", "id", "ms", "th", "fi", "vi",
    )

    def _load_card_name_traps(self) -> frozenset:
        """全部语言的官方卡名，并上内置中文兜底表。"""
        names = set(self._CARD_NAME_TRAPS)
        try:
            path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "card_names_i18n.json")
            with open(path, encoding="utf-8") as handle:
                cards = json.load(handle)
            for entry in cards.values():
                for field in self._TRAP_LANG_FIELDS:
                    value = str(entry.get(field) or "").strip()
                    if value:
                        names.add(value)
        except Exception:
            pass
        return frozenset(names)

    def _start_deck_lookup(self, name: str, clan: str) -> None:
        if self._lookup_busy:
            return
        if (name or "").strip() in self._card_name_traps:
            return
        # 同一个名字已经查到完整卡组就不重查（战斗检测抖动会重复触发边沿）。
        try:
            if self.quick_view is not None:
                snap = self.quick_view.snapshot()
                if snap["decks"] and snap["name"] == name:
                    return
        except Exception:
            pass
        self._lookup_busy = True
        threading.Thread(
            target=self._lookup_deck_worker,
            args=(name, self._usable_clan(clan)),
            daemon=True,
        ).start()

    def _ensure_browser_service(self, port: str) -> None:
        if self._server_running:
            return
        self._browser_send("SERVER START " + port)
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                    "http://127.0.0.1:%s/health" % port, timeout=1
                ):
                    return
            except Exception:
                time.sleep(0.5)
        raise RuntimeError("browser API did not start on port %s" % port)

    def _lookup_deck_worker(self, name: str, clan: str) -> None:
        try:
            # Show the recognised name right away; the deck area shows the
            # streamed lookup stages until the lookup succeeds or fails.
            if self.quick_view is not None:
                self.quick_view.update(
                    {"matched": {"name": name, "clan": {}}, "deck": {"cards": []},
                     "status": "正在查询…"}
                )
            port = self.port_var.get().strip() or "8765"
            self._ensure_browser_service(port)
            direct = bool(
                getattr(self, "direct_lookup_var", None) and self.direct_lookup_var.get()
            )
            tag = self._player_tag(name)
            query = {}
            if tag:
                query["tag"] = tag
            else:
                query["name"] = name
                if clan:
                    query["clan"] = clan
            if direct:
                query["human"] = "0"
                query["direct"] = "1"
            url = "http://127.0.0.1:%s/royaleapi/deck/?%s" % (
                port,
                urllib.parse.urlencode(query),
            )
            label = tag or (name if not clan else "%s / %s" % (name, clan))
            mode = "tag" if tag else "name"
            self._ocr_events.put(
                ("[deck] %s lookup: %s" % (mode, label), "info")
                if not direct
                else ("[deck] %s direct lookup: %s" % (mode, label), "info")
            )

            def _show_status(text):
                # 流式进度：速览页名字下面跟着换阶段文字。
                if self.quick_view is not None and text:
                    self.quick_view.update(
                        {"matched": {"name": name, "clan": {}},
                         "deck": {"cards": []}, "status": text}
                    )

            try:
                # The API streams NDJSON: one {"status": ...} line per stage,
                # the full result as the last line.
                payload = None
                with urllib.request.urlopen(url, timeout=180) as response:
                    for raw in response:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        if "status" in obj and "ok" not in obj:
                            _show_status(str(obj.get("status") or ""))
                            continue
                        payload = obj
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                try:
                    detail = json.loads(body).get("error") or body
                except ValueError:
                    detail = body
                raise RuntimeError("API %s: %s" % (exc.code, detail)) from None
            if payload is None:
                raise RuntimeError("查询流没有返回结果")
            if not payload.get("ok", True):
                raise RuntimeError(payload.get("error") or "deck lookup failed")
            if self.quick_view is not None:
                self.quick_view.update(payload)
            deck = payload.get("deck") or {}
            raw_cards = deck.get("cards") if isinstance(deck, dict) else deck
            cards = ", ".join(
                str(card.get("name", "")) if isinstance(card, dict) else str(card)
                for card in (raw_cards or [])
            )
            self._ocr_events.put(("[deck] %s" % (cards or "no deck"), "resp"))
        except Exception as exc:
            self._ocr_events.put(("[deck] %s" % (exc,), "err"))
            # 查询失败也让速览页说出来，而不是整场挂着“查询中”。
            if self.quick_view is not None:
                self.quick_view.update(
                    {"matched": {"name": name, "clan": {}},
                     "deck": {"cards": []}, "status": "查询失败"}
                )
        finally:
            self._lookup_busy = False

    def _drain_ocr_events(self) -> None:
        while True:
            try:
                text, tag = self._ocr_events.get_nowait()
            except queue.Empty:
                return
            self._append_log(text, tag)

    def _restart_server(self) -> None:
        def work() -> None:
            self._set_pending_status("Restarting receiver...", "wait")
            try:
                self.server.restart()
            except Exception as exc:
                self._set_pending_status(f"Restart failed: {exc}", "error")
                return
            self._set_pending_status("Waiting for phone stream...", "wait")
            self._pending_hint = True

        threading.Thread(target=work, daemon=True).start()

    def _stop_browser(self) -> None:
        proc, self._browser = self._browser, None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
                proc.wait(timeout=3)
        except Exception:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()

    def _on_close(self) -> None:
        self.stop_event.set()
        if self.quick_view is not None:
            self.quick_view.stop()
        self._stop_browser()
        self.server.stop()
        self.root.destroy()


def main() -> None:
    # Single instance, enforced by a named Windows mutex: two app processes
    # each ran their own guard loop and worker, raced teardown/setup against
    # each other and (with duplicated watchers) helped black-hole the
    # machine's networking until reboot. The lock lives for the process
    # lifetime; the OS releases it on exit or crash.
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False,
                                        "CrDeckBasInspector_SingleInstance")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(
            None, "CrDeckBasInspector 已在运行（请使用已打开的窗口）。\n"
                  "为避免两个实例互相打架导致断网，本次启动直接退出。",
            "已在运行", 0x40)
        return
    root = tk.Tk()
    CrDeckInspectorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
