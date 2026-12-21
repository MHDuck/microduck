#!/usr/bin/env python3
"""Manual client for ws://<board>:8082/api/voice. No microphone access."""
import argparse
import asyncio
import getpass
import json
import os
import sys
import time
import uuid

from websockets.asyncio.client import connect


async def run(args):
    key = os.environ.get("DUCK_VOICE_KEY") or getpass.getpass("本机对话密钥 > ")
    op = args.op
    turn_id = args.turn_id or (uuid.uuid4().hex if op == "submit" else None)
    if op in ("turn", "cancel") and not turn_id:
        raise ValueError("请用 --turn-id 指定轮次")
    if op == "submit" and not args.text:
        raise ValueError("请在 submit 之后输入文字")
    async with connect(f"ws://{args.host}:{args.port}/api/voice", open_timeout=4, close_timeout=2) as ws:
        deadline = time.monotonic() + 115
        for seq in range(1, 241):
            params = dict(op=op, key=key)
            if op in ("turn", "cancel", "submit"):
                params["turn_id"] = turn_id
            if op == "submit":
                params["text"] = args.text
            await ws.send(json.dumps(dict(jsonrpc="2.0", id=seq, method="voice.chat", params=params),
                                     ensure_ascii=False))
            response = json.loads(await asyncio.wait_for(ws.recv(), 6))
            if response.get("id") != seq:
                raise ValueError("响应 id 不匹配")
            print(json.dumps(response, ensure_ascii=False), flush=True)
            if "error" in response:
                return 1
            state = response["result"]["state"]
            if state in ("failed", "error"):
                return 1
            if not args.wait or state not in ("checking", "connecting", "thinking", "speaking"):
                return 0
            if time.monotonic() > deadline:
                raise TimeoutError("查询超时，未重发原请求")
            op = "turn" if op in ("submit", "turn") else "status"
            await asyncio.sleep(.5)
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("op", choices="enable disable restart status submit turn cancel".split())
    parser.add_argument("text", nargs="?")
    parser.add_argument("--turn-id")
    parser.add_argument("--port", type=int, default=8082)
    parser.add_argument("--wait", action="store_true", help="只轮询状态，不自动重放消息")
    try:
        sys.exit(asyncio.run(run(parser.parse_args())))
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
    except Exception as exc:
        sys.exit(str(exc) or "连接或查询超时")
