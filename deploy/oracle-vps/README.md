# BoteX on Oracle Cloud Always Free (ARM64)

Systemd deployment package for a `VM.Standard.A1.Flex` instance
(3 OCPU Ampere A1, 18 GiB RAM, Ubuntu 22.04/24.04 aarch64).

## 🚀 Quickstart: One-Click Installation

To automatically install, configure and launch BoteX with all services on a clean Ubuntu VPS:

```bash
# From repository root directory on the VPS:
sudo bash deploy/oracle-vps/install.sh

# Or to also compile llama.cpp and download all three models-preset.ini GGUFs:
#   - Bielik-11B-v3.2-Instruct.Q4_K_M.gguf (~6.26 GB, on-demand heavy batch)
#   - Bielik-4.5B-v3.0-Instruct-Q4_K_M.gguf (~2.9 GB, warm chat slot)
#   - Qwen3.5-9B-OBLITERATED.i1-Q4_K_M.gguf (~5.6 GB, warm curator slot)
sudo bash deploy/oracle-vps/install.sh --with-bielik
```

The script will automatically configure dependencies, Python venv, user permissions, UFW firewall (port 8000), systemd services, and verify health.

---

## Layout

| File | Install to | Purpose |
|---|---|---|
| `install.sh` | CLI runner | One-click automated production installer |
| `botex-cloud.service` | `/etc/systemd/system/` | Uvicorn `botex.server_cloud:app` (legacy alias of `botex.server.server_cloud`), 1 worker, `127.0.0.1:8000`, pinned to OCPU 0 |
| `bielik.service` | `/etc/systemd/system/` | `llama-server` router for Bielik-11B-v3.2 Q4_K_M, `127.0.0.1:8080`, `--models-max 2` dual-warm via `models-preset.ini` (Bielik-4.5B chat + Qwen3.5-9B curator slots stay warm), ctx per preset, all OCPUs at idle priority |
| `botex-maintenance.service` | `/etc/systemd/system/` | `oneshot` background maintenance: SQLite WAL checkpoints, Obsidian graph indexing, log cleanup |
| `botex-maintenance.timer` | `/etc/systemd/system/` | Periodic trigger: runs 5 min after boot, then every 30 minutes |
| `botex-maintenance.sh` | `/usr/local/sbin/` (chmod 755) | Maintenance runner: index synchronization, WAL truncation, graph audit |
| `botex-nightly-curator.service` | `/etc/systemd/system/` | `oneshot` Nightly Knowledge Graph Curator & Memory Vault Compactor (local llama.cpp router) |
| `botex-nightly-curator.timer` | `/etc/systemd/system/` | Daily trigger: runs at 03:30 AM with concurrency collision guard |
| `botex-curator.sh` | `/usr/local/sbin/` (chmod 755) | Curator runner: topology enrichment, orphan elimination, persistent audit trail |

CPU partitioning: OCPU 0 = BoteX (`CPUAffinity=0`); Bielik runs on all 4 OCPUs at idle scheduling priority; maintenance runs at `SCHED_IDLE` / nice 19 so it never competes with live agent workloads.
RAM budget: BoteX <= 6 GiB (cap), Bielik <= 12 GiB (cap; dual-warm ~2.7 GiB chat + ~5.3 GiB curator weights plus quantized KV), maintenance <= 4 GiB (cap).

The nightly curator also runs the self-improvement steps: it promotes verified `candidate` lessons to `active` (confidence >= 0.8 plus >= 2 distinct clean-run confirmations) and writes `learned-*` skill drafts into `/opt/botex/.botex/proposals/` (covered by `ReadWritePaths=/opt/botex`). Drafts are PR-only and never touch live `skills/` or `botex/skills/recipes/`; `promote_to_global` stays off because the CLI does not expose it. Memory provenance (`origin`) on `POST /api/memory` is derived server-side from sanitized `X-Agent-Id`/`X-Host` headers; callers cannot claim reserved origins (`human`, `human-curated`, `operator`, `curator`).

## 1. Prepare the system

