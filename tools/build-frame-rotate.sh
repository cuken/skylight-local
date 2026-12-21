#!/bin/bash
#
# Build the Rotate Frame APK (frame-rotate/).
#
#     tools/build-frame-rotate.sh              # -> build/frame-rotate.apk
#
# ## Why there is no Gradle here
#
# The app is one activity, one layout and no dependencies. A Gradle project for
# that would add a wrapper, a daemon, a plugin version to keep current and a
# multi-minute first build, to drive the same three tools this script calls
# directly: aapt2, javac + d8, apksigner. Keeping it flat means the only thing
# that can go stale is the SDK path.
#
# ## Signing
#
# Signed with a throwaway debug keystore generated on first run into build/.
# The frame installs it as an ordinary user app, so the signature only needs to
# be stable enough that upgrades verify against the previous install -- it is
# not the platform key, and this app deliberately does not need to be
# platform-signed the way the Skylight APK does (see tools/patch-apk.sh).
set -euo pipefail

cd "$(dirname "$0")/.."
SRC=frame-rotate
OUT=build
PKG=io.github.skylightlocal.framerotate

SDK="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-/opt/homebrew/share/android-commandlinetools}}"
BT_DIR="$SDK/build-tools"
[ -d "$BT_DIR" ] || { echo "no build-tools under $SDK — set ANDROID_SDK_ROOT" >&2; exit 1; }
# Highest installed build-tools rather than a pinned version, so a routine SDK
# update does not break the build.
BT="$BT_DIR/$(ls "$BT_DIR" | sort -V | tail -1)"

PLAT_DIR="$SDK/platforms"
PLATFORM="$PLAT_DIR/$(ls "$PLAT_DIR" | sort -V | tail -1)"
ANDROID_JAR="$PLATFORM/android.jar"
[ -f "$ANDROID_JAR" ] || { echo "no android.jar at $ANDROID_JAR" >&2; exit 1; }

# The homebrew SDK ships no JDK, and macOS has no system java -- but it does
# ship a /usr/bin/javac *stub* that exists and then refuses to run. So each
# candidate is tested by actually running it, not by testing for the file.
find_jdk () {
    local c
    for c in "${JAVA_HOME:+$JAVA_HOME/bin}" \
             "$(command -v javac 2>/dev/null | xargs -r dirname)" \
             /opt/homebrew/opt/openjdk/bin \
             /opt/homebrew/opt/openjdk@21/bin \
             /opt/homebrew/opt/openjdk@17/bin \
             "/Applications/Android Studio.app/Contents/jbr/Contents/Home/bin"; do
        [ -n "$c" ] || continue
        if [ -x "$c/javac" ] && "$c/javac" -version >/dev/null 2>&1; then
            echo "$c"
            return 0
        fi
    done
    return 1
}

JAVA_BIN=$(find_jdk) || {
    echo "no working JDK found (a /usr/bin/javac stub does not count)." >&2
    echo "install one with: brew install openjdk" >&2
    exit 1
}
export PATH="$JAVA_BIN:$PATH"
# d8 and apksigner are shell wrappers that resolve java through JAVA_HOME.
export JAVA_HOME="$(dirname "$JAVA_BIN")"

echo "sdk        : $SDK"
echo "build-tools: $(basename "$BT")"
echo "platform   : $(basename "$PLATFORM")"
echo "jdk        : $("$JAVA_BIN/javac" -version 2>&1)"
echo

rm -rf "$OUT/frame-rotate"
mkdir -p "$OUT/frame-rotate"/{res,gen,classes,dex}

echo "==> aapt2 compile"
"$BT/aapt2" compile --dir "$SRC/res" -o "$OUT/frame-rotate/res/resources.zip"

echo "==> aapt2 link"
"$BT/aapt2" link \
    -I "$ANDROID_JAR" \
    --manifest "$SRC/AndroidManifest.xml" \
    --java "$OUT/frame-rotate/gen" \
    -o "$OUT/frame-rotate/base.apk" \
    "$OUT/frame-rotate/res/resources.zip"

echo "==> javac"
# --release pins the bytecode level: a modern JDK defaults to class files newer
# than d8 will accept.
javac --release 17 \
    -classpath "$ANDROID_JAR" \
    -d "$OUT/frame-rotate/classes" \
    $(find "$SRC/java" "$OUT/frame-rotate/gen" -name '*.java')

echo "==> d8"
"$BT/d8" --lib "$ANDROID_JAR" \
    --output "$OUT/frame-rotate/dex" \
    $(find "$OUT/frame-rotate/classes" -name '*.class')

echo "==> package"
cp "$OUT/frame-rotate/base.apk" "$OUT/frame-rotate/unsigned.apk"
# `zip -j` so classes.dex lands at the archive root, where the runtime looks.
(cd "$OUT/frame-rotate/dex" && zip -q -j "../unsigned.apk" classes.dex)

echo "==> zipalign"
"$BT/zipalign" -f 4 "$OUT/frame-rotate/unsigned.apk" "$OUT/frame-rotate/aligned.apk"

KS="$OUT/frame-rotate-debug.keystore"
if [ ! -f "$KS" ]; then
    echo "==> generating debug keystore"
    keytool -genkeypair -v \
        -keystore "$KS" -storepass android -keypass android \
        -alias framerotate -keyalg RSA -keysize 2048 -validity 10000 \
        -dname "CN=Rotate Frame, OU=skylight-local, O=skylight-local, C=US" \
        >/dev/null
fi

echo "==> apksigner"
"$BT/apksigner" sign \
    --ks "$KS" --ks-pass pass:android --key-pass pass:android \
    --out "$OUT/frame-rotate.apk" \
    "$OUT/frame-rotate/aligned.apk"

"$BT/apksigner" verify --print-certs "$OUT/frame-rotate.apk" | head -2

echo
echo "built $OUT/frame-rotate.apk  ($(du -h "$OUT/frame-rotate.apk" | cut -f1))"
echo "install it with: tools/install-frame-rotate.sh"
