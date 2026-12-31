"""Crash guard: returns the fans to the firmware when the app process ends for any reason.

Runs as a separate process. The app holds the other end of its stdin, which the kernel closes even
after SIGKILL. Run as a script, so it must not import the rest of the package.
"""
import signal
import subprocess
import sys
from pathlib import Path

FIRMWARE = "2"


def start(sys_root="/sys"):
    """Start the guard. Keep the returned process referenced: closing its stdin triggers it."""
    return subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).resolve()), str(sys_root)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, start_new_session=True)


def main(sys_root):
    # logout signals every process: outlive the app, then clean up after it
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    sys.stdin.buffer.read()
    for path in Path(sys_root).glob("devices/platform/acer-wmi/hwmon/hwmon*/pwm[12]_enable"):
        try:
            path.write_text(FIRMWARE)
        except OSError as error:
            print(f"nitro-fan guard: {error}", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1])
