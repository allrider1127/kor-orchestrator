#!/usr/bin/env python3
"""
kor-queue — KOR-Orchestrator CLI
Usage:
  kor-queue add   --name "talon_cfd" --cmd "mpirun -np 8 simpleFoam" --dir /path --mode shutdown
  kor-queue run   [--mode shutdown|alert] [--single]
  kor-queue list  [--status pending|running|done|failed]
  kor-queue del   <job_id>
  kor-queue show  <job_id>
  kor-queue tail  <job_id>   [--lines 30]
  kor-queue status           (hardware snapshot)
"""
import argparse
import datetime
import json
import os
import signal
import sys
import time
from pathlib import Path

# Allow running directly from repo root without install
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kor.constants import LOG_DIR, MODE_ALERT, MODE_SHUTDOWN
from kor.db import (
    delete_job,
    enqueue_job,
    get_job,
    init_db,
    list_jobs,
    log_telemetry,
    mark_failed,
)
from kor.runner import run_queue
from kor.telemetry import read_battery_status, read_cpu_temp_celsius

# ─── Colour helpers ────────────────────────────────────────────────────────
RESET  = "\033[0m"
BOLD   = "\033[1m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
GREY   = "\033[90m"
MAGENTA = "\033[95m"

STATUS_COLOR = {
    "pending": YELLOW,
    "running": GREEN,
    "done":    CYAN,
    "failed":  RED,
    "killed":  MAGENTA,
}

def _c(color: str, text: str) -> str:
    return f"{color}{text}{RESET}"

def _ts(epoch: float | None) -> str:
    if epoch is None:
        return "—"
    return datetime.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")

