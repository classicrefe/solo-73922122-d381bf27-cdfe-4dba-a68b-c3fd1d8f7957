#!/usr/bin/env bash
# Local dev launcher (no Docker): needs fastapi + uvicorn on PYTHONPATH.
set -euo pipefail
cd "$(dirname "$0")"
exec uvicorn app.main:app --host 127.0.0.1 --port 8000
