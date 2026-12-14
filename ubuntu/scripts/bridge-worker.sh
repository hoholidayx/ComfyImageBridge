#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
exec .venv/bin/python -m comfy_workflow_api.operations.bridge.worker_control --root "$PWD" "$@"
