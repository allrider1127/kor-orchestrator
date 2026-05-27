"""
KOR-Orchestrator — Module 3: Contextual Policy State Machine + Job Runner

Patches applied vs. original design:
  1. Docker command detection     — inspects command string for 'docker run'.
                                    Injects --name kor_job_<id> automatically.
                                    Delegates thermal pause/resume to docker pause/unpause.
                                    Delegates termination to docker stop + docker rm -f.

  2. Process group cleansing      — termination always sent via os.killpg() for local
                                    processes, catching MPI threads, sub-shells, etc.

  3. 30-second poweroff countdown — terminal countdown with Ctrl+C abort window.
                                    Ensures SQLite WAL, Docker log flush, CFD output
                                    writes all complete before the power rail drops.
"""
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .constants import (
    LOG_DIR,
    MODE_ALERT,
    MODE_SHUTDOWN,
    NOTIFY_TITLE,
    POWEROFF_GRACE_SEC,
    RUN_DIR,
)
from .db import (
    get_next_pending,
    init_db,
    log_telemetry,
    mark_done,
    mark_failed,
    mark_running,
)
from .telemetry import (
    LogScraper,
    ThermalGuard,
    print_alert_banner,
    send_desktop_notify,
)

RUN_DIR.mkdir(parents=True, exist_ok=True)

# ─── ANSI colours (used in countdown) ────────────────────────────────────
_Y  = "\033[1;33m"
_R  = "\033[1;31m"
_G  = "\033[1;32m"
_NC = "\033[0m"


# ══════════════════════════════════════════════════════════════════════════
# Docker command helpers
# ══════════════════════════════════════════════════════════════════════════

