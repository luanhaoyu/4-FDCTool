#!/bin/bash
# 4% 定投 Web 服务单实例守护脚本（不依赖 root / systemd linger）
BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PID_FILE="$BASE_DIR/data/webapp.pid"
LOCK_FILE="$BASE_DIR/data/web_guard.lock"
mkdir -p "$BASE_DIR/data" "$BASE_DIR/logs"
cd "$BASE_DIR" || exit 1

is_running() {
  if [ -f "$PID_FILE" ]; then
    pid=$(cat "$PID_FILE" 2>/dev/null | tr -d ' \r\n')
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "webapp"; then
        return 0
      fi
    fi
  fi
  return 1
}

start_one() {
  if is_running; then
    echo "webapp already running (pid $(cat "$PID_FILE"))"
    return 0
  fi
  nohup /usr/bin/python3 -m src.webapp --base-dir "$BASE_DIR" >> "$BASE_DIR/logs/web.log" 2>&1 &
  newpid=$!
  echo "$newpid" > "$PID_FILE"
  sleep 2
  if is_running; then
    echo "webapp started pid=$newpid"
    return 0
  fi
  echo "webapp failed to start, check logs/web.log" >&2
  return 1
}

case "${1:-ensure}" in
  start|ensure)
    if command -v flock >/dev/null 2>&1; then
      exec 9>"$LOCK_FILE"
      flock -n 9 || exit 0
    fi
    start_one
    ;;
  stop)
    if is_running; then
      kill "$(cat "$PID_FILE")" 2>/dev/null || true
      sleep 1
    fi
    rm -f "$PID_FILE"
    ;;
  status)
    if is_running; then
      echo "running pid=$(cat "$PID_FILE")"
    else
      echo "not running"
      exit 1
    fi
    ;;
  *)
    echo "usage: $0 {start|ensure|stop|status}"
    exit 2
    ;;
esac
