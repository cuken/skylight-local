#!/usr/bin/env bash
#
# Patch the Skylight frame app (com.skylight) so it installs and runs on
# ordinary Android hardware, and optionally so it trusts your private CA.
#
# This script does not contain or download the app. You supply the APK, pulled
# from a Skylight frame you own (see docs/SETUP.md, "Get the APK").
#
# Tested against com.skylight 26.20.0 (versionCode 22909). The smali edits
# target an obfuscated class name (ns/h), so a different build will almost
# certainly need different edits; the script refuses one unless you pass --force.
#
# What it changes:
#
#   1. Manifest:
#      - removes android:sharedUserId="android.uid.system". On a real frame the
#        app is platform-signed and runs as the system user. Nobody else can
#        reproduce that signature, so it has to go or the APK will not install
#        (INSTALL_FAILED_SHARED_USER_INCOMPATIBLE).
#      - adds USE_EXACT_ALARM. On Android 14+ the app's exact-alarm call is
#        denied by default for sideloaded apps and the failure is swallowed into
#        a silent self-kill (looks like a SIGKILL loop with no crash log). This
#        permission is granted at install and fixes it without root or adb.
#
#   2. ns/h.smali (WifiConnectionStatusSource), three edits:
#      a. getNetworkId() is redacted to -1 for any app without privileged Wi-Fi
#         access, so the app could never see itself as connected and sat on
#         "Connect to Wi-Fi" forever. The generated check is
#           const/4 v3, -0x1 ; if-ne v1, v3, :connected
#         Comparing against -0x2 instead makes "connected" always win.
#      b. isWifiEnabled() forced to true.
#      c. The TRANSPORT_WIFI requirement on its NetworkRequest is dropped, so
#         an Ethernet-only device can satisfy it.
#
#   3. Optional, with --ca: bundles your CA certificate in the APK and adds a
#      network_security_config that trusts it (plus the system store). This is
#      what lets an unrooted device talk to your server: without it the app
#      trusts only the system CA store, and writing to that needs root.
#      --trust-user-cas additionally trusts CAs installed through Settings.
#
# Requires: apktool, a JDK (keytool), Android build-tools (zipalign, apksigner),
#           python3.
#
# Usage:
#   tools/patch-apk.sh [options] <com.skylight.apk>
#
# Options:
#   -o, --output FILE      output APK (default: skylight-patched.apk)
#   --ca FILE              PEM CA certificate to bundle and trust
#   --trust-user-cas       also trust user-installed CAs
#   --keystore FILE        signing keystore (default: ~/.android/debug.keystore,
#                          created if missing)
#   --ks-pass PASS         keystore password (default: android)
#   --ks-alias ALIAS       key alias (default: androiddebugkey)
#   --key-pass PASS        key password (default: same as --ks-pass)
#   --force                patch even if the version isn't 26.20.0
#
# KEEP YOUR KEYSTORE. Android will not upgrade an app whose signing key changed.
# A new key means uninstalling first, which wipes the app's data and un-pairs
# the frame from your server.

set -euo pipefail

EXPECTED_VERSION_CODE=22909
EXPECTED_VERSION_NAME=26.20.0

OUT="skylight-patched.apk"
CA=""
TRUST_USER=0
KS="${HOME}/.android/debug.keystore"
KS_PASS="android"
KS_ALIAS="androiddebugkey"
KEY_PASS=""
FORCE=0
IN=""

usage() { sed -n '3,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    -o|--output)      OUT="$2"; shift 2 ;;
    --ca)             CA="$2"; shift 2 ;;
    --trust-user-cas) TRUST_USER=1; shift ;;
    --keystore)       KS="$2"; shift 2 ;;
    --ks-pass)        KS_PASS="$2"; shift 2 ;;
    --ks-alias)       KS_ALIAS="$2"; shift 2 ;;
    --key-pass)       KEY_PASS="$2"; shift 2 ;;
    --force)          FORCE=1; shift ;;
    -h|--help)        usage 0 ;;
    -*)               echo "unknown option: $1" >&2; usage 1 ;;
    *)                IN="$1"; shift ;;
  esac
done
[ -n "$IN" ] || usage 1
[ -f "$IN" ] || { echo "no such file: $IN" >&2; exit 1; }
[ -z "$CA" ] || [ -f "$CA" ] || { echo "no such CA file: $CA" >&2; exit 1; }
: "${KEY_PASS:=$KS_PASS}"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

