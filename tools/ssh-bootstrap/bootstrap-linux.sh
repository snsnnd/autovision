#!/usr/bin/env bash
#
# Trust the Hub SSH CA on a Linux OpenSSH server.
#
# This is the Linux counterpart of bootstrap-windows.ps1. It writes the same
# marker-delimited managed block, validates with "sshd -t", and reloads sshd.
# It intentionally does not install packages or change firewall rules.
#
set -euo pipefail

BEGIN_MARKER='# BEGIN HUB SSH CA MANAGED BLOCK'
END_MARKER='# END HUB SSH CA MANAGED BLOCK'

CONFIG_FILE='/etc/ssh/sshd_config'
CA_FILE='/etc/ssh/hub_ca.pub'
PRINCIPALS_FILE='/etc/ssh/hub_principals'
PRINCIPAL='vision'
PORT='22'
BIND_ADDRESS=''
CA_INPUT=''
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: bootstrap-linux.sh --ca-public-key KEY_OR_PATH [options]

Options:
  --ca-public-key KEY_OR_PATH  Hub CA public key text or path to a .pub file.
  --principal NAME             Accepted certificate principal (default: vision).
  --port PORT                  SSH listening port (default: 22).
  --bind-address ADDRESS       Optional ListenAddress value.
  --config PATH                sshd_config path (default: /etc/ssh/sshd_config).
  --dry-run                    Print planned changes without writing anything.
  -h, --help                   Show this help.

The script must run as root except with --dry-run. It writes:
  /etc/ssh/hub_ca.pub          CA public key (mode 0600, root:root)
  /etc/ssh/hub_principals      accepted principal (mode 0600, root:root)
and prepends a managed block to sshd_config. The original sshd_config is saved
as sshd_config.bak.<timestamp>.
EOF
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --ca-public-key)
            [ "$#" -ge 2 ] || die '--ca-public-key requires a value'
            CA_INPUT=$2
            shift 2
            ;;
        --principal)
            [ "$#" -ge 2 ] || die '--principal requires a value'
            PRINCIPAL=$2
            shift 2
            ;;
        --port)
            [ "$#" -ge 2 ] || die '--port requires a value'
            PORT=$2
            shift 2
            ;;
        --bind-address)
            [ "$#" -ge 2 ] || die '--bind-address requires a value'
            BIND_ADDRESS=$2
            shift 2
            ;;
        --config)
            [ "$#" -ge 2 ] || die '--config requires a value'
            CONFIG_FILE=$2
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            die "unknown argument: $1"
            ;;
    esac
done

[ -n "$CA_INPUT" ] || die '--ca-public-key is required'
[ -n "$PRINCIPAL" ] || die '--principal must not be empty'
[ -n "$PORT" ] || die '--port must not be empty'
case "$PRINCIPAL" in
    *[[:space:]]*|*'#'*) die '--principal must not contain whitespace or #' ;;
esac
case "$BIND_ADDRESS" in
    *[[:space:]]*|*'#'*) die '--bind-address must not contain whitespace or #' ;;
esac
case "$PORT" in
    *[!0-9]*) die '--port must be an integer between 1 and 65535' ;;
esac
[ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die '--port must be between 1 and 65535'
[ -f "$CONFIG_FILE" ] || die "sshd_config not found: $CONFIG_FILE"

if [ -f "$CA_INPUT" ]; then
    CA_RAW=$(cat -- "$CA_INPUT")
elif printf '%s' "$CA_INPUT" | grep -Eq '^(ssh-|ecdsa-sha2-|sk-)'; then
    CA_RAW=$CA_INPUT
else
    die '--ca-public-key is neither an existing file nor a public key line'
fi
CA_TEXT=$(printf '%s\n' "$CA_RAW" | sed -e 's/\r$//' -e '/^[[:space:]]*$/d' -e '/^[[:space:]]*#/d')
[ -n "$CA_TEXT" ] || die 'CA public key is empty'

while IFS= read -r key_line; do
    [ -n "$key_line" ] || continue
    printf '%s\n' "$key_line" | grep -Eq '^(ssh-(ed25519|rsa)|ecdsa-sha2-nistp(256|384|521)|sk-)[[:space:]]+[A-Za-z0-9+/=]+' \
        || die "unsupported or malformed CA public key line: $key_line"
done <<< "$CA_TEXT"

build_block() {
    printf '%s\n' "$BEGIN_MARKER"
    printf '%s\n' 'PubkeyAuthentication yes'
    printf '%s\n' 'PasswordAuthentication no'
    printf 'TrustedUserCAKeys %s\n' "$CA_FILE"
    printf 'AuthorizedPrincipalsFile %s\n' "$PRINCIPALS_FILE"
    printf 'Port %s\n' "$PORT"
    if [ -n "$BIND_ADDRESS" ]; then
        printf 'ListenAddress %s\n' "$BIND_ADDRESS"
    fi
    printf '%s\n' "$END_MARKER"
}

# Print the config with any old managed block removed. The awk exit code is
# non-zero for malformed markers so the script never silently drops content.
render_clean_config() {
    awk -v begin="$BEGIN_MARKER" -v end="$END_MARKER" '
        $0 == begin {
            if (inside) { bad = 1 }
            inside = 1
            next
        }
        $0 == end {
            if (!inside) { bad = 2 }
            inside = 0
            next
        }
        !inside { print }
        END {
            if (!bad && inside) { bad = 3 }
            if (bad) { exit bad }
        }
    ' "$CONFIG_FILE"
}

if ! CLEAN_CONFIG=$(render_clean_config); then
    die 'sshd_config contains malformed Hub SSH CA managed block markers'
fi

if [ -n "$CLEAN_CONFIG" ]; then
    case "$CLEAN_CONFIG" in
        $'\n'*)
            NEW_CONFIG=$(build_block; printf '%s\n' "$CLEAN_CONFIG")
            ;;
        *)
            NEW_CONFIG=$(build_block; printf '\n%s\n' "$CLEAN_CONFIG")
            ;;
    esac
