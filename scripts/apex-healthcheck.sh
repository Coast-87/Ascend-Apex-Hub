#!/usr/bin/env bash
set -euo pipefail

# Lightweight production health, and disk check.
# Optional webhook config (mode 600, never committed): ~/.config/apex-hub/monitor.env
#   ALERT_WEBHOOK_URL=https://...
#   ALERT_FORMAT=json|feishu|wecom|dingtalk|bark   (default: json)
#   ALERT_BARK_GROUP=AscendApexHub
#   ALERT_BARK_LEVEL=timeSensitive
#   ALERT_COOLDOWN_MIN=60
#   ALERT_TZ=Asia/Shanghai
#   HEALTH_URL=https://apex-hub.youoy77.top/health/ready
#   DISK_WARN_PCT=80
#   HEARTBEAT_MAX_MIN=10
#   COOKIE_WARN_HOURS=24
# Run with --test-alert to send a synthetic test push via the configured webhook.

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
APP_DIR=${APEX_APP_DIR:-$(cd -- "$SCRIPT_DIR/.." && pwd)}
MONITOR_ENV_FILE=${MONITOR_ENV_FILE:-"$HOME/.config/apex-hub/monitor.env"}
if [[ -f "$MONITOR_ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$MONITOR_ENV_FILE"
fi

HEALTH_URL=${HEALTH_URL:-"https://apex-hub.youoy77.top/health/ready"}
DISK_WARN_PCT=${DISK_WARN_PCT:-80}
HEARTBEAT_MAX_MIN=${HEARTBEAT_MAX_MIN:-10}
COOKIE_WARN_HOURS=${COOKIE_WARN_HOURS:-24}
ALERT_WEBHOOK_URL=${ALERT_WEBHOOK_URL:-""}
ALERT_FORMAT=${ALERT_FORMAT:-"json"}
ALERT_BARK_GROUP=${ALERT_BARK_GROUP:-"AscendApexHub"}
ALERT_BARK_LEVEL=${ALERT_BARK_LEVEL:-"timeSensitive"}
ALERT_COOLDOWN_MIN=${ALERT_COOLDOWN_MIN:-60}
ALERT_TZ=${ALERT_TZ:-"Asia/Shanghai"}
STATE_FILE=${ALERT_STATE_FILE:-"$HOME/.cache/apex-hub-alert.state"}

hash_stdin() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum | awk '{print $1}'
    else
        shasum -a 256 | awk '{print $1}'
    fi
}

service_label() {
    case "$1" in
        api) printf '%s' "API 服务 (api)" ;;
        postgres) printf '%s' "数据库 (postgres)" ;;
        governor) printf '%s' "调度后台 (governor)" ;;
        *) printf '%s' "$1" ;;
    esac
}

send_alert() {
    local title="$1"
    local msg="$2"
    local target_url="${ALERT_WEBHOOK_URL%/}"
    local payload
    payload=$(TITLE_TEXT="$title" MSG_TEXT="$msg" FMT="$ALERT_FORMAT" BARK_GROUP="$ALERT_BARK_GROUP" BARK_LEVEL="$ALERT_BARK_LEVEL" python3 - <<'PY'
import json, os
title = os.environ["TITLE_TEXT"]
msg = os.environ["MSG_TEXT"]
fmt = os.environ.get("FMT", "json").lower()
if fmt == "bark":
    body = {
        "title": title,
        "body": msg,
        "group": os.environ.get("BARK_GROUP", "AscendApexHub"),
        "level": os.environ.get("BARK_LEVEL", "timeSensitive"),
    }
elif fmt == "feishu":
    body = {"msg_type": "text", "content": {"text": f"{title}\n{msg}"}}
elif fmt in ("wecom", "dingtalk"):
    body = {"msgtype": "text", "text": {"content": f"{title}\n{msg}"}}
else:
    body = {"title": title, "text": f"{title}\n{msg}", "service": "ascend-apex-hub"}
print(json.dumps(body, ensure_ascii=False))
PY
    )
    curl -sf --max-time 8 -H 'Content-Type: application/json' -d "$payload" "$target_url" > /dev/null
}

if [[ "${1:-}" == "--test-alert" ]]; then
    if [[ -z "$ALERT_WEBHOOK_URL" ]]; then
        printf '[ERROR] ALERT_WEBHOOK_URL is not configured in %s\n' "$MONITOR_ENV_FILE" >&2
        exit 2
    fi
    NOW_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    if send_alert "Ascend Apex Hub 测试推送" "这是一条巡检测试通知（${NOW_ISO}）。配置已生效。"; then
        printf '[OK] Test alert sent (format=%s)\n' "$ALERT_FORMAT"
        exit 0
    fi
    printf '[ERROR] Failed to deliver test alert (format=%s)\n' "$ALERT_FORMAT" >&2
    exit 1
fi