```bash
sudo apt update && sudo apt install -y python3-venv python3-dev build-essential cmake git curl
sudo useradd --system --home-dir /opt/botex --shell /usr/sbin/nologin botex
sudo mkdir -p /opt/botex /opt/bielik/models /var/log/botex
sudo chown -R botex:botex /opt/botex /opt/bielik /var/log/botex
```

## 2. Install BoteX

```bash
sudo -u botex git clone <your-repo-url> /opt/botex        # or rsync the tree
cd /opt/botex
sudo -u botex python3 -m venv .venv
sudo -u botex .venv/bin/pip install -r requirements.lock  # fallback: -r requirements.txt or pip install -e .
```

Create `/opt/botex/.env` (mode 600, owner botex) with at least:

```ini
OPENROUTER_API_KEY=sk-or-...
NVIDIA_API_KEY=nvapi-...
GEMINI_API_KEY=AIza-...                  # provider "google" (GOOGLE_API_KEY works as fallback)
BOTEX_ACCESS_TOKEN=<long-random-token>   # operator: Strict Cloud bearer auth (human PWA login)
BOTEX_AGENT_TOKEN_HASH=sha256:<hex>      # optional: agent-scoped credentials for headless MCP clients (see 2.6)
```

Never commit `.env`; it is loaded automatically by BoteX and by
`EnvironmentFile=-/opt/botex/.env` in the unit.

## 2.5. Vertex AI (ADC) on Oracle VPS

BoteX authenticates to Google Cloud Vertex AI via **Application Default Credentials (ADC)** using a least-privilege Service Account JSON key (no `gcloud` CLI login needed on the headless VPS, and no static API keys).

1. **Create a least-privilege Service Account in Google Cloud Console** (IAM & Admin → Service Accounts):
   - Grant **`Vertex AI User`** (`roles/aiplatform.user`) — required for inference.
   - *(Optional, for live RPM/TPM quotas in the PWA Wallet tab)* Grant **`Service Usage Viewer`** (`roles/serviceusage.serviceUsageViewer`).
   - *(Optional, for BigQuery Billing Export reconciliation in Wallet)* Enable **Billing → Billing export → BigQuery export** in GCP Console and grant **`BigQuery Data Viewer`** (`roles/bigquery.dataViewer`) + **`BigQuery Job User`** (`roles/bigquery.jobUser`) on the export dataset only.
   - Enable the **Vertex AI API** (`aiplatform.googleapis.com`) in your GCP project. Live per-1M token prices are fetched automatically from the Cloud Billing Catalog API (24h cache, falling back to `MODEL_PRICING_ESTIMATES`; set `fetch_billing_catalog_prices: false` under `providers.vertex` to disable).
   - Create and download a JSON key for that Service Account.

2. **Install the key outside the Git repository** (`ProtectSystem=strict` and `ProtectHome=true` in `botex-cloud.service` allow read-only access under `/etc/botex/`):

   ```bash
   sudo mkdir -p /etc/botex
   sudo install -o botex -g botex -m 600 /tmp/gcp-vertex-sa.json /etc/botex/gcp-vertex-sa.json
   rm -f /tmp/gcp-vertex-sa.json
   ```

3. **Configure `/opt/botex/.env`** (keep mode `600`, owner `botex:botex`):

   ```ini
   GOOGLE_APPLICATION_CREDENTIALS=/etc/botex/gcp-vertex-sa.json
   GOOGLE_CLOUD_PROJECT=<your-gcp-project-id>
   GOOGLE_CLOUD_LOCATION=global
   ```

