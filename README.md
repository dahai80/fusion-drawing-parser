# fusion-drawing-parser

Drawing / scanned-document parsing service for the Fusion ecosystem. Turns PDF / scanned drawing files into structured, searchable text via VLM OCR (Qwen2.5-VL) served through fusion-gateway, with per-tenant isolation, resumable multi-page pipelines, and optional knowledge-base ingestion via fusion-rag.

## Status

M0 (service skeleton) complete:

- FastAPI service on port `11491`, built on `fusion-core` (`create_app`, tenant middleware, unified error envelope)
- SQLite task store (WAL) with a strict state machine: `queued → rendering → slicing → ocr → assembling → done`, plus `failed` / `suspended` / `cancelled` recovery paths
- JWT + tenant verification against fusion-identity (fail-closed; `X-Tenant-Id` header must match token claims)
- Endpoints: `POST /v1/parse` (JSON path or multipart), `GET /v1/tasks/{id}`, `GET /v1/tasks`, `GET /v1/tasks/{id}/result`, `GET /v1/tasks/{id}/slices/{slice_id}`, `GET /v1/tasks/{id}/review.csv`, `POST /v1/tasks/{id}/retry`, `DELETE /v1/tasks/{id}`, plus `/health`, `/ready`, `/metrics`
- Input-path allowlist + file-type whitelist + 500MB size cap (PRD M1) on every parse request; running tasks accept `DELETE` and stop at the next stage/slice checkpoint
- Per-task checkpoints for resume-after-restart (stage-level: rendered pages and slices are cached on disk)
- Port registered in `architecture/port-registry.yaml` (11491)

M1 (task pipeline) complete:

- Worker pool with bounded concurrency; queued tasks picked up and driven through the full pipeline
- PDF render (PyMuPDF, DPI + max-pixel guard) → raster slicing (fixed px, overlap) → assemble schema v1 → result written to `data_dir/results/`
- `POST /v1/parse` accepts JSON `file_path` or multipart upload (staged under `data_dir/uploads/{task_id}/`)
- Slice download: `GET /v1/tasks/{id}/slices/{slice_id}` (PNG, tenant-scoped)
- Completion callback: HMAC-SHA256 signed (`X-Fusion-Parser-Signature`, key from `FUSION_CLIENT_KEY`), private-network allowlist, retry with backoff, callback failure never flips task status
- TTL sweeper purges terminal tasks (files + DB rows) after `task.ttl_days`
- CLI: `fusion-drawing-parser submit|status|result`

M2 (OCR) complete: `GatewayOcrClient` calls fusion-gateway `:11432` vision chat (never `:11434` directly), 502 cold-start retry window, `parse_llm_json` with raw-prose fallback. Transient failures (network / 429 / 500 / 503) retry up to 3 times with backoff before the task suspends. Prompt templates are versioned (`PROMPT_VERSION`) and packaged under `src/fusion_drawing_parser/prompts/`; a `prompts_dir` override wins over the packaged set. `prompt_version` is recorded in result `params` for provenance. Slice images live under `{data_dir}/slices/{task_id}/`; `/health` reports service version, worker stats, OCR client mode, and gateway reachability + model availability. Test fixtures (standard-frame and hand-drawn degraded sample drawings) live in `tests/fixtures/`, regenerable via `python tests/fixtures/gen_fixtures.py`.

M3 (structure) complete: OpenCV frame / title-bar detection, grid-density table regions, slice classification (`table` > `title_bar` > `annotation`), table and title-bar recognition hooks.

M4 (governance) complete: low-confidence review CSV (`GET /v1/tasks/{id}/review.csv`), fusion-rag ingest adapter (schema v1 → ingest payload).

M5 (QA) complete: stats carry `low_confidence` count and ratio; per-task sampling self-check (`qa.sample_size` slices re-recognized, consistency vs `qa.consistency_floor`) — on failure the effective confidence threshold is raised across the file and a warning logged; report lands in result `qa`.

PRD gap-closure round (PRD §7 / §8.4):

