#!/usr/bin/env python3
"""
Yeelight Daemon - 保持 TCP 长连接，支持效果中断

使用方式:
1. 启动 daemon: python3 yeelight-daemon.py --ip <设备IP> &
2. 发送命令: echo '{"state": "done"}' | nc -U /tmp/yeelight.sock
"""

import socket
import select
import errno
import json
import base64
import dataclasses
import time
import math
import random
import argparse
import sys
import os
import signal
import struct
import threading

import config as app_config
import cursor_plan
import minimax
import deepseek

# ============================================================================
# 配置
# ============================================================================

DEFAULT_IP = None  # 必须通过 --ip 参数或配置文件指定
DEFAULT_PORT = 55443
SOCKET_PATH = "/tmp/yeelight.sock"
ROWS, COLS = 5, 20

# 连接设备与断线重连策略
CONNECT_TIMEOUT = 5.0          # connect() / send() 的 socket 超时
READER_POLL = 1.0              # reader 线程轮询可读的间隔（用 select，不改 socket 超时）
# 退避：整机断网时曾每秒重连一次、刷出三万多行日志（占全日志 69%）。
# 失败后指数退避，避免无谓重试和日志洪泛。
RECONNECT_BACKOFF_BASE = 1.0        # 一般错误
RECONNECT_BACKOFF_TIMEOUT_BASE = 2.0  # 设备不应答（ETIMEDOUT）
RECONNECT_BACKOFF_NET_BASE = 5.0      # 没路由（ENETUNREACH/EHOSTUNREACH），整机断网
RECONNECT_BACKOFF_MAX = 60.0          # 退避上限
RECONNECT_LOG_INTERVAL = 30.0         # 失败日志限流窗口（秒）
SEND_MAX_RETRY_WAIT = 3.0             # 单次调用内最多等这么久再重试

# Unix socket 服务端参数
# LISTEN_BACKLOG: 连接队列深度。Claude Code 的 hook 会在短时间内连发多条命令，
#   队列太浅会直接 ECONNREFUSED，而客户端静默吞掉异常，命令就这么丢了。
LISTEN_BACKLOG = 64
# CLIENT_TIMEOUT: 单个客户端的读写超时。accept() 返回的 socket 是阻塞的，
#   不继承监听 socket 的超时 —— 不设超时的话，一个「连上但不发数据」的客户端
#   会永久占住单线程的 accept 循环，整个 daemon 卡死。
CLIENT_TIMEOUT = 2.0


def log(msg, level="INFO"):
    """写一条带时间戳的日志到 stderr。

    全部诊断日志一律走 stderr 并立即 flush：
    - stdout 是块缓冲的，launchd 重定向到文件时会攒在 8KB 缓冲里，
      导致日志 mtime 停滞、内容与 stderr 交错乱序；
    - 没有时间戳的话，事后排查「哪一次断网」只能靠行数推测。
    """
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} [{level}] {msg}", file=sys.stderr, flush=True)


# 所有可用的效果状态
def blend_grids(a, b, alpha):
    """按 alpha（0..1）线性混合两帧像素；alpha=0 返回 a，alpha=1 返回 b"""
    alpha = max(0.0, min(1.0, alpha))
    if alpha <= 0:
        return list(a)
    if alpha >= 1:
        return list(b)
    inv = 1.0 - alpha
    return [tuple(int(x * inv + y * alpha) for x, y in zip(pa, pb))
            for pa, pb in zip(a, b)]


VALID_STATES = [
    "start", "thinking", "done", "wait", "interrupt",
    "complete", "end", "off", "minimax",
]

# ============================================================================
# 3x5 字体
# ============================================================================

FONT_3X5 = {
    '0': [[1,1,1],[1,0,1],[1,0,1],[1,0,1],[1,1,1]],
    '1': [[0,1,0],[1,1,0],[0,1,0],[0,1,0],[1,1,1]],
    '2': [[1,1,1],[0,0,1],[1,1,1],[1,0,0],[1,1,1]],
    '3': [[1,1,1],[0,0,1],[1,1,1],[0,0,1],[1,1,1]],
    '4': [[1,0,1],[1,0,1],[1,1,1],[0,0,1],[0,0,1]],
    '5': [[1,1,1],[1,0,0],[1,1,1],[0,0,1],[1,1,1]],
    '6': [[1,1,1],[1,0,0],[1,1,1],[1,0,1],[1,1,1]],
    '7': [[1,1,1],[0,0,1],[0,0,1],[0,0,1],[0,0,1]],
    '8': [[1,1,1],[1,0,1],[1,1,1],[1,0,1],[1,1,1]],
    '9': [[1,1,1],[1,0,1],[1,1,1],[0,0,1],[1,1,1]],
    'A': [[1,1,1],[1,0,1],[1,1,1],[1,0,1],[1,0,1]],
    'B': [[1,1,0],[1,0,1],[1,1,0],[1,0,1],[1,1,0]],
    'C': [[1,1,1],[1,0,0],[1,0,0],[1,0,0],[1,1,1]],
    'D': [[1,1,0],[1,0,1],[1,0,1],[1,0,1],[1,1,0]],
    'E': [[1,1,1],[1,0,0],[1,1,0],[1,0,0],[1,1,1]],
    'F': [[1,1,1],[1,0,0],[1,1,0],[1,0,0],[1,0,0]],
    'G': [[1,1,1],[1,0,0],[1,0,1],[1,0,1],[1,1,1]],
    'H': [[1,0,1],[1,0,1],[1,1,1],[1,0,1],[1,0,1]],
    'I': [[1,1,1],[0,1,0],[0,1,0],[0,1,0],[1,1,1]],
    'J': [[1,1,1],[0,1,0],[0,1,0],[1,1,0],[1,0,0]],
    'K': [[1,0,1],[1,0,1],[1,1,0],[1,0,1],[1,0,1]],
    'L': [[1,0,0],[1,0,0],[1,0,0],[1,0,0],[1,1,1]],
    'M': [[1,0,1],[1,1,1],[1,0,1],[1,0,1],[1,0,1]],
    'N': [[1,0,1],[1,1,1],[1,1,1],[1,1,1],[1,0,1]],
    'O': [[1,1,1],[1,0,1],[1,0,1],[1,0,1],[1,1,1]],
    'P': [[1,1,1],[1,0,1],[1,1,1],[1,0,0],[1,0,0]],
    'Q': [[1,1,1],[1,0,1],[1,0,1],[1,1,1],[0,1,1]],
    'R': [[1,1,1],[1,0,1],[1,1,0],[1,0,1],[1,0,1]],
    'S': [[1,1,1],[1,0,0],[1,1,1],[0,0,1],[1,1,1]],
    'T': [[1,1,1],[0,1,0],[0,1,0],[0,1,0],[0,1,0]],
    'U': [[1,0,1],[1,0,1],[1,0,1],[1,0,1],[1,1,1]],
    'V': [[1,0,1],[1,0,1],[1,0,1],[1,0,1],[0,1,0]],
    'W': [[1,0,1],[1,0,1],[1,0,1],[1,1,1],[1,0,1]],
    'X': [[1,0,1],[1,0,1],[0,1,0],[1,0,1],[1,0,1]],
    'Y': [[1,0,1],[1,0,1],[0,1,0],[0,1,0],[0,1,0]],
    'Z': [[1,1,1],[0,0,1],[0,1,0],[1,0,0],[1,1,1]],
    ' ': [[0,0,0],[0,0,0],[0,0,0],[0,0,0],[0,0,0]],
    '.': [[0,0,0],[0,0,0],[0,0,0],[0,0,0],[1,0,0]],
    '!': [[0,1,0],[0,1,0],[0,1,0],[0,0,0],[0,1,0]],
}