4. *(Optional)* **Track promotional / trial credit balance and BigQuery Billing Export in Wallet** by setting a grant cap and/or export table in `/opt/botex/botex.config.local.json` (or `VERTEX_BILLING_EXPORT_TABLE` in `.env`):

   ```json
   {
     "providers": {
       "vertex": {
         "credit_grant_usd": 300.0,
         "credit_grant_since": "2026-12-01",
         "credit_grant_expires_at": "2027-03-01",
         "billing_export_table": "my-gcp-project.billing_export.gcp_billing_export_v1_XXXXXX"
       }
     }
   }
   ```

   When `billing_export_table` is set and billed in `USD`, Wallet reconciles `usage_usd`/`spend_usd` against BigQuery gross Vertex AI spend (cached 15 min, 100 MB `maximumBytesBilled` cap). Non-USD billing accounts keep local USD ledger totals for `CreditsInfo` and expose native-currency gross/credits/net totals under `raw_data.bigquery_billing`.

5. **Restart the gateway:**

   ```bash
   sudo systemctl restart botex-cloud.service
   ```

## 2.6. Agent vs Operator tokens (principal separation)

Cloud authentication resolves a Bearer token to one of two principals:

- **`operator`** — `BOTEX_ACCESS_TOKEN` / `BOTEX_ACCESS_TOKEN_HASH`. Human PWA login (exchanged for the signed `botex_gate` cookie through `/gate`) and operator-only mutations.
- **`agent`** — `BOTEX_AGENT_TOKEN` / `BOTEX_AGENT_TOKEN_HASH`. Headless MCP bridge clients (Devin, ZCode, Antigravity, ...).

Both accept a plain token or a `sha256:<hex>` hash (preferred — never store the plaintext on disk):

```bash
# generate a token, then store only its hash:
python3 -c "import secrets,hashlib; t=secrets.token_urlsafe(48); print(t); print('sha256:'+hashlib.sha256(t.encode()).hexdigest())"
```

Add to `/opt/botex/.env` (mode 600, owner botex) and restart:

```ini
BOTEX_AGENT_TOKEN_HASH=sha256:<hex>
```

```bash
sudo systemctl restart botex-cloud
```

**Why the split:** an agent credential can call `/mcp/*` and the governed sentinel endpoint (`POST /api/bots/ops-sentinel/unfreeze-verify`), but is hard-blocked (`403`) from:

- `POST /api/auth/gate` — cannot mint `botex_gate` cookies;
- `POST /api/approvals/{id}/decide` — cannot self-approve HITL;
- `POST /api/bots/{slug}/pause|resume` — cannot tamper with bot lifecycle;
- `GET /api/health` — must use the `ops-sentinel` brief / `bot_consult` instead.

All agent clients share the **same** agent token (one `agent` principal); per-agent identity travels in the `X-Agent-Id` / `X-Host` provenance headers, so each local bridge sets its own `BOTEX_AGENT_ID` (`devin`, `zcode`, `agy`, ...). Client-side, the bridge sends the agent token value through its own `BOTEX_ACCESS_TOKEN` env (see `docs/MCP_BRIDGE.md`) — the server decides the principal by which credential matches.

**Verification matrix** (from a client holding the agent token `$AGT`):

| Endpoint | Agent token | Operator token |
|---|---|---|
| `/mcp/*`, `GET /api/bots` | 200 | 200 |
| `POST /api/bots/ops-sentinel/unfreeze-verify` | 200 (governed) | 200 |
| `POST /api/auth/gate` | 403 | 200 (mints cookie) |
| `POST /api/approvals/{id}/decide` | 403 | 200 (cookie + Origin) |
| `POST /api/bots/{slug}/pause\|resume` | 403 | 200 (cookie + Origin) |
| `GET /api/health` (remote/proxied) | 403 | 200 (operator session) |

## 3. Install llama.cpp + Bielik model

