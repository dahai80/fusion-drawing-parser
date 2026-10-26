# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Status

**Placeholder.** This directory has no source code yet — `fusion-drawing-parser` is a planned member of the Fusion monorepo. Everything below describes the conventions it must follow once code lands. Update this file as the project takes shape; delete sections that turn out not to apply.

## What This Project Is (TBD)

A drawing/cad file parser for the Fusion ecosystem. Intended input formats and consumers are not yet decided — confirm with the user before building. Likely a Python sub-project (see assumptions below).

## Monorepo Context

Fusion is a local-first Apple Silicon AI ecosystem: 49 `fusion-*` directories share one `.venv/` at the repo root (`/Users/dahai/fusion`). There is **no root `.git`** — each `fusion-*` sub-project is its own git repository. Commit, branch, and PR happen inside this directory, never at the repo root. See `/Users/dahai/fusion/CLAUDE.md` for the full ecosystem map.

## Environment Setup

```bash
cd /Users/dahai/fusion
source .venv/bin/activate   # REQUIRED before any Python work
```

Python version: repo-wide `.python-version` (currently `3.12`). If this project needs its own dependencies added to the shared venv, regenerate the lock:

```bash
uv pip compile --python-version 3.12 --index-url http://mirrors.aliyun.com/pypi/simple/ requirements.in -o requirements.lock
```

## Conventions Once Code Exists (per Fusion rules)

- Build backend: `setuptools` with `[tool.setuptools.packages.find]`; install with `pip install -e ".[test]"`
- Tests: `pytest tests/`, `asyncio_mode=auto`, `testpaths=["tests"]`; single test via `pytest tests/test_foo.py::test_bar -v`
- Lint: `ruff check .` / `ruff format .` (configure `[tool.ruff]` in pyproject.toml)
- Shared libraries: depend on in-tree `fusion-core` (`pip install -e fusion-core` — LLM client, JSON parse, config, logging, FastAPI factory) rather than reinventing
- LLM calls go through the OpenAI-compatible API on `localhost:11434` (fusion-mlx), preferably via fusion-gateway on `:11432`; use `MLXClient` dependency injection and `_parse_json()` for LLM output parsing
- Any service port must be registered in `architecture/port-registry.yaml` (root repo), then validated with `python scripts/check-ports.py`
- If this project ships a daemon, add a `start.sh` (pattern shared by ~24 sibling projects)

## Code Style (hard rules)

- Indentation in multiples of 4 spaces
- No docstrings
- Logging required — every module logs enough to locate problems
- Clean up process data after test verification; keep only final outputs and logs