# ============================================================================
# 工具函数
# ============================================================================

def hsv_to_rgb(h, s, v):
    if s == 0:
        return int(v*255), int(v*255), int(v*255)
    i = int(h * 6)
    f = (h * 6) - i
    p = v * (1 - s)
    q = v * (1 - s * f)
    t = v * (1 - s * (1 - f))
    i %= 6
    if i == 0: return int(v*255), int(t*255), int(p*255)
    if i == 1: return int(q*255), int(v*255), int(p*255)
    if i == 2: return int(p*255), int(v*255), int(t*255)
    if i == 3: return int(p*255), int(q*255), int(v*255)
    if i == 4: return int(t*255), int(p*255), int(v*255)
    return int(v*255), int(p*255), int(q*255)

def render_centered(text, color, grid=None):
    if grid is None:
        grid = [(0,0,0)] * 100
    char_width = 3
    char_gap = 1
    total_width = len(text) * char_width + (len(text) - 1) * char_gap
    start_col = (20 - total_width) // 2

    col = start_col
    for ch in text:
        if ch in FONT_3X5:
            for row_idx, row_data in enumerate(FONT_3X5[ch]):
                phys_row = 4 - row_idx
                for bit_idx, val in enumerate(row_data):
                    if val:
                        px_col = col + bit_idx
                        if 0 <= px_col < 20:
                            idx = phys_row * 20 + px_col
                            grid[idx] = color
        col += char_width + char_gap
    return grid

def render_centered_with_bg(text, text_color, bg_color):
    grid = [bg_color] * 100
    char_width = 3
    char_gap = 1
    total_width = len(text) * char_width + (len(text) - 1) * char_gap
    start_col = (20 - total_width) // 2

    col = start_col
    for ch in text:
        if ch in FONT_3X5:
            for row_idx, row_data in enumerate(FONT_3X5[ch]):
                phys_row = 4 - row_idx
                for bit_idx, val in enumerate(row_data):
                    if val:
                        px_col = col + bit_idx
                        if 0 <= px_col < 20:
                            idx = phys_row * 20 + px_col
                            grid[idx] = text_color
        col += char_width + char_gap
    return grid

# ============================================================================
# Yeelight 连接 (长连接)
# ============================================================================

