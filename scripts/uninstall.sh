#!/usr/bin/env bash
set -euo pipefail

require_root() {
  if [[ "${EUID}" -ne 0 ]]; then
    echo "Please run as root: sudo $0"
    exit 1
  fi
}

require_root

systemctl stop gost-server.service gost-client.service pearl-miner.service lpminer.service 2>/dev/null || true
systemctl disable gost-server.service gost-client.service pearl-miner.service lpminer.service 2>/dev/null || true

rm -f /etc/systemd/system/gost-server.service
rm -f /etc/systemd/system/gost-client.service
rm -f /etc/systemd/system/pearl-miner.service
rm -f /etc/systemd/system/lpminer.service
rm -f /usr/local/lib/gost-thread/wait-for-pearl-miner-pool
rm -f /usr/local/lib/gost-thread/wait-for-lpminer-pool

systemctl daemon-reload

echo "Removed gost-thread systemd services; user configuration was preserved."
