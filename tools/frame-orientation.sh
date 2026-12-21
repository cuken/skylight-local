#!/bin/bash
#
# Turn the frame's display portrait or landscape (#199).
#
#     tools/frame-orientation.sh portrait            # 90°
#     tools/frame-orientation.sh portrait-flipped    # 270° — the other way up
#     tools/frame-orientation.sh landscape           # 0°
#     tools/frame-orientation.sh landscape-flipped   # 180°
#     tools/frame-orientation.sh flip                # turn the current one around
#     tools/frame-orientation.sh status
#     tools/frame-orientation.sh portrait --device 192.168.1.50:5555
#
# ## Why both portraits
#
# Which of 90° and 270° is "up" depends on how the panel is mounted, and there
# is no way to know from here — a frame turned the wrong way is upside down, not
# subtly off. `flip` exists because that is the actual moment of discovery: the
# screen comes on the wrong way up and the fix should be one word, not a table
# of degrees.
#
# ## Why this is two settings and not one
#
# `user_rotation` is only consulted while auto-rotate is **off**. A frame has no
# accelerometer, so auto-rotate can never resolve an orientation on its own and
# leaving it on would make the requested rotation silently do nothing. Both are
# set together, every time, so the result does not depend on what the device
# happened to be set to before.
#
# ## Why nothing here touches the app
#
# The Skylight app does not pin its orientation on a Pi. `OrientationEnforcerImpl`
# is gated on `SupportedDeviceFeatures.supportsEnforcingOrientation()`, which
# returns true only for `DeviceType.HQ_15_CALENDAR_2` — Skylight's own 15"
# hardware. On anything else it logs "Disabling orientation enforcer" and follows
# the system. Nothing in the manifest pins it either. So this is a system
# setting, not an APK patch, and it keeps working across app updates.
#
# ## Touch follows the display by itself
#
# Android transforms a touchscreen's coordinates by the display rotation when the
# device reports `OrientationAware: true`, which the panel on this frame does.
# There is no touch matrix to maintain, unlike the X11 answer to the same
# question. `status` prints the input viewport so that can be *seen* rather than
# believed.
#
# ## It survives a reboot
#
# `settings put system` writes through to
# `/data/system/users/0/settings_system.xml` with `preserve_in_restore="true"`,
# so the orientation is restored on boot with no init script or property.
set -u

DEVICE="${SKYLIGHT_FRAME_ADB:-}"
MODE=""

while [ $# -gt 0 ]; do
    case "$1" in
        portrait|portrait-flipped|landscape|landscape-flipped|flip|status)
            MODE="$1"; shift ;;
        --device) DEVICE="${2:-}"; shift 2 ;;
        -h|--help)
            sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [ -z "$MODE" ]; then
    echo "usage: $0 portrait|portrait-flipped|landscape|landscape-flipped|flip|status" >&2
    echo "       [--device <adb-target>]" >&2
    exit 2
fi

# One device attached is the common case and needing to name it every time is
# friction; more than one is ambiguous and guessing would rotate the wrong
# screen.
if [ -z "$DEVICE" ]; then
    count=$(adb devices | awk 'NR>1 && $2=="device"' | wc -l | tr -d ' ')
    if [ "$count" = "0" ]; then
        echo "no adb device. Connect one, or pass --device." >&2
        exit 1
    fi
    if [ "$count" != "1" ]; then
        echo "more than one adb device attached; name one with --device:" >&2
        adb devices | awk 'NR>1 && $2=="device" {print "  " $1}' >&2
        echo "  (or set SKYLIGHT_FRAME_ADB)" >&2
        exit 1
    fi
    DEVICE=$(adb devices | awk 'NR>1 && $2=="device" {print $1}')
fi

sh () { adb -s "$DEVICE" shell "$@" 2>/dev/null | tr -d '\r'; }

show_status () {
    local rot auto size
    rot=$(sh 'settings get system user_rotation')
    auto=$(sh 'settings get system accelerometer_rotation')
    size=$(sh 'wm size' | tail -1)
    case "$rot" in
        0) name="landscape (0°)" ;;
        1) name="portrait (90°)" ;;
        2) name="landscape, inverted (180°)" ;;
        3) name="portrait, inverted (270°)" ;;
        *) name="unknown" ;;
    esac
    echo "device        : $DEVICE"
    echo "orientation   : $name  [user_rotation=$rot]"
    echo "auto-rotate   : $auto  (0 = locked, which is what lets user_rotation apply)"
    echo "$size"
    # The input viewport is the honest answer to "is touch aligned?" — it is what
    # the framework actually applies to the digitizer's coordinates.
    sh 'dumpsys input' | grep -E "Viewport INTERNAL" | head -1 \
        | sed 's/^ */viewport      : /'
    sh 'dumpsys input' | grep -E "OrientationAware" | head -1 \
        | sed 's/^ */touch aware   : /'
}

if [ "$MODE" = "status" ]; then
    show_status
    exit 0
fi

case "$MODE" in
    landscape)         WANT=0 ;;
    portrait)          WANT=1 ;;
    landscape-flipped) WANT=2 ;;
    portrait-flipped)  WANT=3 ;;
    flip)
        # Turn the current orientation 180°, keeping portrait portrait and
        # landscape landscape. `0<->2` and `1<->3`.
        now=$(sh 'settings get system user_rotation')
        case "$now" in
            0) WANT=2 ;; 1) WANT=3 ;; 2) WANT=0 ;; 3) WANT=1 ;;
            *) echo "cannot read the current rotation (got ${now:-nothing})" >&2
               exit 1 ;;
        esac
        ;;
esac

echo "setting $MODE on $DEVICE …"
sh "settings put system accelerometer_rotation 0" >/dev/null
sh "settings put system user_rotation $WANT" >/dev/null

# Rotation is applied asynchronously by the window manager; read back rather
# than announce success on the strength of having asked for it.
for _ in 1 2 3 4 5 6 7 8; do
    sleep 1
    got=$(sh 'settings get system user_rotation')
    [ "$got" = "$WANT" ] && break
done

if [ "${got:-}" != "$WANT" ]; then
    echo "FAILED: user_rotation is ${got:-unreadable}, wanted $WANT" >&2
    exit 1
fi

echo
show_status
