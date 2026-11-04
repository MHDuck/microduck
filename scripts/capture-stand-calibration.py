#!/usr/bin/env python3
"""Read-only standing capture. Writes a candidate JSON; never enables or moves the robot."""
import argparse
import ast
import hashlib
import json
import math
from pathlib import Path
import re
import socket
import statistics
import time
import tomllib

IDS = [20, 21, 22, 23, 24, 30, 31, 32, 33, 10, 11, 12, 13, 14]
JOINTS = [0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14]


def official_stand(folder):
    page = (folder / "index.html").read_text(encoding="utf-8")
    angles = ast.literal_eval(re.search(r"const DEFAULT_POSITION = (\{.*?\});", page, re.S)[1])
    directions = json.loads((folder / "directions.json").read_text(encoding="utf-8"))
    if any(directions.get(str(sid)) not in (-1, 1) for sid in IDS):
        raise ValueError("servo-web directions must explicitly cover all 14 policy servos")
    counts = [round(2048 + angles[sid] * 4096 / math.tau * directions[str(sid)]) for sid in IDS]
    if any(not 0 <= count <= 4095 for count in counts):
        raise ValueError("official stand exceeds single-turn servo travel")
    return [(2048 - count) * math.tau / 4096 for count in counts]


def eligible(state):
    safety = state.get("safety", {})
    fall = safety.get("fall") or {}
    movement = state.get("move", {})
    vectors = [state.get("joints", []), state.get("targets", []), safety.get("gravity", [])]
    if any(len(v) != n or any(not isinstance(x, (int, float)) or not math.isfinite(x) for x in v)
           for v, n in zip(vectors, (15, 15, 3))):
        return False
    return (state.get("policy") == "stand" and not safety.get("fallen", True)
            and not safety.get("limp", True) and safety.get("gain", 0) is not None
            and safety.get("gain", 0) > 0 and fall.get("imu_ready") is True
            and fall.get("imu_fresh") is True and fall.get("recovery_active") is False
            and not fall.get("recovery_failed", True) and vectors[2][2] < -0.9
            and not movement.get("limited_by", [])
            and all(len(movement.get(k, [])) == 3
                    and all(math.isfinite(x) and abs(x) < 1e-4 for x in movement[k])
                    for k in ("requested", "applied")))


def calculate(rows, desired, model_hash):
    measured = [statistics.mean(row["joints"][j] for row in rows) for j in JOINTS]
    spread = [max(row["joints"][j] for row in rows) - min(row["joints"][j] for row in rows) for j in JOINTS]
    tracking = [max(abs(row["joints"][j] - row["targets"][j]) for row in rows) for j in JOINTS]
    correction = [goal - actual for goal, actual in zip(desired, measured)]
    if max(spread) > math.radians(3) or max(tracking) > math.radians(6):
        raise ValueError("joint motion or tracking error is too large for standing calibration")
    if max(map(abs, correction)) > 0.35:
        raise ValueError("correction exceeds 0.35 rad; inspect assembly, directions and servo zero first")
    return {"model_sha256": model_hash, "offset_rad": correction, "servo_ids": IDS,
            "measured_rad": measured, "desired_rad": desired, "range_rad": spread,
            "samples": len(rows), "duration_s": rows[-1]["t"] - rows[0]["t"],
            "note": "Candidate from uncalibrated ONNX standing; application and recapture required to verify."}


def capture(stream, model, desired, timeout=60):
    for ident, method, params in [(1, "hello", {"api_version": 18}), (2, "robot.subscribe", {"hz": 10})]:
        stream.sendall((json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}) + "\n").encode())
    rows, last_t = [], None
    acknowledged = False
    deadline = time.monotonic() + timeout
    model_hash = hashlib.sha256(model.read_bytes()).hexdigest()
    with stream.makefile("rb") as reader:
        while time.monotonic() < deadline:
            line = reader.readline(1048576)
            if not line or not line.endswith(b"\n"):
                raise ValueError("robotd stream closed or invalid frame")
            message = json.loads(line)
            if "error" in message:
                raise ValueError(str(message["error"]))
            if message.get("id") == 2:
                result = message.get("result") or {}
                if not result.get("accepted") or result.get("stand") != model.name:
                    raise ValueError("runtime standing model does not match requested model")
                acknowledged = True
            if message.get("method") != "robot.state":
                continue
            row = message["params"]
            tick = row.get("t")
            if not isinstance(tick, (int, float)) or not math.isfinite(tick):
                raise ValueError("invalid state timestamp")
            if not acknowledged or not eligible(row) or (last_t is not None and not 0 < tick - last_t < 0.5):
                rows = []
            else:
                rows.append(row)
                while len(rows) > 2 and tick - rows[1]["t"] >= 3:
                    rows.pop(0)
                if len(rows) >= 20 and tick - rows[0]["t"] >= 3:
                    try:
                        return calculate(rows, desired, model_hash)
                    except ValueError:
                        rows = []
            last_t = tick
    raise TimeoutError("no continuous 3-second stable standing window within timeout")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default="/run/robotd.sock")
    parser.add_argument("--config", type=Path, default=Path("/etc/robot/robotd.toml"))
    parser.add_argument("--servo-web", type=Path, default=Path("/home/radxa/microduck/tools/servo-web"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    policy = tomllib.loads(args.config.read_text(encoding="utf-8"))["policy"]
    # shortcut: initial calibration only; runtime-reported applied offsets are needed for recalibration.
    if policy.get("stand_calibration"):
        raise ValueError("capture requires an uncalibrated runtime; stand_calibration is already configured")
    model = Path(policy["stand"])
    desired = official_stand(args.servo_web)
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(5)
        stream.connect(args.socket)
        report = capture(stream, model, desired)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
