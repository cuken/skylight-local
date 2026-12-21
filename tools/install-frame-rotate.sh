#!/bin/bash
#
# Install the Rotate Frame app on a frame and grant it the one permission it
# needs (#199).
#
#     tools/install-frame-rotate.sh
#     tools/install-frame-rotate.sh --device 192.168.1.50:5555
#     tools/install-frame-rotate.sh --launch          # open it once installed
#
# Builds first if build/frame-rotate.apk is missing.
#
# ## The permission is the whole reason this script exists
#
# Writing USER_ROTATION is a Settings.System write, which Android treats as a
# "special" permission: declaring WRITE_SETTINGS in the manifest does nothing on
# its own, and `pm grant` refuses it. It is granted through appops instead, which
# is what the `appops set` line below does. Skip it and the app installs, opens,
# and every button silently fails -- so this verifies the grant rather than
# assuming it.
set -euo pipefail

cd "$(dirname "$0")/.."

PKG=io.github.skylightlocal.framerotate
APK=build/frame-rotate.apk
DEVICE="${SKYLIGHT_FRAME_ADB:-}"
LAUNCH=0

while [ $# -gt 0 ]; do
    case "$1" in
        --device) DEVICE="${2:-}"; shift 2 ;;
        --launch) LAUNCH=1; shift ;;
        -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [ -z "$DEVICE" ]; then
    count=$(adb devices | awk 'NR>1 && $2=="device"' | wc -l | tr -d ' ')
    if [ "$count" = "0" ]; then
        echo "no adb device. Connect one, or pass --device." >&2
        exit 1
    fi
    if [ "$count" != "1" ]; then
        echo "more than one adb device attached; name one with --device:" >&2
        adb devices | awk 'NR>1 && $2=="device" {print "  " $1}' >&2
        exit 1
    fi
    DEVICE=$(adb devices | awk 'NR>1 && $2=="device" {print $1}')
fi

sh () { adb -s "$DEVICE" shell "$@" 2>/dev/null | tr -d '\r'; }

[ -f "$APK" ] || { echo "==> $APK missing, building"; tools/build-frame-rotate.sh; }

echo "==> installing on $DEVICE"
adb -s "$DEVICE" install -r "$APK"

echo "==> granting WRITE_SETTINGS"
sh "appops set $PKG WRITE_SETTINGS allow" >/dev/null

# Read it back. `appops set` reports nothing on failure, so trusting it is how
# you end up with an app whose buttons quietly do nothing.
mode=$(sh "appops get $PKG WRITE_SETTINGS")
case "$mode" in
    *allow*) echo "    WRITE_SETTINGS: allow" ;;
    *)
        echo "FAILED: WRITE_SETTINGS is '${mode:-unreadable}', not allow." >&2
        echo "Grant it on the frame: Settings > Apps > Special app access >" >&2
        echo "Modify system settings > Rotate Frame." >&2
        exit 1 ;;
esac

echo "==> installed"
sh "pm list packages $PKG"

if [ "$LAUNCH" = "1" ]; then
    echo "==> launching"
    sh "monkey -p $PKG -c android.intent.category.LAUNCHER 1" >/dev/null
fi

echo
echo "Open \"Rotate Frame\" from the frame's app list."
