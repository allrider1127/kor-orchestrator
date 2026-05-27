"""
KOR-Orchestrator — Module 2: Telemetry & Log Scraper Engine

Patches applied vs. original design:
  1. Dynamic hardware discovery   — no hardcoded BAT0 or thermal_zone0.
                                    Scans /sys/class/power_supply/*/type for "Battery"
                                    and /sys/class/thermal/thermal_zone*/type for
                                    "x86_pkg_temp" (Intel) or "core" before falling
                                    back to the maximum of all zones.

  2. Chunked I/O log scraper      — reads in 64 KB binary chunks via io.BufferedReader
                                    to keep the OS pipe buffer drained. Two-stage
                                    filtering: fast substring precheck, then regex.
                                    Regex never runs on every line from a high-frequency
                                    solver (OpenFOAM can emit 10k+ lines/sec).

  3. Docker-aware ThermalGuard    — accepts injectable stop_fn/resume_fn callbacks so
                                    the JobRunner can substitute `docker pause` /
                                    `docker unpause` for SIGSTOP / SIGCONT when the
                                    tracked process is a Docker client.
"""
import io
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

from .constants import (
    FALSE_POSITIVE_GUARDS,
    FATAL_TOKENS,
    LOG_CHUNK_BYTES,
    POLL_INTERVAL_SEC,
    POWER_BASE,
    QUICK_FILTER_STRINGS,
    RING_BUFFER_SIZE,
    THERMAL_BASE,
    THERMAL_CHECK_INTERVAL,
    THERMAL_DANGER_C,
    THERMAL_RESUME_C,
)
from .db import log_telemetry

# ─── Pre-compiled patterns ────────────────────────────────────────────────
_FATAL_RE = re.compile(
    "|".join(re.escape(t) for t in FATAL_TOKENS),
    flags=re.IGNORECASE,
)
# Fast bytes-level pre-filter (no regex overhead on clean lines)
_QUICK_NEEDLES: list[bytes] = [s.lower().encode() for s in QUICK_FILTER_STRINGS]
# Known-benign substrings that pass the quick filter (OpenFOAM startup noise)
_FALSE_POSITIVE_NEEDLES: list[str] = [g.lower() for g in FALSE_POSITIVE_GUARDS]


# ══════════════════════════════════════════════════════════════════════════
# 1. Dynamic Hardware Discovery
# ══════════════════════════════════════════════════════════════════════════

def find_battery_path() -> Optional[Path]:
    """
    Scan /sys/class/power_supply/ for the first entry whose 'type' file
    contains "Battery".  Returns the path to its 'status' file, or None.

    Handles BAT0, BAT1, BATT, CMB1, etc. without hardcoding.
    """
    try:
        for entry in sorted(POWER_BASE.iterdir()):
            type_file = entry / "type"
            try:
                if type_file.read_text().strip() == "Battery":
                    status_file = entry / "status"
                    if status_file.exists():
                        return status_file
            except (IOError, PermissionError):
                continue
    except (FileNotFoundError, PermissionError):
        pass
    return None


def find_cpu_thermal_zone() -> Optional[Path]:
    """
    Locate the most accurate CPU temperature node, in priority order:
      1. x86_pkg_temp  — Intel CPU package temperature (most accurate)
      2. Any zone whose type contains "core" or "cpu"
      3. None → caller falls back to max-of-all-zones

    Returns the Path to the zone's 'temp' file, or None.
    """
    priority_keywords = ["x86_pkg_temp", "package", "core", "cpu"]

    candidates: dict[str, Path] = {}
    try:
        for zone in sorted(THERMAL_BASE.glob("thermal_zone*")):
            type_file = zone / "type"
            temp_file = zone / "temp"
            if not temp_file.exists():
                continue
            try:
                zone_type = type_file.read_text().strip().lower()
                for kw in priority_keywords:
                    if kw in zone_type:
                        candidates.setdefault(kw, temp_file)
                        break
            except (IOError, PermissionError):
                continue
    except (FileNotFoundError, PermissionError):
        return None

    for kw in priority_keywords:
        if kw in candidates:
            return candidates[kw]
    return None


# Module-level singletons — discovered once at import time
_BATTERY_STATUS_PATH: Optional[Path] = find_battery_path()
_CPU_TEMP_PATH:       Optional[Path] = find_cpu_thermal_zone()


