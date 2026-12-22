"""Loopback-only integration test. Python 3.11+, websockets 14+, libopus0.
The real voiced performs HTTP, WS, RPC, Opus decode, subprocess and EOF handling.
No real device credentials, network service, microphone or sound card are used.
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from websockets.asyncio.server import serve


def assert_no_tcp_listener(pid):
    """Even after enable, voiced itself must not expose a TCP server."""
    owned = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            owned.add(os.readlink(fd))
        except FileNotFoundError:
            pass
    for name in ("tcp", "tcp6"):
        table = Path(f"/proc/{pid}/net/{name}")
        if table.exists():
            for row in table.read_text().splitlines()[1:]:
                fields = row.split()
                if fields[3] == "0A":
                    assert f"socket:[{fields[9]}]" not in owned, "unexpected voiced listener"


async def main(binary):
    bound = False
    bad_ota = False
    received, checks, errors = [], [], []

    async def ota(reader, writer):
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            length = int(header.split("content-length: ")[1].split("\r\n")[0])
            req = json.loads(await reader.readexactly(length))
            assert "device-id: 02:00:00:00:00:10" in header and req["uuid"] == "test-uuid"
            checks.append(req)
            result = {"websocket": {"url": cloud_url, "token": "short-lived"}} if bound else {
                "activation": {"code": "001234", "message": "private"}}
            body = json.dumps({} if bad_ota else result).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        except Exception as e:
            errors.append(e)
        finally:
            writer.close()

    async def cloud(ws):
        try:
            headers = ws.request.headers
            assert headers["Authorization"] == "Bearer short-lived"
            assert headers["Protocol-Version"] == "1" and headers["Client-Id"] == "test-uuid"
            hello = json.loads(await ws.recv())
            assert hello["type"] == "hello" and "features" not in hello
            assert hello["audio_params"]["sample_rate"] == 24000
            await ws.send(json.dumps(dict(hello, session_id="cloud-1")))
            async for raw in ws:
                assert isinstance(raw, str), "unexpected uplink audio"
                msg = json.loads(raw)
                assert msg == dict(session_id="cloud-1", type="listen", state="detect", text=msg["text"])
                received.append(msg["text"])
                if msg["text"] == "reject":
                    await ws.send('{"type":"alert","message":"detect 仅用于唤醒词"}')
                    continue
                if msg["text"] == "disconnect":
                    await ws.close()
                    break
                for event in [dict(type="stt", text="echo"), dict(type="llm", emotion="happy", text="not reply"),
                              dict(type="mcp", payload={"method": "robot.move"}),
                              dict(type="tts", state="start"),
                              dict(type="tts", state="sentence_start", text="嘎嘎！")]:
                    await ws.send(json.dumps(event))
                if msg["text"] != "silent":
                    await ws.send(b"\xf8\xff\xfe")  # standard 20 ms Opus silence
                if msg["text"] == "hold":
                    await ws.wait_closed()
                    break
                await ws.send(json.dumps(dict(type="tts", state="sentence_start", text="你好")))
                await ws.send('{"type":"tts","state":"stop"}')
        except Exception as e:
            from websockets.exceptions import ConnectionClosed
            if not isinstance(e, ConnectionClosed):
                errors.append(e)

    async with serve(cloud, "127.0.0.1", 0) as cloud_server, \
            await asyncio.start_server(ota, "127.0.0.1", 0) as http:
        cloud_url = "ws://127.0.0.1:%s/" % cloud_server.sockets[0].getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            config = dict(socket=tmp + "/voice.sock",
                          device_id="02:00:00:00:00:10", client_id="test-uuid",
                          ota_url="http://127.0.0.1:%s/" % http.sockets[0].getsockname()[1],
                          ws_url=cloud_url, ws_token="stub", playback_device="default")
            (path / "cfg").write_text(json.dumps(config))
            (path / "aplay").write_text("""#!/usr/bin/env python3