```bash
sudo git clone https://github.com/ggml-org/llama.cpp /opt/llama.cpp
cd /opt/llama.cpp
sudo cmake -B build \
  -DCMAKE_BUILD_TYPE=Release \
  -DGGML_NATIVE=ON \
  -DGGML_CPU_REPACK=ON \
  -DGGML_CPU_KLEIDIAI=OFF
sudo cmake --build build --config Release --target llama-server llama-bench -j"$(nproc)"
sudo chown -R botex:botex /opt/llama.cpp

# Bielik-11B-v3.2-Instruct GGUF, quantization Q4_K_M (~6.26 GiB, on-demand heavy batch model):
sudo -u botex curl -fL -o /opt/bielik/models/Bielik-11B-v3.2-Instruct.Q4_K_M.gguf \
  https://huggingface.co/speakleash/Bielik-11B-v3.2-Instruct-GGUF/resolve/main/Bielik-11B-v3.2-Instruct.Q4_K_M.gguf

# Bielik-4.5B-v3.0-Instruct-Q4_K_M (~2.9 GB, warm chat slot — second-state build):
sudo -u botex curl -fL -o /opt/bielik/models/Bielik-4.5B-v3.0-Instruct-Q4_K_M.gguf \
  https://huggingface.co/second-state/Bielik-4.5B-v3.0-Instruct-GGUF/resolve/main/Bielik-4.5B-v3.0-Instruct-Q4_K_M.gguf

# Qwen3.5-9B-OBLITERATED.i1-Q4_K_M (~5.6 GB, warm curator slot):
sudo -u botex curl -fL -o /opt/bielik/models/Qwen3.5-9B-OBLITERATED.i1-Q4_K_M.gguf \
  https://huggingface.co/mradermacher/Qwen3.5-9B-OBLITERATED-i1-GGUF/resolve/main/Qwen3.5-9B-OBLITERATED.i1-Q4_K_M.gguf
```

The router loads models through `--models-preset`; if GGUF filenames differ,
adjust `deploy/oracle-vps/models-preset.ini` (`bielik.service` only pins
`BIELIK_BIN` and `BIELIK_MODELS_DIR`).
A distro `llama.cpp` package works too - point `BIELIK_BIN` at
`/usr/bin/llama-server`.

### Tuning & A/B Benchmarking on Ampere ARM64

On an already-provisioned VPS, rebuild `/opt/llama.cpp` with explicit Release, native ARM64 (`asimddp`/NEON), and CPU weight-repacking flags without re-running `install.sh`:

```bash
# Default repack build (GGML_CPU_REPACK=ON, GGML_CPU_KLEIDIAI=OFF)
sudo bash deploy/oracle-vps/llama-rebuild.sh --clean --repack --restart

# Optional A/B comparison with KleidiAI enabled (add --pull to fast-forward llama.cpp)
sudo bash deploy/oracle-vps/llama-rebuild.sh --clean --kleidiai --restart
```

Benchmark each warm router slot and record `bielik.service` RSS:

```bash
bash deploy/oracle-vps/bielik-bench.sh http://127.0.0.1:8080 5 Qwen3.5-9B-OBLITERATED.i1-Q4_K_M
bash deploy/oracle-vps/bielik-bench.sh http://127.0.0.1:8080 5 Bielik-4.5B-v3.0-Instruct.Q4_K_M
```

To evaluate `Qwen3.5-9B-OBLITERATED.i1-Q4_0.gguf` (from `mradermacher/Qwen3.5-9B-OBLITERATED-i1-GGUF`, which unlocks ARM64 runtime NEON `SDOT` weight repacking) without changing the active preset, run an isolated `llama-bench` A/B test:

```bash
/opt/llama.cpp/build/bin/llama-bench -t 4 -p 512 -n 128 -fa 1 -ctk q4_0 -ctv q4_0 \
  -m /opt/bielik/models/Qwen3.5-9B-OBLITERATED.i1-Q4_K_M.gguf \
  -m /path/to/Qwen3.5-9B-OBLITERATED.i1-Q4_0.gguf
```

**Promotion gate** before opening a follow-up PR to swap the default GGUF from `i1-Q4_K_M` to `i1-Q4_0`:
- `>= 15%` token-generation (`tg`) tok/s gain over `i1-Q4_K_M`
- `>= 4/5` JSON validity on `bielik-bench.sh`
- `bielik.service MemoryCurrent < 10.5 GiB` under `MemoryMax=12G`

## 4. Install and enable the units

