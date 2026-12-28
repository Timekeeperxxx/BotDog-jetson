#!/usr/bin/python3 -I
"""One clock check per Linux boot. Install as a root-owned, fixed-path executable."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

STATE = Path("/run/botdog-browser-clock")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
CLOCK_FILE = Path("/var/lib/systemd/timesync/clock")


def read_sample(line):
    # The unprivileged service can pass only epoch milliseconds and a local
    # monotonic receipt time. No commands, paths or device names are accepted.
    parts = line.strip().split()
    if len(parts) != 2 or any(not p.isascii() or not p.isdecimal() for p in parts):
        raise ValueError("invalid sample")
    epoch_ms, received_ns = map(int, parts)
    if not 1704067200000 <= epoch_ms < 4102444800000:  # 2024 through 2099 UTC
        raise ValueError("invalid epoch")
    return epoch_ms, received_ns


def sensor_active():
    # Check the running processes too, including a launch outside the web backend.
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            name = (process / "comm").read_text(errors="replace").strip()
            if name.startswith(("livox_ros_drive", "relocation_node", "mapping_node", "rosbag2_record")):
                return True
            if name not in {"ros2", "python3", "bash"}:
                continue
            with (process / "cmdline").open("rb") as stream:
                args = stream.read(2048).split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        if any(arg.endswith((b"/restart_navigation_localization.sh", b"/start_mapping.sh"))
               for arg in args[:3]):
            return True
        if b"nav_bringup" in args and (b"mapping.launch.py" in args or b"navigation.launch.py" in args):
            return True
        if b"bag" in args and b"record" in args:
            return True
    return False


def save_hardware_clocks():
    updated = []
    for device in ("/dev/rtc0", "/dev/rtc1"):
        if not Path(device).exists():
            continue
        try:
            subprocess.run(
                ["/usr/sbin/hwclock", "--systohc", "--utc", "--noadjfile", "--rtc", device],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=2, check=True, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
            )
            updated.append(device)
        except (OSError, subprocess.SubprocessError):
            print("RTC update failed: " + device, file=sys.stderr)
    return updated


def synchronize(sample):
    epoch_ms, received_ns = read_sample(sample)
    STATE.mkdir(mode=0o755, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = STATE / "result.json"
        boot = BOOT_ID.read_text().strip()
        if marker.exists() and json.loads(marker.read_text())["boot_id"] == boot:
            return {"status": "done"}
        if sensor_active():
            return {"status": "busy"}
        elapsed_ns = time.monotonic_ns() - received_ns
        if not 0 <= elapsed_ns <= 10_000_000_000:
            raise ValueError("stale sample")
        target = epoch_ms * 1_000_000 + elapsed_ns
        delta = target - time.time_ns()
        time.clock_settime_ns(time.CLOCK_REALTIME, target)
        result = {"boot_id": boot, "offset_ms": round(delta / 1_000_000), "status": "adjusted"}
        result["checked_ms"] = time.time_ns() // 1_000_000
        # Record the decision before doing optional slower writes. An RTC fault
        # must never cause the next page refresh to step the system clock again.
        pending = STATE / "result.tmp"
        pending.write_text(json.dumps(result) + "\n")
        pending.replace(marker)
        try:
            if CLOCK_FILE.is_file():
                os.utime(CLOCK_FILE, None, follow_symlinks=False)
        except OSError:
            print("offline checkpoint update failed", file=sys.stderr)
        result["rtcs"] = save_hardware_clocks()
        return result


if __name__ == "__main__":
    if len(sys.argv) != 1 or os.geteuid() != 0:
        sys.exit(2)
    os.umask(0o022)
    print(json.dumps(synchronize(sys.stdin.buffer.readline(64).decode("ascii"))))
