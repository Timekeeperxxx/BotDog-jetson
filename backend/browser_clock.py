"""Accept one trusted browser time sample per Linux boot without blocking the API."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

from .config import settings
from .logging_config import get_logger

log = get_logger("浏览器校时")
HELPER = "/usr/local/sbin/botdog-browser-clock"
RESULT = Path("/run/botdog-browser-clock/result.json")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_clock_lock = asyncio.Lock()


def _check(epoch_ms: int, received_ns: int) -> str:
    result = subprocess.run(
        ["/usr/bin/sudo", "-n", HELPER],
        input=f"{epoch_ms} {received_ns}\n",
        text=True, capture_output=True, timeout=7, check=True,
    )
    data = json.loads(result.stdout)
    if result.stderr:
        log.warning("硬件时钟或时间检查点更新提示 {}", result.stderr.strip()[:240])
    if data["status"] == "adjusted":
        log.info("本次开机校时结果 {}，偏差 {} ms，硬件时钟 {}",
                 data["status"], data["offset_ms"], data.get("rtcs", []))
    return data["status"]


def _check_while_idle(epoch_ms: int, received_ns: int) -> str:
    from .services_nav_localization import _restart_lock

    # Hold the same lock as the localization launcher until the clock step
    # completes. A separate locked() check would race the startup of Livox.
    if not _restart_lock.acquire(blocking=False):
        return "busy"
    try:
        return _check(epoch_ms, received_ns)
    finally:
        _restart_lock.release()


async def check_browser_clock(request, role: str, received_ns: int | None = None) -> str:
    if received_ns is None:
        received_ns = time.monotonic_ns()
    sample = request.headers.get("X-BotDog-Time-Ms", "")
    if not settings.AUTH_ENABLED or role not in {"operator", "admin"} or not sample:
        return "ignored"
    if len(sample) != 13 or not sample.isascii() or not sample.isdecimal():
        return "invalid"
    epoch_ms = int(sample)
    if not 1704067200000 <= epoch_ms < 4102444800000:
        return "invalid"
    try:
        # Let concurrent logins finish the same clock check before minting sessions.
        async with _clock_lock:
            if RESULT.exists() and json.loads(RESULT.read_text())["boot_id"] == BOOT_ID.read_text().strip():
                return "done"
            from .api.routes.nav import _sensor_session_lock
            if _sensor_session_lock.locked():
                return "busy"
            async with _sensor_session_lock:
                return await asyncio.to_thread(_check_while_idle, epoch_ms, received_ns)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        log.warning("浏览器校时未完成，允许继续登录并稍后重试。{}", exc)
        return "unavailable"