def _dur(start: float | None, end: float | None) -> str:
    if start is None:
        return "—"
    end = end or time.time()
    secs = end - start
    m, s = divmod(int(secs), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m {s}s"
    elif m:
        return f"{m}m {s}s"
    return f"{s}s"


# ──────────────────────────────────────────────────────────────────────────
# Subcommand handlers
# ──────────────────────────────────────────────────────────────────────────

def cmd_add(args: argparse.Namespace) -> None:
    init_db()
    mode = args.mode or MODE_ALERT
    workdir = str(Path(args.dir or ".").resolve())
    job_id = enqueue_job(
        name=args.name,
        command=args.cmd,
        workdir=workdir,
        mode=mode,
    )
    print(
        f"\n{GREEN}✅  Job #{job_id} queued successfully{RESET}\n"
        f"   Name   : {args.name}\n"
        f"   Command: {args.cmd}\n"
        f"   Workdir: {workdir}\n"
        f"   Mode   : {_c(YELLOW, mode)}\n"
    )


def cmd_run(args: argparse.Namespace) -> None:
    init_db()
    mode   = args.mode or MODE_ALERT
    single = getattr(args, "single", False)
    run_queue(mode=mode, single=single)


def cmd_list(args: argparse.Namespace) -> None:
    init_db()
    status = getattr(args, "status", None)
    jobs   = list_jobs(status)

    if not jobs:
        print(f"\n{GREY}No jobs found.{RESET}\n")
        return

    header = (
        f"\n{BOLD}{'ID':>4}  {'STATUS':>8}  {'MODE':>8}  "
        f"{'NAME':<25}  {'ADDED':>19}  {'DURATION':>10}  COMMAND{RESET}"
    )
    print(header)
    print("─" * 110)
    for j in jobs:
        sc = STATUS_COLOR.get(j["status"], RESET)
        dur = _dur(j["started_at"], j["finished_at"])
        cmd_preview = j["command"][:55] + "…" if len(j["command"]) > 55 else j["command"]
        print(
            f"  {j['id']:>2}  {_c(sc, j['status']):>8}  "
            f"{j['mode']:>8}  {j['name']:<25}  "
            f"{_ts(j['added_at']):>19}  {dur:>10}  {GREY}{cmd_preview}{RESET}"
        )
    print()


def cmd_del(args: argparse.Namespace) -> None:
    init_db()
    ok = delete_job(args.job_id)
    if ok:
        print(f"{GREEN}✅  Job #{args.job_id} removed from queue.{RESET}")
    else:
        print(f"{RED}❌  Job #{args.job_id} not found or not in 'pending' state.{RESET}")


def cmd_show(args: argparse.Namespace) -> None:
    init_db()
    row = get_job(args.job_id)
    if row is None:
        print(f"{RED}❌  Job #{args.job_id} not found.{RESET}")
        return
    j = dict(row)
    sc = STATUS_COLOR.get(j["status"], RESET)
    print(f"\n{BOLD}Job #{j['id']} — {j['name']}{RESET}")
    print("─" * 50)
    for k, v in j.items():
        if k in ("added_at", "started_at", "finished_at") and v:
            v = _ts(v)
        print(f"  {CYAN}{k:<14}{RESET}: {v}")
    print(f"  {'duration':<14}: {_dur(j['started_at'], j['finished_at'])}")
    print()


def cmd_tail(args: argparse.Namespace) -> None:
    init_db()
    row = get_job(args.job_id)
    if row is None:
        print(f"{RED}❌  Job #{args.job_id} not found.{RESET}")
        return
    j = dict(row)
    log_base = j.get("log_path")
    if not log_base:
        print(f"{YELLOW}ℹ️   No log path recorded for job #{args.job_id}.{RESET}")
        return

    lines = getattr(args, "lines", 30)
    # Derive stdout/stderr paths from the stored stdout log path
    stdout_path = Path(log_base)
    stderr_path = Path(log_base.replace("_stdout.log", "_stderr.log"))

    for p in [stdout_path, stderr_path]:
        if p.exists() and p.stat().st_size > 0:
            print(f"\n{GREY}── {p} (last {lines} lines) ──{RESET}")
            os.system(f"tail -n {lines} {p}")
    print()


def cmd_status(_args: argparse.Namespace) -> None:
    temp = read_cpu_temp_celsius()
    bat  = read_battery_status()

    temp_str = f"{temp:.1f}°C" if temp else "unavailable"
    temp_color = RED if (temp or 0) >= 90 else YELLOW if (temp or 0) >= 75 else GREEN

    print(f"\n{BOLD}KOR-Orchestrator — Hardware Status{RESET}")
    print("─" * 40)
    print(f"  🌡️   CPU Temp  : {_c(temp_color, temp_str)}")
    print(f"  🔋  Battery   : {bat}")
    print()


# ──────────────────────────────────────────────────────────────────────────
# Argument parser
# ──────────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kor-queue",
        description="KOR-Orchestrator — Lightweight Engineering Task Queue",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = p.add_subparsers(dest="subcmd", required=True)

    # ── add ───────────────────────────────────────────────────────────
    a = sub.add_parser("add", help="Enqueue a new job")
    a.add_argument("--name", required=True, help="Human-readable job label")
    a.add_argument("--cmd",  required=True, help="Shell command to execute")
    a.add_argument("--dir",  default=".",   help="Working directory (default: cwd)")
    a.add_argument(
        "--mode", choices=[MODE_SHUTDOWN, MODE_ALERT], default=MODE_ALERT,
        help="Policy mode (default: alert)",
    )

    # ── run ───────────────────────────────────────────────────────────
    r = sub.add_parser("run", help="Start processing the queue")
    r.add_argument(
        "--mode", choices=[MODE_SHUTDOWN, MODE_ALERT], default=MODE_ALERT,
        help="Default policy mode (can be overridden per-job)",
    )
    r.add_argument(
        "--single", action="store_true",
        help="Process only the next pending job then exit",
    )

    # ── list ──────────────────────────────────────────────────────────
    ls = sub.add_parser("list", help="List all jobs")
    ls.add_argument(
        "--status",
        choices=["pending", "running", "done", "failed", "killed"],
        help="Filter by status",
    )

    # ── del ───────────────────────────────────────────────────────────
    d = sub.add_parser("del", help="Remove a pending job")
    d.add_argument("job_id", type=int)

    # ── show ──────────────────────────────────────────────────────────
    sh = sub.add_parser("show", help="Show full details for a job")
    sh.add_argument("job_id", type=int)

    # ── tail ──────────────────────────────────────────────────────────
    tl = sub.add_parser("tail", help="Show last N log lines for a job")
    tl.add_argument("job_id", type=int)
    tl.add_argument("--lines", type=int, default=30)

    # ── status ────────────────────────────────────────────────────────
    sub.add_parser("status", help="Show live hardware status (temp, battery)")

    # ── clean ─────────────────────────────────────────────────────────
    sub.add_parser("clean", help="Reap stale 'running' jobs whose processes are gone")

    return p


def cmd_clean(_args: argparse.Namespace) -> None:
    """Mark stale 'running' jobs as 'failed' if their process group is gone."""
    init_db()
    running = list_jobs(status="running")
    if not running:
        print(f"{GREEN}✅  No stale jobs found.{RESET}")
        return

    reaped = 0
    for j in running:
        pgid = j.get("pgid")
        if pgid is None:
            mark_failed(j["id"], -1)
            reaped += 1
            continue
        try:
            os.killpg(pgid, 0)  # signal 0 = existence check, no side effects
        except ProcessLookupError:
            # Process group is dead — reap the stale entry
            mark_failed(j["id"], -1)
            reaped += 1
            print(f"  🧹  Job #{j['id']} ({j['name']!r}) — PGID {pgid} gone, marked failed.")
        except PermissionError:
            pass  # process exists but we can't signal it — leave it
    if reaped:
        print(f"\n{GREEN}✅  Reaped {reaped} stale job(s).{RESET}")
    else:
        print(f"{GREEN}✅  All running jobs are still alive.{RESET}")


def main() -> None:
    parser = build_parser()
    args   = parser.parse_args()

    dispatch = {
        "add":    cmd_add,
        "run":    cmd_run,
        "list":   cmd_list,
        "del":    cmd_del,
        "show":   cmd_show,
        "tail":   cmd_tail,
        "status": cmd_status,
        "clean":  cmd_clean,
    }
    dispatch[args.subcmd](args)


if __name__ == "__main__":
    main()
