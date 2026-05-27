<p align="center">
  <img src="media/kor-banner.svg" alt="KOR-Orchestrator Banner" width="100%"/>
</p>

<p align="center">
  <strong>Lightweight, local-first task daemon for engineering workstations.</strong><br/>
  Manages background compute pipelines, monitors hardware health, and executes<br/>
  automated contextual power policies — all from user-space with zero dependencies.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"/>
  <img src="https://img.shields.io/badge/dependencies-zero-a6e3a1?style=flat-square" alt="Zero Dependencies"/>
  <img src="https://img.shields.io/badge/license-MIT-89b4fa?style=flat-square" alt="MIT License"/>
  <img src="https://img.shields.io/badge/platform-Linux-f9e2af?style=flat-square&logo=linux&logoColor=black" alt="Linux"/>
  <img src="https://img.shields.io/badge/docker-aware-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker Aware"/>
</p>

---

## Why KOR-Orchestrator?

High-performance engineering tasks—such as 1.7M-cell OpenFOAM aerodynamic iterations, multi-agent LLM scraping pipelines, and parallel finite element analysis—are traditionally built to run on dedicated HPC clusters managed by enterprise scheduling software like SLURM. 

When developers attempt to execute these identical, resource-heavy containerized workloads locally on personal laptops, they face major workstation limitations: terminal lockups, thermal throttling, risk of battery degradation, and silent process failures buried inside tens of thousands of lines of log data.

**KOR-Orchestrator** bridges this gap. It provides a lightweight, local-first background task pipeline that treats your personal workstation like a production compute node, enforcing strict hardware protection boundaries and automated power management profiles without any infrastructure bloat.

| Problem | What happens | KOR's solution |
|---|---|---|
| **Thermal runaway** | 4-core `mpirun` pushes CPU to 95°C, throttling kills performance | Auto-pauses at 90°C (`docker pause` / `SIGSTOP`), resumes at 80°C |
| **Overnight babysitting** | You wait hours for a run to finish before powering off | `--mode shutdown` with 30s abort window via Polkit (no sudo backdoor) |
| **Silent crashes** | `FOAM FATAL ERROR` buried in 50K lines of solver output | Two-stage log scraper detects fatal tokens in real-time, fires desktop alerts |

**Built for:** OpenFOAM CFD, Docker containers, MPI parallel runs, Python data pipelines, or any long-running compute job on a personal Linux machine.

---

## Architecture

```
              ┌─────────────────┐
              │   kor-queue CLI │
              └────────┬────────┘
                       │  add / run / list / tail / clean / status
                       ▼
          ┌──────────────────────────┐
          │  SQLite WAL Queue        │
          │  ~/.config/kor-orchestrator/queue.db
          └────────────┬─────────────┘
                       │
                       ▼
          ┌──────────────────────────────────────────────┐
          │  JobRunner                                   │
          │  ┌─────────────────┐  ┌───────────────────┐  │
          │  │ LogScraper × 2  │  │  ThermalGuard     │  │
          │  │ 64KB chunks     │  │  10s polling       │  │
          │  │ ring buffer     │  │  /sys/class/thermal│  │
          │  │ two-stage filter│  │  SIGSTOP / docker  │  │
          │  └────────┬────────┘  └────────┬──────────┘  │
          │           │                    │              │
          │           ▼                    ▼              │
          │        ┌──────────────────────────┐           │
          │        │    PolicyMachine         │           │
          │        │  alert → notify + live   │           │
          │        │  shutdown → 30s poweroff │           │
          │        └──────────────────────────┘           │
          └──────────────────────────────────────────────┘
```

### Module Breakdown

| Module | Responsibility |
|---|---|
| [`constants.py`](kor/constants.py) | All tunable thresholds, paths, fatal tokens, polling cadences |
| [`db.py`](kor/db.py) | SQLite WAL queue — FIFO scheduling, job state machine, telemetry event log |
| [`telemetry.py`](kor/telemetry.py) | Dynamic `/sys` hardware discovery, 64KB chunked log scraper, thermal guard |
| [`runner.py`](kor/runner.py) | Docker interception, process group management, policy state machine |
| [`cli.py`](kor/cli.py) | Argument parsing, job CRUD, hardware status, stale job reaper |

---

## Quick Start

### 1. Install

```bash
git clone https://github.com/allrider1127/kor-orchestrator.git
cd kor-orchestrator
bash scripts/install.sh
```

The installer creates a virtual environment, installs the `kor-queue` CLI, runs a hardware discovery smoke test, and optionally deploys the Polkit poweroff rule.

### 2. Add to PATH

```bash
# Add to ~/.bashrc (one-time)
echo 'export PATH="$HOME/Documents/Engineering_Work/KOR-Orchestrator/.venv/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

### 3. Check Hardware

```bash
$ kor-queue status

KOR-Orchestrator — Hardware Status
────────────────────────────────────────
  🌡️   CPU Temp  : 51.0°C
  🔋  Battery   : Not charging
```

### 4. Run a Simulation

```bash
# Enqueue a dockerized OpenFOAM run
kor-queue add \
  --name "talon_cfd" \
  --cmd "docker run --rm -v $HOME/OpenFOAM_Projects:/home/openfoam/project_hub \
         -u $(id -u):$(id -g) opencfd/openfoam-default \
         mpirun -np 4 simpleFoam -case /home/openfoam/project_hub/talon_aerodynamics -parallel" \
  --mode alert