- Per-request `params` overrides (`dpi`, `slice_px`, `overlap_pct`, `model`, `conf_threshold`, `cloud_fallback`) are validated at the API layer (whitelist; unknown key or wrong type is a 400) and honored end-to-end: render/slice geometry, gateway model selection, confidence threshold, and cloud fallback all use request values over config defaults. Merged params are recorded in the result `params`.
- `POST /v1/tasks/{id}/retry` and the suspend-backoff requeue now re-dispatch through the worker pool — previously a QUEUED row on an idle pool was never picked up (task stuck `queued` forever).
- `GET /v1/tasks` `total` is a full count matching the filter (was the page length); CLI `submit` gained `--dpi --slice-px --overlap-pct --model --conf-threshold --cloud-fallback`.
- Result `stats.stage_ms` carries per-stage durations (`render` / `slice` / `ocr` / `assemble`, PRD §8.4), also exported as the `parser_stage_duration_seconds` histogram on `/metrics`.
- `POST /v1/tasks/{id}/retry` accepts SUSPENDED tasks too (#2): the suspend-backoff timer lives in the suspending process and dies with it, so operators need a manual "gateway is back, retry now" lever. The automatic 30s requeue path is unchanged; a stale backoff timer no-ops once the task has left SUSPENDED.

Ops round (#3 / #4):

- **Process title (#3)**: the serve process shows as `fusion-drawing-parser serve :11491` in `ps`/Activity Monitor (was bare `Python`), via `fusion_core.proc.set_process_title` (fail-open; `setproctitle` is a hard dependency).
- **Single-point config resolution (#4)**: port / data-dir / client-key env resolution migrated to `fusion_core.config` (`service_port("drawing-parser")`, `service_data_dir("drawing-parser")`, `client_key()`), config Phase 2.2. Env contract unchanged: `FUSION_DRAWING_PARSER_PORT`, `FUSION_DRAWING_PARSER_DATA_DIR`, `FUSION_CLIENT_KEY`; a malformed port env now fails fast with `ValueError`; unset client key dev-warns / prod-raises per config-conventions.

## Requirements

- Python 3.12 (workspace `.venv/` at the fusion repo root)
- Running `fusion-identity` for JWT verification (fail-closed when unreachable)
- `fusion-gateway` (:11432) with a `routing.multimodal.local_model` entry for M2+ OCR calls

## Setup

```bash
cd fusion-drawing-parser
source ../.venv/bin/activate
pip install -e ".[test]"
cp config.example.yaml config.yaml   # optional; defaults shown there
```

## Run

```bash
./start.sh start     # nohup uvicorn on :11491
./start.sh status
./start.sh log -f
./start.sh stop
```

## Test / Lint

```bash
source ../.venv/bin/activate
python -m pytest tests/ -q
ruff check .
```

## Configuration

All defaults live in `config.example.yaml`. Overrides: copy to `config.yaml`, or point `FUSION_DRAWING_PARSER_CONFIG` at a YAML file. Env overrides (single-point resolution via `fusion_core.config`, #4): `FUSION_DRAWING_PARSER_PORT`, `FUSION_DRAWING_PARSER_DATA_DIR`, `FUSION_CLIENT_KEY`. API key resolution goes through `fusion-core.load_api_key` (`FUSION_DRAWING_PARSER_API_KEY`).

Key sections:

| Section | Purpose |
|---|---|
| `server` | host / port (11491) |
| `data_dir` | SQLite DB, rendered pages, slices, results |
| `allowed_input_dirs` | directories parse requests may read from |
| `gateway` | fusion-gateway base URL (:11432); direct `:11434` is rejected by config validation |
| `identity` | fusion-identity verify URL |
| `ocr` | model name, confidence threshold, DPI, slice size / overlap |
| `callback` | optional completion callback with private-network allowlist |

## Architecture

See `architecture/fusion-drawing-parser-archi-plan-1026.md` (workspace) for the reviewed design. Layout:

```
src/fusion_drawing_parser/
├── adapters/     # review CSV export, fusion-rag ingest payload
├── api/          # FastAPI app, routes, deps, unified errors
├── clients/      # fusion-identity JWT verifier, gateway OCR, callback sender
├── config.py     # Pydantic config + YAML/env loading
├── pipeline/     # render, slice, frame/table detection, assemble schema v1
├── tasks/        # state machine, SQLite store, sortable IDs, TTL maintenance
├── worker/       # worker pool + OCR client interface
└── cli/          # entry point (serve, submit, status, result)
```

## License

Proprietary — internal to the Fusion workspace.