def _is_docker_run(command: str) -> bool:
    """Return True if command is a `docker run ...` invocation."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    # Accept: docker run ..., sudo docker run ..., /usr/bin/docker run ...
    stripped = [p for p in parts if not p.startswith("-")]
    idx = next((i for i, p in enumerate(stripped) if "docker" in p), None)
    if idx is None:
        return False
    return len(stripped) > idx + 1 and stripped[idx + 1] == "run"


def _inject_container_name(command: str, job_id: int) -> tuple[str, str]:
    """
    Ensure the docker run command has a deterministic --name flag.
    Returns (modified_command, container_name).
    """
    name = f"kor_job_{job_id}"
    if "--name" not in command:
        command = command.replace("docker run", f"docker run --name {name}", 1)
    else:
        # Extract the existing name from the command
        try:
            parts = shlex.split(command)
            idx   = parts.index("--name")
            name  = parts[idx + 1]
        except (ValueError, IndexError):
            pass
    return command, name


def _docker_exec(*args: str) -> None:
    """Run a docker management command, ignoring errors (best-effort)."""
    try:
        subprocess.run(["docker", *args],
                       stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,
                       timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass


# ══════════════════════════════════════════════════════════════════════════
# Policy State Machine
# ══════════════════════════════════════════════════════════════════════════

class PolicyMachine:
    """
    Encapsulates the two operational modes:
      • MODE_ALERT    — desktop notify + terminal banner, keep system alive
      • MODE_SHUTDOWN — 30-second countdown then systemctl poweroff
    """

    def __init__(self, mode: str):
        if mode not in (MODE_SHUTDOWN, MODE_ALERT):
            raise ValueError(f"Unknown mode: {mode!r}. Use 'shutdown' or 'alert'.")
        self.mode = mode

    # ── Events ────────────────────────────────────────────────────────────

    def on_fatal_crash(
        self,
        job_name:  str,
        last_lines: list[str],
        kill_fn:   Callable[[], None],
    ) -> None:
        context = "\n".join(last_lines[-5:])
        msg = f"Job '{job_name}' — FATAL CRASH detected.\n{context}"
        print_alert_banner(msg)
        log_telemetry(None, "fatal_token", msg[:500])

        kill_fn()   # docker stop + rm -f  OR  killpg SIGTERM → SIGKILL

        if self.mode == MODE_SHUTDOWN:
            send_desktop_notify(NOTIFY_TITLE, f"FATAL: '{job_name}'. Shutting down.")
            _trigger_poweroff(reason=f"Fatal crash in job '{job_name}'")
        else:
            send_desktop_notify(
                NOTIFY_TITLE,
                f"FATAL: '{job_name}' crashed. System kept alive.",
                urgency="critical",
            )

    def on_completion(
        self,
        job_name:  str,
        exit_code: int,
        kill_fn:   Callable[[], None],
    ) -> None:
        status = "SUCCESS" if exit_code == 0 else f"EXIT CODE {exit_code}"
        msg    = f"Job '{job_name}' finished — {status}"
        print(f"\n{_G}✅  {msg}{_NC}", flush=True)
        log_telemetry(None, "info", msg)

        kill_fn()   # reap any lingering children

        if self.mode == MODE_SHUTDOWN:
            send_desktop_notify(NOTIFY_TITLE, f"'{job_name}' done ({status}). Shutting down.")
            _trigger_poweroff(reason=f"Job '{job_name}' completed ({status})")
        else:
            send_desktop_notify(
                NOTIFY_TITLE,
                f"'{job_name}' done ({status}). System kept alive.",
                urgency="normal",
            )

    def on_thermal_alert(self, message: str) -> None:
        print_alert_banner(message)
        if self.mode == MODE_ALERT:
            send_desktop_notify(NOTIFY_TITLE, message, urgency="critical")


# ══════════════════════════════════════════════════════════════════════════
# Job Runner
# ══════════════════════════════════════════════════════════════════════════

class JobRunner:
    """
    Executes a single job row from the queue.

    Determines at launch whether the command is a Docker invocation and
    builds the appropriate stop / resume / kill callbacks before handing
    them to ThermalGuard and PolicyMachine.
    """

    def __init__(self, job: dict, policy: PolicyMachine):
        self.job    = job
        self.policy = policy
        self.pgid:           Optional[int] = None
        self.container_name: Optional[str] = None
        self._fatal_event = threading.Event()

    # ── Main entry point ──────────────────────────────────────────────────

    def run(self) -> int:
        job_id  = self.job["id"]
        name    = self.job["name"]
        command = self.job["command"]
        workdir = self.job["workdir"]

        # ── Docker interception ───────────────────────────────────────────
        is_docker = _is_docker_run(command)
        if is_docker:
            command, self.container_name = _inject_container_name(command, job_id)
            print(f"  🐳  Docker mode — container name: {self.container_name}", flush=True)

        log_path = LOG_DIR / f"job_{job_id}_{name.replace(' ', '_')}"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        print(
            f"\n{'─'*68}\n"
            f"  ▶  KOR Runner — job #{job_id}: {name!r}\n"
            f"     CMD : {command}\n"
            f"     CWD : {workdir}\n"
            f"     LOGS: {log_path}_stdout.log / _stderr.log\n"
            f"{'─'*68}",
            flush=True,
        )

        # ── Spawn subprocess in its own process group ─────────────────────
        try:
            proc = subprocess.Popen(
                command,
                shell=True,
                cwd=workdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,              # unbuffered — LogScraper handles its own buffering
                preexec_fn=os.setsid,   # new PGID — captures MPI/sub-shells/Docker client
            )
        except Exception as exc:
            print(f"❌  Failed to launch job #{job_id}: {exc}", flush=True)
            mark_failed(job_id, -1)
            return -1

        self.pgid = os.getpgid(proc.pid)
        mark_running(job_id, self.pgid, str(log_path) + "_stdout.log")
        log_telemetry(job_id, "info",
                      f"Launched PID={proc.pid} PGID={self.pgid} docker={is_docker}")

        # ── Build thermal control callbacks ───────────────────────────────
        if is_docker and self.container_name:
            cn = self.container_name
            stop_fn   = lambda: _docker_exec("pause",   cn)
            resume_fn = lambda: _docker_exec("unpause", cn)
            kill_fn   = lambda: (
                _docker_exec("stop", "--time", "10", cn),
                _docker_exec("rm",   "-f", cn),
                _safe_killpg(self.pgid, signal.SIGTERM),  # also kill the docker CLI client
            )
        else:
            pgid = self.pgid
            stop_fn   = lambda: _safe_killpg(pgid, signal.SIGSTOP)
            resume_fn = lambda: _safe_killpg(pgid, signal.SIGCONT)
            kill_fn   = lambda: (
                _safe_killpg(pgid, signal.SIGTERM),
                time.sleep(2),
                _safe_killpg(pgid, signal.SIGKILL),
            )

        # ── Attach log scrapers ────────────────────────────────────────────
        def on_fatal(line: str) -> None:
            self._fatal_event.set()

        stdout_scraper = LogScraper(
            getattr(proc.stdout, "raw", proc.stdout),  # raw binary fd or unbuffered FileIO
            str(log_path) + "_stdout.log",
            job_id, on_fatal, "stdout",
        )
        stderr_scraper = LogScraper(
            getattr(proc.stderr, "raw", proc.stderr),
            str(log_path) + "_stderr.log",
            job_id, on_fatal, "stderr",
        )
        stdout_scraper.start()
        stderr_scraper.start()

        # ── Activate thermal guard ─────────────────────────────────────────
        thermal = ThermalGuard(
            job_id    = job_id,
            on_alert  = self.policy.on_thermal_alert,
            stop_fn   = stop_fn,
            resume_fn = resume_fn,
        )
        thermal.start()

        # ── Wait loop — wakes on process exit or fatal event ──────────────
        exit_code: Optional[int] = None
        while True:
            try:
                exit_code = proc.wait(timeout=2)
                break
            except subprocess.TimeoutExpired:
                pass
            if self._fatal_event.is_set():
                break

        # ── Clean up threads ──────────────────────────────────────────────
        stdout_scraper.stop()
        stderr_scraper.stop()
        thermal.stop()
        for t in (stdout_scraper, stderr_scraper, thermal):
            t.join(timeout=5)

        tail = stdout_scraper.tail(15) + stderr_scraper.tail(10)

        # ── Apply contextual policy ────────────────────────────────────────
        if self._fatal_event.is_set():
            # Ensure process is dead before handing off to policy
            if exit_code is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            mark_failed(job_id, exit_code if exit_code is not None else -1)
            self.policy.on_fatal_crash(name, tail, kill_fn)
            return exit_code if exit_code is not None else -1
        else:
            if exit_code == 0:
                mark_done(job_id, 0)
            else:
                mark_failed(job_id, exit_code)
            self.policy.on_completion(name, exit_code, kill_fn)
            return exit_code


# ══════════════════════════════════════════════════════════════════════════
# Queue Loop
# ══════════════════════════════════════════════════════════════════════════

def run_queue(mode: str, single: bool = False) -> None:
    """
    Pop and run pending jobs from the queue in FIFO order.

    Args:
        mode:   Global policy mode ('shutdown' | 'alert').
                Individual jobs may override this via their own 'mode' column.
        single: If True, process only the next pending job then exit.
    """
    init_db()
    print(f"\n🚀  KOR Queue Runner  mode={mode!r}  single={single}", flush=True)

    while True:
        job_row = get_next_pending()
        if job_row is None:
            if single:
                print("ℹ️   Queue is empty — nothing to run.", flush=True)
                return
            print("⏳  Queue empty — sleeping 5 s …", flush=True)
            time.sleep(5)
            continue

        job        = dict(job_row)
        job_mode   = job.get("mode") or mode      # per-job override
        runner     = JobRunner(job, PolicyMachine(job_mode))
        runner.run()

        if single:
            return


# ══════════════════════════════════════════════════════════════════════════
# Helpers
# ══════════════════════════════════════════════════════════════════════════

def _safe_killpg(pgid: Optional[int], sig: signal.Signals) -> None:
    """Send signal to an entire process group — ignores stale PGIDs."""
    if pgid is None:
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _trigger_poweroff(reason: str = "Job complete") -> None:
    """
    30-second terminal countdown then `systemctl poweroff`.

    The countdown prints a new line every second so the user can
    hit Ctrl+C to abort if watching the terminal live.

    Requires the KOR Polkit rule to be installed:
        sudo cp polkit/50-kor-orchestrator.rules /etc/polkit-1/rules.d/
    """
    print(f"\n{_Y}{'═'*68}", flush=True)
    print(f"  ⚡  SHUTDOWN TRIGGERED — Reason: {reason}", flush=True)
    print(f"  ⚡  System will power off in {POWEROFF_GRACE_SEC} seconds.", flush=True)
    print(f"  ⚡  Press Ctrl+C to ABORT.", flush=True)
    print(f"{'═'*68}{_NC}", flush=True)

    try:
        for remaining in range(POWEROFF_GRACE_SEC, 0, -1):
            color = _R if remaining <= 5 else _Y
            print(f"\r  {color}Powering off in {remaining:2d} s …{_NC}  ",
                  end="", flush=True)
            time.sleep(1)
        print(flush=True)
    except KeyboardInterrupt:
        print(f"\n{_G}  ✋  Shutdown ABORTED by user.{_NC}\n", flush=True)
        return

    ret = os.system("systemctl poweroff")
    if ret != 0:
        print(
            f"\n{_R}❌  systemctl poweroff failed (exit {ret}).{_NC}\n"
            "   Ensure the KOR Polkit rule is installed:\n"
            "       sudo cp polkit/50-kor-orchestrator.rules /etc/polkit-1/rules.d/\n",
            flush=True,
        )
