"""Crash guard: returns the fans to the firmware when the app process ends for any reason.

Runs as a separate process. The app holds the other end of its stdin, which the kernel closes even
after SIGKILL. Run as a script, so it must not import the rest of the package.
"""
import json
import signal
import subprocess
import sys
from pathlib import Path

FIRMWARE = "2"


def start(sys_root="/sys", power_state_path=None):
    """Start the guard. Keep the returned process referenced: closing its stdin triggers it."""
    cmd = [sys.executable, "-I", str(Path(__file__).resolve()), str(sys_root)]
    if power_state_path is not None:
        cmd.append(str(power_state_path))
    return subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, start_new_session=True)


def _restore_power_state(sys_root, state_path):
    state_file = Path(state_path)
    if not state_file.exists():
        return
    try:
        saved = json.loads(state_file.read_text())
    except (OSError, UnicodeDecodeError, ValueError):
        return
    if not isinstance(saved, dict):
        return
    cpu_root = (Path(sys_root) / "devices/system/cpu").resolve()
    for raw_path, raw_value in saved.items():
        if not isinstance(raw_path, str) or not isinstance(raw_value, str):
            continue
        target = Path(raw_path).resolve()
        try:
            target.relative_to(cpu_root)
        except ValueError:
            continue
        if target.name not in ("no_turbo", "energy_performance_preference"):
            continue
        try:
            target.write_text(raw_value)
        except OSError as error:
            print(f"nitro-fan guard: {error}", file=sys.stderr)
    try:
        state_file.unlink(missing_ok=True)
    except OSError as error:
        print(f"nitro-fan guard: {error}", file=sys.stderr)


def main(sys_root, power_state_path=None):
    # logout signals every process: outlive the app, then clean up after it
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    sys.stdin.buffer.read()
    for path in Path(sys_root).glob("devices/platform/acer-wmi/hwmon/hwmon*/pwm[12]_enable"):
        try:
            path.write_text(FIRMWARE)
        except OSError as error:
            print(f"nitro-fan guard: {error}", file=sys.stderr)
    if power_state_path is not None:
        _restore_power_state(sys_root, power_state_path)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
