#!/usr/bin/env bash
# ════════════════════════════════════════════════════════════════════════════
#  KOR-Orchestrator — One-Command Installer
#  Run from the repository root:  bash scripts/install.sh
# ════════════════════════════════════════════════════════════════════════════
set -euo pipefail

RED='\033[1;31m'; GREEN='\033[1;32m'; YELLOW='\033[1;33m'
CYAN='\033[1;36m'; BOLD='\033[1m'; NC='\033[0m'

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

banner() {
    echo -e "\n${CYAN}${BOLD}════════════════════════════════════════════════════${NC}"
    echo -e "${CYAN}${BOLD}  KOR-Orchestrator Installer${NC}"
    echo -e "${CYAN}${BOLD}════════════════════════════════════════════════════${NC}\n"
}

step() { echo -e "${YELLOW}▶  $1${NC}"; }
ok()   { echo -e "${GREEN}✅  $1${NC}"; }
err()  { echo -e "${RED}❌  $1${NC}" >&2; exit 1; }

# ── Preflight ────────────────────────────────────────────────────────────────
banner

[[ -f "$REPO_ROOT/pyproject.toml" ]] \
    || err "Run this script from the KOR-Orchestrator repository root."

python3 --version >/dev/null 2>&1 \
    || err "python3 not found. Install Python 3.11+ first."

PYTHON_MINOR=$(python3 -c "import sys; print(sys.version_info.minor)")
(( PYTHON_MINOR >= 11 )) \
    || err "Python 3.11+ required (found 3.${PYTHON_MINOR})."

# ── Step 1: Create virtual environment ───────────────────────────────────────
step "Creating virtual environment (.venv) …"
cd "$REPO_ROOT"
python3 -m venv .venv
ok "Virtual environment created at $REPO_ROOT/.venv"

# ── Step 2: Install package (editable, no deps) ───────────────────────────────
step "Installing KOR-Orchestrator in editable mode …"
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -e .
ok "kor-queue binary installed at $REPO_ROOT/.venv/bin/kor-queue"

# ── Step 3: Smoke-test hardware discovery ────────────────────────────────────
step "Running hardware discovery smoke test …"
.venv/bin/python3 - <<'PYEOF'
import sys
sys.path.insert(0, '.')
from kor.telemetry import report_hardware_discovery, read_cpu_temp_celsius, read_battery_status
print("  Hardware nodes discovered:")
print(report_hardware_discovery())
temp = read_cpu_temp_celsius()
bat  = read_battery_status()
if temp is not None:
    print(f"  Live CPU temp  : {temp:.1f} °C")
else:
    print("  Live CPU temp  : unavailable")
print(f"  Battery status : {bat}")
PYEOF
ok "Hardware discovery OK"

# ── Step 4: Install Polkit rule (requires sudo) ───────────────────────────────
step "Installing Polkit rule (requires sudo — one-time only) …"
if sudo cp "$REPO_ROOT/polkit/org.kor.orchestrator.policy" \
           /usr/share/polkit-1/actions/ 2>/dev/null; then
    ok "Polkit action file installed"
else
    echo -e "${YELLOW}  ⚠  Could not install policy file to /usr/share/polkit-1/actions/.${NC}"
    echo -e "${YELLOW}     Manually run:${NC}"
    echo -e "     sudo cp $REPO_ROOT/polkit/org.kor.orchestrator.policy /usr/share/polkit-1/actions/"
fi

if sudo cp "$REPO_ROOT/polkit/50-kor-orchestrator.rules" \
           /etc/polkit-1/rules.d/ 2>/dev/null; then
    sudo systemctl restart polkit 2>/dev/null || true
    ok "Polkit rules file installed and polkit restarted"
else
    echo -e "${YELLOW}  ⚠  Could not install rules file to /etc/polkit-1/rules.d/.${NC}"
    echo -e "${YELLOW}     Manually run:${NC}"
    echo -e "     sudo cp $REPO_ROOT/polkit/50-kor-orchestrator.rules /etc/polkit-1/rules.d/"
    echo -e "     sudo systemctl restart polkit"
fi

# ── Step 5: Print shell integration hint ─────────────────────────────────────
VENV_BIN="$REPO_ROOT/.venv/bin"
SHELL_RC="$HOME/.bashrc"
[[ "$SHELL" == *zsh* ]] && SHELL_RC="$HOME/.zshrc"

echo ""
echo -e "${BOLD}${CYAN}════════════════════════════════════════════════════${NC}"
echo -e "${BOLD}${GREEN}  Installation complete!${NC}"
echo -e "${BOLD}${CYAN}════════════════════════════════════════════════════${NC}"
echo ""
echo -e "  Add ${CYAN}kor-queue${NC} to your PATH by adding this line to ${SHELL_RC}:"
echo ""
echo -e "    ${YELLOW}export PATH=\"${VENV_BIN}:\$PATH\"${NC}"
echo ""
echo -e "  Or activate the venv in each session:"
echo ""
echo -e "    ${YELLOW}source $REPO_ROOT/.venv/bin/activate${NC}"
echo ""
echo -e "  Quick start:"
echo ""
echo -e "    ${CYAN}kor-queue status${NC}                          # hardware snapshot"
echo -e "    ${CYAN}kor-queue add --name test --cmd 'sleep 5'${NC}  # enqueue a job"
echo -e "    ${CYAN}kor-queue run --mode alert${NC}                 # process queue"
echo ""
