#!/usr/bin/env bash
# Operator script for the cosmocai Azure staging environment (run on your own
# machine, needs Azure CLI and `az login`). Every Azure command names the
# subscription and the dedicated resource group explicitly.
#
#   ./stage.sh init --subscription <name-or-id> [--location eastus2] [--allow-my-ip | --allow <ipv4>/32] [--ref <commit>]
#   ./stage.sh preflight          read-only: login, quota, SKU, template build, what-if (no changes)
#   ./stage.sh deploy --yes       create/update the resource group and resources, wait for first boot
#   ./stage.sh status             VM power state and app status
#   ./stage.sh cert               save the private CA certificate locally and show fingerprints
#   ./stage.sh unlock-setup [min] allow first-time setup for <min> minutes (default 15)
#   ./stage.sh lock-setup
#   ./stage.sh release <commit>   build and roll New API from a pushed commit; in-flight streams drain
#   ./stage.sh backup             pg_dump on the VM data disk
#   ./stage.sh snapshot           incremental snapshot of the data disk (in the same resource group)
#   ./stage.sh logs [service]
#   ./stage.sh start | stop       start, or stop and deallocate (stops VM billing)
#   ./stage.sh allow-my-ip        replace the allowed source with your current IPv4/32 (redeploys the NSG rule)
#   ./stage.sh destroy --confirm <resource-group>   delete the whole environment
#
# Publicly trusted certificate for your own domain (Let's Encrypt, manual DNS-01;
# the private key is created on the VM and never leaves it):
#   ./stage.sh public-csr <host>      new key on the VM, CSR saved to .local/acme/
#   ./stage.sh public-issue <host>    run certbot in your terminal; it waits for the TXT record
#   ./stage.sh public-install <host>  check the issued chain locally, install it (no Envoy restart
#                                     except the first time a host is added)
#   ./stage.sh public-switch <host>   point ServerAddress and home page examples at https://<host>
#   ./stage.sh public-rollback        back to the Azure name and the private certificate
#
# Settings live in .local/stage.env next to this script (git-ignored, mode 600).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
LOCAL="$HERE/.local"
CONF="$LOCAL/stage.env"
VM=cosmocai-stg-vm
DISK=cosmocai-stg-data

say() { printf '%s\n' "$*"; }
die() { printf 'stage.sh: %s\n' "$*" >&2; exit 1; }

load_conf() {
  [ -r "$CONF" ] || die "run ./stage.sh init first"
  # shellcheck disable=SC1090
  . "$CONF"
  : "${SUBSCRIPTION:?}" "${LOCATION:?}" "${RG:?}" "${ALLOWED_CIDRS:?}" "${APP_REF:?}"
}

need_az() {
  command -v az >/dev/null 2>&1 || die "Azure CLI not found (brew install azure-cli)"
  az account show --only-show-errors >/dev/null 2>&1 || die "not logged in: run 'az login' in your terminal"
}

az_() { az "$@" --subscription "$SUBSCRIPTION" --only-show-errors; }

my_ipv4() {
  local ip
  ip="$(curl -4 -fsS --max-time 10 https://api.ipify.org)" || die "could not look up your public IPv4"
  printf '%s' "$ip" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$' || die "unexpected answer from the IP lookup service"
  printf '%s/32' "$ip"
}

check_cidrs() {
  local cidr prefix
  for cidr in $(printf '%s' "$1" | tr ',' ' '); do
    printf '%s' "$cidr" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$' || die "not an IPv4 CIDR: $cidr"
    prefix="${cidr#*/}"
    [ "$prefix" -ge 24 ] || [ "${CC_ALLOW_WIDE:-}" = 1 ] || die "$cidr is wider than /24; set CC_ALLOW_WIDE=1 if you really mean it"
  done
}

rg_state() {
  # Prints "absent", "ours" or "foreign" for the configured resource group.
  if [ "$(az_ group exists -n "$RG")" != true ]; then echo absent; return; fi
  if [ "$(az_ group show -n "$RG" --query "tags.\"cosmocai-stage\"" -o tsv)" = true ]; then echo ours; else echo foreign; fi
}

guard_ours() {
  case "$(rg_state)" in
    ours) ;;
    absent) die "resource group $RG does not exist" ;;
    *) die "resource group $RG exists but is not tagged cosmocai-stage=true; refusing to touch it" ;;
  esac
}

