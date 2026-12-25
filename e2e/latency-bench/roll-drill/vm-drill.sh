#!/bin/bash
# One-off rolling-replacement drill for a New API + Envoy compose deployment (VM side, run as root).
#
# It performs the replica steps of a rolling replacement -- start one more New API
# replica of the SAME image, wait until Docker and Envoy report it healthy,
# wait 5 s, then `docker stop -t 130` (SIGTERM, 120 s app drain) the old
# replica and remove it -- but WITHOUT rebuilding, and only once the client's
# streams are in flight on the old replica. Nothing else is touched: no git
# ref, no Envoy/compose/database/network change, no other container.
#
#   vm-drill.sh precheck [sha]        read-only: single healthy replica, Envoy, image, source
#   vm-drill.sh arm [minutes] [sha]   precheck, then wait in the background (transient
#                                     systemd unit) for >= 5 active Envoy->New API requests
#                                     held for 1.5 s; then roll. No trigger before the
#                                     deadline (default 20 min) = no change at all.
#   vm-drill.sh status                state, recent drill log, replicas, Envoy membership
#   vm-drill.sh disarm                cancel while still waiting (refused once rolling)
#   vm-drill.sh collect <part>        evidence: drill | events | envoy | bill  (each < 4 KB)
#   vm-drill.sh recover               after the drill only: back to exactly one healthy replica
#
# Safety: the old replica is stopped only after the new one is healthy in
# Docker AND in Envoy and the old one still carries an in-flight request;
# otherwise the new replica is drained and removed and the old one keeps
# serving. Prints no secrets, environment, request bodies or raw DB errors.
set -u
export LC_ALL=C

# Settings come only from DRILL_* variables (az-drill.sh passes them from its private
# config file); nothing deployment-specific is built in.
#   DRILL_PROJECT         compose project name                      (required)
#   DRILL_COMPOSE_FILE    compose file of the deployment             (required)
#   DRILL_COMPOSE_ENV     optional env files for docker compose (':'-separated, each passed as --env-file
#                         in order; parsed by compose, never sourced or executed by this script)
#   DRILL_SRC             git checkout the deployment was built from (required outside tests)
#   DRILL_EXPECT_SHA      full commit that checkout must be at, clean (required outside tests)
#   DRILL_ADMIN_PORT      Envoy admin port on 127.0.0.1               (default 9901)
#   DRILL_DIR             state directory                            (default /var/tmp/newapi-roll-drill)
ADMIN_PORT="${DRILL_ADMIN_PORT:-9901}"
SRC="${DRILL_SRC:-}"
D="${DRILL_DIR:-/var/tmp/newapi-roll-drill}"
UNIT=newapi-roll-drill
EXPECT_SHA_DEFAULT="${DRILL_EXPECT_SHA:-}"
MIN_ACTIVE="${DRILL_MIN_ACTIVE:-5}"
HOLD_MS="${DRILL_HOLD_MS:-1500}"
HEALTH_TIMEOUT="${DRILL_HEALTH_TIMEOUT:-240}"
SETTLE_S=5            # Envoy health-checks every 2 s and ignores new hosts until the first pass
STOP_TIMEOUT=130      # docker stop -t 130 (the app drains up to SHUTDOWN_TIMEOUT_SECONDS=120)

