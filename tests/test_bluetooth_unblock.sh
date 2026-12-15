#!/bin/sh
# bluetooth-unblock.sh against a fake /sys/class/rfkill, with and without an `rfkill`
# command. The case that matters is the second: the canary receiver had no `rfkill`
# installed, its controller was soft-blocked, and the first version of the fix could
# only warn. Runs unprivileged: the fake sysfs is a temporary directory.
#     sh tests/test_bluetooth_unblock.sh

here="$(cd "$(dirname "$0")/.." && pwd)"
script="$here/bluetooth-unblock.sh"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
failures=0

check() {
    if [ "$2" = "$3" ]; then
        echo "  PASS  $1"
    else
        echo "  FAIL  $1  — expected '$3', got '$2'"
        failures=$((failures + 1))
    fi
}

device() {   # device <dir> <name> <type> <name> <soft>
    mkdir -p "$1/$2"
    echo "$3" > "$1/$2/type"
    echo "$4" > "$1/$2/name"
    echo "$5" > "$1/$2/soft"
    echo 0 > "$1/$2/hard"
}

echo "the canary's state, no rfkill command: Bluetooth soft-blocked, Wi-Fi not"
sys="$tmp/canary"
device "$sys" rfkill0 bluetooth hci0 1
device "$sys" rfkill1 wlan phy1 0
RFKILL_SYSFS="$sys" CIELOTRACK_RFKILL="" sh "$script" > "$tmp/out" 2>&1
check "exits 0 once cleared" "$?" "0"
check "the Bluetooth soft-block is cleared" "$(cat "$sys/rfkill0/soft")" "0"
check "Wi-Fi is left alone" "$(cat "$sys/rfkill1/type"):$(cat "$sys/rfkill1/soft")" "wlan:0"
check "it says what it did" "$(grep -c 'soft-block cleared' "$tmp/out")" "1"

echo "a second run finds nothing to do"
RFKILL_SYSFS="$sys" CIELOTRACK_RFKILL="" sh "$script" > "$tmp/out" 2>&1
check "exits 0" "$?" "0"
check "and says so" "$(grep -c 'not soft-blocked' "$tmp/out")" "1"

echo "a blocked Wi-Fi radio is not this script's business"
sys="$tmp/wifi"
device "$sys" rfkill0 wlan phy0 1
device "$sys" rfkill1 bluetooth hci0 1
RFKILL_SYSFS="$sys" CIELOTRACK_RFKILL="" sh "$script" > /dev/null 2>&1
check "Wi-Fi stays blocked" "$(cat "$sys/rfkill0/soft")" "1"
check "Bluetooth is cleared" "$(cat "$sys/rfkill1/soft")" "0"

echo "no Bluetooth radio at all"
sys="$tmp/none"
mkdir -p "$sys"
RFKILL_SYSFS="$sys" CIELOTRACK_RFKILL="" sh "$script" > "$tmp/out" 2>&1
check "is not a failure" "$?" "0"
check "and is reported" "$(grep -c 'no Bluetooth rfkill device' "$tmp/out")" "1"

echo "a block that cannot be cleared"
sys="$tmp/stuck"
device "$sys" rfkill0 bluetooth hci0 1
chmod 0444 "$sys/rfkill0/soft"
if [ "$(id -u)" = 0 ]; then
    echo "  (running as root: every file is writable, case skipped)"
else
    RFKILL_SYSFS="$sys" CIELOTRACK_RFKILL="" sh "$script" > "$tmp/out" 2>&1
    check "exits 1" "$?" "1"
    check "and says why" "$(grep -c 'could not clear' "$tmp/out")" "1"
fi
chmod 0644 "$sys/rfkill0/soft"

echo "with an rfkill command, it is used"
sys="$tmp/withcmd"
device "$sys" rfkill0 bluetooth hci0 1
fake="$tmp/rfkill"
printf '#!/bin/sh\necho "$@" > "%s/called"\n' "$tmp" > "$fake"
chmod +x "$fake"
RFKILL_SYSFS="$sys" CIELOTRACK_RFKILL="$fake" sh "$script" > /dev/null 2>&1
check "exits 0" "$?" "0"
check "the command is asked to unblock bluetooth" "$(cat "$tmp/called" 2>/dev/null)" "unblock bluetooth"

echo "an rfkill command that fails falls back to sysfs"
sys="$tmp/badcmd"
device "$sys" rfkill0 bluetooth hci0 1
printf '#!/bin/sh\nexit 1\n' > "$fake"
RFKILL_SYSFS="$sys" CIELOTRACK_RFKILL="$fake" sh "$script" > /dev/null 2>&1
check "exits 0" "$?" "0"
check "the soft-block is cleared anyway" "$(cat "$sys/rfkill0/soft")" "0"

if [ "$failures" = 0 ]; then
    echo "all passed"
else
    echo "$failures failed"
    exit 1
fi