vmrun() {
  az_ vm run-command invoke -g "$RG" -n "$VM" --command-id RunShellScript --scripts "$1" \
    --query 'value[0].message' -o tsv
}

deploy_params() {
  local cidrs_json
  cidrs_json="[\"$(printf '%s' "$ALLOWED_CIDRS" | sed 's/,/","/g')\"]"
  printf '%s\n' \
    "location=$LOCATION" "resourceGroupName=$RG" "allowedSourceCidrs=$cidrs_json" \
    "sshPublicKey=$(cat "$LOCAL/id_ed25519.pub")" "appRepo=$APP_REPO" "appRef=$APP_REF" \
    "vmSize=$VM_SIZE"
}

run_deployment() {
  local mode="$1" params=() line
  while IFS= read -r line; do params+=("$line"); done < <(deploy_params)
  az_ deployment sub "$mode" --name "cosmocai-staging-$(date -u +%Y%m%d%H%M%S)" --location "$LOCATION" \
    --template-file "$HERE/main.bicep" --parameters "${params[@]}" "${@:2}"
}

check_ref_published() {
  local repo_root
  repo_root="$(git -C "$HERE" rev-parse --show-toplevel)"
  git -C "$repo_root" fetch -q origin || die "git fetch origin failed"
  git -C "$repo_root" cat-file -e "$APP_REF:deploy/azure-staging/app/bootstrap.sh" 2>/dev/null \
    || die "commit $APP_REF does not contain deploy/azure-staging; commit and push it first"
  git -C "$repo_root" branch -r --contains "$APP_REF" | grep -q 'origin/' \
    || die "commit $APP_REF is not on any branch of origin; the VM clones it from $APP_REPO"
}

cmd_init() {
  local sub="" loc=eastus2 allow="" ref=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --subscription) sub="$2"; shift 2 ;;
      --location) loc="$2"; shift 2 ;;
      --allow) allow="$2"; shift 2 ;;
      --allow-my-ip) allow="$(my_ipv4)"; shift ;;
      --ref) ref="$2"; shift 2 ;;
      *) die "unknown option $1" ;;
    esac
  done
  [ -n "$sub" ] || die "--subscription <name-or-id> is required (kept only in .local/stage.env)"
  [ -n "$allow" ] || die "--allow-my-ip or --allow <ipv4>/32 is required"
  check_cidrs "$allow"
  [ -n "$ref" ] || ref="$(git -C "$HERE" rev-parse HEAD)"
  mkdir -p "$LOCAL"
  chmod 700 "$LOCAL"
  umask 077
  cat > "$CONF" <<EOF
SUBSCRIPTION='$sub'
LOCATION='$loc'
RG='rg-cosmocai-staging'
ALLOWED_CIDRS='$allow'
APP_REPO='https://github.com/kaibocai/new-api.git'
APP_REF='$ref'
VM_SIZE='Standard_B2ms'
EOF
  [ -s "$LOCAL/id_ed25519" ] || ssh-keygen -q -t ed25519 -N '' -C cosmocai-staging -f "$LOCAL/id_ed25519"
  say "wrote $CONF (region $loc, HTTPS allowed from $allow, source $ref)"
}