compose() {  # prepends --env-file per DRILL_COMPOSE_ENV entry, last entry first, so the order is kept
  local rest="${DRILL_COMPOSE_ENV:-}" f
  while [ -n "$rest" ]; do
    f="${rest##*:}"; [ "$f" = "$rest" ] && rest="" || rest="${rest%:*}"
    [ -n "$f" ] && set -- --env-file "$f" "$@"
  done
  docker compose -p "$DRILL_PROJECT" -f "$DRILL_COMPOSE_FILE" "$@"
}
PROJECT="${DRILL_PROJECT:-}"
config_ok() {  # required settings present; prints CONFIG FAIL otherwise
  local miss=""
  [ -n "${DRILL_PROJECT:-}" ] || miss="$miss DRILL_PROJECT"
  [ -n "${DRILL_COMPOSE_FILE:-}" ] && [ -r "${DRILL_COMPOSE_FILE:-}" ] || miss="$miss DRILL_COMPOSE_FILE"
  [ -z "${DRILL_SOURCE:-}" ] || miss="$miss DRILL_SOURCE(unsupported:use-DRILL_COMPOSE_ENV)"
  local rest="${DRILL_COMPOSE_ENV:-}" f
  while [ -n "$rest" ]; do
    f="${rest%%:*}"; [ "$f" = "$rest" ] && rest="" || rest="${rest#*:}"
    case "$f" in /*) [ -r "$f" ] && [ -f "$f" ] || miss="$miss DRILL_COMPOSE_ENV($f)" ;; *) miss="$miss DRILL_COMPOSE_ENV(absolute-paths)" ;; esac
  done
  if [ -z "${DRILL_TEST:-}" ]; then
    [ -n "$SRC" ] || miss="$miss DRILL_SRC"
    printf '%s' "$EXPECT_SHA_DEFAULT" | grep -qE '^[0-9a-f]{40}$' || miss="$miss DRILL_EXPECT_SHA(40-hex)"
  fi
  [ -z "$miss" ] && return 0
  say "CONFIG FAIL missing or invalid:$miss (nothing changed)"; return 1
}

if date +%s%3N 2>/dev/null | grep -qE '^[0-9]{13}$'; then
  utc_ms() { date -u +%Y-%m-%dT%H:%M:%S.%3NZ; }
  epoch_ms() { date +%s%3N; }
else
  utc_ms() { python3 -c 'import datetime as d;print(d.datetime.now(d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]+"Z")'; }
  epoch_ms() { python3 -c 'import time;print(time.time_ns()//1000000)'; }
fi

ev() { printf '%s %s\n' "$(utc_ms)" "$*" >> "$D/drill.log"; }
set_state() { echo "$1" > "$D/state"; ev "STATE $1"; }
get_state() { cat "$D/state" 2>/dev/null || echo none; }
say() { printf '%s\n' "$*"; }

envoy_stat() {  # exact cluster.newapi.<name> value, empty if unavailable
  curl -fsS --max-time 2 "http://127.0.0.1:$ADMIN_PORT/stats?filter=cluster.newapi." 2>/dev/null \
    | awk -F': ' -v k="cluster.newapi.$1" '$1 == k { print $2; exit }'
}
host_stat() {   # <ip> <rq_active|health_flags|cx_active>; "gone" if Envoy no longer lists the host
  local v
  v="$(curl -fsS --max-time 2 "http://127.0.0.1:$ADMIN_PORT/clusters" 2>/dev/null \
    | awk -F'::' -v h="newapi" -v a="$1:3000" -v s="$2" '$1 == h && $2 == a && $3 == s { print $4; exit }')"
  printf '%s' "${v:-gone}"
}
replicas() { compose ps -q new-api 2>/dev/null; }
full_id() { docker inspect -f '{{.Id}}' "$1" 2>/dev/null; }
ip_of() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$1" 2>/dev/null | awk '{print $1}'; }
health_of() { docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$1" 2>/dev/null || echo gone; }
short() { printf '%s' "$1" | cut -c1-12; }

is_running() {
  if [ -n "${DRILL_TEST:-}" ]; then
    [ -s "$D/pid" ] && kill -0 "$(cat "$D/pid")" 2>/dev/null
  else
    systemctl is-active --quiet "$UNIT" 2>/dev/null
  fi
}

precheck() {  # prints PRECHECK lines; returns non-zero on any failure
  local sha="${1:-$EXPECT_SHA_DEFAULT}" ok=0 ids n id img ref refimg head dirty mem
  ids="$(replicas)"; n="$(printf '%s\n' "$ids" | grep -c . || true)"
  if [ "$n" != 1 ]; then say "PRECHECK FAIL replicas=$n (need exactly 1)"; return 1; fi
  id="$(full_id "$ids")"
  say "PRECHECK replica=$(short "$id") ip=$(ip_of "$id") health=$(health_of "$id") started=$(docker inspect -f '{{.State.StartedAt}}' "$id")"
  [ "$(health_of "$id")" = healthy ] || { say "PRECHECK FAIL replica not healthy"; ok=1; }
  img="$(docker inspect -f '{{.Image}}' "$id")"; ref="$(docker inspect -f '{{.Config.Image}}' "$id")"
  refimg="$(docker image inspect -f '{{.Id}}' "$ref" 2>/dev/null)"
  if [ "$img" = "$refimg" ]; then say "PRECHECK image $ref = running image $(printf '%s' "$img" | cut -c8-19) (scale-up reuses it, no build)"
  else say "PRECHECK FAIL tag $ref no longer points at the running image (a new replica would differ)"; ok=1; fi
  if [ -z "${DRILL_TEST:-}" ]; then
    head="$(git -C "$SRC" rev-parse HEAD 2>/dev/null)"; dirty="$(git -C "$SRC" status --porcelain 2>/dev/null | grep -c . || true)"
    if [ "$head" = "$sha" ] && [ "$dirty" = 0 ]; then say "PRECHECK source $(short "$head") clean"
    else say "PRECHECK FAIL source $(short "$head") dirty=$dirty (expected $(short "$sha"), clean)"; ok=1; fi
  fi
  local tot hl act
  tot="$(envoy_stat membership_total)"; hl="$(envoy_stat membership_healthy)"; act="$(envoy_stat upstream_rq_active)"
  say "PRECHECK envoy newapi healthy=${hl:-?}/${tot:-?} rq_active=${act:-?} admin=127.0.0.1:$ADMIN_PORT"
  [ "$tot" = 1 ] && [ "$hl" = 1 ] || { say "PRECHECK FAIL Envoy must list exactly one healthy New API host"; ok=1; }
  [ "${act:-x}" = 0 ] || { say "PRECHECK FAIL Envoy has in-flight New API requests (${act:-unknown}); retry when idle"; ok=1; }
  mem="$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 9999)"
  say "PRECHECK mem_available_mb=$mem"
  [ "$mem" -ge 1000 ] || { say "PRECHECK FAIL less than 1000 MB available for a second replica"; ok=1; }
  if is_running; then say "PRECHECK FAIL a drill is already armed or running ($(get_state))"; ok=1; fi
  [ $ok = 0 ] && say "PRECHECK OK"
  return $ok
}

cmd_arm() {
  local minutes="${1:-20}" sha="${2:-$EXPECT_SHA_DEFAULT}" id now
  case "$minutes" in ''|*[!0-9]*) say "ARM FAIL minutes must be a number"; return 2;; esac
  [ "$minutes" -ge 1 ] && [ "$minutes" -le 60 ] || { say "ARM FAIL minutes must be 1..60"; return 2; }
  precheck "$sha" || { say "ARM REFUSED (nothing changed)"; return 3; }
  if [ -d "$D" ]; then mv "$D" "$D.$(date +%Y%m%dT%H%M%S)" || { say "ARM FAIL cannot archive the previous drill dir"; return 3; }; fi
  mkdir -p "$D" && chmod 700 "$D"
  id="$(full_id "$(replicas)")"; now="$(epoch_ms)"
  {
    echo "OLD_ID=$id"; echo "OLD_IP=$(ip_of "$id")"; echo "ARM_MS=$now"
    if [ -n "${DRILL_TEST:-}" ] && [ -n "${DRILL_TEST_DEADLINE_S:-}" ]; then echo "DEADLINE_MS=$((now + DRILL_TEST_DEADLINE_S * 1000))"
    else echo "DEADLINE_MS=$((now + minutes * 60000))"; fi; echo "MIN_ACTIVE=$MIN_ACTIVE"; echo "HOLD_MS=$HOLD_MS"
  } > "$D/params"
  # Copy of this script for the background unit: the file when run from disk, else the bash -c text.
  if [ -f "$0" ]; then cp "$0" "$D/drill.sh"
  else printf '%s\n' "${BASH_EXECUTION_STRING:-}" > "$D/drill.sh"; fi
  grep -q '^cmd_run()' "$D/drill.sh" 2>/dev/null || { say "ARM FAIL cannot stage the background script (nothing changed)"; return 3; }
  chmod 700 "$D/drill.sh"
  set_state armed
  ev "ARMED old=$(short "$id") ip=$(ip_of "$id") minutes=$minutes min_active=$MIN_ACTIVE hold_ms=$HOLD_MS"
  if [ -n "${DRILL_TEST:-}" ]; then
    nohup /bin/bash "$D/drill.sh" _run >> "$D/runner.out" 2>&1 &
    echo $! > "$D/pid"
  else
    local setenv=() line
    while IFS= read -r line; do setenv+=("--setenv=$line"); done < <(env | grep '^DRILL_')
    systemd-run --quiet --collect --unit "$UNIT" "${setenv[@]}" /bin/bash "$D/drill.sh" _run >/dev/null 2>&1 \
      || { set_state arm_failed; say "ARM FAIL could not start the background unit (nothing changed)"; return 3; }
  fi
  sleep 1
  if is_running; then
    say "ARMED until $(date -u -d "@$(( (now + minutes * 60000) / 1000 ))" +%H:%M:%SZ 2>/dev/null || echo "+${minutes}m") UTC;" \
        "old replica $(short "$id"); waits for >= $MIN_ACTIVE in-flight requests held $HOLD_MS ms"
  else
    say "ARM FAIL background unit is not running (state $(get_state)); nothing changed"; return 3
  fi
}

drop_new() {  # drain + remove the new replica; the old one keeps serving
  local new="$1" why="$2"
  ev "ABORT $why: draining new replica $(short "$new"), old replica untouched"
  docker stop -t "$STOP_TIMEOUT" "$new" >/dev/null 2>&1; docker rm "$new" >/dev/null 2>&1
  ev "ABORT_DONE replicas=$(replicas | grep -c .) old_health=$(health_of "$OLD_ID")"
}

start_event_recorder() {
  docker events --filter type=container --filter "label=com.docker.compose.project=$PROJECT" \
    --filter label=com.docker.compose.service=new-api \
    --format '{{.TimeNano}}|{{.Action}}|{{.Actor.ID}}|{{index .Actor.Attributes "signal"}}|{{index .Actor.Attributes "exitCode"}}' \
    > "$D/events.raw" 2>/dev/null &
  echo $! > "$D/events.pid"
}
stop_event_recorder() {
  sleep 1
  [ -s "$D/events.pid" ] && kill "$(cat "$D/events.pid")" 2>/dev/null
  rm -f "$D/events.pid"
}
on_exit() {
  stop_event_recorder
  case "$(get_state)" in
    done*|disarmed|expired_no_change|aborted*|window_missed*) ;;
    *) set_state "error_unexpected_exit_from_$(get_state)" ;;
  esac
}

cmd_run() {
  . "$D/params"
  trap on_exit EXIT
  start_event_recorder
  set_state waiting
  local since="" a now new id ip h last="" t start_s o newrq
  while :; do
    [ -e "$D/disarm" ] && { set_state disarmed; return 0; }
    now="$(epoch_ms)"
    [ "$now" -ge "$DEADLINE_MS" ] && { set_state expired_no_change; return 0; }
    a="$(envoy_stat upstream_rq_active)"
    if [ -n "$a" ] && [ "$a" -ge "$MIN_ACTIVE" ]; then
      [ -z "$since" ] && { since="$now"; ev "ACTIVE_SEEN active=$a old_rq=$(host_stat "$OLD_IP" rq_active)"; }
      [ $((now - since)) -ge "$HOLD_MS" ] && break
    else
      [ -n "$since" ] && ev "ACTIVE_DROPPED active=${a:-?}"
      since=""
    fi
    sleep 0.2
  done
  ev "TRIGGER active=$a old_rq=$(host_stat "$OLD_IP" rq_active)"
  set_state rolling
  if [ "$(replicas | grep -c .)" != 1 ] || [ "$(full_id "$(replicas)")" != "$OLD_ID" ]; then
    set_state aborted_replicas_changed_before_scale; return 0
  fi
  ev "SCALE_UP start (compose up --no-deps --no-recreate --no-build --scale new-api=2)"
  if ! compose up -d --no-deps --no-recreate --no-build --scale new-api=2 new-api >> "$D/compose.out" 2>&1; then
    ev "SCALE_UP failed rc!=0"
  fi
  new=""
  for id in $(replicas); do id="$(full_id "$id")"; [ "$id" != "$OLD_ID" ] && new="$id"; done
  if [ -z "$new" ]; then set_state aborted_no_new_replica; return 0; fi
  ip="$(ip_of "$new")"; echo "NEW_ID=$new" >> "$D/params"; echo "NEW_IP=$ip" >> "$D/params"
  ev "NEW_REPLICA id=$(short "$new") ip=$ip"
  start_s="$(date +%s)"
  while :; do
    h="$(health_of "$new")"
    [ "$h" != "$last" ] && { ev "NEW_DOCKER_HEALTH $h"; last="$h"; }
    [ "$h" = healthy ] && break
    if [ "$h" = gone ] || [ "$h" = unhealthy ] || [ $(( $(date +%s) - start_s )) -ge "$HEALTH_TIMEOUT" ]; then
      drop_new "$new" "new replica not healthy ($h)"; set_state aborted_new_unhealthy; return 0
    fi
    sleep 1
  done
  # Same settle wait as a normal roll, while recording when Envoy itself marks the new host healthy.
  t=0; last=""
  while [ $t -lt $((SETTLE_S * 4)) ] || [ "$last" != healthy ]; do
    h="$(host_stat "$ip" health_flags)"
    [ "$h" != "$last" ] && { ev "ENVOY_NEW_HOST $h"; last="$h"; }
    t=$((t + 1)); [ $t -ge $(( (SETTLE_S + 20) * 4 )) ] && break
    sleep 0.25
  done
  if [ "$last" != healthy ]; then drop_new "$new" "Envoy never marked the new host healthy"; set_state aborted_envoy_new_not_healthy; return 0; fi
  o="$(host_stat "$OLD_IP" rq_active)"; newrq="$(host_stat "$ip" rq_active)"
  ev "PRE_TERM old_rq=$o new_rq=$newrq envoy_healthy=$(envoy_stat membership_healthy)/$(envoy_stat membership_total)"
  case "$o" in ''|gone|*[!0-9]*) o=0;; esac
  if [ "$o" -lt 1 ]; then
    ev "WINDOW_MISSED no in-flight request on the old replica any more"
    drop_new "$new" "window missed"; set_state window_missed_old_kept; return 0
  fi
  ev "TERM_SEND docker stop -t $STOP_TIMEOUT old=$(short "$OLD_ID")"
  ( docker stop -t "$STOP_TIMEOUT" "$OLD_ID" >/dev/null 2>&1; echo $? > "$D/stop.rc" ) &
  local spid=$! line prev="" n=0
  while kill -0 "$spid" 2>/dev/null; do
    line="old_rq=$(host_stat "$OLD_IP" rq_active) old_hc=$(host_stat "$OLD_IP" health_flags) new_rq=$(host_stat "$ip" rq_active) healthy=$(envoy_stat membership_healthy)/$(envoy_stat membership_total) old_docker=$(docker inspect -f '{{.State.Status}}' "$OLD_ID" 2>/dev/null)"
    n=$((n + 1))
    if [ "$line" != "$prev" ] || [ $((n % 20)) = 0 ]; then ev "DRAIN $line"; prev="$line"; fi
    sleep 0.5
  done
  wait "$spid" 2>/dev/null
  ev "OLD_STOPPED stop_rc=$(cat "$D/stop.rc" 2>/dev/null) exit_code=$(docker inspect -f '{{.State.ExitCode}}' "$OLD_ID" 2>/dev/null) finished=$(docker inspect -f '{{.State.FinishedAt}}' "$OLD_ID" 2>/dev/null | cut -c1-23)"
  docker logs -t "$OLD_ID" 2>&1 | grep -E 'received signal|server forced|server exited|Timed out waiting' | tail -4 | cut -c1-150 \
    | while IFS= read -r l; do ev "OLD_APP_LOG $l"; done
  docker rm "$OLD_ID" >/dev/null 2>&1 && ev "OLD_REMOVED"
  local cnt nh
  sleep 3
  cnt="$(replicas | grep -c .)"; nh="$(health_of "$new")"
  ev "FINAL replicas=$cnt new=$(short "$new") new_health=$nh envoy_healthy=$(envoy_stat membership_healthy)/$(envoy_stat membership_total)"
  if [ "$cnt" = 1 ] && [ "$nh" = healthy ]; then set_state done; else set_state done_needs_check; fi
}

cmd_status() {
  say "STATE $(get_state) running=$(is_running && echo yes || echo no)"
  [ -f "$D/drill.log" ] && tail -n "${1:-15}" "$D/drill.log"
  local id
  for id in $(replicas); do say "REPLICA $(short "$id") ip=$(ip_of "$id") health=$(health_of "$id") started=$(docker inspect -f '{{.State.StartedAt}}' "$id" | cut -c1-19)"; done
  say "ENVOY newapi healthy=$(envoy_stat membership_healthy)/$(envoy_stat membership_total) rq_active=$(envoy_stat upstream_rq_active)"
}

cmd_disarm() {
  local s; s="$(get_state)"
  case "$s" in
    armed|waiting)
      touch "$D/disarm"
      for _ in 1 2 3 4 5 6 7 8 9 10; do is_running || break; sleep 0.5; done
      say "DISARM state=$(get_state) (nothing changed)";;
    rolling) say "DISARM REFUSED: the roll has started and finishes by itself (aborts keep one replica); use status";;
    *) say "DISARM nothing to do (state $s)";;
  esac
}

collect_content() {  # full text of one evidence part (paged by cmd_collect)
  local part="$1" arm_s="$2"
  case "$part" in
    drill)
      say "PARAMS old=$(short "$OLD_ID") old_ip=$OLD_IP new=$(short "${NEW_ID:-}") new_ip=${NEW_IP:-} arm_ms=$ARM_MS state=$(get_state)"
      cat "$D/drill.log";;
    events)
      # Recorded live by the drill (Docker keeps only a short in-memory event buffer).
      if [ -s "$D/events.raw" ]; then
        awk -F'|' '$2 !~ /^exec_/ { a = $2; gsub(/[ :]+/, "_", a); printf "EVENT ns=%s action=%s id=%s sig=%s exit=%s\n", $1, a, substr($3, 1, 12), $4, $5 }' "$D/events.raw"
      else say "EVENT none recorded"; fi;;
    envoy)
      docker logs --since "$arm_s" "$(compose ps -q envoy)" 2>&1 | grep 'bid=drill-' | awk '
        function flush() { if (sn) printf "STATUS %s..%s n=%d up=%s code=%s t0=%s..%s\n", sfirst, slast, sn, sup, scode, st0a, st0b; sn = 0 }
        {
          code=$5; flags=$6; bytes=$7; dur=$8; up=""; t0=""; rid=""; bid=""
          for (i = 9; i <= NF; i++) {
            split($i, kv, "=")
            if (kv[1] == "up") up = kv[2]; else if (kv[1] == "t0") t0 = kv[2]; else if (kv[1] == "rid") rid = kv[2]; else if (kv[1] == "bid") bid = kv[2]
          }
          if (bid ~ /-S[0-9]+$/) {
            sb = bid; sub(/^drill-[0-9]+-/, "", sb)
            if (code != "200") { flush(); printf "STATUS_ERR %s code=%s flags=%s up=%s t0=%s dur=%s\n", sb, code, flags, up, t0, dur; next }
            if (up != sup || !sn) { flush(); sfirst = sb; sup = up; scode = code; st0a = t0 }
            sn++; slast = sb; st0b = t0
          } else { flush(); printf "REQ bid=%s code=%s flags=%s bytes=%s dur=%s up=%s t0=%s rid=%s\n", bid, code, flags, bytes, dur, up, t0, rid }
        }
        END { flush() }';;
    bill)
      if [ -n "${DRILL_TEST:-}" ]; then say "BILL unavailable (test stack has no database)"
      elif out="$(compose exec -T postgres psql -U newapi -d newapi -At -F ' ' -c \
          "SELECT request_id, type, quota, prompt_tokens, completion_tokens, created_at FROM logs WHERE created_at >= $arm_s AND model_name = 'mock-chat' ORDER BY id" </dev/null 2>/dev/null)"; then
        printf '%s\n' "$out" | grep . | awk '{ printf "BILL rid=%s type=%s quota=%s prompt=%s completion=%s created=%s\n", $1, $2, $3, $4, $5, $6 }'
        printf '%s\n' "$out" | grep -q . || say "BILL no mock-chat log rows since arm"
      else say "BILL query failed (error text withheld)"; fi;;
  esac
}

cmd_collect() {  # collect <part> [page]: 25 lines per page so each answer stays under Run Command's 4 KB
  local part="${1:-}" page="${2:-1}" arm_s total pages
  case "$part" in drill|events|envoy|bill) ;; *) say "usage: collect drill|events|envoy|bill [page]"; return 2;; esac
  case "$page" in ''|*[!0-9]*|0) say "page must be >= 1"; return 2;; esac
  [ -f "$D/params" ] || { say "COLLECT no drill found"; say "END part=$part page=1 pages=1"; return 1; }
  . "$D/params"; arm_s=$((ARM_MS / 1000 - 5))
  [ "$page" = 1 ] || [ -s "$D/collect.$part" ] || { say "COLLECT page 1 first"; return 2; }
  [ "$page" = 1 ] && collect_content "$part" "$arm_s" | cut -c1-140 > "$D/collect.$part"
  total="$(grep -c '' "$D/collect.$part")"; pages=$(( (total + 24) / 25 )); [ "$pages" -ge 1 ] || pages=1
  sed -n "$(( (page - 1) * 25 + 1 )),$(( page * 25 ))p" "$D/collect.$part"
  say "END part=$part page=$page pages=$pages"
}

cmd_recover() {
  if is_running; then say "RECOVER REFUSED: the drill unit is still running (state $(get_state)); wait or disarm"; return 3; fi
  local ids n keep="" id best=""
  ids="$(replicas)"; n="$(printf '%s\n' "$ids" | grep -c . || true)"
  say "RECOVER replicas=$n"
  if [ "$n" = 0 ]; then
    compose up -d --no-deps --no-build --scale new-api=1 new-api >/dev/null 2>&1
    id="$(replicas | head -1)"
    for _ in $(seq 1 120); do [ "$(health_of "$id")" = healthy ] && break; sleep 2; done
    say "RECOVER started $(short "$id") health=$(health_of "$id")"
  elif [ "$n" = 1 ]; then
    say "RECOVER single replica $(short "$ids") health=$(health_of "$ids") (no action)"
    [ "$(health_of "$ids")" = healthy ] || say "RECOVER NEEDS ATTENTION: the only replica is not healthy; check the new-api logs before any further roll"
  else
    # Keep the healthy replica that started first; drain the others like a normal roll does.
    for id in $(for i in $ids; do printf '%s %s\n' "$(docker inspect -f '{{.State.StartedAt}}' "$i")" "$i"; done | sort | awk '{print $2}'); do
      if [ -z "$keep" ] && [ "$(health_of "$id")" = healthy ]; then keep="$id"; fi
    done
    [ -n "$keep" ] || { say "RECOVER NEEDS ATTENTION: no healthy replica; nothing stopped"; return 3; }
    for id in $ids; do
      [ "$id" = "$keep" ] && continue
      say "RECOVER draining $(short "$id") (up to $STOP_TIMEOUT s)"
      docker stop -t "$STOP_TIMEOUT" "$id" >/dev/null 2>&1; docker rm "$id" >/dev/null 2>&1
    done
    say "RECOVER kept $(short "$keep") health=$(health_of "$keep")"
  fi
  sleep 3
  say "RECOVER envoy newapi healthy=$(envoy_stat membership_healthy)/$(envoy_stat membership_total)"
}

case "${1:-}" in precheck|arm|_run|status|disarm|collect|recover) config_ok || exit 2 ;; esac
case "${1:-}" in
  precheck) shift; precheck "$@" ;;
  arm) shift; mkdir -p "$(dirname "$D")"; cmd_arm "$@" ;;
  _run) cmd_run ;;
  status) shift; cmd_status "$@" ;;
  disarm) cmd_disarm ;;
  collect) shift; cmd_collect "$@" ;;
  recover) cmd_recover ;;
  *) echo "usage: vm-drill.sh precheck|arm|status|disarm|collect|recover" ; exit 2 ;;
esac