```bash
sudo cp deploy/oracle-vps/*.service deploy/oracle-vps/*.timer /etc/systemd/system/
sudo install -m 0755 deploy/oracle-vps/botex-maintenance.sh /usr/local/sbin/
sudo systemctl daemon-reload

sudo systemctl enable --now botex-cloud.service
sudo systemctl enable --now bielik.service
sudo systemctl enable --now botex-maintenance.timer
```

## 4.5. Skills Catalog & Autonomous Triage Setup (Pre-Deploy Step)

> [!NOTE]
> BoteX na VPS pełni rolę autonomicznego workera procedur inżynieryjnych. Nie wymaga ręcznego wskazywania skilli przez agentów zewnętrznych — selekcja odbywa się automatycznie na poziomie bramki L0 Triage.

1. **Struktura katalogu skilli na serwerze:**
   - Katalog: `/opt/botex/skills/` (lub ścieżka zdefiniowana w `botex.config.json` pod `paths.skills_dir`).
   - Wrzucamy tam standardowe skille inżynieryjne w formacie `SKILL.md` (np. `code-review`, `security-audit`, `refactoring`, `api-design`, `test-generation`).
2. **Autonomiczny Triage i Administracja przez Bielika (`bielik.service` / loopback:8080):**
   - Po odebraniu zadania przez MCP (`run_subagent` / `start_task`) moduł `botex/skills/skills.py` (`triage_skills_for_task`) dopasowuje intencję zadania do zainstalowanych skilli w `/opt/botex/skills/`.
   - Wybrany skill (`SKILL.md`) jest dynamicznie wstrzykiwany jako instrukcja proceduralna do kontekstu modelu wykonawczego, a wynik zwraca listę `applied_skills`.
   - **Wytyczne dla Bielika w roli Administratora Vaulta (`botex/server/chat.py`):**
     - Bielik działa w reżimie **Single-Shot / High-Level Semantic Tools** (`save_memory`, `patch_memory_section`, `delete_memory`, `find_graph_health`, `list_skills`, `install_skill`) zamiast wieloetapowych diffów plikowych (`apply_patch`).
     - Obowiązuje twardy zakaz symulowania wywołań narzędzi w tekście (Zero Fast-Forwarding) oraz zakaz zapisywania tymczasowych raportów telemetrycznych/kuratorskich do `.botex/memory/` (trafiają do `.botex/analytics_digest.json` i `.botex/curator_audit_latest.json`).
     - W razie potrzeby odciążenia lokalnego CPU przy złożonych zadaniach wieloetapowych jako bezpłatny fallback w konfiguracji służy provider `nvidia` (np. `nvidia/nemotron-3.5-super-vl-120b-a12b`).
3. **Zwrot metadanych do wywołującego agenta:**
   - BoteX w odpowiedzi JSON zwraca listę `applied_skills: [...]`, co pozwala agentom lokalnym (Antigravity, Devin) zarejestrować wykonane procedury bez marnowania tokenów na duplikację audytu.

## 5. Open the firewall

Bielik stays on loopback; only the gateway needs ingress:

```bash
sudo ufw allow 8000/tcp
```

Also allow TCP 8000 in the OCI Security List / NSG of the subnet.
All `/api/*` and `/mcp/*` endpoints then require
`Authorization: Bearer $BOTEX_ACCESS_TOKEN`, with two exceptions: the PWA shell
is served through `/gate`, which exchanges the token for a signed `botex_gate`
cookie, and `/api/health` answers without authentication only when probed
directly on `127.0.0.1:8000` (requests arriving through a reverse proxy need
the operator session).
Optionally set `BOTEX_AGENT_TOKEN` to hand MCP bridge clients an agent-scoped
credential; agent credentials cannot obtain the gate cookie.

## 6. Verify

```bash
curl -s http://127.0.0.1:8000/api/health          # {"status":"healthy",...}
curl -s http://127.0.0.1:8080/health              # llama-server ok
systemctl status botex-cloud bielik --no-pager
systemctl list-timers botex-maintenance.timer
journalctl -u botex-maintenance -n 20 --no-pager   # maintenance logs
```
