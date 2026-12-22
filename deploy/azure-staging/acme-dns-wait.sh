#!/usr/bin/env bash
# certbot --manual hook for DNS-01 where a person adds the TXT record by hand.
#
#   auth:    writes the record to add (name and public validation value) to
#            $CC_ACME_DIR/txt-pending.txt, then waits until every authoritative
#            name server of the zone returns that exact value (default 3 hours).
#   cleanup: (called with "cleanup") notes that the TXT record can be deleted.
#
# The validation value is public by design (it is published in DNS); no key or
# account data is written. certbot provides CERTBOT_DOMAIN and CERTBOT_VALIDATION.
set -euo pipefail

dir="${CC_ACME_DIR:?CC_ACME_DIR is not set}"
name="_acme-challenge.${CERTBOT_DOMAIN:?}"
pending="$dir/txt-pending.txt"

if [ "${1:-}" = cleanup ]; then
  rm -f "$pending"
  printf '%s %s: validation finished; the TXT record %s can be deleted\n' "$(date -u +%FT%TZ)" "$CERTBOT_DOMAIN" "$name" >> "$dir/txt-status.log"
  exit 0
fi

value="${CERTBOT_VALIDATION:?}"
umask 022
printf 'Type: TXT\nName: %s\nContent: %s\nTTL: Auto (or 60)\n' "$name" "$value" > "$pending"
# certbot shows hook output only afterwards, so show the record on the terminal now.
{ printf '\nAdd this DNS record, then wait here:\n'; cat "$pending"; } > /dev/tty 2>/dev/null || true

# Find the zone's authoritative name servers by walking up the labels.
zone="$CERTBOT_DOMAIN" ns=""
while [ -n "$zone" ]; do
  # Only NS records: for a CNAME name, `dig +short NS` would print the CNAME.
  ns="$(dig +noall +answer NS "$zone" | awk '$4 == "NS" {sub(/\.$/, "", $5); print $5}')"
  [ -n "$ns" ] && break
  case "$zone" in *.*) zone="${zone#*.}" ;; *) zone="" ;; esac
done
[ -n "$ns" ] || { echo "no authoritative name servers found for $CERTBOT_DOMAIN" >&2; exit 1; }

deadline=$(( $(date +%s) + ${CC_ACME_WAIT_SECONDS:-10800} ))
log="$dir/txt-status.log"
printf '%s waiting for %s on: %s\n' "$(date -u +%FT%TZ)" "$name" "$(echo $ns)" >> "$log"
while :; do
  ok=1
  for server in $ns; do
    dig +short TXT "$name" @"$server" | tr -d '"' | grep -qxF "$value" || ok=0
  done
  if [ "$ok" = 1 ]; then
    printf '%s all authoritative servers return the value; continuing validation\n' "$(date -u +%FT%TZ)" >> "$log"
    # Let the record settle on every anycast node before the CA queries it.
    sleep 20
    exit 0
  fi
  [ "$(date +%s)" -lt "$deadline" ] || { printf '%s gave up waiting\n' "$(date -u +%FT%TZ)" >> "$log"; exit 1; }
  sleep 15
done