class YeelightDaemon:
    def __init__(self, ip, port=55443, instance=0, shared=1,
                 minimax_enabled=False,
                 minimax_api_base=minimax.DEFAULT_API_BASE,
                 minimax_api_key="",
                 minimax_poll_interval=minimax.POLL_INTERVAL_DEFAULT,
                 takeover_delay=minimax.TAKEOVER_DELAY_DEFAULT,
                 deepseek_enabled=False,
                 deepseek_api_base=deepseek.DEFAULT_API_BASE,
                 deepseek_api_key="",
                 deepseek_poll_interval=deepseek.POLL_INTERVAL_DEFAULT,
                 deepseek_alternate_interval=deepseek.ALTERNATE_INTERVAL_DEFAULT,
                 deepseek_state_path="",
                 rotation_interval=10,
                 transition_frames=3,
                 cursor_enabled=False,
                 cursor_api_base=cursor_plan.DEFAULT_API_BASE,
                 cursor_access_token="",
                 cursor_state_db="",
                 cursor_poll_interval=cursor_plan.POLL_INTERVAL_DEFAULT,
                 cursor_alternate_interval=cursor_plan.ALTERNATE_INTERVAL_DEFAULT,
                 cursor_proxy=""):
        self.ip = ip
        self.port = port
        self.instance = instance  # 实例编号 (0=不显示, 1-20=显示位置)
        self.shared = max(1, shared)  # 同时连接此设备的 daemon 数量，用于分摊命令配额
        self.sock = None
        self.running = True
        self.interrupted = False  # 全局停止标志（只由 stop() 置位）
        self.effect_thread = None  # 当前效果线程
        self.effect_state = None   # 当前效果对应的状态（用于去重）
        # 每个效果有自己的「世代号」：启动新效果就 +1，旧效果发现世代对不上
        # 就自行退出。这样新效果不会因为共享布尔量被重置而「复活」旧效果。
        self._effect_gen = 0
        self._effect_tls = threading.local()
        self.command_count = 0
        self.last_command_time = 0
        self.lock = threading.Lock()  # 保护 socket 操作
        self.command_lock = threading.Lock()  # 串行化命令处理（可能来自多个客户端线程）
        self.reader_thread = None  # 后台读取线程，防止设备 send buffer 填满导致假死
        # 断线重连退避状态
        self._failure_count = 0        # 连续失败次数
        self._backoff_delay = 0.0      # 当前退避时长（秒）
        self._next_connect_at = 0.0    # 这个时刻之前不再尝试连接
        self._last_failure_log_at = 0.0  # 上次打失败日志的时刻（用于限流）
        self._suppressed_failures = 0  # 被日志限流省略的失败次数
        # 命令间隔：默认 1 秒（每秒 1 命令 = 60/分钟）。
        # 共享模式下按 daemon 数量均分：shared=2 → 每 2 秒 1 命令（30/分钟）
        self.command_interval = float(self.shared)

        # ===== MiniMax 配额条 =====
        self.minimax_enabled = minimax_enabled and bool(minimax_api_key)
        self.minimax_api_base = minimax_api_base
        self.minimax_api_key = minimax_api_key
        self.minimax_poll_interval = minimax_poll_interval
        self.takeover_delay = takeover_delay
        self.display_thread = None              # 显示线程（轮播两个页面）
        self.minimax_snapshot = None             # 最近一次成功拉到的配额快照（缓存）
        self.last_minimax_rendered = None        # 最近一次画出的 MiniMax 页
        self.last_minimax_reset_fill = None      # 最近一次画出的重置倒计时列数
        self.display_needs_repaint = True        # 效果抢过屏幕后置位
        self.minimax_last_fetch_at = 0.0         # 最近一次尝试拉取的时间戳
        self.last_effect_finished_at = time.time()  # 启动后立即允许显示

        # ===== DeepSeek 余额页 =====
        self.deepseek_enabled = deepseek_enabled and bool(deepseek_api_key)
        self.deepseek_api_base = deepseek_api_base
        self.deepseek_api_key = deepseek_api_key
        self.deepseek_poll_interval = deepseek_poll_interval
        self.deepseek_alternate_interval = deepseek_alternate_interval
        self.rotation_interval = rotation_interval
        self.transition_frames = max(0, int(transition_frames))
        self.transition = None
        self.deepseek_tracker = None
        if self.deepseek_enabled:
            state_path = deepseek_state_path or os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "deepseek_state.json")
            self.deepseek_tracker = deepseek.SpendTracker(state_path)
        self.direct_mode_ready = False
        self.deepseek_balance = None
        self.deepseek_spend = 0.0
        self.deepseek_last_fetch_at = 0.0
        self.page = "minimax"
        self.page_started_at = time.time()
        self.deepseek_subpage = 0
        self.deepseek_subpage_started_at = time.time()
        self.last_deepseek_rendered = None

        # ===== Cursor 套餐余量页 =====
        self.cursor_api_base = cursor_api_base
        self.cursor_access_token = cursor_access_token or ""
        self.cursor_refresh_token = ""
        self.cursor_poll_interval = cursor_poll_interval
        self.cursor_alternate_interval = cursor_alternate_interval
        self.cursor_proxy = cursor_proxy or ""
        self.cursor_state_db = cursor_state_db or ""
        if cursor_enabled and not self.cursor_access_token:
            try:
                access, refresh = cursor_plan.read_local_tokens(cursor_state_db or None)
            except cursor_plan.CursorError as e:
                log("Cursor page disabled: %s" % e)
                access, refresh = "", ""
            self.cursor_access_token = access
            self.cursor_refresh_token = refresh
        if cursor_enabled and not self.cursor_access_token:
            log("Cursor page disabled (not signed in to Cursor)")
        self.cursor_enabled = cursor_enabled and bool(self.cursor_access_token)
        self.cursor_used = 0.0
        self.cursor_remaining = None
        self.cursor_last_fetch_at = 0.0
        self.cursor_subpage = 0
        self.cursor_subpage_started_at = time.time()
        self.last_cursor_rendered = None

    def mark_instance(self, grid, color=(255, 200, 50)):
        """在 grid 上标记实例编号（土豪金像素）

        实例编号 1-5，标记在最右边列从上到下：
        1 = 最右上角 (pixel 99, row 4)
        2 = 右上角往下 (pixel 79, row 3)
        3 = pixel 59 (row 2)
        4 = pixel 39 (row 1)
        5 = 最右下角 (pixel 19, row 0)
        """
        if self.instance < 1 or self.instance > 5:
            return grid

        # 最右边列：从上往下
        # row 4 → pixel 99, row 3 → pixel 79, row 2 → pixel 59, row 1 → pixel 39, row 0 → pixel 19
        pixel_index = 99 - (self.instance - 1) * 20
        if 0 <= pixel_index <= 99:
            grid[pixel_index] = color

        return grid

    def connect(self):
        """连接设备。失败时记录退避，返回 False（不会抛异常）。"""
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(CONNECT_TIMEOUT)
            sock.connect((self.ip, self.port))
        except Exception as e:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            # 不能留下半成品 socket，否则 send_command 里的 `if not self.sock`
            # 会以为连接还在，接着在一个没连上的 socket 上发送
            self.sock = None
            self._record_failure(e, "Connection failed")
            return False

        self.sock = sock
        if self._failure_count:
            log(f"Reconnected to {self.ip}:{self.port} "
                f"after {self._failure_count} failed attempts")
        else:
            log(f"Connected to {self.ip}:{self.port}")
        self._reset_backoff()
        # 连接成功后启动后台 reader 线程，持续清空设备 TCP send buffer
        # 否则长时间运行后设备会因 send buffer 填满而假死
        self._start_reader()
        return True

    # ------------------------------------------------------------------
    # 断线重连退避
    # ------------------------------------------------------------------

    def _classify_error(self, exc):
        """把连接/发送错误归类，决定退避基数"""
        code = getattr(exc, "errno", None)
        if code in (errno.ENETUNREACH, errno.EHOSTUNREACH):
            return RECONNECT_BACKOFF_NET_BASE
        if code == errno.ETIMEDOUT or isinstance(exc, socket.timeout):
            return RECONNECT_BACKOFF_TIMEOUT_BASE
        return RECONNECT_BACKOFF_BASE

    def _record_failure(self, exc, context):
        """记录一次失败：推进退避窗口，按限流打日志"""
        self._failure_count += 1
        base = self._classify_error(exc)
        if self._backoff_delay <= 0:
            self._backoff_delay = base
        else:
            self._backoff_delay = min(self._backoff_delay * 2, RECONNECT_BACKOFF_MAX)
        self._next_connect_at = time.time() + self._backoff_delay
        self._log_rate_limited(
            f"{context}: {exc}（{self._backoff_delay:.0f}s 后重试）")

    def _log_rate_limited(self, msg, level="WARN"):
        """失败日志限流：每个窗口最多打一行，其余折叠成计数"""
        now = time.time()
        if now - self._last_failure_log_at < RECONNECT_LOG_INTERVAL:
            self._suppressed_failures += 1
            return
        if self._suppressed_failures:
            msg = f"{msg}（此前 {self._suppressed_failures} 次同类失败已省略）"
            self._suppressed_failures = 0
        log(msg, level)
        self._last_failure_log_at = now

    def _reset_backoff(self):
        self._failure_count = 0
        self._backoff_delay = 0.0
        self._next_connect_at = 0.0
        self._last_failure_log_at = 0.0
        self._suppressed_failures = 0

    def _start_reader(self):
        """启动后台 reader 线程"""
        if self.reader_thread and self.reader_thread.is_alive():
            return
        self.reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self.reader_thread.start()

    def _reader_loop(self):
        """后台循环读取设备响应，防止设备端 send buffer 填满导致假死

        Yeelight 设备会对每个命令返回响应，状态变化时还会主动推送 props 通知。
        这些数据如果一直不读取，设备 TCP send buffer 会被填满，触发 TCP 流量控制，
        设备会停止处理新命令 —— 表现为「连接还在但所有命令超时」，只能断电恢复。
        """
        while self.running:
            sock = self.sock
            if sock is None:
                time.sleep(0.5)
                continue
            try:
                # 用 select 轮询可读，不改写共享 socket 的超时。
                # 之前这里每秒 sock.settimeout(1.0)，把 send 的超时也拖成了 1 秒，
                # 造成满屏 "Send failed: timed out"。
                readable, _, _ = select.select([sock], [], [], READER_POLL)
                if not readable:
                    continue
                data = sock.recv(4096)
                if not data:
                    # 设备主动关闭连接，让 send_command 的重连逻辑接管
                    log("Device closed connection (reader detected)")
                    self.close()
                    time.sleep(1)
            except (OSError, ValueError) as e:
                if self.running:
                    self._log_rate_limited(f"Reader error: {e}")
                time.sleep(1)

    def reconnect(self):
        """重连"""
        self.close()
        return self.connect()

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except:
                pass
            self.sock = None
        self.direct_mode_ready = False

    def send_command(self, method, params, retry=True):
        """发送命令（带频率限制和自动重连）"""
        with self.lock:
            # 退避窗口内直接失败：不尝试连接、不打日志，避免断网时每秒重试刷屏
            if time.time() < self._next_connect_at:
                return False

            # 频率限制：间隔由 self.command_interval 决定（默认 1 秒）
            # 多 daemon 共享同一台设备时，按 shared 数均分配额
            now = time.time()
            wait = self.command_interval - (now - self.last_command_time)
            if wait > 0:
                time.sleep(wait)

            cmd = {"id": int(time.time() * 1000) % 10000, "method": method, "params": params}

            # 尝试发送（retry 时最多 3 次）
            max_attempts = 3 if retry else 1
            for attempt in range(max_attempts):
                if attempt and time.time() < self._next_connect_at:
                    return False
                try:
                    # 检查并建立连接
                    if not self.sock:
                        if not self.connect():
                            # connect() 已记录失败并推进退避窗口
                            return False

                    self.sock.send((json.dumps(cmd) + "\r\n").encode())
                    self.command_count += 1
                    self.last_command_time = time.time()
                    return True

                except Exception as e:
                    self._record_failure(e, f"Send failed (attempt {attempt + 1})")
                    self.close()
                    if attempt < max_attempts - 1:
                        delay = self._next_connect_at - time.time()
                        if delay > SEND_MAX_RETRY_WAIT:
                            # 退避已拉长，别在本次调用里干等，交给下次调用
                            return False
                        if delay > 0:
                            time.sleep(delay)
                    continue

            return False

    def send_pixels(self, grid):
        """发送像素数据"""
        payload = "".join(base64.b64encode(bytes(rgb)).decode() for rgb in grid)
        return self.send_command("update_leds", [payload])

    def activate_direct_mode(self):
        self.send_command("set_power", ["on"])
        time.sleep(0.1)
        self.send_command("activate_fx_mode", [{"mode": "direct"}])
        time.sleep(0.2)

    def check_interrupted(self):
        """当前效果是否应停止：被更新的效果取代，或 daemon 要退出"""
        gen = getattr(self._effect_tls, "gen", None)
        if gen is not None and gen != self._effect_gen:
            return True
        return self.interrupted or not self.running

    def interrupt(self):
        """中断当前效果（推进世代号，旧效果会在下一个检查点退出）"""
        self._effect_gen += 1

    def send_pixels_with_mark(self, grid):
        """发送像素并标记实例编号"""
        grid = self.mark_instance(grid)
        self.send_pixels(grid)

    # ========================================================================
    # MiniMax 配额条
    # ========================================================================

    def minimax_snapshot_if_available(self, now=None):
        """取当前可用的配额快照（带缓存）。

        缓存新鲜时直接复用；过期时请求接口。请求失败时返回上一次成功的快照
        （可能为 None），这样接口临时故障不会让画面消失。
        """
        if now is None:
            now = time.time()
        if (self.minimax_snapshot is not None
                and now - self.minimax_last_fetch_at < self.minimax_poll_interval):
            return self.minimax_snapshot

        try:
            snapshot = minimax.fetch_quota(self.minimax_api_key, self.minimax_api_base)
        except minimax.MinimaxError as e:
            log("MiniMax fetch failed: %s" % e)
            # 失败也要等一个轮询周期再重试
            self.minimax_last_fetch_at = now
            return self.minimax_snapshot

        self.minimax_snapshot = snapshot
        self.minimax_last_fetch_at = now
        return snapshot

    def deepseek_values_if_available(self, now=None):
        """取 (今日消费, 余额)；不可用时返回 None"""
        if not self.deepseek_enabled:
            return None
        if now is None:
            now = time.time()
        if now - self.deepseek_last_fetch_at < self.deepseek_poll_interval:
            if self.deepseek_balance is None:
                return None
            return (self.deepseek_spend, self.deepseek_balance)

        try:
            balance = deepseek.fetch_balance(self.deepseek_api_key,
                                             self.deepseek_api_base)
        except deepseek.DeepSeekError as e:
            log("DeepSeek fetch failed: %s" % e)
            self.deepseek_last_fetch_at = now
            if self.deepseek_balance is None:
                return None
            return (self.deepseek_spend, self.deepseek_balance)

        today = time.strftime("%Y-%m-%d", time.localtime())
        self.deepseek_spend = self.deepseek_tracker.update(balance, today)
        self.deepseek_balance = balance
        self.deepseek_last_fetch_at = now
        return (self.deepseek_spend, self.deepseek_balance)

    def _reload_cursor_token(self):
        """重新读取本机 Cursor 登录态；拿到不同的 access token 时返回 True"""
        try:
            access, refresh = cursor_plan.read_local_tokens(
                self.cursor_state_db or None)
        except cursor_plan.CursorError as e:
            log("Cursor token reload failed: %s" % e)
            return False
        if refresh:
            self.cursor_refresh_token = refresh
        if access and access != self.cursor_access_token:
            self.cursor_access_token = access
            return True
        return False

    def _fetch_cursor_usage(self):
        """拉当前账期用量。

        Cursor 会自己刷新本地登录态，daemon 启动时读到的 token 可能已经过期。
        鉴权失败时先重读 state.vscdb；没有新 token 再用 refresh token 换一次。
        """
        try:
            return cursor_plan.fetch_period_usage(
                self.cursor_access_token, self.cursor_api_base,
                proxy=self.cursor_proxy)
        except cursor_plan.CursorAuthError as auth_error:
            if self._reload_cursor_token():
                try:
                    return cursor_plan.fetch_period_usage(
                        self.cursor_access_token, self.cursor_api_base,
                        proxy=self.cursor_proxy)
                except cursor_plan.CursorAuthError:
                    pass
            if not self.cursor_refresh_token:
                raise auth_error
            self.cursor_access_token = cursor_plan.refresh_access_token(
                self.cursor_refresh_token, self.cursor_api_base,
                proxy=self.cursor_proxy)
            return cursor_plan.fetch_period_usage(
                self.cursor_access_token, self.cursor_api_base,
                proxy=self.cursor_proxy)

    def cursor_values_if_available(self, now=None):
        """取 (本周期已用, 剩余额度)；不可用时返回 None"""
        if not self.cursor_enabled:
            return None
        if now is None:
            now = time.time()
        if now - self.cursor_last_fetch_at < self.cursor_poll_interval:
            if self.cursor_remaining is None:
                return None
            return (self.cursor_used, self.cursor_remaining)

        try:
            used, remaining = self._fetch_cursor_usage()
        except cursor_plan.CursorError as e:
            log("Cursor fetch failed: %s" % e)
            self.cursor_last_fetch_at = now
            if self.cursor_remaining is None:
                return None
            return (self.cursor_used, self.cursor_remaining)

        self.cursor_used = used
        self.cursor_remaining = remaining
        self.cursor_last_fetch_at = now
        return (self.cursor_used, self.cursor_remaining)

    def available_pages(self, now=None):
        """当前可显示的页面列表（顺序即轮播顺序）"""
        pages = []
        if self.minimax_enabled and self.minimax_snapshot_if_available(now) is not None:
            pages.append("minimax")
        if (self.deepseek_enabled
                and self.deepseek_values_if_available(now) is not None):
            pages.append("deepseek")
        if (self.cursor_enabled
                and self.cursor_values_if_available(now) is not None):
            pages.append("cursor")
        return pages

    def reset_page_after_effect(self, now=None):
        """效果结束后回到第一页，并重置子页"""
        if now is None:
            now = time.time()
        self.page = "minimax"
        self.page_started_at = now
        self.deepseek_subpage = 0
        self.deepseek_subpage_started_at = now
        self.cursor_subpage = 0
        self.cursor_subpage_started_at = now
        self.transition = None

    def display_should_paint(self, now=None):
        """是否需要重绘当前屏幕（可能顺带切换页面）"""
        if now is None:
            now = time.time()
        if not (self.minimax_enabled or self.deepseek_enabled or self.cursor_enabled):
            return False
        if self.effect_thread and self.effect_thread.is_alive():
            return False
        if now - self.last_effect_finished_at < self.takeover_delay:
            return False

        pages = self.available_pages(now)
        if not pages:
            # 配额接口都挂时也要收掉 hook 留下的最后一帧
            if (now - self.last_effect_finished_at >= self.takeover_delay
                    and self.display_needs_repaint):
                return True
            return False

        # 当前页不再可用 → 回到第一页
        if self.page not in pages:
            self.transition = None
            self.page = pages[0]
            self.page_started_at = now
            return True

        # 过渡进行中：等待下一帧的时刻
        if self.transition is not None:
            return now >= self.transition["next_at"]

        # 轮播：到点后开始交叉淡化
        if len(pages) > 1 and now - self.page_started_at >= self.rotation_interval:
            index = pages.index(self.page)
            self.start_transition(pages[(index + 1) % len(pages)], now)
            return True

        if self.page == "deepseek":
            values = self.deepseek_values_if_available(now)
            if values is None:
                return False
            mode, texts = deepseek.compose_page(values[0], values[1])
            if mode == "alternate":
                if (now - self.deepseek_subpage_started_at
                        >= self.deepseek_alternate_interval):
                    self.deepseek_subpage ^= 1
                    self.deepseek_subpage_started_at = now
                    return True
                key = (mode, tuple(texts), self.deepseek_subpage)
            else:
                key = (mode, tuple(texts), 0)
            return key != self.last_deepseek_rendered or self.display_needs_repaint

        if self.page == "cursor":
            values = self.cursor_values_if_available(now)
            if values is None:
                return False
            mode, texts = cursor_plan.compose_page(values[0], values[1])
            if mode == "alternate":
                if (now - self.cursor_subpage_started_at
                        >= self.cursor_alternate_interval):
                    self.cursor_subpage ^= 1
                    self.cursor_subpage_started_at = now
                    return True
                key = (mode, tuple(texts), self.cursor_subpage)
            else:
                key = (mode, tuple(texts), 0)
            return key != self.last_cursor_rendered or self.display_needs_repaint

        # MiniMax 页
        snapshot = self.minimax_snapshot_if_available(now)
        if snapshot is None:
            return False
        if snapshot.differs_from(self.last_minimax_rendered) or self.display_needs_repaint:
            return True
        reset_pct = minimax.reset_progress_pct(snapshot.interval_reset_at,
                                             now_ms=int(now * 1000))
        return minimax.reset_fill_columns(reset_pct) != self.last_minimax_reset_fill

    def _takeover_and_send(self, grid):
        """必要时接管设备（停内置效果、进 direct 模式），然后发像素"""
        if not self.direct_mode_ready:
            self.send_command("stop_cf", [])
            self.send_command("set_power", ["on"])
            self.send_command("activate_fx_mode", [{"mode": "direct"}])
            self.direct_mode_ready = True
        self.send_pixels_with_mark(grid)

    def _render_minimax(self, snapshot, now):
        """MiniMax 页像素（不含实例标记）→ (grid, reset_pct)"""
        reset_pct = minimax.reset_progress_pct(snapshot.interval_reset_at,
                                               now_ms=int(now * 1000))
        grid = minimax.render_bar(snapshot.interval_pct, snapshot.weekly_pct,
                                  reset_pct)
        return grid, reset_pct

    def _page_grid(self, page, now=None):
        """某一页的像素（不含实例标记）；数据不可用返回 None"""
        if now is None:
            now = time.time()
        if page == "deepseek":
            values = self.deepseek_values_if_available(now)
            if values is None:
                return None
            mode, texts = deepseek.compose_page(values[0], values[1])
            index = self.deepseek_subpage if mode == "alternate" else 0
            return deepseek.render_page(mode, texts, index)
        if page == "cursor":
            values = self.cursor_values_if_available(now)
            if values is None:
                return None
            mode, texts = cursor_plan.compose_page(values[0], values[1])
            index = self.cursor_subpage if mode == "alternate" else 0
            return cursor_plan.render_page(mode, texts, index)
        snapshot = self.minimax_snapshot_if_available(now)
        if snapshot is None:
            return None
        grid, _ = self._render_minimax(snapshot, now)
        return grid

    def start_transition(self, to_page, now=None):
        """开始从当前页到目标页的交叉淡化；帧数为 0 时直接切换"""
        if now is None:
            now = time.time()
        if self.transition_frames <= 0:
            self.page = to_page
            self.page_started_at = now
            self.deepseek_subpage = 0
            self.deepseek_subpage_started_at = now
            self.cursor_subpage = 0
            self.cursor_subpage_started_at = now
            self.transition = None
            return
        self.transition = {
            "from": self.page,
            "to": to_page,
            "step": 0,
            "frames": self.transition_frames,
            "next_at": now,
        }

    def _paint_transition_frame(self, now):
        """画出过渡的下一帧；最后一帧正好是目标页"""
        t = self.transition
        from_grid = self._page_grid(t["from"], now)
        to_grid = self._page_grid(t["to"], now)
        if from_grid is None or to_grid is None:
            # 数据突然不可用：落到目标页，避免卡在半透明状态
            self.transition = None
            self.page = t["to"]
            self.page_started_at = now
            self.cursor_subpage = 0
            self.cursor_subpage_started_at = now
            return

        t["step"] += 1
        self._takeover_and_send(blend_grids(from_grid, to_grid,
                                            t["step"] / float(t["frames"])))
        if t["step"] >= t["frames"]:
            self.page = t["to"]
            self.page_started_at = now
            self.deepseek_subpage = 0
            self.deepseek_subpage_started_at = now
            self.cursor_subpage = 0
            self.cursor_subpage_started_at = now
            self.transition = None
        else:
            t["next_at"] = now + self.command_interval

    def paint_minimax(self, snapshot):
        """接管屏幕并画出 MiniMax 配额页"""
        now = time.time()
        grid, reset_pct = self._render_minimax(snapshot, now)
        self._takeover_and_send(grid)
        self.last_minimax_rendered = snapshot
        self.last_minimax_reset_fill = minimax.reset_fill_columns(reset_pct)
        self.display_needs_repaint = False

    def paint_current_page(self):
        """画出当前页（过渡中则画下一帧）"""
        now = time.time()
        if self.transition is not None:
            self._paint_transition_frame(now)
            return
        if not self.available_pages(now):
            self._takeover_and_send([(0, 0, 0)] * 100)
            self.display_needs_repaint = False
            return
        if self.page == "deepseek":
            values = self.deepseek_values_if_available(now)
            if values is None:
                return
            mode, texts = deepseek.compose_page(values[0], values[1])
            index = self.deepseek_subpage if mode == "alternate" else 0
            grid = deepseek.render_page(mode, texts, index)
            self._takeover_and_send(grid)
            self.last_deepseek_rendered = (mode, tuple(texts), index)
            self.display_needs_repaint = False
            return
        if self.page == "cursor":
            values = self.cursor_values_if_available(now)
            if values is None:
                return
            mode, texts = cursor_plan.compose_page(values[0], values[1])
            index = self.cursor_subpage if mode == "alternate" else 0
            grid = cursor_plan.render_page(mode, texts, index)
            self._takeover_and_send(grid)
            self.last_cursor_rendered = (mode, tuple(texts), index)
            self.display_needs_repaint = False
            return
        snapshot = self.minimax_snapshot_if_available(now)
        if snapshot is not None:
            self.paint_minimax(snapshot)

    def display_tick(self):
        """显示线程的一轮：判断并（必要时）绘制一次。返回是否绘制了"""
        if not self.display_should_paint():
            return False
        self.paint_current_page()
        return True

    def display_loop(self):
        """显示线程主循环"""
        while self.running:
            time.sleep(1)
            try:
                self.display_tick()
            except Exception as e:
                log("Display loop error: %s" % e)

    def start_display_thread(self):
        """启动显示线程（两个数据源都不可用时不启动）"""
        if not (self.minimax_enabled or self.deepseek_enabled or self.cursor_enabled):
            log("Display disabled (no API key)")
            return
        self.display_thread = threading.Thread(target=self.display_loop, daemon=True)
        self.display_thread.start()

    # ========================================================================
    # 效果方法
    # ========================================================================

    def effect_off(self):
        """关灯"""
        for _ in range(2):
            if self.check_interrupted():
                return
            self.send_pixels([(0, 0, 0)] * 100)
            time.sleep(0.1)

    def effect_start(self, duration=2.0):
        """彩虹背景 + 白字"""
        frames = int(duration * 2)
        for i in range(frames):
            if self.check_interrupted():
                return
            grid = []
            for col in range(20):
                h = ((col / 20) + i * 0.05) % 1.0
                r, g, b = hsv_to_rgb(h, 0.6, 0.15)
                for row in range(5):
                    grid.append((r, g, b))
            render_centered("START", (255, 255, 255), grid)
            self.send_pixels_with_mark(grid)
            time.sleep(0.5)

    def effect_thinking(self, duration=300):
        """蜡烛效果"""
        random.seed()
        frames = int(duration * 2)
        for i in range(frames):
            if self.check_interrupted():
                return
            grid = []
            base_hue = 0.08
            for col in range(20):
                for row in range(5):
                    hue = base_hue + random.uniform(-0.03, 0.04)
                    hue = max(0.02, min(0.15, hue))
                    sat = random.uniform(0.8, 1.0)
                    base_brightness = 0.6 - row * 0.08
                    flicker = random.uniform(-0.15, 0.2)
                    if random.random() < 0.08:
                        flicker += random.uniform(0.1, 0.25)
                    brightness = max(0.15, min(0.95, base_brightness + flicker))
                    r, g, b = hsv_to_rgb(hue, sat, brightness)
                    grid.append((r, g, b))
            render_centered("THINK", (255, 240, 200), grid)
            self.send_pixels_with_mark(grid)
            time.sleep(random.uniform(0.45, 0.55))

    def effect_done(self):
        """柔和蓝色渐入渐出

        帧数刻意压到很少：设备限速 1 条命令/秒，帧数直接等于时长。
        原来 26 帧 = 29 秒，看起来像 DONE 一直挂着不走。
        现在 6 帧 ≈ 6 秒：渐入 → 保持 → 渐出到黑。
        """
        color = (0, 60, 120)

        def at(level):
            return tuple(int(c * level) for c in color)

        for level in (0.5, 1.0, 1.0, 1.0, 0.5, 0.0):
            if self.check_interrupted():
                return
            self.send_pixels_with_mark(render_centered("DONE", at(level)))

    def effect_wait(self, duration=300):
        """紫色波浪"""
        frames = int(duration * 2)
        for i in range(frames):
            if self.check_interrupted():
                return
            t = i * 0.5
            grid = render_centered("INPUT", (170, 0, 255))
            wave_row = int((t * 1.5) % 6) - 1
            for row in range(5):
                distance = abs(row - wave_row)
                brightness = {0: 1.0, 1: 0.8, 2: 0.5}.get(distance, 0.3)
                for col in range(20):
                    idx = row * 20 + col
                    r, g, b = grid[idx]
                    if r > 0 or g > 0 or b > 0:
                        grid[idx] = (int(r * brightness), int(g * brightness), int(b * brightness))
            self.send_pixels_with_mark(grid)
            time.sleep(0.5)

    def effect_interrupt(self):
        """红色快闪"""
        grid_on = render_centered("ERROR", (255, 0, 0))
        grid_off = [(0,0,0)] * 100
        for _ in range(5):
            if self.check_interrupted():
                return
            self.send_pixels_with_mark(grid_on)
            time.sleep(0.5)
            if self.check_interrupted():
                return
            self.send_pixels(grid_off)  # 关灯不显示实例标记
            time.sleep(0.4)

    def effect_complete(self):
        """任务完成 - 内置绿色呼吸效果"""
        # 退出 direct mode
        self.send_command("set_power", ["on"])
        time.sleep(0.1)

        # 使用内置绿色呼吸效果
        # flow_string: 2000ms 亮 100%, 2000ms 暗 1%
        flow_string = "2000,1,65280,50,2000,1,65280,1"
        # count=0 无限循环, action=1 保持最后状态（亮）
        self.send_command("start_cf", [0, 1, flow_string])

    def effect_minimax(self):
        """立即绘制一次配额条（调试 / 手动刷新用）"""
        snapshot = self.minimax_snapshot_if_available()
        if snapshot is None:
            log("No MiniMax data available")
            return
        self.paint_minimax(snapshot)

    def effect_end(self, duration=2.0):
        """红色渐出"""
        steps = 15
        for i in range(steps, 0, -1):
            if self.check_interrupted():
                return
            brightness = i / steps
            tc = (int(255 * brightness), int(50 * brightness), int(50 * brightness))
            bc = (int(40 * brightness), int(5 * brightness), int(5 * brightness))
            grid = render_centered_with_bg("END", tc, bc)
            self.send_pixels_with_mark(grid)
            time.sleep(duration / steps)
        self.effect_off()

    # ========================================================================
    # 命令处理
    # ========================================================================

    def run_effect(self, state, duration=5.0, gen=None):
        """运行效果（在独立线程中）

        注意：这里不能重置中断标志 —— 那会把上一个本该退出的效果「复活」
        （它和新效果共用一个布尔量）。世代号在 check_interrupted 里比较。
        """
        self._effect_tls.gen = gen
        # 效果抢过了屏幕，回来后需要重画一次配额条
        self.display_needs_repaint = True

        try:
            # complete 用 start_cf 切到内置效果，之后必须重新接管 direct mode
            if state == "complete":
                self.direct_mode_ready = False

            # 对于点阵效果，确保先进入 direct mode。
            # 如果已经接管过（direct_mode_ready=True）就跳过 —— 省 3 条命令（≈3 秒）。
            # complete 使用内置效果，不需要 direct mode。
            if state not in ("complete", "off", "minimax") and not self.direct_mode_ready:
                if self.check_interrupted():
                    return
                ok = self.send_command("stop_cf", [])  # 停止内置效果
                if not ok or self.check_interrupted():
                    return
                ok = self.send_command("set_power", ["on"])
                if not ok or self.check_interrupted():
                    return
                ok = self.send_command("activate_fx_mode", [{"mode": "direct"}])
                if not ok or self.check_interrupted():
                    return
                time.sleep(0.2)
                self.direct_mode_ready = True

            handlers = {
                "start": lambda: self.effect_start(duration),
                "thinking": lambda: self.effect_thinking(duration),
                "done": lambda: self.effect_done(),
                "wait": lambda: self.effect_wait(duration),
                "interrupt": lambda: self.effect_interrupt(),
                "complete": lambda: self.effect_complete(),
                "end": lambda: self.effect_end(duration),
                "off": lambda: self.effect_off(),
                "minimax": lambda: self.effect_minimax(),
            }

            handler = handlers.get(state)
            if handler:
                handler()
        finally:
            # 记录效果结束时间，显示线程据此判断保护期
            self.last_effect_finished_at = time.time()
            self.reset_page_after_effect(self.last_effect_finished_at)

    def handle_command(self, cmd):
        """处理命令

        串行化：命令可能来自并发的客户端线程，而它们都在改同一个
        effect_thread，必须加锁。
        """
        state = cmd.get("state")
        duration = cmd.get("duration", 5.0)

        if state not in VALID_STATES:
            return {"status": "error", "message": f"Unknown state: {state}"}

        with self.command_lock:
            # 同一个效果还在跑时，重复的同一状态不重放：
            # 否则一次工具风暴会把 DONE 从头重放很多轮。
            if (self.effect_thread and self.effect_thread.is_alive()
                    and self.effect_state == state):
                return {"status": "ok"}

            # 推进世代号取代旧效果，并等它退出（preamble 是可中断的，通常很快）
            self.interrupt()
            gen = self._effect_gen
            if self.effect_thread and self.effect_thread.is_alive():
                self.effect_thread.join(timeout=2.0)

            self.effect_state = state
            self.effect_thread = threading.Thread(
                target=self.run_effect, args=(state, duration, gen))
            self.effect_thread.daemon = True
            self.effect_thread.start()

        return {"status": "ok"}

    # ========================================================================
    # Unix Socket 服务器
    # ========================================================================

    def run_server(self):
        """运行 Unix Socket 服务器"""
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(SOCKET_PATH)
        server.listen(LISTEN_BACKLOG)
        server.settimeout(1.0)
        log(f"Listening on {SOCKET_PATH}")

        try:
            while self.running:
                try:
                    client, _ = server.accept()
                    # 每个连接一个线程：handle_command 中断旧效果时最多要 join 1 秒，
                    # 放在 accept 循环里会把这些客户端一个个堵住。
                    threading.Thread(target=self._handle_client, args=(client,),
                                     daemon=True).start()
                except socket.timeout:
                    continue
        finally:
            server.close()
            os.unlink(SOCKET_PATH)
            self.close()
            log("Daemon stopped")

    def _handle_client(self, client):
        """处理单个客户端连接（在独立线程中运行）"""
        try:
            # accept 返回的 socket 是阻塞的，不继承监听 socket 的 1 秒超时
            client.settimeout(CLIENT_TIMEOUT)
            data = client.recv(1024).decode()
            if data:
                cmd = json.loads(data)
                result = self.handle_command(cmd)
                try:
                    client.send((json.dumps(result) + "\n").encode())
                except (BrokenPipeError, ConnectionResetError):
                    # 客户端不等响应直接关闭是正常用法
                    # （yeelight-client.py 发完就关，不读响应）
                    pass
        except socket.timeout:
            log("Client timeout: no data received")
        except (BrokenPipeError, ConnectionResetError):
            # 客户端在收发过程中断开，属正常用法
            pass
        except Exception as e:
            log(f"Client error: {e}")
        finally:
            client.close()

    def stop(self):
        self.running = False
        self.interrupted = True


