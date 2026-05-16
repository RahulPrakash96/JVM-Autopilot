# JVM Autopilot

An AI-powered JVM diagnostics dashboard for Kubernetes workloads. Point it at a pod and it collects heap dumps, thread dumps, native memory reports, and 8 more diagnostics — then uses Claude to give you a root-cause analysis with interactive memory visualisation and optional automated code fixes.

---

## What it does

1. **Watch** — the `jvm-watcher` sidecar (deployed per cluster) continuously monitors pods. Every interval it collects pod memory % from the K8s Metrics API, reads pod lifecycle info (age, restarts), then — if the pod is past its startup/restart grace window — fetches a full 60-min Prometheus JVM snapshot and asks Claude Haiku to decide whether diagnostics are needed. Haiku works from a rolling history table of watcher observations (up to 20 entries, ~1 hr) so it can spot leak trajectories and trigger **before** thresholds are crossed. Watcher-triggered jobs automatically fetch Prometheus metrics and Grafana logs alongside diagnostics.
2. **Collect** — triggers the `slack-trigger-bot`'s `/api/trigger` endpoint, which runs a workflow to collect 12 JVM diagnostics from the target pod via `jcmd` / `kubectl`.
3. **Download** — fetches the resulting text files from the GCS bucket (`pod-diagnostics`) in parallel.
4. **Visualise** — shows per-diagnostic cards with live status, raw file viewer, and (optionally) Prometheus time-series charts pulled from Grafana for the last 3 hours.
5. **Analyse** — sends all downloaded files + Prometheus metrics to Claude (`claude-opus-4-7` with adaptive thinking) and returns a structured report:
   - Executive summary + root cause
   - Interactive memory region cards (Heap, Non-Heap, Metaspace, Code Cache, Native/NMT, Buffer Pools, Process RSS)
   - Clicking any card opens a detail drawer with an explanation, AI findings filtered to that region, a Prometheus chart, and a link to the raw diagnostic file
   - Thread analysis, findings (critical / warning / info), and prioritised recommendations
6. **Fix** — if the service's source repo is registered, Claude generates a targeted code fix and opens a GitHub PR automatically.

---

## Architecture

```
jvm-watcher (k8s, per cluster)
  │  Tier 1: K8s Metrics API → memory % + pod age/restarts
  │  Pre-filter: skip pods in startup/restart grace window
  │  Record: append snapshot to per-pod rolling history (≤20 entries)
  │  Tier 2: Prometheus      → 60-min JVM snapshot (heap, threads, GC, nonheap)
  │  Tier 3: Claude Haiku    → evaluate with trend table + projections
  │          - current-state rules (thresholds)
  │          - predictive rules (trigger before threshold if trajectory clear)
  │          - skip rules (trending down, transient burst, duplicate)
  │  Dedup:  skip if already triggered and metrics haven't worsened
  │  POST /api/analyze
  ▼
FastAPI  (backend/)
  ├── main.py           — routes, in-memory job store, background task orchestration
  ├── slack_client.py   — POST /api/trigger on your Slack trigger bot, parses GCS paths
  ├── gcs_client.py     — downloads diagnostic files from GCS concurrently
  ├── grafana_client.py — queries 9 Prometheus metrics via Grafana datasource proxy
  ├── analyzer.py       — sends files + metrics to Claude Opus, returns structured AIAnalysis
  ├── code_fixer.py     — selects relevant source files, asks Claude to generate fixes, raises PR
  ├── service_registry.py — maps service names to local repo paths
  ├── models.py         — JobState, AnalyzeRequest, StatusResponse, AIAnalysisStatus
  └── config.py         — pydantic-settings, reads from .env

Browser  (frontend/templates/)
  ├── index.html        — form + Recent Jobs list
  ├── job.html          — diagnostic grid, Prometheus charts, AI panel, memory drawer
  └── services.html     — service registry (name → repo path)

demo-service/
  ├── LeakyService.java — intentional memory leak + thread contention demo service
  ├── Dockerfile        — eclipse-temurin:17 multi-stage build
  ├── deploy.sh         — build + push image, apply k8s manifests, restart watcher
  └── k8s/
      └── deployment.yaml — Namespace + Deployment + Service for jvm-demo namespace

jvm-watcher/
  ├── watcher/          — Python watcher agent
  └── k8s/              — Deployment, ConfigMap, RBAC, Secret
```

