#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
action="${1:-status}"
if (( $# )); then shift; fi
case "$action" in
  configure-email)
    exec .venv/bin/python -m comfy_workflow_api.operations.hardware.smtp_setup --root "$PWD" "$@"
    ;;
  check|test-email)
    exec .venv/bin/python -m comfy_workflow_api.operations.hardware.monitor --root "$PWD" "$action" "$@"
    ;;
  status)
    exec /usr/bin/python3 ubuntu/scripts/hardware-service.py --root "$PWD" status "$@"
    ;;
  install|uninstall|start|stop|restart|retry|abort)
    exec /usr/bin/python3 ubuntu/scripts/hardware-service.py --root "$PWD" "$@" "$action"
    ;;
  *)
    printf 'Usage: %s {install|uninstall|start|stop|restart|status|check|configure-email|test-email|retry|abort}\n' "$0" >&2
    exit 2
    ;;
esac
