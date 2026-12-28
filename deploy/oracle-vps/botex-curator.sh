#!/usr/bin/env bash
# ==============================================================================
# botex-curator.sh - Autonomous Knowledge Graph Nightly Curator (Bielik LLM)
# ==============================================================================
# Fired nightly at 00:00 by botex-nightly-curator.timer (window 00:00-07:00).
# Operating Principles:
# 1. Non-destructive: Never alters original technical conclusions or code.
# 2. Append-only linking: Enriches graph topology via verified wikilinks.
# 3. Collision avoidance: Defers (bounded) while active agent tasks are running.
# 4. Strict Audit Trail: Generates a persistent audit log in Memory Vault.
# ==============================================================================

set -euo pipefail

BOTEX_DIR="${BOTEX_DIR:-/opt/botex}"
LOG_DIR="${LOG_DIR:-/var/log/botex}"
PYTHON_BIN="${BOTEX_DIR}/.venv/bin/python"
CURATOR_LOCAL_MODEL="${CURATOR_LOCAL_MODEL:-Bielik-4.5B-v3.0-Instruct.Q4_K_M}"
export CURATOR_LOCAL_MODEL

mkdir -p "$LOG_DIR"
exec >> "${LOG_DIR}/curator.log" 2>&1

log() { printf '[%s] [botex-curator] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

log "Starting Nightly Knowledge Graph Curation cycle..."

if [ ! -d "$BOTEX_DIR" ]; then
    log "ERROR: BoteX directory $BOTEX_DIR does not exist."
    exit 1
fi

cd "$BOTEX_DIR"

# Source environment variables if .env exists and executing outside systemd
if [ -f "${BOTEX_DIR}/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "${BOTEX_DIR}/.env"
    set +a
fi

# 1. Check for active agent tasks (Concurrency Collision Safety Gate).
#    Bounded defer: retry every 15m up to 4 times (~1h max); abort only if
#    tasks are still running afterwards or the 05:00 hard cutoff has passed.
count_running_tasks() {
    local body
    body=$(curl -s --max-time 10 http://127.0.0.1:8000/api/tasks 2>/dev/null || true)
    printf '%s' "$body" | { grep -o '"status":"RUNNING"' || true; } | wc -l
}
ACTIVE_TASKS=$(count_running_tasks)
DEFER_ATTEMPT=0
MAX_DEFER_ATTEMPTS=4
while [ "$ACTIVE_TASKS" -gt 0 ]; do
    NOW_HM=$((10#$(date +%H%M)))
    if [ "$NOW_HM" -ge 500 ] || [ "$DEFER_ATTEMPT" -ge "$MAX_DEFER_ATTEMPTS" ]; then
        log "ACTIVE AGENT TASKS STILL RUNNING ($ACTIVE_TASKS) - aborting curation (past 05:00 cutoff or defer budget exhausted)."
        exit 0
    fi
    log "ACTIVE AGENT TASKS DETECTED ($ACTIVE_TASKS running). Deferring curation (defer $((DEFER_ATTEMPT + 1))/${MAX_DEFER_ATTEMPTS}); retrying in 15m."
    sleep 900
    DEFER_ATTEMPT=$((DEFER_ATTEMPT + 1))
    ACTIVE_TASKS=$(count_running_tasks)
done

# 2. Verify Bielik llama.cpp / Ollama local endpoint availability
BIELIK_UP=$(curl -s --max-time 10 http://127.0.0.1:8080/health 2>/dev/null || curl -s --max-time 10 http://127.0.0.1:11434/api/tags 2>/dev/null || echo "DOWN")
BIELIK_UP_OK=false
if [[ "$BIELIK_UP" == *"DOWN"* ]] && [[ "$BIELIK_UP" != *"ok"* ]] && [[ "$BIELIK_UP" != *"models"* ]]; then
    log "NOTICE: Local Bielik inference server not responding. Running lightweight graph maintenance only."
else
    BIELIK_UP_OK=true
fi

# 3. Best-effort warm-up of the local chat slot so the first real synthesis
#    does not pay cold model-load / TTFT cost inside the curation window.
if [ "$BIELIK_UP_OK" = true ]; then
    WARMUP_PAYLOAD=$("$PYTHON_BIN" -c "import json, os; print(json.dumps({'model': os.environ['CURATOR_LOCAL_MODEL'], 'messages': [{'role': 'user', 'content': 'ping'}], 'max_tokens': 1, 'temperature': 0}))" 2>/dev/null || true)
    if [ -n "$WARMUP_PAYLOAD" ]; then
        curl -s --max-time 60 -o /dev/null http://127.0.0.1:8080/v1/chat/completions \
            -H 'Content-Type: application/json' \
            -d "$WARMUP_PAYLOAD" \
            || log "NOTICE: Local model warm-up skipped"
    fi
fi

# 4. Execute Curator Logic via Unified Python Service
log "Dispatching curation engine via botex.ops.curator.curator_service..."
"$PYTHON_BIN" -m botex.ops.curator.curator_service --scope all --window-end 07:00 --apply-links --apply-truth

log "Nightly Knowledge Graph Curation cycle completed successfully."