# Process the queue (runs the job, scrapes logs, monitors thermal)
kor-queue run --mode alert --single
```

### 5. Overnight Mode

```bash
# Queue multiple jobs, then let the machine power off when done
kor-queue add --name "mesh_refinement" --cmd "..." --mode shutdown
kor-queue add --name "final_run"      --cmd "..." --mode shutdown
kor-queue run --mode shutdown
# → Processes all jobs in FIFO order
# → 30-second countdown after last job completes
# → Ctrl+C to abort shutdown at any time
```

---

## CLI Reference

```
kor-queue <subcommand> [options]
```

| Subcommand | Description |
|---|---|
| `add --name NAME --cmd CMD [--dir DIR] [--mode alert\|shutdown]` | Enqueue a new job |
| `run [--mode alert\|shutdown] [--single]` | Start processing the queue |
| `list [--status pending\|running\|done\|failed]` | List all jobs |
| `show <job_id>` | Show full details for a job |
| `tail <job_id> [--lines N]` | Show last N log lines for a job |
| `del <job_id>` | Remove a pending job |
| `status` | Show live hardware snapshot (CPU temp, battery) |
| `clean` | Reap stale "running" jobs whose processes are gone |

---

## Key Design Decisions

### Zero External Dependencies

The entire system is built on Python's standard library (`os`, `subprocess`, `threading`, `sqlite3`, `io`, `signal`, `shlex`). No pip packages. No YAML configs. No SLURM. This is a personal workstation tool, not a cluster scheduler.

### Docker-Aware Process Management

When `kor-queue` detects a `docker run` command, it automatically:
1. **Injects a `--name kor_job_<id>` flag** for deterministic container tracking
2. **Delegates thermal control** to `docker pause` / `docker unpause` instead of `SIGSTOP` / `SIGCONT` (which would only freeze the Docker CLI client, not the container)
3. **Uses `docker stop` + `docker rm -f`** for termination to prevent zombie containers

### Two-Stage Log Scraper

OpenFOAM solvers can emit 10,000+ lines per second. The scraper avoids becoming a CPU bottleneck:
1. **Stage 1:** Fast `bytes.lower() in` substring precheck against known fatal keywords
2. **Stage 2:** Compiled regex runs *only* on candidate lines that pass Stage 1

All reads use 64KB binary chunks via `io.BufferedReader.read1()` to keep the OS pipe buffer drained.

### Dynamic Hardware Discovery

No hardcoded paths to `BAT0` or `thermal_zone0`. At import time, the system scans:
- `/sys/class/power_supply/*/type` → finds the first `"Battery"` entry
- `/sys/class/thermal/thermal_zone*/type` → prioritizes `x86_pkg_temp` (Intel package sensor)

### Polkit Security Model

The shutdown capability uses Polkit rules (not sudoers). The rule requires:
- `subject.active` — only live console sessions (not SSH)
- `subject.isInGroup("sudo")` — only trusted administrators

```bash
# One-time installation
sudo cp polkit/org.kor.orchestrator.policy /usr/share/polkit-1/actions/
sudo cp polkit/50-kor-orchestrator.rules /etc/polkit-1/rules.d/
sudo systemctl restart polkit
```

---

## Thermal Protection

```
  ┌─────────────────────────────────────────────────────┐
  │                                                     │
  │   50°C        75°C        80°C        90°C          │
  │   ┃───────────┃───────────┃───────────┃             │
  │   ▲           ▲           ▲           ▲             │
  │   normal      warning     resume      STOP          │
  │              (color)     threshold   threshold       │
  │                                                     │
  │   Below 80°C  →  SIGCONT / docker unpause           │
  │   Above 90°C  →  SIGSTOP / docker pause             │
  │   Poll rate   :  10s normal, 5s while paused        │
  │                                                     │
  └─────────────────────────────────────────────────────┘
```

---

## Configuration

All tunable parameters live in [`kor/constants.py`](kor/constants.py):

| Parameter | Default | Description |
|---|---|---|
| `THERMAL_DANGER_C` | `90` | °C threshold to pause workloads |
| `THERMAL_RESUME_C` | `80` | °C threshold to resume workloads |
| `POLL_INTERVAL_SEC` | `10` | Hardware sensor poll cadence (seconds) |
| `THERMAL_CHECK_INTERVAL` | `5` | Re-check interval while paused (seconds) |
| `POWEROFF_GRACE_SEC` | `30` | Countdown before poweroff |
| `LOG_CHUNK_BYTES` | `65536` | Log scraper read chunk size |
| `RING_BUFFER_SIZE` | `500` | Lines kept per job in memory ring |

---

## Project Structure

```
kor-orchestrator/
├── kor/
│   ├── __init__.py          # Package metadata
│   ├── constants.py         # All tunable thresholds & paths
│   ├── db.py                # SQLite WAL job queue
│   ├── telemetry.py         # Hardware discovery, log scraper, thermal guard
│   ├── runner.py            # Docker-aware job runner + policy machine
│   └── cli.py               # CLI argument parser + subcommands
├── polkit/
│   ├── org.kor.orchestrator.policy   # Polkit action definition
│   └── 50-kor-orchestrator.rules     # Polkit JavaScript rules
├── scripts/
│   └── install.sh           # One-command installer
├── media/
│   └── kor-banner.svg       # Repository banner
├── pyproject.toml           # PEP 621 package metadata
├── .gitignore
├── LICENSE
└── README.md
```

---

## Requirements

- **Python 3.11+** (uses `type[str, str]` syntax)
- **Linux** with `/sys/class/thermal/` and `/sys/class/power_supply/` (all modern distros)
- **Docker** (optional — only needed for containerized workloads)
- **notify-send** (optional — for desktop notifications, `sudo apt install libnotify-bin`)

---

## License

MIT — see [LICENSE](LICENSE).

---

<p align="center">
  <sub>Built for personal engineering workstations by <a href="https://github.com/allrider1127">karahanli</a></sub>
</p>
