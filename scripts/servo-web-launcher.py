#!/usr/bin/env python3
# microduck-ota-servo-web-launcher
"""Installed as the existing servo-web/server.py; retain its service arguments and venv."""
import os
from pathlib import Path
import runpy
import sys

data = Path(__file__).resolve().parent
source = Path('/opt/robot/daemon/current/tools/servo-web/server.py').resolve()
if not source.is_file():
    source = data / '.server-before-ota.py'
os.environ['SERVO_WEB_DATA_DIR'] = str(data)
sys.path.insert(0, str(source.parent))
runpy.run_path(str(source), run_name='__main__')