# ---- find the tools ---------------------------------------------------------
# PATH first, then the usual SDK locations (Linux, macOS, Homebrew).
find_build_tool() {
  local name="$1" dir hit
  if command -v "$name" >/dev/null 2>&1; then command -v "$name"; return; fi
  for dir in "${ANDROID_HOME:-}" "${ANDROID_SDK_ROOT:-}" "$HOME/Android/Sdk" \
             "$HOME/Library/Android/sdk" /opt/homebrew/share/android-commandlinetools \
             /usr/local/share/android-commandlinetools /usr/lib/android-sdk; do
    [ -n "$dir" ] && [ -d "$dir/build-tools" ] || continue
    hit="$(ls -d "$dir"/build-tools/*/ 2>/dev/null | sort -V | tail -1)"
    if [ -n "$hit" ] && [ -x "$hit$name" ]; then echo "$hit$name"; return; fi
  done
}

# macOS ships /usr/bin/java and keytool stubs that fail without a JDK, so test
# that java actually runs, and fall back to common JDK locations.
if ! java -version >/dev/null 2>&1; then
  for jh in "${JAVA_HOME:-}" /opt/homebrew/opt/openjdk /usr/local/opt/openjdk /usr/lib/jvm/default-java; do
    if [ -n "$jh" ] && [ -x "$jh/bin/java" ]; then export JAVA_HOME="$jh" PATH="$jh/bin:$PATH"; break; fi
  done
fi
java -version >/dev/null 2>&1 || die "no working Java found: install a JDK or set JAVA_HOME"
command -v apktool >/dev/null || die "apktool not found (https://apktool.org)"
command -v keytool >/dev/null || die "keytool not found (install a JDK)"
command -v python3 >/dev/null || die "python3 not found"
ZIPALIGN="$(find_build_tool zipalign)";   [ -n "$ZIPALIGN" ]  || die "zipalign not found: install Android build-tools or set ANDROID_HOME"
APKSIGNER="$(find_build_tool apksigner)"; [ -n "$APKSIGNER" ] || die "apksigner not found: install Android build-tools or set ANDROID_HOME"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
WORK="$TMP/apk"

# ---- decode and check the version -------------------------------------------
say "Decoding $(basename "$IN")…"
apktool d -f -o "$WORK" "$IN" >/dev/null

read -r VCODE VNAME < <(python3 - "$WORK/apktool.yml" <<'PY'
import re, sys
s = open(sys.argv[1]).read()
code = re.search(r"versionCode:\s*'?(\d+)", s)
name = re.search(r"versionName:\s*'?([^'\n]+)", s)
print(code.group(1) if code else "?", name.group(1).strip() if name else "?")
PY
)
echo "  version $VNAME ($VCODE)"
if [ "$VCODE" != "$EXPECTED_VERSION_CODE" ]; then
  [ "$FORCE" = 1 ] || die "Expected $EXPECTED_VERSION_NAME ($EXPECTED_VERSION_CODE). The patch targets that build; pass --force to try anyway."
  echo "  --force: continuing with an untested version"
fi

# ---- 1. manifest ------------------------------------------------------------
say "Patching the manifest (sharedUserId, exact-alarm permission)…"
python3 - "$WORK/AndroidManifest.xml" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read()

# (a) remove the system-only sharedUserId so the APK installs off-frame.
out = re.sub(r'\s*android:sharedUserId="[^"]*"', '', s, count=1)
print("  sharedUserId removed" if s != out else "  sharedUserId (not present)")

# (b) declare USE_EXACT_ALARM. On Android 14+ SCHEDULE_EXACT_ALARM is denied
#     by default for sideloaded apps, and the app calls AlarmManager.setExact()
#     during cache prewarm right after the calendar opens; the resulting
#     SecurityException is swallowed and turned into a silent self-kill, so the
#     app appears to be SIGKILLed every few seconds with no crash log. This
#     permission is granted at install without a prompt and satisfies the call.
perm = ('    <uses-permission '
        'android:name="android.permission.USE_EXACT_ALARM"/>\n')
if 'android.permission.USE_EXACT_ALARM' in out:
    print("  USE_EXACT_ALARM (already present)")
else:
    m = re.search(r'(<uses-permission\b)', out)
    if m:                                   # insert before the first permission
        out = out[:m.start()] + perm + out[m.start():]
    else:                                   # or right after <manifest ...>
        out = re.sub(r'(<manifest\b[^>]*>\s*)', r'\1' + perm, out, count=1)
    print("  USE_EXACT_ALARM added")

open(p, "w").write(out)
PY

# ---- 2. Wi-Fi gate ----------------------------------------------------------
say "Patching the Wi-Fi checks…"
SMALI="$(find "$WORK" -path '*/ns/h.smali' | head -1)"
[ -n "$SMALI" ] || die "ns/h.smali not found: this isn't the build the patch was written for"

