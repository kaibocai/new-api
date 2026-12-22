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
    "vmSize=$VM_SIZE" "autoShutdownTime=$SHUTDOWN_TIME" "autoShutdownTimeZone=$SHUTDOWN_TZ"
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
SHUTDOWN_TIME='2200'
SHUTDOWN_TZ='Central Standard Time'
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
  for ns in Microsoft.Compute Microsoft.Network Microsoft.DevTestLab; do
    reg="$(az_ provider show -n "$ns" --query registrationState -o tsv)"
    say "provider $ns: $reg"
    if [ "$reg" != Registered ]; then
      say "  -> not registered. The deployment would register it (free; needed for: ${ns#Microsoft.})."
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
  logs) load_conf; case "${2:-}" in *[!a-z-]*) die "unknown service";; esac
    need_az; guard_ours; vmrun "cosmocai logs '${2:-}' 80" ;;
  start) load_conf; need_az; guard_ours; az_ vm start -g "$RG" -n "$VM"; say "started" ;;
  stop) load_conf; need_az; guard_ours; az_ vm deallocate -g "$RG" -n "$VM"; say "stopped and deallocated" ;;
  allow-my-ip) cmd_allow_my_ip ;;
  destroy) shift; cmd_destroy "$@" ;;
  *) sed -n '2,22p' "$0"; exit 2 ;;
esac
