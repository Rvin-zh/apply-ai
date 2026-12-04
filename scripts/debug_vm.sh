#!/usr/bin/env bash
set -euo pipefail

# Quick diagnostic script for ApplyAI services on the Oracle VM.
# Usage: VM_HOST=opc@129.151.134.105 SSH_KEY=/path/to/key ./scripts/debug_vm.sh [lines]

VM_HOST="${VM_HOST:-opc@129.151.134.105}"
LINES="${1:-80}"
SSH_OPTS=(-o StrictHostKeyChecking=no)
if [[ -n "${SSH_KEY:-}" ]]; then
  SSH_OPTS+=(-i "$SSH_KEY")
fi

echo "=== Service Status ==="
ssh "${SSH_OPTS[@]}" "$VM_HOST" "sudo systemctl is-active apply-ai.service apply-ai-bot.service"

echo "=== Recent Bot Logs (last ${LINES} lines) ==="
ssh "${SSH_OPTS[@]}" "$VM_HOST" "sudo journalctl -u apply-ai-bot.service -n ${LINES} --no-pager"

echo "=== Recent Errors / Tracebacks ==="
ssh "${SSH_OPTS[@]}" "$VM_HOST" "sudo journalctl -u apply-ai-bot.service -u apply-ai.service -n 200 --no-pager | grep -i -E 'error|exception|traceback|failed' | tail -n 25 || true"
