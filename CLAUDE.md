# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

`fusion-drawing-parser` — drawing/scanned-document parsing service for the Fusion ecosystem. End-to-end pipeline: PDF/raster ingest → page rendering → grid slicing (figure-frame detection lands in M3) → VLM OCR (via fusion-gateway, M2) → table extraction → confidence-flagged schema-v1 output for fusion-rag ingest. PRD: `~/fusion/architecture/fusion-drawing-parser-prd-1026.md` (GitHub issue #1).

**Status: M0–M5 complete + PRD gap-closure round** (task pipeline, worker pool, restart recovery, SUSPENDED-on-gateway-outage with auto requeue, schema v1 output incl. duration_ms/page-level errors/unified title_bar, gateway OCR client with cloud_fallback, callback, frame/title-bar/table extraction, confidence cross-validation, mem-limit concurrency clamp, batch endpoint, review export, fusion-rag ingest adapter, custom Prometheus metrics, CLI). Remaining: fusion-rag #88 end-to-end verification and fusion-mlx #1414 model tuning (upstream-driven).

## Monorepo Context

Fusion is a local-first Apple Silicon AI ecosystem; each `fusion-*` is its own git repo (no root `.git`). Shared venv at `/Users/dahai/fusion/.venv` — activate before any Python work:

```bash
source ~/fusion/.venv/bin/activate
pip install -e ".[test]"
```

## Build & Run

```bash
python -m pytest tests/ -q          # all tests (offline; no gateway/identity needed)
python -m pytest tests/test_worker_e2e.py -v   # M1 end-to-end suite
ruff check . && ruff format --check .          # CI gates
./start.sh start|stop|restart|status|log       # daemon on 127.0.0.1:11491
```

Port 11491 is registered in `~/fusion/architecture/port-registry.yaml` (11400–11499 core segment).

## Architecture

```
src/fusion_drawing_parser/
├── api/            # FastAPI app (fusion-core create_app + tenant middleware), routes, deps, errors
├── tasks/          # states (transition machine), store (SQLite + checkpoints), ids
├── pipeline/       # core.py: render (PyMuPDF), grid slice (Pillow), schema-v1 assemble
├── worker/         # pool (async consumer, restart recovery), ocr.py (M2 injection point)
├── clients/        # identity client (JWT verify, fail-closed)
├── config.py       # pydantic AppConfig; env > config file > defaults
└── logging_setup.py
```

- Request lifecycle: `POST /v1/parse` → task row (queued) → `WorkerPool.submit` → stages `queued→rendering→slicing→ocr→assembling→done|failed` (see `tasks/states.py` TRANSITIONS — all moves validated).
- **Restart recovery**: `WorkerPool.recover()` re-spawns all ACTIVE tasks; render/slice artifacts are cached by deterministic path (`{data_dir}/work/{task_id}/` pages, `{data_dir}/slices/{task_id}/` slices), so re-entered tasks skip completed work. `checkpoints` table exists for page-level resume (M1+).
- **OCR injection**: `worker/ocr.py` `OcrClient.recognize()` is the M2 seam — M1 stub returns empty text; `build_app(cfg, ocr=...)` accepts a replacement. Real client must call fusion-gateway `:11432`, never fusion-mlx `:11434` (config validator enforces this).
- **Results**: schema v1 JSON at `{data_dir}/results/{task_id}.json`, exposed via `GET /v1/tasks/{id}/result`. `text_chunks[]` carry `page/bbox/slice_id/ocr_confidence/low_confidence` — the fields fusion-rag needs (upstream issues #84–86).
- **Auth**: fusion-core tenant middleware verifies JWTs via fusion-identity `:11470`; `/health /ready /metrics` exempt.

## Hard Rules (per `~/fusion/business/AGENTS.md` + PRD §6)

1. All LLM calls go through fusion-gateway `http://127.0.0.1:11432` — never direct to fusion-mlx
2. Only env vars `FUSION_CLIENT_KEY`, `FUSION_DRAWING_PARSER_PORT`, `FUSION_DRAWING_PARSER_DATA_DIR`; secrets via identity issuance, nothing in `.env`
3. `config.example.yaml` committed; real values never
4. No CAD (dwg/dxf) parsing, no editing, no UI, no user store — scope is parse-only (PRD §2)
5. New tests must run offline (mock the OCR client); real-model tests behind a marker

## Code Style

Indentation in multiples of 4. No docstrings in new code. Logging by default (task-id in every pipeline log line). Fail visibly — loud errors over silent fallbacks.

## Issue Workflow (AGENTS.md)

Implementation happens against GitHub issues (`gh issue view <N> --repo dahai80/fusion-drawing-parser`); after commit + local verification, hand over via `gh issue comment`. Cross-repo issues (fusion-rag #84–86, fusion-mlx #1414) are already filed; comment back on parent issue #1 when upstream landings unblock M2/M4.
