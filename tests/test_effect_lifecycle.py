#!/usr/bin/env python3
"""效果生命周期测试

修复的三个问题（都是「灯上 DONE 一直在刷」的直接原因）：

1. 新效果没有真正取代旧效果 —— run_effect 开头把共享的 interrupted 标志
   清成 False，等于把上一个效果复活；加上 preamble 不可中断、join 只等 1 秒，
   两个效果会并排跑几十秒。
2. 重复的同一状态每次都会把效果从头重放，一次工具风暴就重放很多轮。
3. 单条 DONE 有 26 帧，按设备限速 1 命令/秒就是 29 秒。

daemon 文件名带连字符，用 importlib 按路径加载。
"""

import importlib.util
import os
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load_daemon_module():
    path = os.path.join(ROOT, "yeelight-daemon.py")
    spec = importlib.util.spec_from_file_location("yeelight_daemon_lifecycle", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


daemon_module = load_daemon_module()


class FakeSock:
    """假装连上了设备：send 立即成功，不产生任何网络动作"""

    def settimeout(self, t):
        pass

    def send(self, data):
        pass

    def close(self):
        pass


def make_daemon(command_interval=0.02):
    d = daemon_module.YeelightDaemon(ip="203.0.113.1")
    d.sock = FakeSock()
    # 测试里别真的按 1 秒/条等
    d.command_interval = command_interval
    return d


def wait_until_idle(d, timeout=10):
    deadline = time.time() + timeout
    while d.effect_thread and d.effect_thread.is_alive() and time.time() < deadline:
        time.sleep(0.02)


class TestEffectSuperseding(unittest.TestCase):
    def test_new_effect_does_not_overlap_old_one(self):
        """新效果必须让旧效果停下，不能两个并排跑"""
        d = make_daemon()
        active = 0
        peak = 0
        guard = threading.Lock()
        orig = d.run_effect

        def spy(state, duration=5.0, gen=None):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            try:
                orig(state, duration, gen)
            finally:
                with guard:
                    active -= 1

        d.run_effect = spy
        try:
            d.handle_command({"state": "wait", "duration": 60})
            time.sleep(0.2)
            d.handle_command({"state": "done"})
            wait_until_idle(d)
        finally:
            d.running = False
        self.assertLessEqual(peak, 1, f"同时运行的效果数峰值 = {peak}，应该始终 ≤ 1")

    def test_old_effect_actually_stops(self):
        """旧效果线程必须自己结束，而不是一直挂在那里"""
        d = make_daemon()
        try:
            d.handle_command({"state": "wait", "duration": 60})
            time.sleep(0.2)
            old = d.effect_thread
            d.handle_command({"state": "done"})
            old.join(timeout=5)
            self.assertFalse(old.is_alive(), "旧效果没有被取代，仍在运行")
            wait_until_idle(d)
        finally:
            d.running = False


class TestDuplicateCoalescing(unittest.TestCase):
    def test_duplicate_state_does_not_restart(self):
        """同一个效果正在跑时，重复的同一状态不应把它从头重放"""
        d = make_daemon()
        calls = []
        orig = d.run_effect

        def spy(state, duration=5.0, gen=None):
            calls.append(state)
            orig(state, duration, gen)

        d.run_effect = spy
        try:
            d.handle_command({"state": "wait", "duration": 60})
            d.handle_command({"state": "wait", "duration": 60})
            d.handle_command({"state": "wait", "duration": 60})
            self.assertEqual(calls, ["wait"], "重复的 wait 把效果重放了")
        finally:
            d.running = False

    def test_different_state_still_restarts(self):
        d = make_daemon()
        calls = []
        orig = d.run_effect

        def spy(state, duration=5.0, gen=None):
            calls.append(state)
            orig(state, duration, gen)

        d.run_effect = spy
        try:
            d.handle_command({"state": "wait", "duration": 60})
            d.handle_command({"state": "done"})
            self.assertEqual(calls, ["wait", "done"])
            wait_until_idle(d)
        finally:
            d.running = False


class TestDoneDuration(unittest.TestCase):
    def test_done_uses_few_frames(self):
        """DONE 的帧数必须很少 —— 设备限速 1 命令/秒，帧数就是秒数"""
        d = make_daemon(command_interval=0)
        frames = []
        d.send_pixels = lambda grid: frames.append(grid)
        d.direct_mode_ready = True  # 跳过 takeover，只数效果帧
        try:
            d.handle_command({"state": "done"})
            wait_until_idle(d)
        finally:
            d.running = False
        self.assertLessEqual(
            len(frames), 8,
            f"DONE 发了 {len(frames)} 帧，按 1 命令/秒要 {len(frames)} 秒",
        )
        self.assertGreaterEqual(len(frames), 2, "DONE 至少要有渐入渐出")


class TestPreambleSkipping(unittest.TestCase):
    def test_preamble_skipped_when_already_direct(self):
        """已经处于 direct mode 时不必再发 3 条接管命令（省 3 秒）"""
        d = make_daemon(command_interval=0)
        d.direct_mode_ready = True
        sent = []
        d.send_command = lambda method, params=None, **kw: sent.append(method) or True
        d.send_pixels = lambda grid: None
        try:
            d.handle_command({"state": "done"})
            wait_until_idle(d)
        finally:
            d.running = False
        self.assertNotIn("activate_fx_mode", sent, "已经在 direct mode 却重复接管")

    def test_preamble_runs_when_mode_unknown(self):
        """刚启动/重连后 direct_mode_ready=False，必须先接管"""
        d = make_daemon(command_interval=0)
        d.direct_mode_ready = False
        sent = []
        d.send_command = lambda method, params=None, **kw: sent.append(method) or True
        d.send_pixels = lambda grid: None
        try:
            d.handle_command({"state": "done"})
            wait_until_idle(d)
        finally:
            d.running = False
        self.assertIn("activate_fx_mode", sent)
        self.assertTrue(d.direct_mode_ready)


if __name__ == "__main__":
    unittest.main()
