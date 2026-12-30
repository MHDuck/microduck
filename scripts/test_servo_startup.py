"""Offline Linux robotd regression tests using a private pseudo-terminal.

    ROBOTD_TEST_BIN=/path/to/debug/robotd python3 -B scripts/test_servo_startup.py -v

No device path is accepted. Only robot.health is queried on the temporary socket.
"""

import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch


ROBOTD = os.getenv("ROBOTD_TEST_BIN")
IDS = (20, 21, 22, 23, 24, 30, 31, 32, 33, 34, 10, 11, 12, 13, 14)
FAULT_ID = 12


def simulator():
    # feetech imports pyserial for its hardware backend. SimSerial needs only the
    # protocol constants and decoder, and must never be able to open a device.
    tools = Path(__file__).resolve().parents[1] / "tools" / "servo-web"
    with patch.object(sys, "path", [str(tools), *sys.path]), \
            patch.dict(sys.modules, {"serial": types.ModuleType("serial")}):
        import sim_bus
    return sim_bus


class VirtualBus:
    def __init__(self, master, fault):
        sim = simulator()
        self.port = sim.SimSerial(IDS)
        self.protocol = sim.feetech
        self.master = master
        self.fault = fault
        self.fixed = threading.Event()
        self.stop = threading.Event()
        self.error = None
        self.frames = 0
        self.dropped_acks = 0
        self.pings = set()
        self.retry_pings = set()
        self.torque_off = set()
        self.level_reads = []
        self.lock_writes = []
        self.probes = {}
        self.writes_after_feedback = []
        self.target = self.port.servos[FAULT_ID]
        if fault in ("silent", "stuck_level", "torque_on"):
            self.target.r[8] = 0
        if fault in ("unlock_ignored", "relock_ignored"):
            self.target.r[33] = 0  # Force a mode correction requiring a verified EEPROM lock.
        # A deliberately distinct last ID proves mapping by ID, even for the mouth.
        self.port.servos[34].r[63] = 45

    def answer(self, packet):
        sid, op, args = packet[2], packet[4], packet[5:-1]
        fault = None if self.fixed.is_set() else self.fault
        silent = sid == FAULT_ID and self.target.r[8] == 0
        if op == self.protocol.PING:
            (self.pings if fault else self.retry_pings).add(sid)
            if fault == "lost_ping" and sid == FAULT_ID:
                return b""
            if fault == "no_ping" or (fault == "two_missing" and sid in (12, 34)):
                return b""
        if fault in ("lost_ping", "no_ping", "two_missing") and op in (
                self.protocol.WRITE, self.protocol.REG_WRITE, self.protocol.SYNC_WRITE):
            if args[0] < 40 or args[0] == 55:
                raise AssertionError(f"EEPROM write or lock change with missing servo: {packet!r}")
        if op == self.protocol.READ:
            if sid == FAULT_ID and args[0] == 8:
                self.level_reads.append(self.target.r[8])
            if self.frames and args[0] == 56:
                self.probes.setdefault(self.frames, set()).add(sid)
                if fault == "changing_id" and self.frames == 1 and sid == 20:
                    return b""
        if self.frames and op in (self.protocol.WRITE, self.protocol.SYNC_WRITE):
            self.writes_after_feedback.append(packet)
        if op == self.protocol.WRITE and args == bytes([40, 0]):
            self.torque_off.add(sid)
        self.target.phys = -1 if fault == "negative" else 2048
        self.port.write(packet)
        if any(s.r[40] or s.goal is not None for s in self.port.servos.values()):
            raise AssertionError("--no-policy enabled torque or sent a goal")
        reply = self.port.read(len(self.port.rx))
        if fault == "torque_on" and sid == FAULT_ID and op == self.protocol.READ and args[0] == 40:
            # The write may have failed. Return a valid status packet reporting torque still on.
            bad = bytearray(reply)
            bad[5] = 1
            bad[-1] = ~sum(bad[2:-1]) & 255
            return bad
        if sid == FAULT_ID and op == self.protocol.WRITE:
            if fault == "stuck_level" and args[0] == 8:
                self.target.r[8] = 0
            if args[0] == 55:
                self.lock_writes.append(args[1])
                if fault == "unlock_ignored":
                    self.target.r[55] = 1
                elif fault == "relock_ignored":
                    self.target.r[55] = 0
            if silent or (fault == "lost_ack" and args[0] == 40):
                self.dropped_acks += 1
                return b""
        if op != self.protocol.SYNC_READ or args[0] != 56:
            return reply

        self.frames += 1
        if sorted(args[2:]) != sorted(IDS):
            raise AssertionError(f"unexpected feedback IDs {args[2:]!r}")
        size = args[1] + 6
        packets = [reply[i:i + size] for i in range(0, len(reply), size)]
        index = args[2:].index(FAULT_ID)
        if fault == "reversed":
            packets.reverse()
        elif fault == "duplicate":
            packets[index] = packets[args[2:].index(11)]
        elif fault == "changing_id":
            del packets[args[2:].index(20 if self.frames == 1 else 21)]
        elif fault == "missing" or (fault == "first" and self.frames == 1):
            del packets[index]
        elif fault == "checksum":
            bad = bytearray(packets[index])
            bad[-1] ^= 1
            packets[index] = bad
        return b"".join(packets)

    def run(self):
        incoming = bytearray()
        try:
            while not self.stop.is_set():
                if not select.select([self.master], [], [], 0.05)[0]:
                    continue
                incoming.extend(os.read(self.master, 4096))
                while len(incoming) >= 4:
                    length = incoming[3] + 4
                    if len(incoming) < length:
                        break
                    packet = bytes(incoming[:length])
                    del incoming[:length]
                    if packet[:2] != b"\xff\xff" or sum(packet[2:]) % 256 != 255:
                        raise AssertionError(f"malformed request {packet!r}")
                    reply = self.answer(packet)
                    if reply and os.write(self.master, reply) != len(reply):
                        raise AssertionError("short pseudo-terminal write")
        except Exception as error:
            self.error = error


