# fusion-drawing-parser

Drawing / scanned-document parsing service for the Fusion ecosystem. Turns PDF / scanned drawing files into structured, searchable text via VLM OCR (Qwen2.5-VL) served through fusion-gateway, with per-tenant isolation, resumable multi-page pipelines, and optional knowledge-base ingestion via fusion-rag.

## Status

M0 (service skeleton) complete:

- FastAPI service on port `11491`, built on `fusion-core` (`create_app`, tenant middleware, unified error envelope)
- SQLite task store (WAL) with a strict state machine: `queued → rendering → slicing → ocr → assembling → done`, plus `failed` / `suspended` / `cancelled` recovery paths
- JWT + tenant verification against fusion-identity (fail-closed; `X-Tenant-Id` header must match token claims)
- Endpoints: `POST /v1/parse`, `GET /v1/tasks/{id}`, `GET /v1/tasks`, `POST /v1/tasks/{id}/retry`, `DELETE /v1/tasks/{id}`, plus `/health`, `/ready`, `/metrics`
- Input-path allowlist + file-type whitelist on every parse request
- Per-task checkpoints for resume-after-restart
- Port registered in `architecture/port-registry.yaml` (11491)

Milestones ahead: M1 task pipeline (render / slice / assemble workers), M2 OCR integration, M3 title-block & table extraction, M4 governance.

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

All defaults live in `config.example.yaml`. Overrides: copy to `config.yaml`, or point `FUSION_DRAWING_PARSER_CONFIG` at a YAML file. Env overrides: `PORT`, `DATA_DIR`. API key resolution goes through `fusion-core.load_api_key` (`FUSION_DRAWING_PARSER_API_KEY`).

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
├── api/          # FastAPI app, routes, deps, unified errors
├── clients/      # fusion-identity JWT verifier
├── config.py     # Pydantic config + YAML/env loading
├── tasks/        # state machine, SQLite store, sortable IDs
└── cli/          # entry point (serve)
```

## License

Proprietary — internal to the Fusion workspace.