ALERTS=()
ALERT_KEYS=()
add_alert() {
    local key="$1"
    local msg="$2"
    ALERT_KEYS+=("$key")
    ALERTS+=("$msg")
}

# 1. Public health endpoint
health_rc=0
health_body=$(curl -sf --max-time 8 "$HEALTH_URL" 2>&1) || health_rc=$?
if [[ "$health_rc" -ne 0 ]] || ! grep -q '"ok"' <<< "$health_body"; then
    health_raw="health_url_failed: ${HEALTH_URL}"
    if [[ "$health_rc" -ne 0 ]]; then
        health_err=$(printf '%s\n' "$health_body" | grep -v '^[[:space:]]*$' | tail -n 1 | cut -c1-120)
        health_raw="${health_raw} (curl rc=${health_rc}${health_err:+, ${health_err}})"
    fi
    add_alert "health_url_failed:${HEALTH_URL}" "公网健康检查失败，请确认 Hub 是否可访问（原始：${health_raw}）"
fi

# 2. Docker compose services
cd -- "$APP_DIR"
for svc in api postgres; do
    svc_cn=$(service_label "$svc")
    cid=$(docker compose ps -q "$svc" 2>/dev/null || true)
    if [[ -z "$cid" ]]; then
        add_alert "container_missing:${svc}" "核心容器「${svc_cn}」不存在或未启动（原始：container_missing: ${svc}）"
        continue
    fi
    state=$(docker inspect --format '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || echo "unknown")
    if [[ "$state" != "running/healthy" ]]; then
        add_alert "container_unhealthy:${svc}" "核心容器「${svc_cn}」状态异常，请检查容器日志（原始：container_unhealthy: ${svc} (${state})）"
    fi
done

gov_cid=$(docker compose ps -q governor 2>/dev/null || true)
if [[ -z "$gov_cid" ]]; then
    add_alert "container_missing:governor" "核心容器「$(service_label governor)」不存在或未启动（原始：container_missing: governor）"
else
    gov_state=$(docker inspect --format '{{.State.Status}}' "$gov_cid" 2>/dev/null || echo "unknown")
    if [[ "$gov_state" != "running" ]]; then
        add_alert "container_unhealthy:governor" "核心容器「$(service_label governor)」状态异常，请检查容器日志（原始：container_unhealthy: governor (${gov_state})）"
    fi
fi

# 3. Root disk usage
disk_pct=$(df -P / | awk 'NR==2 {gsub(/%/,"",$5); print $5}')
if [[ "$disk_pct" =~ ^[0-9]+$ && "$disk_pct" -ge "$DISK_WARN_PCT" ]]; then
    add_alert "disk_high:/" "服务器根分区空间不足，请清理旧日志或备份（原始：disk_high: / at ${disk_pct}% (threshold ${DISK_WARN_PCT}%)）"
fi

NOW_TS=$(date -u +%s)
NOW_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)
if [[ "$ALERT_TZ" == "Asia/Shanghai" ]]; then
    NOW_HUMAN="$(TZ="$ALERT_TZ" date '+%Y-%m-%d %H:%M')（北京时间）"
else
    NOW_HUMAN="$(TZ="$ALERT_TZ" date '+%Y-%m-%d %H:%M')（${ALERT_TZ}）"
fi

if [[ ${#ALERTS[@]} -eq 0 ]]; then
    if [[ -f "$STATE_FILE" ]]; then
        rm -f -- "$STATE_FILE"
    fi
    printf '[OK] %s disk=%s%% health=ok\n' "$NOW_ISO" "$disk_pct"
    exit 0
fi

TITLE="Ascend Apex Hub 巡检告警"
BODY="巡检时间：${NOW_HUMAN}"
for a in "${ALERTS[@]}"; do
    BODY="${BODY}"$'\n'"- ${a}"
done
printf '[%s]\n%s\n' "$TITLE" "$BODY" >&2

# Optional webhook with dedupe cooldown (hash stable keys, not dynamic display text)
if [[ -n "$ALERT_WEBHOOK_URL" ]]; then
    mkdir -p -- "$(dirname -- "$STATE_FILE")"
    SIG=$(printf '%s\n' "${ALERT_KEYS[@]}" | LC_ALL=C sort -u | hash_stdin)
    LAST_SIG=""
    LAST_TS=0
    if [[ -f "$STATE_FILE" ]]; then
        read -r LAST_SIG LAST_TS < "$STATE_FILE" || true
    fi
    COOLDOWN_SEC=$((ALERT_COOLDOWN_MIN * 60))
    if [[ "$SIG" != "$LAST_SIG" || $((NOW_TS - LAST_TS)) -ge "$COOLDOWN_SEC" ]]; then
        if send_alert "$TITLE" "$BODY"; then
            printf '%s %s\n' "$SIG" "$NOW_TS" > "$STATE_FILE"
        else
            printf '[WARN] Failed to deliver webhook alert (format=%s)\n' "$ALERT_FORMAT" >&2
        fi
    fi
fi

exit 1