python3 - "$SMALI" <<'PY'
import sys
p = sys.argv[1]
lines = open(p).read().split("\n")

# (a) getNetworkId() == -1 -> compare against -2 so "connected" always wins
i = next(i for i, l in enumerate(lines) if "getNetworkId()I" in l)
c = next(j for j in range(i, i + 16) if "const/4" in lines[j] and "-0x1" in lines[j])
lines[c] = lines[c].replace("-0x1", "-0x2")
print(f"  getNetworkId compare -> {lines[c].strip()}")

# (b) force isWifiEnabled() true
w = next(i for i, l in enumerate(lines) if "isWifiEnabled()Z" in l)
m = next(j for j in range(w, w + 8) if "move-result" in lines[j])
reg = lines[m].strip().split()[-1]
indent = " " * (len(lines[m]) - len(lines[m].lstrip()))
lines.insert(m + 1, f"{indent}const/4 {reg}, 0x1")
print(f"  isWifiEnabled -> always true ({reg})")

# (c) drop the TRANSPORT_WIFI constraint. Safe to delete both lines: the
#     register already holds the builder from the preceding addCapability.
try:
    t = next(i for i, l in enumerate(lines) if "addTransportType" in l)
    j = t + 1
    while lines[j].strip() == "" or lines[j].strip().startswith(".line"):
        j += 1
    assert "move-result-object" in lines[j]
    for k in sorted([t, j], reverse=True):
        del lines[k]
    print("  TRANSPORT_WIFI requirement removed")
except StopIteration:
    print("  (no addTransportType: already absent)")

open(p, "w").write("\n".join(lines))
PY

# ---- 3. trust your CA -------------------------------------------------------
if [ -n "$CA" ]; then
  say "Bundling your CA and a network_security_config…"
  mkdir -p "$WORK/res/raw" "$WORK/res/xml"
  if command -v openssl >/dev/null 2>&1; then
    openssl x509 -in "$CA" -outform PEM -out "$WORK/res/raw/skylight_local_ca.pem" \
      || die "$CA is not a PEM certificate"
    echo "  $(openssl x509 -in "$CA" -noout -subject)"
  else
    cp "$CA" "$WORK/res/raw/skylight_local_ca.pem"
  fi
  USER_LINE=""
  [ "$TRUST_USER" = 1 ] && USER_LINE='            <certificates src="user" />'
  cat > "$WORK/res/xml/skylight_local_network_security_config.xml" <<XML
<?xml version="1.0" encoding="utf-8"?>
<!-- Added by skylight-local tools/patch-apk.sh -->
<network-security-config>
    <base-config>
        <trust-anchors>
            <certificates src="system" />
            <certificates src="@raw/skylight_local_ca" />
${USER_LINE}
        </trust-anchors>
    </base-config>
</network-security-config>
XML
  python3 - "$WORK/AndroidManifest.xml" <<'PY'
import re, sys
p = sys.argv[1]; s = open(p).read()
attr = 'android:networkSecurityConfig="@xml/skylight_local_network_security_config"'
if "android:networkSecurityConfig=" in s:
    s = re.sub(r'android:networkSecurityConfig="[^"]*"', attr, s, count=1)
    print("  replaced the existing networkSecurityConfig")
else:
    s = re.sub(r"<application\b", "<application " + attr, s, count=1)
    print("  networkSecurityConfig added")
open(p, "w").write(s)
PY
fi

# ---- rebuild, align, sign ---------------------------------------------------
say "Rebuilding…"
apktool b -f -o "$TMP/out.apk" "$WORK" >/dev/null

if [ ! -f "$KS" ]; then
  [ "$KS" = "${HOME}/.android/debug.keystore" ] || die "keystore not found: $KS"
  say "Creating $KS (back this file up)…"
  mkdir -p "$(dirname "$KS")"
  keytool -genkeypair -keystore "$KS" -storepass android -alias androiddebugkey \
    -keypass android -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=Android Debug,O=Android,C=US" >/dev/null 2>&1
fi

say "Aligning and signing…"
"$ZIPALIGN" -f -p 4 "$TMP/out.apk" "$TMP/aligned.apk"
"$APKSIGNER" sign --ks "$KS" --ks-pass "pass:$KS_PASS" --ks-key-alias "$KS_ALIAS" \
  --key-pass "pass:$KEY_PASS" --out "$OUT" "$TMP/aligned.apk" 2>&1 | grep -v '^WARNING' || true
"$APKSIGNER" verify "$OUT" >/dev/null || die "signature check failed"

say "Done: $OUT"
cat <<EOF
Install it with:
  adb install -g --no-incremental $OUT
(uninstall com.skylight first if it was signed with a different key)
EOF
