#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="/usr/bin/python3"
SERVER_SCRIPT="$REPO_DIR/scripts/bcp_search_server.py"
INDEX_SCRIPT="$REPO_DIR/scripts/build_search_index.py"
DB_PATH="$REPO_DIR/bcp_search_index.db"
LOG_DIR="$REPO_DIR/logs"
PID_FILE="$LOG_DIR/bcp_search_server.pid"
LOG_FILE="$LOG_DIR/bcp_search_server.log"

HOST="${BCP_HOST:-0.0.0.0}"
PORT="${BCP_PORT:-8420}"
LABEL="jp.shinonaga.karte-bcp-search"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
SYNC_LABEL="jp.shinonaga.karte-bcp-karte2-sync"
SYNC_PLIST_PATH="$HOME/Library/LaunchAgents/$SYNC_LABEL.plist"
SYNC_SCRIPT="$REPO_DIR/scripts/daily_bcp_sync.sh"
SYNC_STATE_FILE="$LOG_DIR/sync_state.json"
SYNC_LOG_FILE="$LOG_DIR/karte2_sync.log"

mkdir -p "$LOG_DIR"

get_lan_ips() {
  ifconfig | awk '/inet / && $2 != "127.0.0.1" && $2 !~ /^169\.254\./ {print $2}'
}