---

## Diagnostics collected

| Key | File | Description |
|---|---|---|
| `heap_dump` | `.hprof` | Full heap snapshot — binary, download on demand only |
| `thread_dump` | `.txt` | All thread stack traces |
| `nmt` | `.txt` | Native Memory Tracking summary |
| `metaspace` | `.txt` | Class metadata memory report |
| `class_histogram` | `.txt` | Instance counts and sizes by class |
| `heap_info` | `.txt` | Heap region summary (Young / Old / G1) |
| `code_cache` | `.txt` | JIT compiled code cache usage |
| `smaps_rollup` | `.txt` | OS-level RSS / PSS / private dirty |
| `native_libs` | `.txt` | Loaded `.so` files from `/proc` |
| `jvm_flags` | `.txt` | Active `-XX` flags |
| `process_status` | `.txt` | VmRSS, VmPeak, thread count from `/proc/status` |
| `gc_stats` | `.txt` | GC log summary (if available) |

---

## Prerequisites

- Python 3.11+
- [Poetry](https://python-poetry.org/)
- Access to your Slack trigger bot deployment (staging or prod)
- GCS service account with `roles/storage.objectViewer` on the `pod-diagnostics` bucket
- Anthropic API key
- *(Optional)* Grafana service account token + Prometheus datasource UID

---

## Setup

```bash
git clone <this repo>
cd jvm-analyser

# Install dependencies
poetry install

# Configure
cp .env.example .env
# Edit .env — fill in all required values (see below)
```

### `.env` reference

```env
# Slack trigger bot
SLACK_BOT_URL=https://your-slack-bot.example.com
SLACK_BOT_USER_ID=YOUR_SLACK_USER_ID          # Slack user ID with pod:diagnose permission
SLACK_BOT_USER_NAME=your.name@example.com
SLACK_BOT_CHANNEL_NAME=temp-slack-bot-test
TRIGGER_TIMEOUT_SECONDS=1200           # heap dumps can take ~10 min

# GCS — service account JSON key with objectViewer on the diagnostics bucket
GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json

# Claude AI
ANTHROPIC_API_KEY=sk-ant-...

# Grafana / Prometheus (optional — enables "Fetch metrics" toggle)
GRAFANA_URL=https://grafana.example.com
GRAFANA_API_KEY=glsa_...
GRAFANA_DATASOURCE_UID=grafanacloud-prom   # find via GET /api/datasources
```

---

## Running

```bash
python run.py
# → http://localhost:8080
```

Or with Poetry:

```bash
poetry run python run.py
```

---

## Usage

1. Open `http://localhost:8080`
2. Select **Environment**, **Cloud Provider**, **Cluster**, and enter the **Pod name**
3. *(Optional)* Toggle **Fetch Prometheus metrics** to pull the last 3h of container + JVM metrics from Grafana alongside the diagnostics
4. Click **Collect Diagnostics** — the job page opens and shows live status for each diagnostic
5. Once all files are downloaded, click **Analyze with AI**
6. The AI panel shows:
   - Summary and root cause
   - **Memory region cards** — click any card (Heap, Non-Heap, Metaspace, Code Cache, Native/NMT, Buffer Pools, RSS) to open a detail drawer with explanation, findings, Prometheus chart, and a link to the raw diagnostic file
   - Findings by severity, thread analysis, and actionable recommendations

---

## Prometheus metrics fetched (when Grafana toggle is on)

| Metric | Description |
|---|---|
| `container_memory_working_set_bytes` | What Kubernetes uses for OOMKill decisions |
| `container_memory_rss` | Anonymous + swap memory pages |
| `container_memory_cache` | File-backed (evictable) cache pages |
| `kube_pod_container_resource_limits` | Configured memory limit |
| `jvm_memory_used_bytes` | JVM heap + non-heap used, by area and pool |
| `jvm_memory_committed_bytes` | JVM committed memory |
| `jvm_memory_max_bytes` | JVM max memory (-Xmx) |
| `jvm_buffer_memory_used_bytes` | NIO direct buffer pool usage |
| `jvm_buffer_count_buffers` | NIO buffer count |

All queries use `{pod="...", cluster="..."}` filters and a 3-hour window with 2-minute step resolution.

---

## Memory region cards explained

| Card | JVM source | OOMKill risk |
|---|---|---|
| **Heap** | `jvm_memory_used_bytes{area="heap"}` | High if used/max > 85% |
| **Non-Heap** | `jvm_memory_used_bytes{area="nonheap"}` total | Growing = ClassLoader or Code Cache issue |
| **Metaspace** | metaspace diagnostic | ClassLoader leak if growing without unloads |
| **Code Cache** | code_cache diagnostic | Critical if full — JVM stops JIT compiling |
| **Native / NMT** | nmt diagnostic | Thread stacks × count add up fast |
| **Buffer Pools** | `jvm_buffer_memory_used_bytes` | Netty/gRPC leaks don't show in heap dumps |
| **Process RSS** | `container_memory_working_set_bytes` | This is what Kubernetes enforces |

---

## Project structure

```
jvm-analyser/
├── backend/
│   ├── main.py
│   ├── models.py
│   ├── config.py
│   ├── slack_client.py
│   ├── gcs_client.py
│   ├── grafana_client.py
│   ├── analyzer.py
│   ├── code_fixer.py
│   └── service_registry.py
├── frontend/
│   ├── templates/
│   │   ├── index.html
│   │   ├── job.html
│   │   └── services.html
│   └── static/
│       └── styles.css
├── jvm-watcher/
│   ├── watcher/
│   └── k8s/
├── demo-service/
│   ├── LeakyService.java
│   ├── Dockerfile
│   ├── deploy.sh
│   └── k8s/
├── run.py
├── pyproject.toml
└── .env.example
```

---

## JVM Watcher

The watcher runs as a single-replica Deployment per cluster and autonomously decides when to trigger jvm-analyser. It is designed to be smart — not just reactive.

### How it works (3-tier evaluation)

```
Every interval_minutes per watched service:

  Tier 1 → K8s Metrics API
             • Current memory % per pod
             • Pod age + restart count (startTime, containerStatuses)
             Pre-filter: skip pods younger than startup_grace_minutes (default 5)
                         skip pods that restarted within restart_grace_minutes (default 5)
                         → avoids false positives from JVM warmup and post-crash spikes

  Record   → Append snapshot to per-pod rolling history window (up to 20 entries, ~1 hr)

  Tier 2 → Prometheus (all pods, not just high-memory ones)
             • heap_pct, threads, gc_rate, nonheap_mb, alloc_mb_s
             • 60-min growth deltas (heap_growth_pp, thread_growth, etc.)

  Tier 3 → Claude Haiku
             Haiku receives three layers of context:
               1. Pod lifecycle: age, restart count
               2. Watcher trend table: timestamped history + computed projections
                    ‣ rate-of-change per metric (pp/hr, threads/hr, GC/hr)
                    ‣ ETA to heap 90% and thread saturation
                    ‣ monotonic growth flag (≥4 consecutive increases)
               3. Prometheus 60-min aggregated summary
               4. Last-trigger state (for dedup)

             Haiku applies three classes of rules:
               • Current-state rules — fire when thresholds are already crossed
               • Predictive rules    — fire early when trajectory makes outcome clear
                    e.g. heap at 70% growing fast → trigger before reaching 85%
               • Skip rules          — trending down, transient burst, duplicate
```

### Safeguards against over-triggering

| Guard | What it does |
|---|---|
| **Startup grace** | Pods < `startup_grace_minutes` old are skipped entirely — JVM warmup causes benign spikes |
| **Restart grace** | Pods that restarted within `restart_grace_minutes` are skipped — post-OOM ramp-up |
| **Trending-down skip** | Haiku skips if metrics have been falling across last 3+ observations |
| **Transient skip** | Haiku skips if spike appears but then plateaued (not a leak) |
| **Dedup** | After a trigger, a pod is only re-triggered if heap grew ≥ `retrigger_heap_growth_pp`, threads grew ≥ `retrigger_thread_growth`, or GC rate grew ≥ `retrigger_gc_rate_growth` |
| **`DRY_RUN=true`** | Logs all decisions without making any HTTP calls |
| **Prometheus + logs** | Every watcher-triggered job fetches Prometheus metrics and Grafana logs automatically — same as toggling both options in the UI |

### Deploying the watcher

```bash
cd jvm-watcher/k8s

# Fill in your Anthropic API key
kubectl apply -f secret.yaml

kubectl apply -f rbac.yaml
kubectl apply -f configmap.yaml
kubectl apply -f deployment.yaml
```

### Adding a new service to watch

Edit `jvm-watcher/k8s/configmap.yaml` (and `watch_targets.json` for local dev):

```json
{
  "service": "my-service",
  "namespace": "my-namespace",
  "pod_prefix": "my-service",
  "env": "staging",
  "cluster": "gcp/my-cluster",
  "interval_minutes": 3,
  "startup_grace_minutes": 5,
  "restart_grace_minutes": 5,
  "memory_threshold_pct": 80.0,
  "heap_threshold_pct": 80.0,
  "thread_threshold": 200,
  "gc_rate_threshold": 0.1,
  "retrigger_heap_growth_pp": 10.0,
  "retrigger_thread_growth": 50,
  "retrigger_gc_rate_growth": 0.05
}
```

Then `kubectl apply -f configmap.yaml` and restart the watcher pod.

---

## Demo service (LeakyService)

A deliberately broken Java service for end-to-end testing — no real cluster needed for local testing:

**Pathologies:**
- **Memory leak** — static `LinkedHashMap` grows +1 MB every 500 ms (simulates unbounded cache)
- **Thread contention** — 12 workers acquire two locks in opposite order (classic deadlock risk; jstack shows many `BLOCKED` threads)

**Deploy to staging:**
```bash
cd demo-service
export REGISTRY=docker.io/your-registry
./deploy.sh   # builds image, pushes, applies k8s manifests, restarts watcher
```

The watcher's `jvm-demo` target triggers at 50% memory (~3 min after deploy).

---

## Code fix

If a service's source repo is registered in the Services page, after AI analysis completes a **Fix Code** button appears. Clicking it:

1. Scans the repo and scores files by relevance to the findings (class names, keywords)
2. Sends top 25 files + findings to Claude Opus
3. Claude returns a targeted diff
4. Backend applies changes, commits to a new branch, and opens a GitHub PR

---

- [FastAPI](https://fastapi.tiangolo.com/) + Jinja2 templates
- [anthropic-sdk](https://github.com/anthropics/anthropic-sdk-python) — `claude-opus-4-7` with adaptive thinking and prompt caching
- [google-cloud-storage](https://cloud.google.com/python/docs/reference/storage/latest) — GCS downloads
- [httpx](https://www.python-httpx.org/) — async HTTP (Slack trigger bot + Grafana)
- [Chart.js](https://www.chartjs.org/) — Prometheus time-series visualisation
- [Tailwind CSS](https://tailwindcss.com/) (CDN)
