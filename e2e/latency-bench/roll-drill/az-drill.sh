#!/bin/bash
# Operator-side entry for the roll drill: runs roll-drill/vm-drill.sh on an Azure VM
# through `az vm run-command invoke` (one command per call, no retries).
#
#   DRILL_CONFIG=<private drill.env> ./az-drill.sh <command> [args]
#
#   precheck          read-only checks (one replica, Envoy, image, source)
#   arm [minutes]     ONLINE CHANGE: arm the VM side (default 20 min, max 60)
#   status            state + recent drill log (read-only)
#   disarm            cancel while still waiting (no change)
#   collect           evidence -> ../results/rolldrill-collect-<time>.txt (one call per 25-line page)
#   recover           ONLINE CHANGE: only if status shows 2 replicas or none
#
# DRILL_CONFIG names a private KEY=VALUE file (see drill.env.example; keep it out
# of git). It is parsed line by line, never sourced. The script is sent inline
# (base64), decoded in memory and run with /bin/bash even when Run Command uses
# /bin/sh; only `arm` writes on the VM (its state dir and a transient systemd unit).
# Output without the DRILL_EXIT marker means "no or truncated answer: state
# unknown" -- run status, never repeat arm.
# CCDRILL_LOCAL=1 runs the same payload with /bin/sh locally (test stack) instead of az.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cmd="${1:-}"; shift || true
case "$cmd" in precheck|arm|status|disarm|collect|recover) ;; *) sed -n '2,24p' "$0"; exit 2 ;; esac

for a in "$@"; do case "$a" in ''|*[!A-Za-z0-9]*) echo "invalid argument" >&2; exit 2;; esac; done

AZ_SUBSCRIPTION=""; AZ_RESOURCE_GROUP=""; AZ_VM=""; VM_ENV=""
if [ -n "${DRILL_CONFIG:-}" ]; then
  [ -r "$DRILL_CONFIG" ] || { echo "DRILL_CONFIG is not readable" >&2; exit 2; }
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    k="${line%%=*}"; v="${line#*=}"
    [ "$k" != "$line" ] || { echo "config: line without '='" >&2; exit 2; }
    case "$v" in *[!A-Za-z0-9_./:@-]*) echo "config: $k has characters outside [A-Za-z0-9_./:@-]" >&2; exit 2 ;; esac
    case "$k" in
      AZ_SUBSCRIPTION) AZ_SUBSCRIPTION="$v" ;;
      AZ_RESOURCE_GROUP) AZ_RESOURCE_GROUP="$v" ;;
      AZ_VM) AZ_VM="$v" ;;
      DRILL_PROJECT|DRILL_COMPOSE_FILE|DRILL_COMPOSE_ENV|DRILL_SRC|DRILL_EXPECT_SHA|DRILL_ADMIN_PORT|DRILL_DIR)
        [ -n "$v" ] && VM_ENV="$VM_ENV '$k=$v'" ;;
      DRILL_SOURCE) echo "config: DRILL_SOURCE is not supported (files are never sourced); list env files in DRILL_COMPOSE_ENV" >&2; exit 2 ;;
      *) echo "config: unknown key $k" >&2; exit 2 ;;
    esac
  done < "$DRILL_CONFIG"
elif [ -z "${CCDRILL_LOCAL:-}" ]; then
  echo "set DRILL_CONFIG to your private drill config (see roll-drill/drill.env.example); no default target" >&2; exit 2
fi

run_vm() {  # run vm-drill.sh with the given arguments; prints its stdout; fails without the end marker
  local out payload b64
  b64="$(base64 < "$HERE/vm-drill.sh" | tr -d '\n')"
  payload="$(mktemp -t ccdrill.XXXXXX)"
  # Decoded in memory and run with bash -c: nothing is written on the VM except by `arm`
  # (its state dir and the transient unit). VM_ENV values are restricted to safe characters.
  printf '%s\n' "exec env$VM_ENV /bin/bash -c 's=\"\$(printf %s \"\$1\" | base64 -d)\" && [ -n \"\$s\" ] || { echo DRILL_EXIT=90; exit 90; }; shift; /bin/bash -c \"\$s\" vm-drill.sh \"\$@\" </dev/null 2>&1; echo DRILL_EXIT=\$?' _ '$b64' $*" > "$payload"
  if [ -n "${CCDRILL_LOCAL:-}" ]; then
    out="$(/bin/sh "$payload" 2>&1)" || true   # same payload, run by /bin/sh like Run Command may do
  else
    [ -n "$AZ_SUBSCRIPTION" ] && [ -n "$AZ_RESOURCE_GROUP" ] && [ -n "$AZ_VM" ] \
      || { rm -f "$payload"; echo "config needs AZ_SUBSCRIPTION, AZ_RESOURCE_GROUP and AZ_VM" >&2; return 3; }
    out="$(az vm run-command invoke --subscription "$AZ_SUBSCRIPTION" -g "$AZ_RESOURCE_GROUP" -n "$AZ_VM" --command-id RunShellScript \
             --scripts @"$payload" --query "value[0].message" -o tsv 2>&1)" || true
    out="$(printf '%s\n' "$out" | sed -e '/^Enable succeeded/d' -e '/^\[stdout\]$/d' -e '/^\[stderr\]$/d')"
  fi
  rm -f "$payload"
  printf '%s\n' "$out" | grep -v '^DRILL_EXIT=' | grep -v '^$' || true
  if ! printf '%s\n' "$out" | grep -q '^DRILL_EXIT='; then
    echo "!! NO COMPLETE ANSWER from the VM (timeout, Azure error or truncated output): the state is UNKNOWN."
    echo "!! Do not repeat '$cmd'. Run './az-drill.sh status' first."
    return 4
  fi
  return "$(printf '%s\n' "$out" | sed -n 's/^DRILL_EXIT=//p' | tail -1)"
}

if [ "$cmd" = collect ]; then
  dir="$HERE/../$( [ -n "${CCDRILL_LOCAL:-}" ] && echo results-test || echo results )"
  mkdir -p "$dir" && chmod 700 "$dir"
  dst="$dir/rolldrill-collect-$(date +%Y%m%d-%H%M%S).txt"
  ( umask 077; : > "$dst" )
  rc=0
  for part in drill events envoy bill; do
    page=1
    while :; do
      if ! run_vm collect "$part" "$page" >> "$dst"; then rc=1; break; fi
      pages="$(sed -n "s/^END part=$part page=$page pages=\([0-9]*\)$/\1/p" "$dst" | tail -1)"
      [ -n "$pages" ] || { echo "!! $part page $page incomplete" >&2; rc=1; break; }
      [ "$page" -ge "$pages" ] && break
      page=$((page + 1))
    done
  done
  echo "saved: $dst"
  exit $rc
fi
run_vm "$cmd" "$@"
