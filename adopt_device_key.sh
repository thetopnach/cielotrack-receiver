#!/usr/bin/env bash
#
# Moves a receiver's update fetches from the account's install token to its own device key.
#
#   adopt_device_key.sh <checkout> <device credentials file> <helper install dir>
#
# Run by update.sh before every fetch. It is idempotent and it never makes things worse:
#
#   - it keeps the credential helper installed and current, outside the checkout, so a
#     rollback to an older release cannot leave git pointing at a helper that is gone;
#   - it acts only on a remote that still carries an embedded credential
#     (https://x:<install token>@host/...). A public GitHub clone, or a receiver that has
#     already moved over, is left as it is;
#   - it waits until the receiver has been claimed, because only then does it have a key;
#   - it switches the remote only after a real fetch handshake with the key has
#     succeeded. If the server does not accept the key yet, the install token stays and
#     updates carry on exactly as before.
#
# Once moved, no account-wide token sits in the checkout, and rotating that token on the
# Receivers page no longer cuts this receiver off from its updates.
set -uo pipefail

CHECKOUT="$1"
CREDS="$2"
LIBEXEC="$3"
HELPER="$LIBEXEC/git-credential-cielotrack"

log() { echo "[cielotrack-update] $*" >&2; }

cd "$CHECKOUT" || exit 0
[[ -f "$CHECKOUT/git-credential-cielotrack" ]] || exit 0

if ! install -D -m 0755 "$CHECKOUT/git-credential-cielotrack" "$HELPER" 2>/dev/null; then
    log "could not install the credential helper at $HELPER; still fetching as before"
    exit 0
fi

url="$(git remote get-url origin 2>/dev/null)" || exit 0
if [[ ! "$url" =~ ^(https?://)[^/@]+@(.+)$ ]]; then
    exit 0      # no embedded credential: already moved over, or a public clone
fi
plain="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"

if ! python3 - "$CREDS" <<'EOF' 2>/dev/null
import json, sys
c = json.load(open(sys.argv[1]))
sys.exit(0 if c.get("device_id") and c.get("api_key") else 1)
EOF
then
    log "not claimed yet, so there is no device key; still fetching with the install token"
    exit 0
fi

key="credential.${plain}.helper"
git config --unset-all "$key" 2>/dev/null
# The empty entry clears any helper inherited from system or global config for this URL,
# so the probe below proves this helper alone is enough.
git config --add "$key" ""
git config --add "$key" "$HELPER --file $CREDS"

if GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false SSH_ASKPASS=/bin/false \
        timeout 120 git ls-remote --quiet "$plain" >/dev/null 2>&1; then
    git remote set-url origin "$plain"
    log "updates now fetch with this receiver's own device key; the install token was removed from the git remote"
else
    git config --unset-all "$key" 2>/dev/null
    log "the update server did not accept this receiver's device key yet; still fetching with the install token"
fi
exit 0
