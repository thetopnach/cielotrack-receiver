#!/bin/sh
# Clear the Bluetooth rfkill soft-block, so the controller can do extended scanning.
#
# Run as root by cielotrack-rfkill-unblock.service before the receiver starts, every
# boot, and once by provision.sh. Why it is needed at all is in provision.sh, step 4b:
# bluetoothd normally lifts the block, and the receiver masks bluetoothd.
#
# The `rfkill` command is used when it is installed, and the kernel's own interface
# (/sys/class/rfkill/*/soft) when it is not. Stock Raspberry Pi OS does not always ship
# `rfkill`: the canary receiver had none, so the first version of this fix only printed
# a warning there, and its controller stayed blocked through every reboot.
#
# Overridable for the tests: RFKILL_SYSFS (the class directory), CIELOTRACK_RFKILL (the
# command; empty forces the sysfs path).
# Exit status: 0 when no Bluetooth radio is left soft-blocked (including when there is
# no Bluetooth radio at all), 1 when one could not be cleared.

sysfs="${RFKILL_SYSFS:-/sys/class/rfkill}"
if [ "${CIELOTRACK_RFKILL+set}" = set ]; then
    rfkill_bin="$CIELOTRACK_RFKILL"
else
    rfkill_bin="$(command -v rfkill 2>/dev/null || true)"
fi

if [ -n "$rfkill_bin" ] && "$rfkill_bin" unblock bluetooth 2>/dev/null; then
    echo "bluetooth unblocked with $rfkill_bin"
    exit 0
fi

status=0
found=0
for dev in "$sysfs"/rfkill*; do
    [ -r "$dev/type" ] || continue
    [ "$(cat "$dev/type")" = "bluetooth" ] || continue
    found=1
    name="$(cat "$dev/name" 2>/dev/null || basename "$dev")"
    if [ "$(cat "$dev/soft" 2>/dev/null)" = "0" ]; then
        echo "$name: not soft-blocked"
        continue
    fi
    if echo 0 > "$dev/soft" 2>/dev/null && [ "$(cat "$dev/soft")" = "0" ]; then
        echo "$name: soft-block cleared through $dev/soft"
    else
        echo "$name: could not clear the soft-block through $dev/soft" >&2
        status=1
    fi
done
[ "$found" = 1 ] || echo "no Bluetooth rfkill device under $sysfs"
exit "$status"