else
    NEW_CONFIG=$(build_block)
fi

show_verification() {
    local host_name="$BIND_ADDRESS"
    case "$host_name" in
        ''|'0.0.0.0'|'::'|'*')
            host_name=$(hostname -f 2>/dev/null || hostname)
            ;;
    esac
    case "$host_name" in
        \[*\]) ;;
        *:*) host_name="[$host_name]" ;;
    esac

    local port_option=''
    if [ "$PORT" -ne 22 ]; then
        port_option=" -p $PORT"
    fi

    printf '\nClient verification (replace key/cert with the actual short-lived files):\n'
    printf '  ssh -i key -o CertificateFile=cert%s %s@%s\n' "$port_option" "$PRINCIPAL" "$host_name"
    printf '  ssh-keygen -L -f cert\n'
    printf 'The certificate should list %s as a principal and show the Hub CA as its signer.\n' "$PRINCIPAL"
}

find_sshd() {
    if command -v sshd >/dev/null 2>&1; then
        command -v sshd
    elif [ -x /usr/sbin/sshd ]; then
        printf '%s\n' '/usr/sbin/sshd'
    elif [ -x /usr/local/sbin/sshd ]; then
        printf '%s\n' '/usr/local/sbin/sshd'
    else
        return 1
    fi
}

if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] No files or services will be changed.\n'
    printf 'CA key file: %s (mode 0600, root:root)\n' "$CA_FILE"
    printf '%s\n' "$CA_TEXT"
    printf 'Principals file: %s (mode 0600, root:root)\n' "$PRINCIPALS_FILE"
    printf '%s\n' "$PRINCIPAL"
    printf '\nManaged block to prepend to %s:\n' "$CONFIG_FILE"
    build_block | sed 's/^/  /'
    if SSHD_BIN=$(find_sshd); then
        printf '\nWould validate: %s -t -f "%s"\n' "$SSHD_BIN" "$CONFIG_FILE"
    else
        printf '\nWould validate with sshd -t after sshd is available.\n'
    fi
    printf 'Would reload: systemctl reload sshd (or the local equivalent)\n'
    show_verification
    exit 0
fi

[ "$(id -u)" -eq 0 ] || die 'this script must run as root (or use --dry-run)'

SSHD_BIN=$(find_sshd) || die 'sshd binary not found (looked in PATH, /usr/sbin, /usr/local/sbin)'

TIMESTAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="${CONFIG_FILE}.bak.${TIMESTAMP}"
suffix=1
while [ -e "$BACKUP" ]; do
    BACKUP="${CONFIG_FILE}.bak.${TIMESTAMP}-${suffix}"
    suffix=$((suffix + 1))
done

cp -a -- "$CONFIG_FILE" "$BACKUP"
printf 'Backed up sshd_config to %s\n' "$BACKUP"

printf '%s\n' "$CA_TEXT" > "$CA_FILE"
chmod 600 "$CA_FILE"
chown root:root "$CA_FILE"
printf 'Wrote CA public key to %s\n' "$CA_FILE"

printf '%s\n' "$PRINCIPAL" > "$PRINCIPALS_FILE"
chmod 600 "$PRINCIPALS_FILE"
chown root:root "$PRINCIPALS_FILE"
printf 'Wrote accepted principal to %s\n' "$PRINCIPALS_FILE"

# Write through the existing inode so the original owner and mode are kept.
printf '%s\n' "$NEW_CONFIG" > "$CONFIG_FILE"

if ! "$SSHD_BIN" -t -f "$CONFIG_FILE"; then
    cp -a -- "$BACKUP" "$CONFIG_FILE"
    printf 'sshd -t rejected the configuration; restored %s from %s\n' "$CONFIG_FILE" "$BACKUP" >&2
    exit 1
fi
printf 'sshd -t validation passed.\n'

reload_sshd() {
    if command -v systemctl >/dev/null 2>&1; then
        if systemctl reload sshd 2>/dev/null; then
            return 0
        fi
        if systemctl reload ssh 2>/dev/null; then
            return 0
        fi
        return 1
    fi

    if command -v service >/dev/null 2>&1; then
        if service sshd reload >/dev/null 2>&1; then
            return 0
        fi
        if service ssh reload >/dev/null 2>&1; then
            return 0
        fi
        return 1
    fi

    return 1
}

if ! reload_sshd; then
    printf 'WARNING: configuration validated but sshd could not be reloaded automatically.\n' >&2
    printf 'Run: systemctl reload sshd   (or: systemctl reload ssh)\n' >&2
    exit 1
fi

printf 'sshd reloaded with certificate authentication enabled.\n'
printf 'CA key:        %s\n' "$CA_FILE"
printf 'Principals:    %s\n' "$PRINCIPALS_FILE"
printf 'Config backup: %s\n' "$BACKUP"
show_verification
