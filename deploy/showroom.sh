#!/usr/bin/env bash
set -euo pipefail

# Showroom deployment helper for rebot-teleop-interact (arm service).
# Decoupled: communicates with the voice service solely via HTTP + Bearer tokens.
# Safety: never opens /dev/tty*, never guesses which serial port is the arm,
# never prints secrets, never installs system packages, and `down` never uses -v.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
COMPOSE_BASE="${SCRIPT_DIR}/docker-compose.yml"
COMPOSE_OVERRIDE="${SCRIPT_DIR}/docker-compose.showroom.yml"
DEFAULT_ENV_FILE="${SCRIPT_DIR}/.env.showroom"
PROJECT_NAME="rebot-teleop-interact"
SERVICE_NAME="rebot-teleop-interact"
IMAGE_NAME="rebot-teleop-interact:latest"
MIN_COMPOSE_VERSION="2.24.4"

# Testable / overridable environment hooks (never read or open /dev/tty*).
DOCKER_BIN="${DOCKER_BIN:-docker}"
SERIAL_BY_ID_DIR="${SERIAL_BY_ID_DIR:-/dev/serial/by-id}"
PROC_NET_TCP="${PROC_NET_TCP:-/proc/net/tcp}"
PROC_NET_TCP6="${PROC_NET_TCP6:-/proc/net/tcp6}"

usage() {
  cat <<'EOF'
Usage:
  deploy/showroom.sh setup   [--env-file <path>] [--slave-port <path>] [--port <n>] [--non-interactive]
  deploy/showroom.sh record  [--env-file <path>] [--master-port <path>] [--non-interactive]
  deploy/showroom.sh exhibit [--env-file <path>]
  deploy/showroom.sh up      [--env-file <path>] [--build] [--confirm-safety|--yes]
  deploy/showroom.sh down    [--env-file <path>]
  deploy/showroom.sh status  [--env-file <path>]
  deploy/showroom.sh logs    [--env-file <path>] [-f|--follow] [--tail <n>]

Options:
  --env-file <path>     Path to .env file (default: deploy/.env.showroom)
  --slave-port <path>   Pin SLAVE_PORT explicitly (e.g. /dev/serial/by-id/usb-...)
  --master-port <path>  Pin MASTER_PORT explicitly during `record`
  --port <n>            Host port for arm Web UI/API (default: 5000)
  --build               Force image rebuild during `up`
  --confirm-safety      Confirm area is clear and physical E-stop is within reach (alias: --yes)
  --non-interactive     Do not prompt for interactive input during `setup`/`record`
  -h, --help            Show this help message
EOF
}

info() {
  echo "INFO: $*"
}

warn() {
  echo "WARN: $*" >&2
}

die() {
  echo "ERROR: $*" >&2
  exit 1
}

trim_cr() {
  printf '%s' "${1%$'\r'}"
}