cmd_preflight() {
  load_conf
  need_az
  local state
  say "subscription: $(az_ account show --query '{name:name, state:state}' -o tsv | tr '\t' ' ')"
  local ns reg blocked=0 restrictions
  for ns in Microsoft.Compute Microsoft.Network; do
    reg="$(az_ provider show -n "$ns" --query registrationState -o tsv)"
    say "provider $ns: $reg"
    if [ "$reg" != Registered ]; then
      say "  -> not registered. The deployment would register it automatically."
      say "     Confirm first, or register it yourself: az provider register -n $ns"
    fi
  done
  restrictions="$(az_ vm list-skus -l "$LOCATION" --size "$VM_SIZE" --resource-type virtualMachines \
    --query "[0].restrictions[].join(' ', [type, reasonCode, join(',', restrictionInfo.zones || \`[]\`)])" -o tsv)"
  if [ -z "$restrictions" ]; then
    say "VM size $VM_SIZE in $LOCATION: available"
  else
    printf '%s\n' "$restrictions" | while read -r type reason zones; do
      say "VM size $VM_SIZE in $LOCATION: $type restriction $reason${zones:+ (zones $zones)}"
    done
    if printf '%s\n' "$restrictions" | grep -q '^Location'; then
      blocked=1; say "  -> not deployable in this region for this subscription"
    else
      say "  -> zone-only restriction; this template does not pin a zone, so the VM is still deployable"
    fi
  fi
  az_ vm list-usage -l "$LOCATION" --query "[?name.value=='standardBSFamily' || name.value=='cores'].{quota:name.localizedValue, used:currentValue, limit:limit}" -o table
  az_ network list-usages -l "$LOCATION" --query "[?name.value=='PublicIPAddresses' || name.value=='LoadBalancers' || name.value=='VirtualNetworks'].{quota:name.value, used:currentValue, limit:limit}" -o table
  [ "$blocked" = 0 ] || die "preflight failed: $VM_SIZE is not available in $LOCATION"
  state="$(rg_state)"
  say "resource group $RG: $state"
  [ "$state" != foreign ] || die "a resource group with that name exists and is not ours"
  check_ref_published && say "source $APP_REF is published on origin"
  az bicep build --file "$HERE/main.bicep" --stdout >/dev/null && say "template builds"
  say "what-if (no changes are made):"
  run_deployment what-if
}

cmd_deploy() {
  load_conf
  [ "${1:-}" = --yes ] || die "this creates billable resources in $RG ($LOCATION); re-run with --yes"
  need_az
  check_cidrs "$ALLOWED_CIDRS"
  [ "$(rg_state)" != foreign ] || die "resource group $RG exists and is not ours"
  check_ref_published
  run_deployment create --query 'properties.outputs.{fqdn:fqdn.value, vm:vmName.value}' -o tsv
  say "waiting for first boot (Docker install and image build take about 15 minutes)..."
  vmrun "cloud-init status --wait >/dev/null; tail -n 15 /var/log/cosmocai-bootstrap.log; cosmocai status"
  say "next: ./stage.sh cert, then ./stage.sh unlock-setup and finish setup in your browser"
}

# Azure platform metrics of the VM (read-only, free): CPU incl. B-series credits,
# memory and network, 5-minute averages. `--gate MIN_CREDITS MAX_CPU` exits
# non-zero when the newest credits are below MIN or CPU is above MAX (for the
# benchmark's --gate-cmd).
cmd_azure_metrics() {
  load_conf; need_az; guard_ours
  local id rows
  id="$(az_ vm show -g "$RG" -n "$VM" --query id -o tsv)"
  rows="$(az_ monitor metrics list --resource "$id" --interval PT5M --offset 1h --aggregation Average \
    --metric "Percentage CPU" "CPU Credits Remaining" "CPU Credits Consumed" "Available Memory Bytes" \
             "Network In Total" "Network Out Total" \
    --query "value[].{m:name.value, v:timeseries[0].data[?average!=null] | [-1].average, t:timeseries[0].data[?average!=null] | [-1].timeStamp}" -o tsv)"
  if [ "${1:-}" = --gate ]; then
    local credits cpu
    credits="$(printf '%s\n' "$rows" | awk -F'\t' '$1=="CPU Credits Remaining"{print $2}')"
    cpu="$(printf '%s\n' "$rows" | awk -F'\t' '$1=="Percentage CPU"{print $2}')"
    say "gate: CPU credits remaining ${credits:-n/a} (min ${2:?}), CPU ${cpu:-n/a}% (max ${3:?}%)"
    awk -v c="${credits:-0}" -v p="${cpu:-100}" -v mc="$2" -v mp="$3" 'BEGIN{exit !(c>=mc && p<=mp)}'
    return
  fi
  printf '%s\n' "$rows" | awk -F'\t' '{printf "%-24s %-22s %s\n", $1, $2, $3}'
}

cmd_cert() {
  load_conf; need_az; guard_ours
  local out fqdn
  out="$(vmrun "cosmocai cert")"
  printf '%s\n' "$out" | sed -n '/^-----BEGIN CERTIFICATE-----$/,/^-----END CERTIFICATE-----$/p' > "$LOCAL/cosmocai-staging-ca.pem"
  [ -s "$LOCAL/cosmocai-staging-ca.pem" ] || die "could not read the certificate from the VM"
  fqdn="$(az_ network public-ip show -g "$RG" -n cosmocai-stg-pip --query dnsSettings.fqdn -o tsv)"
  say "saved $LOCAL/cosmocai-staging-ca.pem"
  say "local copy: $(openssl x509 -in "$LOCAL/cosmocai-staging-ca.pem" -noout -fingerprint -sha256)"
  printf '%s\n' "$out" | grep -E '^(CA|server) '
  say "site: https://$fqdn/"
  say "check: curl --cacert $LOCAL/cosmocai-staging-ca.pem https://$fqdn/api/status"
}

cmd_allow_my_ip() {
  load_conf
  local cidr; cidr="$(my_ipv4)"
  sed -i.bak "s#^ALLOWED_CIDRS=.*#ALLOWED_CIDRS='$cidr'#" "$CONF" && rm -f "$CONF.bak"
  say "allowed source is now $cidr; applying with a redeploy"
  ALLOWED_CIDRS="$cidr" cmd_deploy --yes
}

cmd_destroy() {
  load_conf
  [ "${1:-}" = --confirm ] && [ "${2:-}" = "$RG" ] || die "usage: ./stage.sh destroy --confirm $RG"
  need_az; guard_ours
  az_ group delete -n "$RG" --yes
  say "deleted $RG (VM, disks, snapshots, IP, load balancer). Nothing else was touched."
}

ACME="$LOCAL/acme"

valid_host() { printf '%s' "$1" | grep -Eq '^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$' || die "not a host name: $1"; }

azure_fqdn() { az_ network public-ip show -g "$RG" -n cosmocai-stg-pip --query dnsSettings.fqdn -o tsv; }

cmd_public_csr() {
  local host="${1:-}"; valid_host "$host"
  load_conf; need_az; guard_ours
  mkdir -p "$ACME"; chmod 700 "$ACME"
  vmrun "cosmocai public-csr $host" | sed -n '/BEGIN CERTIFICATE REQUEST/,/END CERTIFICATE REQUEST/p' > "$ACME/$host.csr"
  openssl req -in "$ACME/$host.csr" -noout -verify >/dev/null 2>&1 || die "could not read the CSR from the VM"
  say "saved $ACME/$host.csr (the private key stays on the VM)"
  say "next: ./stage.sh public-issue $host"
}

cmd_public_issue() {
  local host="${1:-}" ts; valid_host "$host"
  command -v certbot >/dev/null || die "certbot not found (brew install certbot)"
  [ -s "$ACME/$host.csr" ] || die "run ./stage.sh public-csr $host first"
  [ -t 0 ] || die "run this in your own terminal: certbot may ask you to accept the CA's terms"
  mkdir -p "$ACME/config" "$ACME/work" "$ACME/logs"; chmod 700 "$ACME" "$ACME"/*
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  say "certbot will print the TXT record to add (also in $ACME/txt-pending.txt) and wait until"
  say "every authoritative name server returns it. Terms are only accepted if you agree when asked."
  CC_ACME_DIR="$ACME" certbot certonly --server https://acme-v02.api.letsencrypt.org/directory \
    --manual --preferred-challenges dns \
    --manual-auth-hook "$HERE/acme-dns-wait.sh" --manual-cleanup-hook "$HERE/acme-dns-wait.sh cleanup" \
    --csr "$ACME/$host.csr" --cert-path "$ACME/$host-$ts-cert.pem" \
    --fullchain-path "$ACME/$host-$ts-fullchain.pem" --chain-path "$ACME/$host-$ts-chain.pem" \
    --config-dir "$ACME/config" --work-dir "$ACME/work" --logs-dir "$ACME/logs"
  say "next: ./stage.sh public-install $host (the TXT record can now be deleted)"
}

cmd_public_install() {
  local host="${1:-}" chain; valid_host "$host"
  load_conf; need_az; guard_ours
  chain="$(ls -1t "$ACME/$host"-*-fullchain.pem 2>/dev/null | head -1)"
  [ -s "$chain" ] || die "no issued certificate for $host in $ACME"
  [ "$(openssl x509 -in "$chain" -noout -pubkey)" = "$(openssl req -in "$ACME/$host.csr" -noout -pubkey)" ] \
    || die "$chain does not match the CSR from the VM"
  openssl verify -CAfile /etc/ssl/cert.pem -untrusted "$chain" -purpose sslserver "$chain" >/dev/null \
    || die "$chain is not trusted by the system root store"
  say "installing $(basename "$chain"): $(openssl x509 -in "$chain" -noout -enddate)"
  vmrun "set -e; f=\$(mktemp); echo '$(base64 < "$chain" | tr -d '\n')' | base64 -d > \"\$f\"; cosmocai public-install \"\$f\"; rm -f \"\$f\""
  local ip; ip="$(az_ network public-ip show -g "$RG" -n cosmocai-stg-pip --query ipAddress -o tsv)"
  sleep 3
  curl -fsS -o /dev/null --resolve "$host:443:$ip" "https://$host/api/status" \
    && say "verified: https://$host/ serves a publicly trusted certificate" \
    || die "https://$host/ does not verify yet; roll back with ./stage.sh public-rollback"
  say "next: ./stage.sh public-switch $host"
}

cmd_public_switch() {
  local host="${1:-}" fqdn; valid_host "$host"
  load_conf; need_az; guard_ours
  fqdn="$(azure_fqdn)"
  [ "$(dig +short CNAME "$host")" = "$fqdn." ] || die "$host is not a CNAME of $fqdn yet"
  curl -fsS -o /dev/null "https://$host/api/status" || die "https://$host/ does not verify with the system root store"
  vmrun "cosmocai site-address https://$host"
}

cmd_public_rollback() {
  load_conf; need_az; guard_ours
  vmrun "cosmocai site-address https://$(azure_fqdn); cosmocai public-rollback"
}

case "${1:-}" in
  init) shift; cmd_init "$@" ;;
  preflight) cmd_preflight ;;
  deploy) shift; cmd_deploy "$@" ;;
  status) load_conf; need_az; guard_ours
    say "power: $(az_ vm get-instance-view -g "$RG" -n "$VM" --query "instanceView.statuses[?starts_with(code,'PowerState')].displayStatus" -o tsv)"
    vmrun "cosmocai status" ;;
  cert) cmd_cert ;;
  unlock-setup) load_conf; case "${2:-15}" in *[!0-9]*) die "minutes must be a number";; esac
    need_az; guard_ours; vmrun "cosmocai unlock-setup ${2:-15}" ;;
  lock-setup) load_conf; need_az; guard_ours; vmrun "cosmocai lock-setup" ;;
  release) load_conf; printf '%s' "${2:-}" | grep -Eq '^[0-9a-f]{7,40}$' || die "usage: ./stage.sh release <commit sha>"
    APP_REF="$2"; need_az; guard_ours; check_ref_published
    vmrun "cosmocai release $2" ;;
  backup) load_conf; need_az; guard_ours; vmrun "cosmocai backup" ;;
  snapshot) load_conf; need_az; guard_ours
    az_ snapshot create -g "$RG" -n "$DISK-$(date -u +%Y%m%d%H%M%S)" --source "$(az_ disk show -g "$RG" -n "$DISK" --query id -o tsv)" \
      --incremental true --sku Standard_LRS --tags cosmocai-stage=true --query name -o tsv ;;
  azure-metrics) shift; cmd_azure_metrics "$@" ;;
  logs) load_conf; case "${2:-}" in *[!a-z-]*) die "unknown service";; esac
    need_az; guard_ours; vmrun "cosmocai logs '${2:-}' 80" ;;
  start) load_conf; need_az; guard_ours; az_ vm start -g "$RG" -n "$VM"; say "started" ;;
  stop) load_conf; need_az; guard_ours; az_ vm deallocate -g "$RG" -n "$VM"; say "stopped and deallocated" ;;
  allow-my-ip) cmd_allow_my_ip ;;
  destroy) shift; cmd_destroy "$@" ;;
  public-csr) cmd_public_csr "${2:-}" ;;
  public-issue) cmd_public_issue "${2:-}" ;;
  public-install) cmd_public_install "${2:-}" ;;
  public-switch) cmd_public_switch "${2:-}" ;;
  public-rollback) cmd_public_rollback ;;
  *) sed -n '2,30p' "$0"; exit 2 ;;
esac