@unittest.skipUnless(sys.platform.startswith("linux") and ROBOTD,
                     "set ROBOTD_TEST_BIN to run the Linux pseudo-terminal tests")
class ServoStartupTests(unittest.TestCase):
    def start(self, fault):
        import pty
        import tty

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        tty.setraw(slave)
        port = os.ttyname(slave)
        self.bus = VirtualBus(master, fault)
        worker = threading.Thread(target=self.bus.run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 1)
        self.addCleanup(self.bus.stop.set)
        self.socket = str(root / "robotd.sock")
        self.log = root / "robotd.log"
        config = root / "robotd.toml"
        config.write_text(f"""[platform]
variant = "open_microduck"
[bus]
driver = "hd1910"
port = "{port}"
[imu]
driver = "bno085"
bus = "{root}/nonexistent-imu"
[policy]
remember_mode = false
[audio]
enabled = false
[tof]
stop_on_obstacle = false
[safety]
battery_empty_shutdown = false
""", encoding="utf-8")
        with self.log.open("wb") as log:
            self.proc = subprocess.Popen(
                [str(Path(ROBOTD).resolve()), "--no-policy", "--port", port,
                 "--params", str(config), "--socket", self.socket],
                cwd=root, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                # A non-root testlog build uses HOME/log independently of DUCK_RUNTIME_DIR.
                env={**os.environ, "DUCK_RUNTIME_DIR": str(root), "HOME": str(root),
                     "PATH": str(root)},
            )
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            self.fail("robotd did not shut down")
        if self.bus.error:
            raise self.bus.error
        self.assertEqual(self.proc.returncode, 0)

    def wait_health(self, predicate):
        deadline = time.monotonic() + 6
        health = None
        while self.proc.poll() is None and time.monotonic() < deadline:
            if self.bus.error:
                raise self.bus.error
            time.sleep(0.02)
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                try:
                    client.connect(self.socket)
                except (FileNotFoundError, ConnectionRefusedError):
                    continue
                client.sendall(b'{"jsonrpc":"2.0","id":1,"method":"robot.health"}\n')
                with client.makefile("rb") as stream:
                    health = json.loads(stream.readline())["result"]
            if predicate(health):
                return health
        self.fail(f"last health: {health}\n{self.log.read_text(errors='replace')[-2000:]}")

    def blocked(self, attempts=1, expected_id=FAULT_ID):
        h = self.wait_health(lambda h: h["bus"]["startup_failures"] >= attempts
                             or h["control_loop"]["ticks"])
        self.assertFalse(h["healthy"], h)
        self.assertTrue(h.get("degraded"), h)
        self.assertEqual(h["control_loop"]["ticks"], 0, h)
        # A diagnostic and health.reason describing the same fault should only display once.
        self.assertEqual(len(h["diagnostics"]), 1, h)
        finding = h["diagnostics"][0]
        self.assertEqual(finding["code"], "servo_unavailable" if expected_id else "servo_bus_unavailable", h)
        self.assertEqual(finding["severity"], "error", h)
        self.assertEqual(finding.get("servo_id"), expected_id, h)
        self.assertEqual(finding["message"], h["reason"], h)
        return h

    def running(self):
        h = self.wait_health(lambda h: h["healthy"] and h["control_loop"]["ticks"] >= 3)
        self.assertEqual(h["bus"]["startup_failures"], 0, h)
        self.assertEqual(h["bus"]["consecutive_errors"], 0, h)
        self.assertFalse(any(d["code"] in ("servo_unavailable", "servo_bus_unavailable")
                             for d in h["diagnostics"]), h)
        return h

    def test_reversed_replies_preserve_each_servo_identity(self):
        self.start("reversed")
        self.running()
        h = self.wait_health(lambda h: "motors" in h)
        self.assertEqual(h["motors"]["hottest"], "mouth")
        self.assertEqual(h["motors"]["max_c"], 45)

    def test_negative_position_identifies_servo_and_recovers(self):
        self.start("negative")
        h = self.blocked()
        for detail in (f"ID{FAULT_ID}", "-1", "4095"):
            self.assertIn(detail, h["reason"], h)
        self.bus.fixed.set()
        self.running()

    def test_bad_first_frame_retries_without_restart(self):
        self.start("first")
        self.running()
        self.assertGreaterEqual(self.bus.frames, 5)

    def check_bad_frame(self, fault, expected_id=FAULT_ID):
        self.start(fault)
        self.blocked(expected_id=expected_id)
        self.assertGreater(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()

    def test_missing_reply(self):
        self.check_bad_frame("missing")

    def test_new_incomplete_frame_clears_an_old_individual_probe_failure(self):
        self.start("changing_id")
        self.blocked(expected_id=20)
        self.assertIn(20, self.bus.probes[1])
        # ID 20 answered in this group. Its timed-out probe belongs to the first frame.
        h = self.blocked(attempts=2, expected_id=21)
        self.assertNotIn("ID20", h["reason"], h)
        self.assertEqual(self.bus.writes_after_feedback, [])
        self.bus.fixed.set()
        self.running()

    def test_missing_ping_releases_responders_and_rechecks_all_ids_on_recovery(self):
        self.start("lost_ping")
        self.blocked()
        self.assertEqual(self.bus.pings, set(IDS))
        self.assertEqual(set(IDS) - {FAULT_ID}, self.bus.torque_off)
        self.assertEqual(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()
        self.assertEqual(self.bus.retry_pings, set(IDS))

    def test_silent_bus_reports_no_responses_and_never_writes(self):
        self.start("no_ping")
        health = self.blocked(expected_id=None)
        self.assertIn("15 颗", health["reason"])
        self.assertFalse(self.bus.torque_off)
        self.assertEqual(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()

    def test_multiple_missing_responders_are_listed_together(self):
        self.start("two_missing")
        health = self.blocked(expected_id=None)
        self.assertIn("[12, 34]", health["reason"])
        self.assertEqual(set(IDS) - {12, 34}, self.bus.torque_off)
        self.bus.fixed.set()
        self.running()

    def test_repeat_failures_probe_multiple_servos_without_writing(self):
        self.start("missing")
        self.blocked(attempts=3)
        self.assertEqual(len(self.bus.probes[1]), 1)
        self.assertEqual(len(self.bus.probes[2]), 1)
        self.assertGreater(len(self.bus.probes[3]), 1)
        self.assertEqual(self.bus.writes_after_feedback, [])
        self.bus.fixed.set()
        self.running()

    def test_duplicate_id(self):
        self.check_bad_frame("duplicate", expected_id=11)

    def test_bad_checksum(self):
        self.check_bad_frame("checksum")

    def test_lost_torque_off_ack_at_normal_response_level_blocks_startup(self):
        self.start("lost_ack")
        h = self.blocked()
        self.assertIn("40", h["reason"], h)
        self.assertGreater(self.bus.dropped_acks, 0)
        self.assertEqual(self.bus.torque_off, set(IDS))
        self.assertEqual(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()

    def test_response_level_zero_is_repaired_and_verified(self):
        self.start("silent")
        self.running()
        self.assertGreater(self.bus.dropped_acks, 0)
        self.assertIn(0, self.bus.level_reads)
        self.assertIn(1, self.bus.level_reads)
        self.assertEqual(self.bus.target.r[8], 1)
        self.assertEqual(self.bus.target.r[55], 1)

    def test_failed_response_level_repair_cannot_start(self):
        self.start("stuck_level")
        self.blocked()
        self.assertIn(0, self.bus.level_reads)
        self.assertEqual(self.bus.target.r[55], 1)
        self.assertEqual(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()

    def test_response_level_zero_with_unconfirmed_torque_must_not_unlock(self):
        self.start("torque_on")
        h = self.blocked()
        self.assertIn("40", h["reason"], h)
        self.assertIn(0, self.bus.level_reads)
        self.assertEqual(self.bus.lock_writes, [])
        self.assertEqual(self.bus.target.r[8], 0)
        self.assertEqual(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()

    def test_ignored_unlock_prevents_mode_write(self):
        self.start("unlock_ignored")
        h = self.blocked()
        self.assertIn("55", h["reason"], h)
        self.assertEqual(self.bus.lock_writes, [0, 1])
        self.assertEqual(self.bus.target.r[33], 0)
        self.assertEqual(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()
        self.assertEqual(self.bus.target.r[33], 4)

    def test_ignored_relock_prevents_startup(self):
        self.start("relock_ignored")
        h = self.blocked()
        self.assertIn("55", h["reason"], h)
        self.assertEqual(self.bus.lock_writes, [0, 1])
        self.assertEqual(self.bus.target.r[55], 0)
        self.assertEqual(self.bus.frames, 0)
        self.bus.fixed.set()
        self.running()
        self.assertEqual(self.bus.target.r[55], 1)


if __name__ == "__main__":
    unittest.main()
