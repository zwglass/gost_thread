#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR="${GOST_THREAD_CONFIG_DIR:-/etc/gost-thread}"
SYSTEMD_DIR="${GOST_THREAD_SYSTEMD_DIR:-/etc/systemd/system}"
ROLE="both"
NO_SYSTEMD=0

usage() {
  echo "Usage: $0 [--no-systemd] [--role server|client|both]"
}

require_root() {
  if [[ "${EUID}" -ne 0 ]]; then
    echo "Please run as root: sudo $0"
    exit 1
  fi
}

read_env_value() {
  local file="$1"
  local key="$2"
  local value

  value="$(sed -n "s/^${key}=//p" "${file}" | tail -n 1)"
  # EnvironmentFile accepts quoted values, but the installer compares and
  # executes this path itself. Normalize the shell quoting before testing it.
  value="${value//\\/}"
  value="${value//\'/}"
  value="${value//\"/}"
  printf "%s" "${value}"
}

effective_config_file() {
  local name="$1"

  if [[ -f "${CONFIG_DIR}/${name}" ]]; then
    printf "%s" "${CONFIG_DIR}/${name}"
  else
    printf "%s" "${ROOT_DIR}/configs/${name}"
  fi
}

check_gost_installed() {
  local server_file
  local client_file
  local server_gost_bin
  local client_gost_bin

  server_file="$(effective_config_file "server.env")"
  client_file="$(effective_config_file "client.env")"
  server_gost_bin="$(read_env_value "${server_file}" "GOST_BIN")"
  client_gost_bin="$(read_env_value "${client_file}" "GOST_BIN")"

  if [[ -z "${server_gost_bin}" || -z "${client_gost_bin}" ]]; then
    echo "GOST_BIN is required in:"
    echo "  ${server_file}"
    echo "  ${client_file}"
    exit 1
  fi

  if [[ "${server_gost_bin}" != "${client_gost_bin}" ]]; then
    echo "GOST_BIN must be the same in the effective server and client configs."
    echo "  ${server_file}: ${server_gost_bin}"
    echo "  ${client_file}: ${client_gost_bin}"
    exit 1
  fi

  if [[ ! -x "${server_gost_bin}" ]]; then
    echo "gost is not installed or is not executable at: ${server_gost_bin}"
    echo
    echo "Install gost first:"
    echo "  bash <(curl -fsSL https://github.com/go-gost/gost/raw/master/install.sh) --install"
    echo
    echo "Then check the actual binary path:"
    echo "  which gost"
    echo "  gost -V"
    echo
    echo "If the path is different, update GOST_BIN in:"
    echo "  ${server_file}"
    echo "  ${client_file}"
    exit 1
  fi
}

install_config_files() {
  local name

  for name in server.env client.env profiles.env; do
    if [[ -f "${CONFIG_DIR}/${name}" ]]; then
      echo "Preserving existing configuration: ${CONFIG_DIR}/${name}"
      continue
    fi
    install -m 0644 "${ROOT_DIR}/configs/${name}" "${CONFIG_DIR}/${name}"
  done
}

parse_args() {
  while [[ "$#" -gt 0 ]]; do
    case "$1" in
      --no-systemd)
        NO_SYSTEMD=1
        shift
        ;;
      --role)
        [[ "$#" -ge 2 ]] || { echo "Missing value for --role"; exit 1; }
        ROLE="${2:-}"
        shift 2
        ;;
      --role=*)
        ROLE="${1#*=}"
        shift
        ;;
      -h | --help)
        usage
        exit 0
        ;;
      *)
        echo "Unknown argument: $1"
        usage
        exit 1
        ;;
    esac
  done

  case "${ROLE}" in
    server | client | both) ;;
    *)
      echo "Invalid role: ${ROLE}"
      usage
      exit 1
      ;;
  esac
}

main() {
  parse_args "$@"
  require_root
  check_gost_installed

  install -d -m 0755 "${CONFIG_DIR}"
  install_config_files
  if ! command -v systemctl >/dev/null 2>&1; then NO_SYSTEMD=1; fi
  if [[ "${NO_SYSTEMD}" == "1" ]]; then
    echo "Installed configuration without systemd services: ${CONFIG_DIR}"
    return 0
  fi
  install -d -m 0755 "${SYSTEMD_DIR}"
  install -m 0644 "${ROOT_DIR}/systemd/gost-server.service" "${SYSTEMD_DIR}/gost-server.service"
  install -m 0644 "${ROOT_DIR}/systemd/gost-client.service" "${SYSTEMD_DIR}/gost-client.service"

  systemctl daemon-reload

  case "${ROLE}" in
    server)
      systemctl enable gost-server.service
      systemctl disable gost-client.service 2>/dev/null || true
      ;;
    client)
      systemctl enable gost-client.service
      systemctl disable gost-server.service 2>/dev/null || true
      ;;
    both)
      systemctl enable gost-server.service
      systemctl enable gost-client.service
      ;;
  esac

  echo "Installed systemd services:"
  case "${ROLE}" in
    server)
      echo "  gost-server.service"
      ;;
    client)
      echo "  gost-client.service"
      ;;
    both)
      echo "  gost-server.service"
      echo "  gost-client.service"
      ;;
  esac
  echo
  echo "Start with:"
  case "${ROLE}" in
    server)
      echo "  sudo systemctl start gost-server"
      ;;
    client)
      echo "  sudo systemctl start gost-client"
      ;;
    both)
      echo "  sudo systemctl start gost-server"
      echo "  sudo systemctl start gost-client"
      ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