read_env_value() {
  local file="$1" key="$2" line val
  [[ -f "${file}" ]] || return 1
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="$(trim_cr "${line}")"
    [[ "${line}" == "${key}="* ]] || continue
    val="${line#*=}"
    if [[ "${val}" == \"*\" && "${val}" == *\" && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    elif [[ "${val}" == \'*\' && "${val}" == *\' && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    fi
    printf '%s' "${val}"
    return 0
  done < "${file}"
  return 1
}

has_env_key() {
  local file="$1" key="$2" line
  [[ -f "${file}" ]] || return 1
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="$(trim_cr "${line}")"
    if [[ "${line}" == "${key}="* ]]; then
      return 0
    fi
  done < "${file}"
  return 1
}

append_env_kv() {
  local file="$1" key="$2" val="$3"
  printf '%s=%s\n' "${key}" "${val}" >> "${file}"
}

upsert_env_kv() {
  local file="$1" key="$2" val="$3"
  local tmp line found=0 prev_umask
  prev_umask="$(umask)"
  umask 077
  tmp="$(mktemp "$(dirname "${file}")/.env.tmp.XXXXXX")"
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="$(trim_cr "${line}")"
    if [[ "${line}" == "${key}="* ]]; then
      printf '%s=%s\n' "${key}" "${val}" >> "${tmp}"
      found=1
    else
      printf '%s\n' "${line}" >> "${tmp}"
    fi
  done < "${file}"
  if (( found == 0 )); then
    printf '%s=%s\n' "${key}" "${val}" >> "${tmp}"
  fi
  chmod 600 "${tmp}"
  mv -f "${tmp}" "${file}"
  umask "${prev_umask}"
}

generate_secret() {
  local prefix="$1"
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets, sys; print(sys.argv[1] + secrets.token_hex(24))' "${prefix}"
  elif command -v openssl >/dev/null 2>&1; then
    printf '%s%s\n' "${prefix}" "$(openssl rand -hex 24)"
  else
    printf '%s%s\n' "${prefix}" "$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')"
  fi
}

version_ge() {
  local a="$1" b="$2"
  local a1 a2 a3 b1 b2 b3
  IFS='.' read -r a1 a2 a3 <<< "${a%%[-+]*}"
  IFS='.' read -r b1 b2 b3 <<< "${b%%[-+]*}"
  a1="${a1:-0}"; a2="${a2:-0}"; a3="${a3:-0}"
  b1="${b1:-0}"; b2="${b2:-0}"; b3="${b3:-0}"
  [[ "${a1}" =~ ^[0-9]+$ && "${a2}" =~ ^[0-9]+$ && "${a3}" =~ ^[0-9]+$ ]] || return 1
  if (( a1 != b1 )); then (( a1 > b1 )); return; fi
  if (( a2 != b2 )); then (( a2 > b2 )); return; fi
  (( a3 >= b3 ))
}

check_docker_compose() {
  command -v "${DOCKER_BIN}" >/dev/null 2>&1 || die "docker command not found: ${DOCKER_BIN}"
  local raw ver
  raw="$("${DOCKER_BIN}" compose version --short 2>/dev/null || "${DOCKER_BIN}" compose version 2>/dev/null || true)"
  [[ -n "${raw}" ]] || die "docker compose v2 plugin not available"
  ver="$(printf '%s\n' "${raw}" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
  [[ -n "${ver}" ]] || die "could not parse docker compose version from: ${raw}"
  if ! version_ge "${ver}" "${MIN_COMPOSE_VERSION}"; then
    die "docker compose >= ${MIN_COMPOSE_VERSION} required (found ${ver}) for volumes: !override"
  fi
  info "docker compose version: ${ver} (>= ${MIN_COMPOSE_VERSION})"
}

port_is_listening() {
  local port="$1" hex_port f
  hex_port="$(printf '%04X' "${port}")"
  for f in "${PROC_NET_TCP}" "${PROC_NET_TCP6}"; do
    [[ -r "${f}" ]] || continue
    if awk -v p=":${hex_port}$" 'NR>1 && $4=="0A" && $2 ~ p {found=1} END {exit !found}' "${f}" 2>/dev/null; then
      return 0
    fi
  done
  if command -v ss >/dev/null 2>&1; then
    if ss -ltn 2>/dev/null | awk -v p=":${port}$" 'NR>1 && $4 ~ p {found=1} END {exit !found}'; then
      return 0
    fi
  fi
  return 1
}

check_arch() {
  local arch
  arch="$(uname -m)"
  case "${arch}" in
    aarch64|arm64|x86_64|amd64)
      info "architecture: ${arch}"
      ;;
    *)
      warn "untested architecture: ${arch}"
      ;;
  esac
}