# ══════════════════════════════════════════════════════════════════════════
# 2. Hardware Sensor Readers
# ══════════════════════════════════════════════════════════════════════════

def read_cpu_temp_celsius() -> Optional[float]:
    """
    Read the CPU temperature in °C.
    Uses the discovered x86_pkg_temp zone when available;
    falls back to the maximum across all readable thermal zones.
    """
    if _CPU_TEMP_PATH is not None:
        try:
            return int(_CPU_TEMP_PATH.read_text().strip()) / 1000.0
        except (IOError, ValueError):
            pass  # zone disappeared; fall through to scan

    # Fallback: max of all zones
    temps: list[float] = []
    for zone_temp in THERMAL_BASE.glob("thermal_zone*/temp"):
        try:
            temps.append(int(zone_temp.read_text().strip()) / 1000.0)
        except (IOError, ValueError):
            continue
    return max(temps) if temps else None


def read_battery_status() -> str:
    """
    Returns 'Charging', 'Discharging', 'Full', or 'Unknown'.
    Uses the dynamically discovered battery node.
    """
    if _BATTERY_STATUS_PATH is None:
        return "Unknown (no battery node found)"
    try:
        return _BATTERY_STATUS_PATH.read_text().strip()
    except IOError:
        return "Unknown"


def report_hardware_discovery() -> str:
    """Human-readable summary of discovered hardware nodes (for install/debug)."""
    bat  = str(_BATTERY_STATUS_PATH) if _BATTERY_STATUS_PATH else "not found"
    temp = str(_CPU_TEMP_PATH)       if _CPU_TEMP_PATH       else "not found (using zone max)"
    return f"  Battery  : {bat}\n  CPU Temp : {temp}"


# ══════════════════════════════════════════════════════════════════════════
# 3. Log Scraper — chunked, non-blocking
# ══════════════════════════════════════════════════════════════════════════

