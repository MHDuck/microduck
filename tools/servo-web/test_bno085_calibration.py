"""Exercise SHTP calibration commands through the I²C worker with a simulated chip."""
from collections import deque
import struct
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import board_sensors


class FakeBno:
    O_RDWR = 2

    def __init__(self):
        self.replies = deque()
        self.commands = []
        self.packet = b""
        self.features = 0
        self.sequence = 0
        self.save_status = 4
        self.gyro_status = 0xFC

    def open(self, _path, _mode):
        return 1

    def close(self, _fd):
        pass

    def write(self, _fd, packet):
        payload = packet[4:]
        if payload[0] == 0xFD:
            self.features += 1
        if payload[0] == 0xF2:
            self.commands.append(payload)
            _, sequence, command = payload[:3]
            status = self.save_status if command == 0x06 else 0
            if status is None:
                return len(packet)
            # Query reports acceleration off, gyro and magnetometer on, planar on.
            data = bytes((status, 0, 1, 1, 1, 0)) + bytes(5)
            stale = bytes((0xF1, 0, command, (sequence - 1) % 256, 0)) + bytes(11)
            response = bytes((0xF1, 1, command, sequence, 0)) + data
            self.replies.append((2, stale + response))
        return len(packet)

    def read(self, _fd, length):
        if length != 4:
            packet, self.packet = self.packet, b""
            return packet
        if self.replies:
            channel, payload = self.replies.popleft()
        elif self.features == 3:
            self.sequence = (self.sequence + 1) % 256
            channel = 3
            payload = struct.pack("<BBBBhhhh", 8, self.sequence, 0, 0, 0, 0, 0, 16384)
            payload += struct.pack("<Bi", 0xFA, 2)
            payload += struct.pack("<BBBBhhh", 2, self.sequence, self.gyro_status, 0, 0, 0, 0)
            payload += struct.pack("<BBBBhhh", 1, self.sequence, 3, 0, 2511, 0, 0)
        else:
            return bytes(4)
        self.packet = struct.pack("<HBB", len(payload) + 4, channel, 0) + payload
        return self.packet[:4]


class BnoCalibrationTests(unittest.TestCase):
    def test_worker_confirms_command_status_and_binds_it_to_connection(self):
        service = board_sensors.BoardSensors()
        chip = FakeBno()
        worker = threading.Thread(target=service._worker, args=("bno085", service._bno), daemon=True)
        service.threads.append(worker)
        with patch.object(board_sensors, "os", chip), patch.dict(sys.modules, {"fcntl": SimpleNamespace(ioctl=lambda *_: None)}):
            worker.start()
            try:
                deadline = time.monotonic() + 3
                while not service.get_status()["live"] and time.monotonic() < deadline:
                    time.sleep(0.01)
                session = service.get_status()["sample_session"]
                self.assertEqual(service.get_status()["gyro_accuracy"], 0)
                for level in (1, 2, 3):
                    chip.gyro_status = 0xFC | level
                    deadline = time.monotonic() + 1
                    while service.get_status()["gyro_accuracy"] != level and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(service.get_board_status()["bno085"]["gyro_accuracy"], level)
                service.enable_accel_calibration(session)
                self.assertEqual(chip.commands, [
                    b"\xf2\x00\x07\x00\x00\x00\x01" + bytes(5),
                    b"\xf2\x01\x07\x01\x01\x01" + bytes(6),
                ])
                with self.assertRaisesRegex(OSError, "重新连接"):
                    service.save_dcd(session - 1)
                self.assertEqual(len(chip.commands), 2)
                with self.assertRaisesRegex(OSError, "状态 4"):
                    service.save_dcd(session)
                chip.save_status = None
                with patch.object(board_sensors, "SH2_TIMEOUT", 0.2):
                    with self.assertRaisesRegex(TimeoutError, "未在时限内确认"):
                        service.save_dcd(session)
                chip.save_status = 0
                service.save_dcd(session)
                self.assertEqual(chip.commands[2:], [bytes((0xF2, seq, 0x06)) + bytes(9) for seq in (2, 3, 4)])
                self.assertTrue(service.get_status()["live"])
            finally:
                service.stop()