is_pid_running() {
  local pid="$1"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

is_agent_loaded() {
  launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1
}

get_port_pid() {
  lsof -tiTCP:"$PORT" -sTCP:LISTEN -P -n 2>/dev/null | head -n 1 || true
}

wait_for_port() {
  local watch_pid="${1:-}"
  local exclude_pid="${2:-}"
  local port_pid
  for _ in {1..24}; do
    port_pid="$(get_port_pid)"
    if [[ -n "$port_pid" && "$port_pid" != "$exclude_pid" ]]; then
      return 0
    fi
    if [[ -n "$watch_pid" ]] && ! is_pid_running "$watch_pid"; then
      return 1
    fi
    sleep 0.25
  done
  return 2
}

read_pid() {
  if [[ -f "$PID_FILE" ]]; then
    cat "$PID_FILE" 2>/dev/null || true
  fi
}

print_urls() {
  local local_host
  local_host="$(scutil --get LocalHostName 2>/dev/null || hostname -s)"
  echo "  - Local : http://127.0.0.1:${PORT}/"
  echo "  - mDNS  : http://${local_host}.local:${PORT}/"
  while IFS= read -r ip; do
    [[ -n "$ip" ]] && echo "  - LAN   : http://${ip}:${PORT}/"
  done < <(get_lan_ips)
}

start_server() {
  local existing_pid port_pid
  existing_pid="$(read_pid)"
  port_pid="$(get_port_pid)"

  if [[ -n "$port_pid" ]]; then
    echo "Server is already running (PID: $port_pid, Port: $PORT)"
    print_urls
    return 0
  fi
  if is_pid_running "$existing_pid"; then
    echo "Server is already running (PID: $existing_pid, Port: $PORT)"
    print_urls
    return 0
  fi
  rm -f "$PID_FILE"

  if [[ ! -f "$DB_PATH" ]]; then
    echo "Search index not found. Building $DB_PATH ..."
    "$PYTHON_BIN" -u "$INDEX_SCRIPT" --out-root "$REPO_DIR" --db "$DB_PATH"
  fi

  if is_agent_loaded; then
    echo "Loaded LaunchAgent detected; kickstarting $LABEL ..."
    launchctl kickstart -k "gui/$(id -u)/$LABEL" 2>/dev/null || true
    if wait_for_port ""; then
      local started_pid
      started_pid="$(get_port_pid)"
      echo "Started Karte-BCP-Local Search Server via LaunchAgent (PID: ${started_pid:-launchd}, Port: $PORT)"
      print_urls
      return 0
    fi
    echo "Timed out waiting for LaunchAgent on port $PORT. Check $LOG_FILE" >&2
    return 1
  fi

  nohup "$PYTHON_BIN" -u "$SERVER_SCRIPT" \
    --host "$HOST" \
    --port "$PORT" \
    --out-root "$REPO_DIR" \
    --db "$DB_PATH" \
    >>"$LOG_FILE" 2>&1 </dev/null &
  local new_pid=$!
  echo "$new_pid" > "$PID_FILE"

  local rc=0
  wait_for_port "$new_pid" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    echo "Started Karte-BCP-Local Search Server (PID: $new_pid, Port: $PORT)"
    print_urls
    return 0
  elif [[ "$rc" -eq 1 ]]; then
    echo "Server failed to start. Check $LOG_FILE:" >&2
    tail -n 20 "$LOG_FILE" >&2 || true
    rm -f "$PID_FILE"
    return 1
  fi

  echo "Timed out waiting for port $PORT. Check $LOG_FILE" >&2
  return 1
}

stop_server() {
  local stopped_any=0
  if is_agent_loaded; then
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    stopped_any=1
    for _ in {1..20}; do
      if ! is_agent_loaded && [[ -z "$(get_port_pid)" ]]; then
        break
      fi
      sleep 0.2
    done
  fi

  local pid port_pid stray_pids all_pids p
  pid="$(read_pid)"
  port_pid="$(get_port_pid)"
  stray_pids="$(pgrep -f "python.*$SERVER_SCRIPT" || true)"
  all_pids="$(printf "%s\n%s\n%s\n" "$pid" "$port_pid" "$stray_pids" | awk 'NF && !seen[$0]++')"

  for p in $all_pids; do
    if is_pid_running "$p"; then
      stopped_any=1
      kill "$p" 2>/dev/null || true
      for _ in {1..20}; do
        if ! is_pid_running "$p"; then
          break
        fi
        sleep 0.2
      done
      if is_pid_running "$p"; then
        kill -9 "$p" 2>/dev/null || true
      fi
      echo "Stopped server (PID: $p)"
    fi
  done

  for _ in {1..15}; do
    if [[ -z "$(get_port_pid)" ]]; then
      break
    fi
    sleep 0.2
  done

  if [[ -n "$(get_port_pid)" ]]; then
    echo "WARNING: Port $PORT is still listening (PID: $(get_port_pid))." >&2
    return 1
  fi

  if [[ "$stopped_any" -eq 0 ]]; then
    echo "Server is not running."
  fi
  rm -f "$PID_FILE"
}

status_server() {
  local pid
  pid="$(read_pid)"
  local agent_state="not installed"
  if [[ -f "$PLIST_PATH" ]]; then
    if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
      agent_state="installed & loaded ($PLIST_PATH)"
    else
      agent_state="installed but unloaded ($PLIST_PATH)"
    fi
  fi
  echo "LaunchAgent: $agent_state"

  local sync_state="not installed"
  if [[ -f "$SYNC_PLIST_PATH" ]]; then
    if launchctl print "gui/$(id -u)/$SYNC_LABEL" >/dev/null 2>&1; then
      sync_state="installed & loaded ($SYNC_PLIST_PATH, weekdays 21:00 + boot check)"
    else
      sync_state="installed but unloaded ($SYNC_PLIST_PATH)"
    fi
  fi
  echo "Karte2SyncAgent: $sync_state"
  if [[ -f "$SYNC_STATE_FILE" ]]; then
    "$PYTHON_BIN" - "$SYNC_STATE_FILE" <<'PY' || true
import json, sys
with open(sys.argv[1], "r", encoding="utf-8") as f:
    s = json.load(f)
print(
    f"SyncState: status={s.get('last_status', '?')}, "
    f"last_success={s.get('last_success_at', 'none')}, "
    f"failures={s.get('consecutive_failures', 0)}, "
    f"reason={s.get('last_reason', '?')}"
)
PY
  fi

  if is_pid_running "$pid" || lsof -iTCP:"$PORT" -sTCP:LISTEN -P -n >/dev/null 2>&1; then
    echo "Server Status: RUNNING (Port: $PORT, PID file: ${pid:-launchd})"
    lsof -iTCP:"$PORT" -sTCP:LISTEN -P -n || true
    print_urls
  else
    echo "Server Status: STOPPED"
  fi
}

install_agent() {
  if [[ ! -f "$DB_PATH" ]]; then
    echo "Building search index before installing LaunchAgent..."
    "$PYTHON_BIN" -u "$INDEX_SCRIPT" --out-root "$REPO_DIR" --db "$DB_PATH"
  fi

  stop_server || true
  mkdir -p "$HOME/Library/LaunchAgents"
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true

  cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>-c</string>
    <string>trap 'kill "\$child" 2&gt;/dev/null; wait "\$child" 2&gt;/dev/null; exit 0' TERM INT
"${PYTHON_BIN}" -u "${SERVER_SCRIPT}" --host "${HOST}" --port "${PORT}" --out-root "${REPO_DIR}" --db "${DB_PATH}" &amp;
child=\$!
wait "\$child"</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_DIR}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>${LOG_FILE}</string>
</dict>
</plist>
EOF

  launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
  launchctl kickstart -k "gui/$(id -u)/$LABEL" 2>/dev/null || true

  if wait_for_port ""; then
    echo "Installed and started LaunchAgent: $LABEL"
    print_urls
    return 0
  fi
  echo "LaunchAgent installed, waiting for port $PORT timed out. Check $LOG_FILE" >&2
  return 1
}

