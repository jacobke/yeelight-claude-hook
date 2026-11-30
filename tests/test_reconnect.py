#!/usr/bin/env python3
"""断线重连策略测试

覆盖四件事：

A. 日志带时间戳 —— 没有时间戳的日志在排查「哪一次断网」时几乎没用。
B. 重连指数退避 + 失败日志限流 —— 整机断网 10 小时曾刷出 36,000 行日志
   （占当时全日志 69%），把真正的错误全埋了。
C. reader 线程不得改写共享 socket 的超时 —— 它每秒把超时设成 1 秒，
   导致 send 实际用的是 1 秒而不是 5 秒，满屏 "Send failed: timed out"。
D. ENETUNREACH（没路由，整机断网）要比一般错误退避更久。

daemon 文件名带连字符，不能直接 import，用 importlib 按路径加载。
"""

import errno
import importlib.util
import io
import os
import socket
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load_daemon_module():
    path = os.path.join(ROOT, "yeelight-daemon.py")
    spec = importlib.util.spec_from_file_location("yeelight_daemon_reconnect", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


daemon_module = load_daemon_module()


class CaptureStderr:
    def __enter__(self):
        self.buf = io.StringIO()
        self._orig = sys.stderr
        sys.stderr = self.buf
        return self

    def __exit__(self, *exc):
        sys.stderr = self._orig
        return False

    @property
    def text(self):
        return self.buf.getvalue()


def make_daemon():
    """构造一个不连接设备的 daemon 实例"""
    return daemon_module.YeelightDaemon(ip="192.0.2.10", port=55443)


class TestTimestampedLog(unittest.TestCase):
    def test_log_has_timestamp_and_level(self):
        with CaptureStderr() as cap:
            daemon_module.log("hello world")
        line = cap.text.strip()
        self.assertRegex(
            line,
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\] hello world$",
            "日志必须带可排序的时间戳，否则排查断网精确时刻全靠猜",
        )


class TestBackoff(unittest.TestCase):
    def setUp(self):
        self.d = make_daemon()

    def _fail(self, exc):
        with CaptureStderr():
            self.d._record_failure(exc, "Connection failed")

    def test_network_unreachable_backs_off_harder_than_generic(self):
        """ENETUNREACH 表示整机没路由，应比一般的瞬态错误退避更久"""
        d_generic = make_daemon()
        with CaptureStderr():
            d_generic._record_failure(OSError(errno.ECONNRESET, "reset"), "Connect")

        d_net = make_daemon()
        with CaptureStderr():
            d_net._record_failure(
                OSError(errno.ENETUNREACH, "Network is unreachable"), "Connect")

        self.assertGreater(d_net._backoff_delay, d_generic._backoff_delay)

    def test_backoff_grows_exponentially_and_caps(self):
        delays = []
        for _ in range(12):
            self._fail(OSError(errno.ENETUNREACH, "Network is unreachable"))
            delays.append(self.d._backoff_delay)
        self.assertEqual(delays, sorted(delays), "退避应单调不减")
        self.assertGreater(delays[-1], delays[0], "多次失败后退避应增长")
        self.assertLessEqual(delays[-1], daemon_module.RECONNECT_BACKOFF_MAX)

    def test_backoff_window_skips_connect_attempts(self):
        """退避窗口内 send_command 应立刻返回 False，不发起连接、不打日志"""
        self.d._next_connect_at = time.time() + 100
        self.d.connect = mock.Mock(side_effect=AssertionError("不该尝试连接"))
        with CaptureStderr() as cap:
            ok = self.d.send_command("set_power", ["on"])
        self.assertFalse(ok)
        self.d.connect.assert_not_called()
        self.assertEqual(cap.text, "", "退避窗口内不应再刷日志")

    def test_failure_logs_are_rate_limited(self):
        """连续失败只能打一行日志，其余折叠成计数"""
        self.d._last_failure_log_at = 0.0
        with CaptureStderr() as cap:
            for _ in range(20):
                self.d._record_failure(
                    OSError(errno.ENETUNREACH, "Network is unreachable"), "Connect")
        lines = [l for l in cap.text.splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, f"20 次失败应只打 1 行，实际 {len(lines)} 行")
        self.assertGreaterEqual(self.d._suppressed_failures, 19)

    def test_suppressed_failures_are_reported_after_window(self):
        """限流窗口过后，应打一行并带上被省略的次数"""
        self.d._last_failure_log_at = 0.0
        with CaptureStderr():
            self.d._record_failure(OSError(errno.ENETUNREACH, "x"), "Connect")  # 立即打
            for _ in range(5):
                self.d._record_failure(OSError(errno.ENETUNREACH, "x"), "Connect")

        # 模拟时间流逝：把上次打日志的时刻往前推一个窗口
        self.d._last_failure_log_at -= daemon_module.RECONNECT_LOG_INTERVAL
        with CaptureStderr() as cap:
            self.d._record_failure(OSError(errno.ENETUNREACH, "x"), "Connect")
        self.assertIn("省略", cap.text)
        self.assertIn("5", cap.text)

    def test_successful_connect_resets_backoff(self):
        for _ in range(4):
            self._fail(OSError(errno.ENETUNREACH, "Network is unreachable"))
        self.assertGreater(self.d._backoff_delay, 0)

        fake = mock.Mock()
        fake.settimeout = mock.Mock()
        fake.connect = mock.Mock()
        with mock.patch.object(daemon_module.socket, "socket", return_value=fake), \
                mock.patch.object(self.d, "_start_reader"):
            with CaptureStderr() as cap:
                ok = self.d.connect()
        self.assertTrue(ok)
        self.assertEqual(self.d._backoff_delay, 0.0)
        self.assertEqual(self.d._next_connect_at, 0.0)
        self.assertEqual(self.d._failure_count, 0)
        self.assertIn("Reconnected", cap.text, "恢复后应报告重连成功")
        self.assertIn("4", cap.text, "应带上失败的次数")

    def test_failed_connect_clears_socket(self):
        """连接失败后不能留下一个半成品 socket，否则后续 if not self.sock 判断失效"""
        fake = mock.Mock()
        fake.connect = mock.Mock(
            side_effect=OSError(errno.ENETUNREACH, "Network is unreachable"))
        with mock.patch.object(daemon_module.socket, "socket", return_value=fake):
            with CaptureStderr():
                ok = self.d.connect()
        self.assertFalse(ok)
        self.assertIsNone(self.d.sock, "失败的 socket 应被关闭并清空")


class TestReaderDoesNotClobberTimeout(unittest.TestCase):
    def test_reader_leaves_socket_timeout_untouched(self):
        """reader 线程每秒设 timeout(1) 会让 send 实际只有 1 秒超时"""
        d = make_daemon()
        a, b = socket.socketpair()
        try:
            a.settimeout(5.0)
            d.sock = a
            d.running = True
            t = __import__("threading").Thread(target=d._reader_loop, daemon=True)
            t.start()
            time.sleep(0.25)
            d.running = False
            t.join(timeout=3)
            self.assertEqual(
                a.gettimeout(), 5.0,
                "reader 线程改写了共享 socket 的超时，send 会退化成 1 秒超时",
            )
        finally:
            d.running = False
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
