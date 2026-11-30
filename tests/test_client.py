#!/usr/bin/env python3
"""yeelight-client.py 的错误报告测试

客户端以前静默吞掉所有异常：命令丢了没有任何痕迹，排查时只能猜。
现在约定：
- daemon 未运行（socket 文件不存在）→ 静默，这是正常的「关闭」状态；
- 其它失败（socket 残留但没人监听、发送失败）→ 回报错误，命令可能丢了。

文件名带连字符，用 importlib 按路径加载。
"""

import importlib.util
import os
import shutil
import socket
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_client_module():
    path = os.path.join(ROOT, "yeelight-client.py")
    spec = importlib.util.spec_from_file_location("yeelight_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = load_client_module()


class ClientErrorReportingTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="yeelight-client-")
        self.path = os.path.join(self.tmpdir, "test.sock")
        self._orig = client.SOCKET_PATH
        client.SOCKET_PATH = self.path

    def tearDown(self):
        client.SOCKET_PATH = self._orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_daemon_not_running_is_silent(self):
        """socket 文件不存在 = daemon 没开，属正常状态，不该报错"""
        ok, error = client.send_command("done")
        self.assertFalse(ok)
        self.assertIsNone(error, "daemon 未运行时不应报警")

    def test_stale_socket_is_reported(self):
        """socket 文件还在但没人监听 —— daemon 崩了，命令丢了，必须报"""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)   # 只 bind 不 listen，连接会被拒绝
        s.close()
        self.assertTrue(os.path.exists(self.path))

        ok, error = client.send_command("done")
        self.assertFalse(ok)
        self.assertIsNotNone(error, "socket 残留时应报告发送失败")
        self.assertIn("done", error, "错误信息应带上命令名")

    def test_successful_send_has_no_error(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.settimeout(3)
        server.bind(self.path)
        server.listen(1)
        received = []

        def accept_one():
            try:
                conn, _ = server.accept()
                received.append(conn.recv(1024))
                conn.close()
            except OSError:
                pass

        t = threading.Thread(target=accept_one, daemon=True)
        t.start()
        try:
            ok, error = client.send_command("wait", 7.0)
            t.join(timeout=3)
            self.assertTrue(ok)
            self.assertIsNone(error)
            self.assertIn(b'"state"', received[0])
            self.assertIn(b'wait', received[0])
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
