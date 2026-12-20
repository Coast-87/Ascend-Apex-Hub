#!/usr/bin/env bash
set -euo pipefail

# Lightweight production health, disk, submitter/cookie, and NPU heartbeat check.
# Optional webhook config (mode 600, never committed): ~/.config/apex-hub/monitor.env
#   ALERT_WEBHOOK_URL=https://...
#   ALERT_FORMAT=json|feishu|wecom|dingtalk|bark   (default: json)
#   ALERT_BARK_GROUP=AscendApexHub
#   ALERT_BARK_LEVEL=timeSensitive
#   ALERT_COOLDOWN_MIN=60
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
STATE_FILE=${ALERT_STATE_FILE:-"$HOME/.cache/apex-hub-alert.state"}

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
add_alert() {
    ALERTS+=("$1")
}

# 1. Public health endpoint
if ! curl -sf --max-time 8 "$HEALTH_URL" | grep -q '"ok"'; then
    add_alert "health_url_failed: ${HEALTH_URL}"
fi

# 2. Docker compose services
cd -- "$APP_DIR"
for svc in api postgres; do
    cid=$(docker compose ps -q "$svc" 2>/dev/null || true)
    if [[ -z "$cid" ]]; then
        add_alert "container_missing: ${svc}"
        continue
    fi
    state=$(docker inspect --format '{{.State.Status}}/{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || echo "unknown")
    if [[ "$state" != "running/healthy" ]]; then
        add_alert "container_unhealthy: ${svc} (${state})"
    fi
done

gov_cid=$(docker compose ps -q governor 2>/dev/null || true)
if [[ -z "$gov_cid" ]]; then
    add_alert "container_missing: governor"
else
    gov_state=$(docker inspect --format '{{.State.Status}}' "$gov_cid" 2>/dev/null || echo "unknown")
    if [[ "$gov_state" != "running" ]]; then
        add_alert "container_unhealthy: governor (${gov_state})"
    fi
fi

# 3. Root disk usage
disk_pct=$(df -P / | awk 'NR==2 {gsub(/%/,"",$5); print $5}')
if [[ "$disk_pct" =~ ^[0-9]+$ && "$disk_pct" -ge "$DISK_WARN_PCT" ]]; then
    add_alert "disk_high: / at ${disk_pct}% (threshold ${DISK_WARN_PCT}%)"
fi

# 4. JudgeSubmitter heartbeats, cookie expiry, and NPU node heartbeats (read-only via governor container)
if [[ -n "$gov_cid" ]]; then
    db_issues=$(docker exec -i -e "HB_MAX_MIN=${HEARTBEAT_MAX_MIN}" -e "COOKIE_WARN_H=${COOKIE_WARN_HOURS}" "$gov_cid" \
        /opt/hub/.venv/bin/python - <<'PY' 2>&1 || echo "db_check_error"
import os
from datetime import UTC, datetime, timedelta
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.db import create_database_engine
from app.platform.models import JudgeSubmitter, NpuNode

now = datetime.now(UTC)
hb_cutoff = now - timedelta(minutes=int(os.environ.get("HB_MAX_MIN", "10")))
cookie_cutoff = now + timedelta(hours=int(os.environ.get("COOKIE_WARN_H", "24")))

issues: list[str] = []
eng = create_database_engine()
with Session(eng) as db:
    for s in db.scalars(select(JudgeSubmitter)).all():
        hb = s.last_heartbeat.replace(tzinfo=UTC) if s.last_heartbeat and s.last_heartbeat.tzinfo is None else s.last_heartbeat
        if hb is None or hb < hb_cutoff:
            issues.append(f"submitter_stale: {s.kind}/{s.label}")
        if s.cookie_expires_at is not None:
            exp = s.cookie_expires_at.replace(tzinfo=UTC) if s.cookie_expires_at.tzinfo is None else s.cookie_expires_at
            if exp < now:
                issues.append(f"cookie_expired: {s.kind}/{s.label}")
            elif exp < cookie_cutoff:
                hrs = round((exp - now).total_seconds() / 3600, 1)
                issues.append(f"cookie_expiring_soon: {s.kind}/{s.label} ({hrs}h left)")
    nodes = list(db.scalars(select(NpuNode)).all())
    if nodes:
        stale_nodes = []
        for n in nodes:
            hb = n.last_heartbeat.replace(tzinfo=UTC) if n.last_heartbeat and n.last_heartbeat.tzinfo is None else n.last_heartbeat
            if hb is None or hb < hb_cutoff:
                stale_nodes.append(n.name)
        if stale_nodes:
            if len(stale_nodes) == len(nodes):
                issues.append(f"npu_all_stale: {len(stale_nodes)}/{len(nodes)} nodes")
            else:
                issues.append(f"npu_partial_stale: {','.join(sorted(stale_nodes))}")
for item in issues:
    print(item)
PY
    )
    if [[ -n "$db_issues" ]]; then
        while IFS= read -r line; do
            [[ -n "$line" ]] && add_alert "$line"
        done <<< "$db_issues"
    fi
fi

NOW_TS=$(date -u +%s)
NOW_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)

if [[ ${#ALERTS[@]} -eq 0 ]]; then
    if [[ -f "$STATE_FILE" ]]; then
        rm -f -- "$STATE_FILE"
    fi
    printf '[OK] %s disk=%s%% health=ok\n' "$NOW_ISO" "$disk_pct"
    exit 0
fi

TITLE="Ascend Apex Hub 告警"
BODY="${NOW_ISO}"
for a in "${ALERTS[@]}"; do
    BODY="${BODY}"$'\n'"- ${a}"
done
printf '[%s]\n%s\n' "$TITLE" "$BODY" >&2

# Optional webhook with dedupe cooldown
if [[ -n "$ALERT_WEBHOOK_URL" ]]; then
    mkdir -p -- "$(dirname -- "$STATE_FILE")"
    SIG=$(printf '%s\n' "${ALERTS[@]}" | sha256sum | awk '{print $1}')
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
