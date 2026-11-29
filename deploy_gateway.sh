#!/usr/bin/env bash
# ==============================================================================
#  deploy_gateway.sh - standardised deployment to the SHARED gateway host
#
#  One gateway serves every node (see README -> "One shared domain"), so this
#  script is the only supported way to publish it: the deployed gateway, the
#  served installers and the node bootstrap payload can never drift apart again.
#
#  It is idempotent and verified:
#    1. reachability + directory checks,
#    2. upload to a staging dir with an sha256 manifest checked on the host,
#    3. timestamped backup of everything it replaces,
#    4. atomic install with the correct owner (service user for the app dir),
#    5. service restart and a public health check naming the shared domain.
#
#  USAGE
#    MESH_GATEWAY_SSH=root@<gateway-ip> ./deploy_gateway.sh
#    MESH_GATEWAY_SSH=root@<gateway-ip> MESH_GATEWAY_SSH_PASS_FILE=~/.ssh/gw-pass \
#        ./deploy_gateway.sh
#    ./deploy_gateway.sh --dry-run
#
#  CONFIGURATION (environment only - never hardcode hosts or secrets)
#    MESH_GATEWAY_SSH            required ssh target, e.g. root@203.0.113.10
#    MESH_GATEWAY_SSH_KEY        optional private key path
#    MESH_GATEWAY_SSH_PASS_FILE  optional password file for sshpass
#    MESH_GATEWAY_SSH_OPTS       optional extra ssh flags (e.g. "-F /dev/null"
#                                inside a sandbox that cannot read /etc/ssh)
#    MESH_GATEWAY_APP_DIR        default /opt/remote-harness-mcp
#    MESH_GATEWAY_WWW_DIR        default /var/www/remote-harness-mcp
#    MESH_GATEWAY_SERVICE        default rhm-gateway.service
#    MESH_GATEWAY_BACKUP_DIR     default /root/backups/remote-harness-mcp
#    MESH_PUBLIC_URL             the public domain. When unset it is read from
#                                MESH_DOMAIN_FILE (default
#                                /etc/remote-harness-mcp/domain.env), and failing
#                                that from core/domain.py's single default
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

BOLD=""; GREEN=""; YELLOW=""; RED=""; RESET=""
if [ -t 1 ]; then
    BOLD="\033[1m"; GREEN="\033[0;32m"; YELLOW="\033[1;33m"; RED="\033[0;31m"; RESET="\033[0m"
fi
info() { printf "${BOLD}%s${RESET}\n" "$*"; }
ok()   { printf "${GREEN}✓ %s${RESET}\n" "$*"; }
warn() { printf "${YELLOW}! %s${RESET}\n" "$*"; }
die()  { printf "${RED}✗ %s${RESET}\n" "$*" >&2; exit 1; }

DRY_RUN=false
WITH_NODE_CODE=true
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=true ;;
        --no-node-code) WITH_NODE_CODE=false ;;
        -h|--help) sed -n '2,30p' "$0" | sed 's/^#\{1,2\} \{0,1\}//'; exit 0 ;;
        *) die "Unknown parameter: $1 (try --help)" ;;
    esac
    shift
done

APP_DIR="${MESH_GATEWAY_APP_DIR:-/opt/remote-harness-mcp}"
WWW_DIR="${MESH_GATEWAY_WWW_DIR:-/var/www/remote-harness-mcp}"
SERVICE="${MESH_GATEWAY_SERVICE:-rhm-gateway.service}"
BACKUP_ROOT="${MESH_GATEWAY_BACKUP_DIR:-/root/backups/remote-harness-mcp}"
# ------------------------------------------------------------------------------
# The public domain: ONE source. ops/mesh-domain.sh implements the same order
# that core/domain.py implements at runtime - MESH_PUBLIC_URL, then the domain
# file, then core/domain.py's single default - so this script holds no domain
# literal of its own and switching the domain is never an edit here.
# ------------------------------------------------------------------------------
# shellcheck source=ops/mesh-domain.sh
. "$SCRIPT_DIR/ops/mesh-domain.sh"
mesh_resolve_domain "$SCRIPT_DIR" \
    || die "Cannot determine the public domain: export MESH_PUBLIC_URL, write MESH_PUBLIC_URL into ${MESH_DOMAIN_FILE:-/etc/remote-harness-mcp/domain.env}, or run from a checkout that has core/domain.py"