import sys, time, pathlib, os
assert sys.argv[1:] == ['-q','-N','-D','default','-t','raw','-f','S16_LE','-r','24000','-c','2']
pathlib.Path('pid').write_text(str(os.getpid()))
pcm = sys.stdin.buffer.read()
assert len(pcm) == 480 * 2 * 2
time.sleep(.2)
pathlib.Path('played').write_bytes(pcm)
sys.exit(int(pathlib.Path('fail').exists()))
""")
            (path / "aplay").chmod(0o700)
            proc = await asyncio.create_subprocess_exec(str(Path(binary).resolve()), "cfg", cwd=path,
                env={**os.environ, "PATH": tmp + ":" + os.environ["PATH"]})
            try:
                for _ in range(150):
                    if (path / "voice.sock").exists():
                        break
                    await asyncio.sleep(.02)
                assert proc.returncode is None
                cli = await asyncio.create_subprocess_exec(
                    sys.executable, str(Path(__file__).resolve().parents[1] / "voice_cli.py"),
                    "status", "--socket", config["socket"],
                    stdout=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL)
                output, _ = await cli.communicate()
                assert cli.returncode == 0 and json.loads(output)["result"]["state"] == "disabled"
                assert_no_tcp_listener(proc.pid)
                ipc_reader, ipc_writer = await asyncio.open_unix_connection(config["socket"])
                try:
                    counter = 0

                    async def rpc(op, expect=None, method="voice.chat", **args):
                        nonlocal counter
                        counter += 1
                        req = dict(jsonrpc="2.0", id=counter, method=method, params={"op": op, **args})
                        ipc_writer.write(json.dumps(req).encode() + b"\n")
                        await ipc_writer.drain()
                        response = (await asyncio.wait_for(ipc_reader.readline(), 2)).decode()
                        assert "short-lived" not in response and "test-uuid" not in response
                        res = json.loads(response)
                        assert res["id"] == counter
                        if expect:
                            assert res["error"]["message"] == expect, res
                            return
                        return res["result"]

                    async def wait(state):
                        for _ in range(200):
                            r = await rpc("status")
                            if r["state"] == state:
                                return r
                            await asyncio.sleep(.015)
                        raise AssertionError((state, r, errors))

                    assert (await rpc("status"))["state"] == "disabled" and not checks
                    # All operations use the control session alone. No additional fields are accepted.
                    for op in ("status", "enable", "restart", "disable"):
                        await rpc(op, audio="bad", expect="INVALID_PARAMS")
                    assert not checks
                    await rpc("status", method="robot.move", expect="VOICE_ONLY")
                    await rpc("submit", text="x", turn_id="one", expect="DISABLED")
                    ipc_writer.write(b"bad input\n")
                    await ipc_writer.drain()
                    assert json.loads(await ipc_reader.readline())["error"]["code"] == -32700
                    await rpc("enable")
                    assert (await wait("needs_binding"))["activation_code"] == "001234"
                    await rpc("enable")
                    assert len(checks) == 1
                    await rpc("submit", text="x", turn_id="one", expect="NEEDS_BINDING")
                    bound = True
                    await rpc("restart")
                    assert (await wait("ready"))["activation_code"] is None
                    assert_no_tcp_listener(proc.pid)
                    for text in ["   ", "啊" * 342, "x\x00y"]:
                        await rpc("submit", text=text, turn_id="one", expect="INVALID_TEXT_OR_ID")
                    await rpc("submit", text="x", turn_id="one", audio="bad", expect="INVALID_PARAMS")
                    args = dict(text="  这是一段超过十个字的普通中文对话  ", turn_id="one")
                    await rpc("submit", **args)
                    await rpc("submit", **args)
                    await rpc("submit", text="x", turn_id="one", expect="TURN_CONFLICT")
                    await rpc("submit", text="x", turn_id="two", expect="BUSY")
                    await wait("speaking")
                    assert not (path / "played").exists()
                    await wait("ready")
                    assert (path / "played").stat().st_size == 1920
                    turn = await rpc("turn", turn_id="one")
                    assert turn["state"] == "completed" and turn["reply_text"] == "嘎嘎！你好" and turn["emotion"] == "happy"
                    assert received == [args["text"].strip()]
                    reader, writer = await asyncio.open_unix_connection(config["socket"])
                    writer.write(json.dumps(dict(jsonrpc="2.0", id="rtc", method="voice.chat",
                        params=dict(op="status"))).encode() + b"\n")
                    await writer.drain()
                    assert json.loads(await reader.readline())["result"]["turn"] == turn
                    writer.close()
                    await writer.wait_closed()
                    await rpc("turn", turn_id="missing", expect="TURN_NOT_FOUND")
                    for op in ["cancel", "disable"]:
                        (path / "pid").unlink(missing_ok=True)
                        await rpc("submit", text="hold", turn_id=op)
                        await wait("speaking")
                        for _ in range(100):
                            if (path / "pid").exists():
                                break
                            await asyncio.sleep(.01)
                        pid = int((path / "pid").read_text())
                        await rpc("cancel", turn_id="one", expect="NOT_ACTIVE")
                        await rpc(op, **({"turn_id": op} if op == "cancel" else {}))
                        assert (await rpc("turn", turn_id=op))["state"] == "cancelled"
                        if op == "disable":
                            await wait("disabled")
                            await rpc("enable")
                        await wait("ready")
                        for _ in range(100):
                            if not Path(f"/proc/{pid}").exists():
                                break
                            await asyncio.sleep(.01)
                        assert not Path(f"/proc/{pid}").exists()
                    for text, reason in [("reject", "TEXT_UNSUPPORTED"), ("silent", "NO_AUDIO"),
                                         ("disconnect", "DISCONNECTED"), ("fail", "PLAYBACK_FAILED")]:
                        if text == "fail":
                            (path / "fail").touch()
                        await rpc("submit", text=text, turn_id=text)
                        assert (await wait("error"))["turn"]["failure"] == reason
                        await rpc("restart")
                        await wait("ready")
                    # A bound board keeps its cloud identity, including across a new App session.
                    await rpc("disable")
                    assert (await rpc("status"))["activation_code"] is None
                    await rpc("enable")
                    assert (await wait("ready"))["activation_code"] is None
                    assert all(c["uuid"] == "test-uuid" for c in checks)
                    bad_ota = True
                    await rpc("restart")
                    assert (await wait("error"))["error"] == "OTA_INVALID"
                    await rpc("disable")
                    assert not errors, errors
                    print("PASS: 7 operations without local credentials, first binding and bound restart, Unix IPC, no TCP listener, cloud WS, Opus/PCM, cancel and errors")
                finally:
                    ipc_writer.close()
                    await ipc_writer.wait_closed()
            finally:
                if proc.returncode is None:
                    proc.terminate()
                await proc.wait()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "target/debug/voiced"))
