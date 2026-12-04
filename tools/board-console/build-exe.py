"""Build the standalone Windows Master board console with PyInstaller."""
from pathlib import Path
import runpy
import sys
import tempfile

import PyInstaller.__main__


here = Path(__file__).resolve().parent
repo = here.parents[1]
servo = here.parent / "servo-web"
package = servo / "package.py"


def main():
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise SystemExit("Build on Windows with 64-bit Python.")
    assets = [(here / name, ".") for name in ("remote_audio.py", "remote_policy.py", "remote_servo_web.py")]
    assets.extend((servo / name, str(Path("servo-web") / Path(name).parent))
                  for name in runpy.run_path(str(package))["runtime_files"]())
    assets += [(package, "servo-web"), (repo / "scripts/cn-mirrors.sh", "servo-web")]
    assets.append((repo / "scripts/keyboard-control.py", "scripts"))
    with tempfile.TemporaryDirectory(prefix="microduck-exe-build-") as temp:
        PyInstaller.__main__.run([
            "--onefile", "--windowed", "--noconfirm", "--name", "MicroDuck-Board-Console-Master",
            "--distpath", str(here / "dist"), "--specpath", temp, "--workpath", temp,
            "--collect-all", "onnxruntime", "--hidden-import", "tarfile",
            *[f"--add-data={source};{destination}" for source, destination in assets],
            str(here / "board_console.py"),
        ])


if __name__ == "__main__":
    main()
