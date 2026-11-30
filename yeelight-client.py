#!/usr/bin/env python3
"""
Yeelight Client - 通过 Unix Socket 与 daemon 通信

使用方式:
    python3 yeelight-client.py --state done
    python3 yeelight-client.py --state thinking --duration 300
"""

import socket
import json
import argparse
import sys

SOCKET_PATH = "/tmp/yeelight.sock"

def send_command(state, duration=5.0):
    """发送命令到 daemon

    返回 (ok, error)：
      - (True, None)     已送达
      - (False, None)    daemon 未运行（socket 文件不存在），属正常的关闭状态
      - (False, "原因")  发送失败，命令可能丢了

    以前这里吞掉所有异常，命令丢了没有任何痕迹，排查时只能猜。
    """
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2)  # 快速失败
    try:
        try:
            sock.connect(SOCKET_PATH)
        except FileNotFoundError:
            # socket 文件不存在 = daemon 没开，不是错误
            return False, None
        except OSError as e:
            return False, f"连接 daemon 失败，{state} 未送达（{SOCKET_PATH}）: {e}"

        cmd = {"state": state, "duration": duration}
        try:
            sock.send((json.dumps(cmd) + "\n").encode())
        except OSError as e:
            return False, f"发送 {state} 失败: {e}"

        # 不等响应直接关闭：daemon 是先启动效果线程再立刻回 {"status":"ok"}，
        # 回包并不慢，但等它会让每次 hook 都多花一个往返。
        # daemon 侧已把这种「客户端不等响应就关闭」当作正常用法处理。
        return True, None
    finally:
        sock.close()

def main():
    parser = argparse.ArgumentParser(description="Yeelight Client")
    parser.add_argument("--state", "-s", required=True,
                        choices=['start', 'thinking', 'done', 'wait', 'interrupt',
                                 'complete', 'end', 'off', 'minimax'])
    parser.add_argument("--duration", "-d", type=float, default=5.0)

    args = parser.parse_args()

    ok, error = send_command(args.state, args.duration)
    if error:
        print(f"yeelight-client: {error}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())