class LogScraper(threading.Thread):
    """
    Reads a subprocess output stream in a daemon thread using 64 KB binary
    chunks.  This prevents the OS pipe buffer from filling and throttling
    the compute process (critical for high-frequency solvers like simpleFoam).

    Two-stage filtering minimises CPU overhead:
      Stage 1 — fast bytes.lower() `in` check against QUICK_NEEDLES
      Stage 2 — compiled regex run only on candidate lines

    Maintains a fixed-size deque ring buffer for post-mortem tail output.
    """

    def __init__(
        self,
        raw_fd,                                    # raw binary file (proc.stdout raw)
        log_path: str,
        job_id: Optional[int],
        on_fatal_token: Callable[[str], None],
        label: str = "stdout",
    ):
        super().__init__(daemon=True, name=f"kor-scraper-{label}")
        self.raw_fd         = raw_fd
        self.log_path       = Path(log_path)
        self.job_id         = job_id
        self.on_fatal_token = on_fatal_token
        self.label          = label
        self.ring           = deque(maxlen=RING_BUFFER_SIZE)
        self._stop_flag     = threading.Event()
        self._fatal_fired   = False

    def run(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        reader = io.BufferedReader(self.raw_fd, buffer_size=LOG_CHUNK_BYTES)
        buf    = b""

        with open(self.log_path, "ab", buffering=0) as log_file:   # raw binary append
            while not self._stop_flag.is_set():
                try:
                    chunk = reader.read1(LOG_CHUNK_BYTES)           # non-blocking read of available bytes
                except (OSError, ValueError):
                    break
                if not chunk:
                    break

                buf += chunk
                # Split on newlines; keep incomplete trailing line in buffer
                *lines_b, buf = buf.split(b"\n")

                for line_b in lines_b:
                    log_file.write(line_b + b"\n")
                    self.ring.append(line_b.decode(errors="replace"))
                    self._check_line(line_b)

        # Flush any remaining partial line
        if buf:
            with open(self.log_path, "ab", buffering=0) as log_file:
                log_file.write(buf + b"\n")
            self.ring.append(buf.decode(errors="replace"))
            self._check_line(buf)

    def _check_line(self, line_b: bytes) -> None:
        """Two-stage filter: quick bytes check → regex."""
        if self._fatal_fired:
            return                                                   # don't re-fire
        line_lower = line_b.lower()
        # Stage 1: fast substring check (no regex overhead)
        if not any(needle in line_lower for needle in _QUICK_NEEDLES):
            return
        # Stage 2: full regex on candidate line only
        line_str = line_b.decode(errors="replace")
        line_str_lower = line_str.lower()
        if any(guard in line_str_lower for guard in _FALSE_POSITIVE_NEEDLES):
            return
        match    = _FATAL_RE.search(line_str)
        if match:
            self._fatal_fired = True
            token = match.group(0)
            log_telemetry(
                self.job_id,
                "fatal_token",
                f"[{self.label}] token='{token}' | {line_str[:300]}",
            )
            self.on_fatal_token(line_str)

    def stop(self) -> None:
        self._stop_flag.set()

    def tail(self, n: int = 20) -> list[str]:
        """Return the last n lines from the in-memory ring buffer."""
        return list(self.ring)[-n:]


# ══════════════════════════════════════════════════════════════════════════
# 4. Thermal Guard — Docker-aware SIGSTOP / docker pause
# ══════════════════════════════════════════════════════════════════════════

class ThermalGuard(threading.Thread):
    """
    Polls CPU temperature every POLL_INTERVAL_SEC seconds.

    Thermal response:
      temp ≥ THERMAL_DANGER_C (90°C) → call stop_fn()   [SIGSTOP or docker pause]
      temp ≤ THERMAL_RESUME_C  (80°C) → call resume_fn() [SIGCONT or docker unpause]

    The stop_fn / resume_fn are injected by the JobRunner so this class
    stays agnostic of whether the payload is a local process or a container.
    """

    def __init__(
        self,
        job_id: Optional[int],
        on_alert: Callable[[str], None],
        stop_fn:   Callable[[], None],       # called when overheating
        resume_fn: Callable[[], None],       # called after cool-down
    ):
        super().__init__(daemon=True, name="kor-thermal-guard")
        self.job_id    = job_id
        self.on_alert  = on_alert
        self.stop_fn   = stop_fn
        self.resume_fn = resume_fn

        self._stop_flag  = threading.Event()
        self._is_paused  = False

    def run(self) -> None:
        while not self._stop_flag.is_set():
            temp = read_cpu_temp_celsius()

            if temp is not None:
                if not self._is_paused and temp >= THERMAL_DANGER_C:
                    self._do_stop(temp)
                elif self._is_paused and temp <= THERMAL_RESUME_C:
                    self._do_resume(temp)

            # Poll faster when paused to catch cool-down quickly
            interval = THERMAL_CHECK_INTERVAL if self._is_paused else POLL_INTERVAL_SEC
            self._stop_flag.wait(interval)

    def _do_stop(self, temp: float) -> None:
        msg = (
            f"THERMAL DANGER: CPU {temp:.1f}°C ≥ {THERMAL_DANGER_C}°C  "
            f"→ Pausing workload until it cools to {THERMAL_RESUME_C}°C"
        )
        self.on_alert(msg)
        log_telemetry(self.job_id, "thermal_stop", msg)
        try:
            self.stop_fn()
            self._is_paused = True
        except Exception as exc:
            log_telemetry(self.job_id, "thermal_stop", f"stop_fn failed: {exc}")

    def _do_resume(self, temp: float) -> None:
        msg = (
            f"THERMAL CLEAR:  CPU {temp:.1f}°C ≤ {THERMAL_RESUME_C}°C  "
            f"→ Resuming workload"
        )
        self.on_alert(msg)
        log_telemetry(self.job_id, "thermal_resume", msg)
        try:
            self.resume_fn()
            self._is_paused = False
        except Exception as exc:
            log_telemetry(self.job_id, "thermal_resume", f"resume_fn failed: {exc}")

    def stop(self) -> None:
        self._stop_flag.set()


# ══════════════════════════════════════════════════════════════════════════
# 5. Notification Helpers
# ══════════════════════════════════════════════════════════════════════════

def send_desktop_notify(title: str, body: str, urgency: str = "critical") -> None:
    """Fire a desktop notification via notify-send (best-effort, no crash)."""
    try:
        subprocess.Popen(
            ["notify-send", "-u", urgency, title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        pass  # notify-send not installed — degrade gracefully


def print_alert_banner(message: str) -> None:
    """Print a coloured terminal alert box to stderr."""
    RED   = "\033[1;31m"
    RESET = "\033[0m"
    line  = "═" * 68
    print(f"\n{RED}{line}\n  ⚠  KOR ALERT: {message}\n{line}{RESET}\n",
          flush=True, file=sys.stderr)