DOMAIN_FILE="$MESH_DOMAIN_FILE_RESOLVED"
PUBLIC_URL="$MESH_DOMAIN_URL"
# The installers take an authority ("mesh.example.com"), not a URL.
PUBLISH_HOST="$MESH_DOMAIN_HOST"

for d in "$APP_DIR" "$WWW_DIR" "$BACKUP_ROOT"; do
    case "$d" in /*) ;; *) die "Path must be absolute: $d" ;; esac
done

# ------------------------------------------------------------------------------
# What gets deployed
#   app dir  : the gateway process itself
#   www dir  : installers and node bootstrap payload served to new nodes
# ------------------------------------------------------------------------------
APP_FILES=(gateway.py)
WWW_FILES=(install.sh install.ps1)
NODE_FILES=()
if [ "$WITH_NODE_CODE" = true ]; then
    for f in core/*.py skills/*.md; do
        [ -f "$f" ] && NODE_FILES+=("$f")
    done
    # The Windows watchdog, the doctor and the updater ship with the node code:
    # install.ps1 registers the scheduled tasks that run the watchdog and the
    # updater, and points the operator at the doctor, so a node that bootstraps
    # itself from this domain must be able to download all three.
    for f in ops/windows/agent-watchdog.ps1 ops/windows/rhm-tray.ps1 ops/doctor.ps1 ops/update.ps1; do
        [ -f "$f" ] && NODE_FILES+=("$f")
    done
fi

for f in "${APP_FILES[@]}" "${WWW_FILES[@]}" ${NODE_FILES[@]+"${NODE_FILES[@]}"}; do
    [ -f "$f" ] || die "Missing local file: $f"
done

# ------------------------------------------------------------------------------
# SSH transport
# ------------------------------------------------------------------------------
SSH_TARGET="${MESH_GATEWAY_SSH:-}"
[ -n "$SSH_TARGET" ] || die "MESH_GATEWAY_SSH is not set (e.g. root@<gateway-ip>); try --help."

SSH_BIN=(ssh -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new)
if [ -n "${MESH_GATEWAY_SSH_OPTS:-}" ]; then
    # shellcheck disable=SC2206  # intentional word splitting of extra flags
    SSH_BIN+=(${MESH_GATEWAY_SSH_OPTS})
fi
[ -n "${MESH_GATEWAY_SSH_KEY:-}" ] && SSH_BIN+=(-i "$MESH_GATEWAY_SSH_KEY")
if [ -n "${MESH_GATEWAY_SSH_PASS_FILE:-}" ]; then
    command -v sshpass >/dev/null 2>&1 || die "sshpass is required for MESH_GATEWAY_SSH_PASS_FILE"
    [ -f "$MESH_GATEWAY_SSH_PASS_FILE" ] || die "Password file not found: $MESH_GATEWAY_SSH_PASS_FILE"
    SSH_BASE=(sshpass -f "$MESH_GATEWAY_SSH_PASS_FILE" "${SSH_BIN[@]}")
else
    SSH_BASE=("${SSH_BIN[@]}" -o BatchMode=yes)
fi

rsh()  { "${SSH_BASE[@]}" "$SSH_TARGET" "$@"; }
rput() {
    local src="$1" dst="$2"
    "${SSH_BASE[@]}" "$SSH_TARGET" "cat > $(printf '%q' "$dst")" < "$src"
}

TS="$(date +%Y%m%d-%H%M%S)"
STAGE=""

info "Deploying Remote Harness MCP gateway"
echo "  target     : $SSH_TARGET"
echo "  app dir    : $APP_DIR"
echo "  www dir    : $WWW_DIR"
echo "  service    : $SERVICE"
echo "  public url : $PUBLIC_URL"
echo "  node code  : $WITH_NODE_CODE (${#NODE_FILES[@]} files)"
echo "  dry run    : $DRY_RUN"

# The served installers must carry the resolved domain instead of the
# __MESH_DOMAIN__ placeholder: the published copy is what a new user downloads,
# and 'irm .../install.ps1 | iex' cannot be handed a parameter. Only the
# PUBLISHED_DOMAIN / $PublishedDomain line is rewritten, so the placeholder stays
# in the file as the "this copy came from the repository" marker.
PUBLISH_DIR="$(mktemp -d)"
manifest=""
trap 'rm -f "${manifest:-}"; rm -rf "${PUBLISH_DIR:-}"' EXIT

publish_installer() {
    src="$1"
    dst="$2"
    sed -e "s|^PUBLISHED_DOMAIN=.*|PUBLISHED_DOMAIN=\"$PUBLISH_HOST\"|" \
        -e "s|^\([[:space:]]*\)\$PublishedDomain = .*|\1\$PublishedDomain = \"$PUBLISH_HOST\"|" \
        "$src" > "$dst"
    grep -q '__MESH_DOMAIN__' "$dst" \
        || die "publishing $src would lose the placeholder marker"
}

# local path -> relative staging path
PAIRS=()
for f in "${APP_FILES[@]}"; do PAIRS+=("$f|$(basename "$f")"); done
for f in "${WWW_FILES[@]}"; do
    published="$PUBLISH_DIR/$(basename "$f")"
    publish_installer "$f" "$published"
    PAIRS+=("$published|$(basename "$f")")
done
for f in ${NODE_FILES[@]+"${NODE_FILES[@]}"}; do PAIRS+=("$f|$f"); done

if [ "$DRY_RUN" = true ]; then
    echo "  domain source : ${MESH_PUBLIC_URL:+MESH_PUBLIC_URL environment variable}${MESH_PUBLIC_URL:-$( [ -f "$DOMAIN_FILE" ] && echo "$DOMAIN_FILE" || echo "core/domain.py default" )}"
    echo "  publishes as  : $PUBLISH_HOST"
    for pair in "${PAIRS[@]}"; do
        local_f="${pair%%|*}"; rel_f="${pair##*|}"
        case "$local_f" in
            "$PUBLISH_DIR"/*) shown="$(basename "$local_f") (domain rewritten to $PUBLISH_HOST)" ;;
            *)                shown="$local_f" ;;
        esac
        case "$local_f" in
            */gateway.py|gateway.py) dest="$APP_DIR/gateway.py" ;;
            */core/*.py)             dest="$APP_DIR/core/$(basename "$local_f")" ;;
            *)                       dest="$WWW_DIR/$rel_f" ;;
        esac
        echo "  would deploy: $shown -> $dest"
    done
    echo "  would write : $DOMAIN_FILE  (MESH_PUBLIC_URL=$PUBLIC_URL)"
    echo "  would back up into: $BACKUP_ROOT/$TS"
    echo "  would restart     : $SERVICE"
    ok "dry run complete"
    exit 0
fi

# 1) reachability + layout -----------------------------------------------------
# The gateway was published as "Antigravity Mesh" and a host that already runs it
# keeps /opt/antigravity-mesh with agy-gateway.service. Deploy to the layout that
# is actually there instead of creating a second, empty one; an explicit
# MESH_GATEWAY_APP_DIR / MESH_GATEWAY_SERVICE / MESH_GATEWAY_WWW_DIR always wins.
if [ -z "${MESH_GATEWAY_APP_DIR:-}" ] \
    && rsh "[ -d /opt/antigravity-mesh ] && [ ! -d /opt/remote-harness-mcp ]" >/dev/null 2>&1; then
    APP_DIR="/opt/antigravity-mesh"
    warn "using the pre-rename gateway directory $APP_DIR (set MESH_GATEWAY_APP_DIR to override)"
fi
if [ -z "${MESH_GATEWAY_WWW_DIR:-}" ] \
    && rsh "[ -d /var/www/antigravity-mesh ] && [ ! -d /var/www/remote-harness-mcp ]" >/dev/null 2>&1; then
    WWW_DIR="/var/www/antigravity-mesh"
    warn "using the pre-rename web root $WWW_DIR (set MESH_GATEWAY_WWW_DIR to override)"
fi
if [ -z "${MESH_GATEWAY_SERVICE:-}" ] \
    && rsh "systemctl cat agy-gateway.service >/dev/null 2>&1 && ! systemctl cat rhm-gateway.service >/dev/null 2>&1" >/dev/null 2>&1; then
    SERVICE="agy-gateway.service"
    warn "using the pre-rename gateway service $SERVICE (set MESH_GATEWAY_SERVICE to override)"
fi

Q_SERVICE="$(printf '%q' "$SERVICE")"
Q_APP_DIR="$(printf '%q' "$APP_DIR")"
Q_WWW_DIR="$(printf '%q' "$WWW_DIR")"
Q_BACKUP_ROOT="$(printf '%q' "$BACKUP_ROOT")"
Q_TS="$(printf '%q' "$TS")"
Q_PUBLIC_URL="$(printf '%q' "$PUBLIC_URL")"

STAGE="$(rsh "umask 077 && mktemp -d /root/.mesh-deploy.XXXXXX")"
case "$STAGE" in
    /root/.mesh-deploy.*) ;;
    *) die "Unexpected remote staging directory: $STAGE" ;;
esac
Q_STAGE="$(printf '%q' "$STAGE")"

rsh "set -e
systemctl cat $Q_SERVICE >/dev/null 2>&1 || { echo 'service '$Q_SERVICE' not found' >&2; exit 1; }
[ -d $Q_APP_DIR ] || { echo 'missing '$Q_APP_DIR >&2; exit 1; }
[ -d $Q_WWW_DIR ] || { echo 'missing '$Q_WWW_DIR >&2; exit 1; }
chmod 700 $Q_STAGE
mkdir -p $Q_STAGE/core $Q_STAGE/skills $Q_STAGE/ops/windows"
ok "gateway reachable, directories present"

# 2) upload + on-host sha256 manifest verification -----------------------------
manifest="$(mktemp)"
for pair in "${PAIRS[@]}"; do
    local_f="${pair%%|*}"; rel_f="${pair##*|}"
    remote_f="$STAGE/$rel_f"
    rput "$local_f" "$remote_f"
    printf '%s  %s\n' "$(sha256sum "$local_f" | cut -d' ' -f1)" "$remote_f" >> "$manifest"
done
rput "$manifest" "$STAGE/manifest.sha256"
rsh "sha256sum -c $Q_STAGE/manifest.sha256 >/dev/null" \
    || die "sha256 verification failed on the gateway (nothing was installed)"
ok "uploaded and verified ${#PAIRS[@]} files"

# 3) backup --------------------------------------------------------------------
rsh "set -e
mkdir -p $Q_BACKUP_ROOT/$Q_TS
[ -f $Q_APP_DIR/gateway.py ] && cp -a $Q_APP_DIR/gateway.py $Q_BACKUP_ROOT/$Q_TS/gateway.py || true
for n in install.sh install.ps1 gateway.py; do
    [ -f $Q_WWW_DIR/\"\$n\" ] && cp -a $Q_WWW_DIR/\"\$n\" $Q_BACKUP_ROOT/$Q_TS/\"\$n\".www || true
done
[ -d $Q_WWW_DIR/core ] && cp -a $Q_WWW_DIR/core $Q_BACKUP_ROOT/$Q_TS/core || true
[ -d $Q_APP_DIR/core ] && cp -a $Q_APP_DIR/core $Q_BACKUP_ROOT/$Q_TS/app-core || true
[ -d $Q_WWW_DIR/skills ] && cp -a $Q_WWW_DIR/skills $Q_BACKUP_ROOT/$Q_TS/skills || true
[ -d $Q_WWW_DIR/ops ] && cp -a $Q_WWW_DIR/ops $Q_BACKUP_ROOT/$Q_TS/ops || true
[ -f /etc/remote-harness-mcp/gateway.env ] && cp -a /etc/remote-harness-mcp/gateway.env $Q_BACKUP_ROOT/$Q_TS/ || true
true"
ok "backup written to $BACKUP_ROOT/$TS"

# 4) install -------------------------------------------------------------------
SVC_USER="$(rsh "systemctl show -p User --value $Q_SERVICE | tr -d '[:space:]'")"
[ -n "$SVC_USER" ] || SVC_USER=root
Q_SVC_USER="$(printf '%q' "$SVC_USER")"
rsh "set -e
install -o $Q_SVC_USER -g $Q_SVC_USER -m 644 $Q_STAGE/gateway.py $Q_APP_DIR/gateway.py

# gateway.py imports core.domain for the single domain source. systemd runs
# '/usr/bin/python3 $APP_DIR/gateway.py', so sys.path[0] is $APP_DIR and the
# package has to live beside the script.
mkdir -p $Q_APP_DIR/core
install -o $Q_SVC_USER -g $Q_SVC_USER -m 644 $Q_STAGE/core/__init__.py $Q_APP_DIR/core/__init__.py
install -o $Q_SVC_USER -g $Q_SVC_USER -m 644 $Q_STAGE/core/domain.py $Q_APP_DIR/core/domain.py

install -o root -g root -m 755 $Q_STAGE/install.sh $Q_WWW_DIR/install.sh
install -o root -g root -m 644 $Q_STAGE/install.ps1 $Q_WWW_DIR/install.ps1

# The repository copy of install.ps1 carries a UTF-8 BOM on purpose: Windows
# PowerShell 5.1 decodes a BOM-less script with the ANSI code page, and the
# Cyrillic strings then turn into smart quotes that break the parser, so
# '.\install.ps1' from a clone would not run at all.
#
# The SERVED copy must not carry it. Invoke-WebRequest hands the BOM to iex as
# part of the first token, which stops param(...) from being the first statement,
# and the documented 'irm https://<domain>/install.ps1 | iex' then fails to
# parse. nginx declares 'charset utf-8' for this location, so the BOM-less copy
# is decoded correctly by the client and iex parses it cleanly.
if [ \"\$(head -c 3 $Q_WWW_DIR/install.ps1 | od -An -tx1 | tr -d ' \\n')\" = 'efbbbf' ]; then
    tail -c +4 $Q_WWW_DIR/install.ps1 > $Q_WWW_DIR/install.ps1.nobom
    chown --reference=$Q_WWW_DIR/install.ps1 $Q_WWW_DIR/install.ps1.nobom
    chmod --reference=$Q_WWW_DIR/install.ps1 $Q_WWW_DIR/install.ps1.nobom
    mv -f $Q_WWW_DIR/install.ps1.nobom $Q_WWW_DIR/install.ps1
fi"
if [ "$WITH_NODE_CODE" = true ]; then
    rsh "set -e
for f in $Q_STAGE/core/*.py; do install -o root -g root -m 644 \"\$f\" $Q_WWW_DIR/core/; done
for f in $Q_STAGE/skills/*.md; do install -o root -g root -m 644 \"\$f\" $Q_WWW_DIR/skills/; done
if [ -f $Q_STAGE/ops/windows/agent-watchdog.ps1 ]; then
    mkdir -p $Q_WWW_DIR/ops/windows
    install -o root -g root -m 644 $Q_STAGE/ops/windows/agent-watchdog.ps1 $Q_WWW_DIR/ops/windows/agent-watchdog.ps1
fi
if [ -f $Q_STAGE/ops/doctor.ps1 ]; then
    mkdir -p $Q_WWW_DIR/ops
    install -o root -g root -m 644 $Q_STAGE/ops/doctor.ps1 $Q_WWW_DIR/ops/doctor.ps1
fi
if [ -f $Q_STAGE/ops/update.ps1 ]; then
    mkdir -p $Q_WWW_DIR/ops
    install -o root -g root -m 644 $Q_STAGE/ops/update.ps1 $Q_WWW_DIR/ops/update.ps1
fi"
fi

# The one place this host configures the domain. core/domain.py reads this file,
# so the gateway, the served installers and any node here agree on one value.
rsh "set -e
mkdir -p /etc/remote-harness-mcp
if [ -f /etc/remote-harness-mcp/domain.env ] && ! grep -Fxq -- MESH_PUBLIC_URL=$Q_PUBLIC_URL /etc/remote-harness-mcp/domain.env; then
    cp -a /etc/remote-harness-mcp/domain.env $Q_BACKUP_ROOT/$Q_TS/domain.env.previous || true
fi
printf 'MESH_PUBLIC_URL=%s\n' $Q_PUBLIC_URL > /etc/remote-harness-mcp/domain.env
chmod 644 /etc/remote-harness-mcp/domain.env
cat /etc/remote-harness-mcp/domain.env"

if rsh "grep -q '^[[:space:]]*MESH_PUBLIC_URL=' /etc/remote-harness-mcp/gateway.env 2>/dev/null"; then
    warn "gateway.env also sets MESH_PUBLIC_URL and wins over $DOMAIN_FILE"
    warn "drop that line so the domain file stays the only place (backup: $BACKUP_ROOT/$TS)"
fi
ok "files installed (app owner: $SVC_USER)"

# 5) restart + public health ---------------------------------------------------
rsh "systemctl restart $Q_SERVICE; sleep 3; systemctl is-active $Q_SERVICE"
health="$(curl -fsS -m 15 "$PUBLIC_URL/")" || die "public health check failed: $PUBLIC_URL/"
echo "$health" | grep -q '"status":"healthy"' || die "gateway reported unhealthy: $health"
ok "gateway healthy: $(echo "$health" | head -c 140)"

rsh "rm -rf $Q_STAGE" >/dev/null 2>&1 || true
ok "deploy complete"
warn "rollback: cp -a $BACKUP_ROOT/$TS/gateway.py $APP_DIR/ && systemctl restart $SERVICE"
