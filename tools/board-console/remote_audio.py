"""Play the board's test WAV until the time limit or SSH stdin closes."""

from pathlib import Path
import select
import subprocess
import sys
import time


RELEASE_SAMPLE = Path("/opt/robot/daemon/current/tools/servo-web/assets/hello_loud.wav")


def sample_path():
    sample = Path.home() / "hello_loud.wav"
    if sample.is_file():
        return sample
    unit = subprocess.run(["systemctl", "show", "servo-web.service", "-p", "WorkingDirectory", "--value"],
                          capture_output=True, text=True, timeout=2)
    fallback = Path(unit.stdout.strip() or Path.home() / "microduck/tools/servo-web")
    for sample in (fallback / "assets/hello_loud.wav", RELEASE_SAMPLE):
        if sample.is_file():
            return sample
    raise FileNotFoundError(f"找不到播放文件：{sample}")


def play(device, sample, duration):
    deadline = time.monotonic() + duration

    def finished(wait):
        remaining = deadline - time.monotonic()
        return remaining <= 0 or bool(select.select([sys.stdin], [], [], min(wait, remaining))[0])

    print(f"正在循环播放 {sample}，最多 {duration:g} 秒。")
    while not finished(0):
        player = subprocess.Popen(["aplay", "-q", "-D", device, str(sample)],
                                  stdin=subprocess.DEVNULL)
        try:
            while player.poll() is None:
                if finished(0.1):
                    return
            if player.returncode:
                raise RuntimeError(f"aplay 退出码 {player.returncode}")
        finally:
            if player.poll() is None:
                player.terminate()
                try:
                    player.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    player.kill()
                    player.wait(timeout=1)
        if finished(1):
            break


if __name__ == "__main__":
    play(sys.argv[1], sample_path(), float(sys.argv[2]))