def main():
    parser = argparse.ArgumentParser(description="Yeelight Daemon")
    parser.add_argument("--ip", default=None, help="设备 IP 地址")
    parser.add_argument("--port", type=int, default=None, help="设备端口 (默认 55443)")
    parser.add_argument("--instance", type=int, default=None,
                        help="Instance number (1-5) for pixel marking, 0=disabled")
    parser.add_argument("--shared", type=int, default=None,
                        help="Number of daemons sharing this device (default 1). "
                             "Each daemon will limit to 60/shared commands per minute.")
    parser.add_argument("--config", default=None,
                        help="配置文件路径 (默认: 脚本同目录的 config.json)")
    parser.add_argument("--minimax-api-key", default=None, help="MiniMax API key")
    parser.add_argument("--minimax-api-base", default=None, help="MiniMax API 域名")
    parser.add_argument("--minimax-interval", type=int, default=None,
                        help="配额轮询间隔（秒，默认 300）")
    parser.add_argument("--no-minimax", action="store_true", help="关闭配额条功能")
    parser.add_argument("--deepseek-api-key", default=None, help="DeepSeek API key")
    parser.add_argument("--deepseek-api-base", default=None, help="DeepSeek API 域名")
    parser.add_argument("--no-deepseek", action="store_true", help="关闭 DeepSeek 余额页")
    parser.add_argument("--cursor-access-token", default=None,
                        help="Cursor access token（默认读取本机 Cursor 登录态）")
    parser.add_argument("--cursor-api-base", default=None, help="Cursor API 域名")
    parser.add_argument("--cursor-proxy", default=None,
                        help="访问 Cursor API 用的 HTTP 代理（如 http://127.0.0.1:7890）")
    parser.add_argument("--no-cursor", action="store_true", help="关闭 Cursor 余量页")
    parser.add_argument("--rotation-interval", type=int, default=None,
                        help="两页轮播间隔（秒，默认 10）")
    parser.add_argument("--transition-frames", type=int, default=None,
                        help="切页交叉淡化帧数（默认 3，0 表示直接切换）")
    parser.add_argument("--dry-run", action="store_true",
                        help="打印解析后的配置后退出，不连接设备")
    args = parser.parse_args()

    cfg = app_config.load_config(args.config)
    settings = app_config.resolve_settings(
        args, cfg,
        claude_token=app_config.read_claude_settings_token(),
        claude_env=app_config.read_claude_settings_env())

    if args.dry_run:
        data = dataclasses.asdict(settings)
        for field in ("minimax_api_key", "deepseek_api_key", "cursor_access_token"):
            key = data.get(field) or ""
            if key:
                # 打码，避免把完整 key 留在终端记录里
                data[field] = "%s...%s" % (key[:6], key[-4:])
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    if not settings.ip:
        log("Error: device IP not specified (use --ip or config.json)", "ERROR")
        return 1

    daemon = YeelightDaemon(
        settings.ip, settings.port, settings.instance, settings.shared,
        settings.minimax_enabled, settings.minimax_api_base,
        settings.minimax_api_key, settings.minimax_poll_interval,
        settings.takeover_delay,
        settings.deepseek_enabled, settings.deepseek_api_base,
        settings.deepseek_api_key, settings.deepseek_poll_interval,
        settings.deepseek_alternate_interval, settings.deepseek_state_path,
        settings.rotation_interval, settings.rotation_transition_frames,
        settings.cursor_enabled, settings.cursor_api_base,
        settings.cursor_access_token, settings.cursor_state_db,
        settings.cursor_poll_interval, settings.cursor_alternate_interval,
        settings.cursor_proxy)

    def signal_handler(sig, frame):
        log("Shutting down...")
        daemon.stop()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    if not daemon.connect():
        return 1

    daemon.activate_direct_mode()
    daemon.start_display_thread()
    daemon.run_server()

    return 0


if __name__ == "__main__":
    sys.exit(main())