list_serial_candidates() {
  local -a entries=()
  if [[ -d "${SERIAL_BY_ID_DIR}" ]]; then
    local entry
    for entry in "${SERIAL_BY_ID_DIR}"/*; do
      [[ -e "${entry}" || -L "${entry}" ]] || continue
      entries+=("${entry}")
    done
  fi
  if (( ${#entries[@]} == 0 )); then
    warn "no entries found under ${SERIAL_BY_ID_DIR}; connect the slave arm USB cable before running 'up'"
    return 1
  fi
  printf '%s\n' "${entries[@]}"
}

compose_args() {
  local env_file="$1"
  COMPOSE_CMD=(
    "${DOCKER_BIN}" compose
    -p "${PROJECT_NAME}"
    -f "${COMPOSE_BASE}"
    -f "${COMPOSE_OVERRIDE}"
    --env-file "${env_file}"
  )
}

cmd_setup() {
  local env_file="$1"
  local slave_port="$2"
  local port="$3"
  local non_interactive="$4"

  check_docker_compose
  check_arch

  if [[ ! -f "${COMPOSE_BASE}" || ! -f "${COMPOSE_OVERRIDE}" ]]; then
    die "compose files not found under ${SCRIPT_DIR}"
  fi

  local rec_dir="${REPO_ROOT}/recordings"
  if [[ -d "${rec_dir}" ]]; then
    info "recordings directory present: ${rec_dir}"
  else
    warn "recordings directory not found yet (${rec_dir}); docker compose will create it on 'up'"
  fi

  local check_port="${port}"
  if [[ -z "${check_port}" && -f "${env_file}" ]]; then
    check_port="$(read_env_value "${env_file}" "REBOT_PORT" || true)"
  fi
  check_port="${check_port:-5000}"
  [[ "${check_port}" =~ ^[0-9]+$ ]] && (( check_port >= 1 && check_port <= 65535 )) \
    || die "invalid port: ${check_port}"

  if port_is_listening "${check_port}"; then
    die "port ${check_port} is already in use; stop the existing process or pass --port <n>"
  fi
  info "port ${check_port} is free"

  local existing=0
  if [[ -f "${env_file}" ]]; then
    existing=1
    info "existing env file detected; will NOT overwrite existing keys: ${env_file}"
  else
    mkdir -p "$(dirname "${env_file}")"
    ( umask 077 && : > "${env_file}" )
    info "created new env file (mode 600): ${env_file}"
  fi

  local added=()

  # 1. REBOT_PORT
  if ! has_env_key "${env_file}" "REBOT_PORT"; then
    append_env_kv "${env_file}" "REBOT_PORT" "${check_port}"
    added+=("REBOT_PORT")
  fi

  # 2. MASTER_PORT (leader arm disabled by default in showroom)
  if ! has_env_key "${env_file}" "MASTER_PORT"; then
    append_env_kv "${env_file}" "MASTER_PORT" "none"
    added+=("MASTER_PORT")
  fi

  # 3. SLAVE_PORT (never auto-guess)
  if ! has_env_key "${env_file}" "SLAVE_PORT"; then
    local chosen_port="${slave_port}"
    if [[ -z "${chosen_port}" ]]; then
      local -a candidates=()
      while IFS= read -r line; do
        candidates+=("${line}")
      done < <(list_serial_candidates || true)

      if (( ${#candidates[@]} > 0 && non_interactive == 0 )); then
        echo "Detected serial ports under ${SERIAL_BY_ID_DIR} (not opened):"
        local i
        for i in "${!candidates[@]}"; do
          printf '  [%d] %s\n' "$((i + 1))" "${candidates[${i}]}"
        done
        local choice=""
        read -r -p "Select slave arm port number (or leave blank to edit later): " choice || true
        if [[ "${choice}" =~ ^[0-9]+$ ]] && (( choice >= 1 && choice <= ${#candidates[@]} )); then
          chosen_port="${candidates[$((choice - 1))]}"
        fi
      elif (( non_interactive == 1 )); then
        warn "SLAVE_PORT not provided in --non-interactive mode; writing placeholder to ${env_file}"
      fi
    fi
    if [[ -z "${chosen_port}" ]]; then
      chosen_port="/dev/serial/by-id/replace-with-your-arm"
      warn "SLAVE_PORT still needs to be pinned before running 'up'"
    fi
    append_env_kv "${env_file}" "SLAVE_PORT" "${chosen_port}"
    added+=("SLAVE_PORT")
  elif [[ -n "${slave_port}" ]]; then
    warn "SLAVE_PORT already exists in ${env_file}; keeping existing value (not overwritten)"
  fi

  # 4. Tokens (generated silently, never printed to stdout/stderr)
  local prev_umask
  prev_umask="$(umask)"
  umask 077
  if ! has_env_key "${env_file}" "REBOT_ADMIN_TOKEN"; then
    append_env_kv "${env_file}" "REBOT_ADMIN_TOKEN" "$(generate_secret "adm_")"
    added+=("REBOT_ADMIN_TOKEN")
  fi
  if ! has_env_key "${env_file}" "REBOT_TRIGGER_TOKEN"; then
    append_env_kv "${env_file}" "REBOT_TRIGGER_TOKEN" "$(generate_secret "trg_")"
    added+=("REBOT_TRIGGER_TOKEN")
  fi
  umask "${prev_umask}"

  # Ensure strict permissions even on pre-existing env files.
  chmod 600 "${env_file}"

  if (( existing == 1 && ${#added[@]} == 0 )); then
    info "env file already complete; no keys added (permissions ensured: 600)"
  elif (( ${#added[@]} > 0 )); then
    info "added missing key(s) to ${env_file} (values hidden): ${added[*]}"
  fi

  echo "Next steps:"
  echo "  1. Verify SLAVE_PORT in ${env_file} points to your B601-DM under /dev/serial/by-id/."
  echo "  2. Pass '--arm-env \"${env_file}\"' to the voice repo's deploy/showroom/showroom.sh setup (or copy REBOT_TRIGGER_TOKEN privately)."
  echo "  3. Clear the area, keep the physical E-stop within reach, then run: deploy/showroom.sh up --env-file \"${env_file}\""
}

cmd_record() {
  local env_file="$1"
  local master_port="$2"
  local non_interactive="$3"

  [[ -f "${env_file}" ]] || die "env file not found: ${env_file} (run 'deploy/showroom.sh setup' first)"

  local chosen="${master_port}"
  if [[ -z "${chosen}" ]]; then
    local -a candidates=()
    while IFS= read -r line; do
      candidates+=("${line}")
    done < <(list_serial_candidates || true)

    if (( ${#candidates[@]} > 0 && non_interactive == 0 )); then
      echo "Detected serial ports under ${SERIAL_BY_ID_DIR} for leader arm (not opened):"
      local i
      for i in "${!candidates[@]}"; do
        printf '  [%d] %s\n' "$((i + 1))" "${candidates[${i}]}"
      done
      local choice=""
      read -r -p "Select leader arm port number (MASTER_PORT): " choice || true
      if [[ "${choice}" =~ ^[0-9]+$ ]] && (( choice >= 1 && choice <= ${#candidates[@]} )); then
        chosen="${candidates[$((choice - 1))]}"
      else
        die "invalid selection; pass --master-port <path> explicitly"
      fi
    else
      die "MASTER_PORT not specified; pass --master-port <path> (never auto-guessed)"
    fi
  fi

  local slave_port
  slave_port="$(read_env_value "${env_file}" "SLAVE_PORT" || true)"
  if [[ -n "${slave_port}" ]] && { [[ "${chosen}" == "${slave_port}" ]] || [[ "${chosen}" -ef "${slave_port}" ]]; }; then
    die "MASTER_PORT must differ from SLAVE_PORT (${slave_port}); select the leader arm's port"
  fi

  upsert_env_kv "${env_file}" "MASTER_PORT" "${chosen}"
  info "updated MASTER_PORT in ${env_file} (other keys preserved, mode 600)"
  echo "Next steps:"
  echo "  1. Re-run 'deploy/showroom.sh up --env-file \"${env_file}\"' to apply recording mode."
  echo "  2. Open the web UI and log in with REBOT_ADMIN_TOKEN (view locally with: grep '^REBOT_ADMIN_TOKEN=' \"${env_file}\" | cut -d= -f2-)."
  echo "  3. After recording and homing/disabling torque, run: deploy/showroom.sh exhibit --env-file \"${env_file}\" && deploy/showroom.sh up --env-file \"${env_file}\""
}

cmd_exhibit() {
  local env_file="$1"
  [[ -f "${env_file}" ]] || die "env file not found: ${env_file} (run 'deploy/showroom.sh setup' first)"

  upsert_env_kv "${env_file}" "MASTER_PORT" "none"
  info "restored MASTER_PORT=none in ${env_file} (other keys preserved, mode 600)"
  echo "Next step: re-run 'deploy/showroom.sh up --env-file \"${env_file}\"' to return to headless exhibition mode."
}

cmd_up() {
  local env_file="$1"
  local force_build="$2"
  local confirm_safety="$3"

  check_docker_compose
  [[ -f "${env_file}" ]] || die "env file not found: ${env_file} (run 'deploy/showroom.sh setup' first)"

  local slave_port adm_tok trg_tok
  slave_port="$(read_env_value "${env_file}" "SLAVE_PORT" || true)"
  adm_tok="$(read_env_value "${env_file}" "REBOT_ADMIN_TOKEN" || true)"
  trg_tok="$(read_env_value "${env_file}" "REBOT_TRIGGER_TOKEN" || true)"
  [[ -n "${slave_port}" && "${slave_port}" != *replace-with-* ]] \
    || die "SLAVE_PORT is missing or still a placeholder in ${env_file}"
  [[ -n "${adm_tok}" && "${adm_tok}" != replace-with-* ]] \
    || die "REBOT_ADMIN_TOKEN is missing or still a placeholder in ${env_file}"
  [[ -n "${trg_tok}" && "${trg_tok}" != replace-with-* ]] \
    || die "REBOT_TRIGGER_TOKEN is missing or still a placeholder in ${env_file}"

  compose_args "${env_file}"
  "${COMPOSE_CMD[@]}" config -q
  info "compose config check passed"

  echo "SAFETY CHECK:"
  echo "  - Confirm the arm workspace is clear of people and obstacles."
  echo "  - Confirm the physical E-stop is within immediate arm's reach."
  echo "  - Voice 'stop' is NOT an emergency stop."
  if (( confirm_safety == 0 )); then
    local ans=""
    if [[ -t 0 ]]; then
      read -r -p "Proceed to start ${SERVICE_NAME}? [y/N]: " ans || true
    fi
    case "${ans}" in
      y|Y|yes|YES) ;;
      *) die "aborted (pass --confirm-safety or --yes for non-interactive use)" ;;
    esac
  fi

  local need_build="${force_build}"
  if (( need_build == 0 )); then
    if ! "${DOCKER_BIN}" image inspect "${IMAGE_NAME}" >/dev/null 2>&1; then
      need_build=1
      info "image ${IMAGE_NAME} not found locally; will build"
    fi
  fi

  if (( need_build == 1 )); then
    "${COMPOSE_CMD[@]}" up -d --build
  else
    "${COMPOSE_CMD[@]}" up -d
  fi
  info "${SERVICE_NAME} started"
}

cmd_down() {
  local env_file="$1"
  check_docker_compose
  [[ -f "${env_file}" ]] || die "env file not found: ${env_file}"
  compose_args "${env_file}"
  # Never pass -v: recordings and user data must be preserved.
  "${COMPOSE_CMD[@]}" down
  info "${SERVICE_NAME} stopped (volumes/recordings preserved)"
}

cmd_status() {
  local env_file="$1"
  check_docker_compose
  [[ -f "${env_file}" ]] || die "env file not found: ${env_file} (run 'deploy/showroom.sh setup' first)"
  local port
  port="$(read_env_value "${env_file}" "REBOT_PORT" || true)"
  port="${port:-5000}"

  compose_args "${env_file}"
  echo "=== Showroom Arm Status ==="
  local ps_out=""
  if ps_out="$("${COMPOSE_CMD[@]}" ps 2>&1)"; then
    echo "${ps_out}"
  else
    warn "failed to query compose status"
    echo "${ps_out}"
  fi

  if command -v curl >/dev/null 2>&1; then
    if curl -fsS --max-time 2 "http://127.0.0.1:${port}/api/health" >/dev/null 2>&1; then
      echo "Health API (:${port}/api/health): OK"
    else
      echo "Health API (:${port}/api/health): FAILED"
      echo "Next step: deploy/showroom.sh logs --env-file \"${env_file}\" --tail 80"
    fi
  else
    info "curl not found; skipping HTTP health probe"
  fi
}

cmd_logs() {
  local env_file="$1"
  shift
  check_docker_compose
  [[ -f "${env_file}" ]] || die "env file not found: ${env_file}"
  compose_args "${env_file}"
  "${COMPOSE_CMD[@]}" logs "$@" "${SERVICE_NAME}"
}

main() {
  local subcmd="${1:-}"
  if [[ -z "${subcmd}" || "${subcmd}" == "-h" || "${subcmd}" == "--help" ]]; then
    usage
    exit 0
  fi
  shift

  local env_file="${DEFAULT_ENV_FILE}"
  local slave_port=""
  local master_port=""
  local port=""
  local force_build=0
  local confirm_safety=0
  local non_interactive=0
  local -a extra_args=()

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --env-file) env_file="${2:-}"; shift 2 ;;
      --env-file=*) env_file="${1#*=}"; shift ;;
      --slave-port) slave_port="${2:-}"; shift 2 ;;
      --slave-port=*) slave_port="${1#*=}"; shift ;;
      --master-port) master_port="${2:-}"; shift 2 ;;
      --master-port=*) master_port="${1#*=}"; shift ;;
      --port) port="${2:-}"; shift 2 ;;
      --port=*) port="${1#*=}"; shift ;;
      --build) force_build=1; shift ;;
      --confirm-safety|--yes|-y) confirm_safety=1; shift ;;
      --non-interactive) non_interactive=1; shift ;;
      -h|--help) usage; exit 0 ;;
      *) extra_args+=("$1"); shift ;;
    esac
  done

  case "${subcmd}" in
    setup) cmd_setup "${env_file}" "${slave_port}" "${port}" "${non_interactive}" ;;
    record) cmd_record "${env_file}" "${master_port}" "${non_interactive}" ;;
    exhibit) cmd_exhibit "${env_file}" ;;
    up) cmd_up "${env_file}" "${force_build}" "${confirm_safety}" ;;
    down) cmd_down "${env_file}" ;;
    status) cmd_status "${env_file}" ;;
    logs) cmd_logs "${env_file}" "${extra_args[@]}" ;;
    *) die "unknown subcommand: ${subcmd} (expected: setup|record|exhibit|up|down|status|logs)" ;;
  esac
}

main "$@"
