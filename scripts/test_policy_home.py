"""Keep the hardware HOME used for policy alignment in sync with servo-web."""

import ast
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PolicyHomeTests(unittest.TestCase):
    def test_hardware_home_matches_servo_web_builtin_stand_in_servo_id_order(self):
        model = (ROOT / "duck-control/src/model.rs").read_text(encoding="utf-8")
        page = (ROOT / "tools/servo-web/index.html").read_text(encoding="utf-8")

        def rust_array(name):
            value = re.search(rf"pub const {name}: .*? = (\[.*?\]);", model, re.S)[1]
            return ast.literal_eval(re.sub(r"//[^\n]*", "", value))

        servo_home = ast.literal_eval(
            re.search(r"const DEFAULT_POSITION = (\{.*?\});", page, re.S)[1]
        )
        ids = rust_array("JOINT_IDS")
        home = rust_array("DEFAULT_POSITION")
        self.assertEqual(len(ids), 15)
        self.assertEqual(ids[9], 34)
        self.assertEqual(dict(zip(ids, home, strict=True)), servo_home)


if __name__ == "__main__":
    unittest.main()
