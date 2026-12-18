#!/usr/bin/env python3
"""Report StandUp outcomes and compare Walk, Roller and Roulade ONNX output with joint feedback."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from statistics import median


def load(path):
    sessions = []
    events = Counter()
    standup_events = []
    hardware_events = []
    with path.open(encoding="utf-8") as log:
        for line in log:
            if not line.endswith("\n"):
                events["truncated"] += 1
                break
            record = json.loads(line)
            kind = record["type"]
            if kind == "robotd":
                if (record["schema"], record["observation_len"], record["action_len"]) != (1, 61, 14):
                    raise ValueError("不支持的日志版本或 ONNX 张量维度")
                sessions.append((record, []))
            elif kind == "roller_home":
                if not sessions or any(len(record[key]) != 15 for key in ("positions_rad", "requested_rad")):
                    raise ValueError("轮滑回位记录应含 15 路反馈和目标")
                sessions[-1][1].append(record)
            elif kind in ("walk", "roller", "standup", "roulade"):
                if not sessions or len(record["observation"]) != 61 or (
                    record["action"] is not None and len(record["action"]) != 14
                ):
                    raise ValueError(f"无效 {kind} 帧，tick {record['tick']}")
                sessions[-1][1].append(record)
            elif kind in ("standup_client", "standup_status"):
                standup_events.append(record)
            elif kind in ("servo_error", "imu_diagnostic"):
                hardware_events.append(record)
            else:
                events[kind] += record.get("count", 1)
    return sessions, events, standup_events, hardware_events


def p95(values):
    ordered = sorted(value for value in values if value is not None)
    return f"{ordered[math.ceil(len(ordered) * 0.95) - 1]:.4f}" if ordered else "—"


def value(frame, field, slot):
    values = frame[field]
    return values[slot] if values is not None else None


def delta(a, b):
    return abs(a - b) if a is not None and b is not None else None


def goal(frame, slot):
    counts = value(frame, "goal_counts", slot)
    return math.pi - counts * (math.tau / 4096) if counts is not None else value(frame, "written_rad", slot)


def command(frame):
    return tuple(round(v, 3) if v is not None else None for v in frame["observation"][48:51])


def compare(header, twist, pairs):
    print(f"\n指令 vx/vy/yaw {twist}，连续拍对 {len(pairs)}")
    print("| 舵机 | Δ动作 | Δ缩放目标 | Δ滤后目标 | Δ下发目标 | Δ实测位置 | 下发/下一拍实测误差 | HD1910 限幅拍 |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for ident in (20, 10, 21, 11, 22, 12, 23, 13, 24, 14):
        slot = header["joint_ids"].index(ident)
        action_slot = header["action_joint_ids"].index(ident)
        measurements = [
            p95(delta(value(a, "action", action_slot), value(b, "action", action_slot)) for a, b in pairs),
            *(p95(delta(value(a, field, slot), value(b, field, slot)) for a, b in pairs)
              for field in ("unfiltered_rad", "filtered_rad")),
            p95(delta(goal(a, slot), goal(b, slot)) for a, b in pairs),
            p95(delta(value(a, "positions_rad", slot), value(b, "positions_rad", slot))
                for a, b in pairs if a["currents_ma"] is not None and b["currents_ma"] is not None),
            p95(delta(goal(a, slot), value(b, "positions_rad", slot))
                for a, b in pairs if b["currents_ma"] is not None),
        ]
        # A half count is expected quantization. Larger deviations indicate endpoint clipping.
        clipped = sum((delta(goal(b, slot), value(b, "written_rad", slot)) or 0) > math.pi / 4096 + 1e-8
                      for _, b in pairs if b["goal_counts"] is not None)
        count = str(clipped) if any(b["goal_counts"] is not None for _, b in pairs) else "—"
        print(f"| {ident} {header['joint_names'][slot]} | {' | '.join(measurements)} | {count} |")

    spikes = []
    for a, b in pairs:
        for ident in (20, 21, 22, 23, 24):
            action_slot = header["action_joint_ids"].index(ident)
            jump = delta(value(a, "action", action_slot), value(b, "action", action_slot))
            if jump is not None:
                spikes.append((jump, ident, a, b))
    for jump, ident, a, b in sorted(spikes, key=lambda entry: entry[0], reverse=True)[:3]:
        slot = header["joint_ids"].index(ident)
        t = datetime.fromtimestamp(b["unix_us"] / 1e6, timezone.utc).isoformat(timespec="milliseconds")
        print(f"- {t} tick {b['tick']}，ID{ident} Δ动作 {jump:.4f}，"
              f"目标 {_fmt(goal(a, slot))}→{_fmt(goal(b, slot))} rad，"
              f"反馈 {_fmt(value(a, 'positions_rad', slot))}→{_fmt(value(b, 'positions_rad', slot))} rad，"
              f"速度 {_fmt(value(a, 'velocities_rad_s', slot))}→{_fmt(value(b, 'velocities_rad_s', slot))} rad/s，"
              f"电流 {_fmt(value(b, 'currents_ma', slot))} mA。")


def _fmt(value):
    return f"{value:.4f}" if value is not None else "—"


def report_hardware(sessions, events):
    imu_recording = any("imu_diagnostic" in header.get("streams", []) for header, _ in sessions)
    if not events and not imu_recording:
        return
    print("\n## 舵机与 IMU 诊断")
    errors = defaultdict(list)
    imu_counts = Counter()
    imu_last_error = {}
    jumps = []
    for event in events:
        if event["type"] == "servo_error":
            qualified = set()
            for servo in event["servos"]:
                device = f"ID{servo['id']} {servo['joint']}"
                if servo["evidence"] == "checksum_header":
                    device += "（CRC 失败帧头）"
                if device not in qualified:
                    errors[(event["operation"], device)].append((event, servo["detail"]))
                    qualified.add(device)
            if not qualified:
                errors[(event["operation"], "总线，舵机 ID 待定位")].append((event, event["error"]))
        else:
            imu_counts.update(event["findings"])
            if event["read_error"]:
                imu_last_error[event["findings"][0]] = event["read_error"]
            if any(finding.endswith("_jump") for finding in event["findings"]):
                jumps.append(event)
    for (operation, device), rows in sorted(errors.items()):
        last, detail = rows[-1]
        at = datetime.fromtimestamp(last["unix_us"] / 1e6, timezone.utc).astimezone().isoformat(timespec="milliseconds")
        tick = f" tick {last['tick']}" if last["tick"] is not None else ""
        print(f"- 舵机 {device}，{operation} {len(rows)} 次，最后 {at}{tick}，{detail}")
    if imu_counts or imu_recording:
        print(f"- IMU 疑似突变 {len(jumps)} 条，事件计数 {dict(imu_counts)}，最后的读错信息 {imu_last_error}。")
    for event in sorted(jumps, key=lambda row: max(row['attitude_delta_deg'] / 15, row['gravity_delta_deg'] / 15,
                                                   row['gyro_delta_rad_s'] / 3), reverse=True)[:5]:
        at = datetime.fromtimestamp(event["unix_us"] / 1e6, timezone.utc).astimezone().isoformat(timespec="milliseconds")
        source = "滤波前" if event["before_filter"] is not None else "控制层"
        print(f"- IMU 疑似突变 {at} tick {event['tick']}，{source} {event['dt_ms']:.1f} ms 内，"
              f"姿态 Δ{event['attitude_delta_deg']:.1f}°，重力方向 Δ{event['gravity_delta_deg']:.1f}°，"
              f"角速度 Δ{event['gyro_delta_rad_s']:.2f} rad/s。")


def report_roller_home(sessions):
    count = 0
    for header, frames in sessions:
        home = [f for f in frames if f["type"] == "roller_home"]
        if not home:
            continue
        count += len(home)
        idle = [f for f in home if f["policy"] == "stand"]
        errors = sum(f["write_error"] is not None for f in home)
        print(f"\n## robotd {header['pid']} 轮滑固定回位")
        waiting = sum(f["policy"] == "roller_wait" for f in home)
        print(f"回位 {len(home)-len(idle)-waiting} 帧，等待放直 {waiting} 帧，待命 {len(idle)} 帧，写入错误 {errors} 帧。")
        if idle:
            print("待命时目标与实测角度的绝对误差 P95（rad），含独立嘴部。")
            for i, ident in enumerate(header["joint_ids"]):
                error = p95(delta(value(f, "requested_rad", i), value(f, "positions_rad", i))
                            for f in idle if f["currents_ma"] is not None)
                print(f"- ID {ident} {header['joint_names'][i]}  {error}")
    return count


def report_standup(sessions, events):
    if not events and not any(f["type"] == "standup" for _, frames in sessions for f in frames):
        return 0
    print("\n## 起身诊断")
    for event in events:
        phase = event["phase"]
        if event["type"] == "standup_status":
            at = datetime.fromtimestamp(event["unix_us"] / 1e6, timezone.utc).astimezone().isoformat(timespec="milliseconds")
            origin = "自动" if event["automatic"] else "手动"
            print(f"- {at} {origin}起身 {phase}，tick {event['tick']}，"
                  f"重力 Z {_fmt(event['gravity'][2])}，角速度 {_fmt(event['angular_speed'])} rad/s，"
                  f"直立 {event['upright_ms']} ms，剩余 {event['remaining_ms']} ms，"
                  f"IMU 就绪={event['imu_ready']}，复用 {event['imu_stale_run']}，"
                  f"读错 {event['imu_read_errors']}，新舵机反馈={event['servo_fresh']}，"
                  f"原因 {event['reason'] or '—'}，保护 {event['protection'] or '—'}，"
                  f"总线错误 {event['bus_error'] or '—'}。")
        elif phase == "health":
            health = event["health"]
            imu = (health.get("imu") or {}).get("ready")
            print(f"- {event['at']} 尝试 {event['attempt']}，服务健康={health.get('healthy')}，"
                  f"IMU 就绪={imu}，{health.get('reason') or '无异常原因'}。")
        else:
            detail = event.get("detail") or event.get("model") or (event.get("models") or {}).get("stand") or ""
            stage = event.get("stage", "")
            print(f"- {event['at']} 尝试 {event['attempt']}，键盘 {phase} {stage} {detail}".rstrip())

    for header, frames in sessions:
        frames = [f for f in frames if f["type"] == "standup"]
        if frames:
            models = {f['model']['path'] for f in frames}
            errors = Counter(f[field] for f in frames for field in ("write_error", "inference_error") if f[field])
            limits = Counter(l for f in frames for l in f["limits"])
            print(f"robotd {header['pid']} 起身推理 {len(frames)} 帧，模型 {', '.join(sorted(models))}，"
                  f"推理和写入错误 {dict(errors)}，限制 {dict(limits)}。")
    return len(events) or 1


def report_motion(sessions, kind, title, feedback):
    total = 0
    for header, frames in sessions:
        frames = [frame for frame in frames if frame["type"] == kind]
        if not frames:
            continue
        total += len(frames)
        print(f"\n## {title} · robotd {header['pid']}")
        for path, digest in sorted({(f["model"]["path"], f["model"]["sha256"] or "未知") for f in frames}):
            print(f"- 模型 {path}，SHA-256 {digest}")
        for label, matches in (
            ("无新舵机反馈", [f for f in frames if not f[feedback]["servo_fresh"]]),
            ("IMU 缺样或复用", [f for f in frames if not f["imu_fresh"]]),
            ("推理错误", [f for f in frames if f["inference_error"]]),
            ("非有限输入或输出", [f for f in frames if None in f["observation"] or None in (f["action"] or ())]),
            ("写入错误", [f for f in frames if f["write_error"]]),
            ("限幅", [f for f in frames if f["limits"]]),
        ):
            first = min((f["unix_us"] for f in matches), default=None)
            stamp = datetime.fromtimestamp(first / 1e6, timezone.utc).astimezone().isoformat(
                timespec="milliseconds") if first is not None else "—"
            print(f"- {label} {len(matches)} / {len(frames)} 帧，首次 {stamp}。")
        pairs = [(a, b) for a, b in zip(frames, frames[1:])
                 if b["tick"] == a["tick"] + 1 and b[feedback]["servo_fresh"]]
        fresh = [f for f in frames if f[feedback]["servo_fresh"]]
        print("| 舵机 | 峰值绝对电流 (mA) | 下发目标到下一拍实测误差 P95 (rad) |")
        print("| --- | ---: | ---: |")
        for slot, ident in enumerate(header["joint_ids"]):
            peak = max((abs(current) for f in fresh
                        if (current := value(f, "currents_ma", slot)) is not None), default=None)
            tracking = p95(delta(goal(a, slot), value(b, "positions_rad", slot)) for a, b in pairs)
            print(f"| {ident} {header['joint_names'][slot]} | {_fmt(peak)} | {tracking} |")
    return total


def report(sessions, events, standup_events, hardware_events):
    print("# Walk、轮滑、起身与前翻滚诊断")
    report_hardware(sessions, hardware_events)
    home_samples = report_roller_home(sessions)
    diagnosed = report_standup(sessions, standup_events)
    roll_samples = report_motion(sessions, "roulade", "前翻滚", "roll_feedback")
    roller_samples = report_motion(sessions, "roller", "轮滑", "roller_feedback")
    print("\n## Walk 闭环")
    print("相邻拍指标均为绝对变化的 P95；角度用 rad，原始 ONNX 动作用模型单位。"
          "舵机反馈在本拍下发之前读取，因此用下一拍反馈计算跟踪误差。")
    print(f"采集事件 {dict(events)}")
    samples = 0
    for header, frames in sessions:
        frames = [f for f in frames if f["type"] == "walk"]
        build = header["build"]
        print(f"\n## robotd {header['pid']} · {build['version']} · {build.get('revision')} · {build.get('built_at')}")
        for path, digest in sorted({(f["model"]["path"], f["model"]["sha256"] or "未知") for f in frames}):
            print(f"- 模型 {path}，SHA-256 {digest}")
        groups = defaultdict(list)
        missed = mismatched = 0
        periods = []
        for a, b in zip(frames, frames[1:]):
            if b["tick"] != a["tick"] + 1 or a["model"] != b["model"]:
                missed += max(0, b["tick"] - a["tick"] - 1)
                continue
            periods.append(b["monotonic_us"] - a["monotonic_us"])
            mismatched += a["action"] is not None and a["action"] != b["observation"][34:48]
            if command(a) == command(b):
                groups[command(b)].append((a, b))
        samples += len(frames)
        missing_feedback = sum(f["currents_ma"] is None for f in frames)
        inference_errors = sum(f["inference_error"] is not None for f in frames)
        nonfinite = sum(None in f["observation"] or (f["action"] is not None and None in f["action"]) for f in frames)
        write_errors = sum(f["write_error"] is not None for f in frames)
        stale_imu = sum(not f["imu_fresh"] for f in frames)
        limits = Counter(limit for f in frames for limit in f["limits"])
        print(f"{len(frames)} 帧，推理错误 {inference_errors}，非有限张量 {nonfinite}，"
              f"写入错误 {write_errors}，无新舵机读数 {missing_feedback}，IMU 复用 {stale_imu}，"
              f"上一拍动作回填差异 {mismatched}，帧号间隔累计 {missed}（含其它策略或暂停）。")
        if periods:
            print(f"拍间隔中位数 {median(periods) / 1000:.2f} ms，最长 {max(periods) / 1000:.2f} ms，限制事件 {dict(limits)}。")
        for twist, pairs in sorted(groups.items(), key=lambda item: len(item[1]), reverse=True):
            compare(header, twist, pairs)
    return samples or roll_samples or roller_samples or home_samples or diagnosed or len(hardware_events)


def replay(path, sessions):
    import numpy as np
    import onnxruntime as ort

    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    frames = [f for _, group in sessions for f in group
              if f["type"] != "roller_home" and f["model"]["sha256"] == digest and f["action"] is not None
              and None not in f["action"] and None not in f["observation"]]
    if not frames:
        raise ValueError("没有 SHA-256 匹配且输入输出均可重放的帧")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    model = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    name = model.get_inputs()[0].name
    max_abs, mismatches = 0.0, 0
    for frame in frames:
        action = model.run(None, {name: np.asarray([frame["observation"]], dtype=np.float32)})[0].reshape(-1)
        logged = np.asarray(frame["action"], dtype=np.float32)
        max_abs = max(max_abs, float(np.max(np.abs(action - logged))))
        mismatches += not np.allclose(action, logged, rtol=1e-4, atol=1e-5)
    print(f"\nONNX 重放 {len(frames)} 帧，最大绝对差 {max_abs:.3g}，超差 {mismatches} 帧。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--model", type=Path, help="用 SHA-256 匹配的原始 ONNX 离线重放（需要 onnxruntime 和 numpy）")
    args = parser.parse_args()
    try:
        sessions, events, standup_events, hardware_events = load(args.log)
        if not report(sessions, events, standup_events, hardware_events):
            parser.exit(1, "日志没有硬件诊断、起身诊断或 Walk / 轮滑 / 前翻滚推理帧。\n")
        if args.model:
            replay(args.model, sessions)
    except (OSError, ValueError, KeyError, ImportError) as error:
        parser.exit(1, f"分析失败：{error}\n")


if __name__ == "__main__":
    main()
