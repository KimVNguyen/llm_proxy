#!/bin/sh
# Forced-command wrapper for GPU nodes' ~/.ssh/authorized_keys:
#   restrict,command="/usr/local/bin/ssh_poweroff_gate.sh" ssh-ed25519 AAAA... llm-proxy
set -eu

case "${SSH_ORIGINAL_COMMAND:-}" in
  "sudo -n systemctl poweroff || systemctl poweroff")
    exec sudo -n /bin/systemctl poweroff || exec /bin/systemctl poweroff
    ;;
  "command -v ss >/dev/null 2>&1 || exit 2; test \"\$(ss -Htn state established '( sport = :22 )' 2>/dev/null | wc -l)\" -gt 1")
    command -v ss >/dev/null 2>&1 || exit 2
    test "$(ss -Htn state established '( sport = :22 )' 2>/dev/null | wc -l)" -gt 1
    ;;
  *)
    echo "Denied command" >&2
    exit 126
    ;;
esac
