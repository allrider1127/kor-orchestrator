"""
KOR-Orchestrator — Shared Constants & Configuration Defaults

All tunable parameters are centralised here. Edit this file to adjust
thresholds without touching module logic.
"""
import os
from pathlib import Path

# ─── User-space root ────────────────────────────────────────────────────────
KOR_HOME = Path(os.environ.get("KOR_HOME", Path.home() / ".config" / "kor-orchestrator"))
DB_PATH  = KOR_HOME / "queue.db"
LOG_DIR  = KOR_HOME / "logs"
RUN_DIR  = KOR_HOME / "run"          # PID / lock files

# ─── Telemetry ────────────────────────────────────────────────────────────
POLL_INTERVAL_SEC       = 10          # Hardware sensor poll cadence (seconds)
                                      # NOTE: CPU temps can spike 70→95°C in <5 s;
                                      # 10 s is the safe minimum blind spot.

THERMAL_DANGER_C        = 90          # °C — SIGSTOP / docker pause threshold
THERMAL_RESUME_C        = 80          # °C — SIGCONT / docker unpause threshold
                                      # 80°C confirms fans have cleared heat without
                                      # forcing a 5-minute wait at 75°C.

THERMAL_CHECK_INTERVAL  = 5           # seconds between re-checks while process is paused
                                      # (faster than POLL to catch cool-down quickly)

POWEROFF_GRACE_SEC      = 30          # seconds of countdown before systemctl poweroff
                                      # Ensures SQLite WAL close, Docker log flush, etc.

# ─── Log scraper ─────────────────────────────────────────────────────────
LOG_CHUNK_BYTES   = 65536             # 64 KB read chunks — keeps pipe buffer drained
RING_BUFFER_SIZE  = 500               # last N lines kept per job

# ─── Fatal token list ────────────────────────────────────────────────────
# Two-stage filter: QUICK_FILTER_STRINGS must match first (fast `in` check),
# then FATAL_TOKENS regex runs only on candidate lines.
QUICK_FILTER_STRINGS: list[str] = [
    "FOAM", "foam",
    "fault", "Fault",
    "Error", "error", "ERROR",
    "exception", "Exception",
    "memory", "Memory",
    "timeout", "Timeout",
    "OOM", "oom",
    "core dumped",
    "SIGKILL",
]

FATAL_TOKENS: list[str] = [
    # Engineering / CFD
    "Floating point exception",
    "FOAM FATAL ERROR",
    "FOAM FATAL IO ERROR",
    # System / runtime
    "Segmentation fault",
    "MemoryError",
    "OutOfMemory",
    "Out of memory",
    "API Timeout",
    "SIGKILL",
    "core dumped",
]

# Lines containing these substrings pass the quick filter but should NOT
# be treated as fatal crashes (known benign messages from OpenFOAM / MPI).
FALSE_POSITIVE_GUARDS: list[str] = [
    "trapping enabled",          # trapFpe: Floating point exception trapping enabled
    "error trapping",            # Alternate OpenFOAM phrasing
    "ErrorEstimate",             # OpenFOAM error estimation function objects
]

# ─── Mode strings ─────────────────────────────────────────────────────────
MODE_ALERT    = "alert"     # default: stay alive, desktop notify on events
MODE_SHUTDOWN = "shutdown"  # overnight: safe poweroff on completion or crash

# ─── Kernel hardware paths (base directories — actual nodes resolved dynamically) ──
THERMAL_BASE  = Path("/sys/class/thermal")
POWER_BASE    = Path("/sys/class/power_supply")

# ─── Desktop notification ────────────────────────────────────────────────
NOTIFY_TITLE = "KOR-Orchestrator"