uninstall_agent() {
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST_PATH"
  stop_server || true
  echo "Uninstalled LaunchAgent: $LABEL"
}

install_sync_agent() {
  mkdir -p "$HOME/Library/LaunchAgents"
  launchctl bootout "gui/$(id -u)/$SYNC_LABEL" 2>/dev/null || true

  cat > "$SYNC_PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${SYNC_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${SYNC_SCRIPT}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_DIR}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>StartCalendarInterval</key>
  <array>
    <dict>
      <key>Weekday</key><integer>1</integer>
      <key>Hour</key><integer>21</integer>
      <key>Minute</key><integer>0</integer>
    </dict>
    <dict>
      <key>Weekday</key><integer>2</integer>
      <key>Hour</key><integer>21</integer>
      <key>Minute</key><integer>0</integer>
    </dict>
    <dict>
      <key>Weekday</key><integer>3</integer>
      <key>Hour</key><integer>21</integer>
      <key>Minute</key><integer>0</integer>
    </dict>
    <dict>
      <key>Weekday</key><integer>4</integer>
      <key>Hour</key><integer>21</integer>
      <key>Minute</key><integer>0</integer>
    </dict>
    <dict>
      <key>Weekday</key><integer>5</integer>
      <key>Hour</key><integer>21</integer>
      <key>Minute</key><integer>0</integer>
    </dict>
  </array>
  <key>StandardOutPath</key>
  <string>${SYNC_LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>${SYNC_LOG_FILE}</string>
</dict>
</plist>
EOF

  launchctl bootstrap "gui/$(id -u)" "$SYNC_PLIST_PATH"
  echo "Installed and loaded Karte2SyncAgent: $SYNC_LABEL (weekdays 21:00 + boot check)"
}

uninstall_sync_agent() {
  launchctl bootout "gui/$(id -u)/$SYNC_LABEL" 2>/dev/null || true
  rm -f "$SYNC_PLIST_PATH"
  echo "Uninstalled Karte2SyncAgent: $SYNC_LABEL"
}

case "${1:-status}" in
  start) start_server ;;
  stop) stop_server ;;
  restart)
    if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
      old_pid="$(get_port_pid)"
      launchctl kickstart -k "gui/$(id -u)/$LABEL"
      wait_for_port "" "$old_pid" || wait_for_port "" || true
      status_server
    else
      stop_server
      start_server
    fi
    ;;
  status) status_server ;;
  install-agent) install_agent ;;
  uninstall-agent) uninstall_agent ;;
  install-sync-agent) install_sync_agent ;;
  uninstall-sync-agent) uninstall_sync_agent ;;
  sync-now)
    shift
    /bin/bash "$SYNC_SCRIPT" --force "$@"
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status|install-agent|uninstall-agent|install-sync-agent|uninstall-sync-agent|sync-now}" >&2
    exit 1
    ;;
esac
