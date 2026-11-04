#!/bin/sh
# Run inside the extracted release, before changing current. No microphone or robot socket.
set -eu

speech_venv="${1:-/home/radxa/microduck-speech/current/.venv}"
vision_venv="${2:-/home/radxa/microduck-vision/.venv}"
for runtime in "$speech_venv" "$vision_venv"; do
    [ -x "$runtime/bin/python" ] || {
        echo "preinstall: missing Python runtime $runtime; provision speech/vision first" >&2
        exit 1
    }
done

# shortcut: reuse this board's provisioned Python libraries; package wheels when supporting fresh boards.
"$speech_venv/bin/python" speech/recognize.py --check
"$vision_venv/bin/python" -c 'import cv2; cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_5X5_50)); print("OpenCV ArUco ready:", cv2.__version__)'
# Resolve the old speech release now, so a later change to its current link cannot break this one.
ln -s "$(readlink -f "$speech_venv")" speech/.venv
echo "preinstall: speech model and vision runtime ready"
