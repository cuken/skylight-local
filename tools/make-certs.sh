#!/usr/bin/env bash
#
# Mint a private CA and the server certificates skylight-local needs.
#
# The frame app talks to hostnames you don't own (app.ourskylight.com and
# friends). Your DNS sends those names to your server, and the server presents
# certificates for them signed by this CA. The frame trusts the CA either
# because tools/patch-apk.sh --ca bundled it into the app (no root needed), or
# because you copied it into the device's system trust store (root).
#
# Usage:
#   tools/make-certs.sh [out-dir] [web-hostname]
#
#   out-dir        where to write everything (default: ./certs)
#   web-hostname   optional name for the web app, e.g. skylight.home.arpa
#
# Output:
#   ca/ca.crt, ca/ca.key                         the CA. Keep ca.key private and
#                                                safe; no container ever sees it.
#   server/app.ourskylight.com.{crt,key}         the API
#   server/skylight-us-east-1.pushy.me.{crt,key} push (Caddy AND mosquitto)
#   server/launchdarkly.{crt,key}                feature flags (both hosts)
#   server/<web-hostname>.{crt,key}              the web app, if you named one
#
# Re-running keeps an existing CA and only issues leaf certificates that are
# missing, so you never have to re-patch the APK just because you added a name.

set -euo pipefail

OUT="${1:-./certs}"
WEB_HOST="${2:-}"
DAYS_CA=7300     # 20 years
DAYS_LEAF=3650   # 10 years. Android's validator doesn't apply the 398-day browser limit.

command -v openssl >/dev/null || { echo "openssl not found" >&2; exit 1; }
mkdir -p "$OUT/ca" "$OUT/server"
OUT="$(cd "$OUT" && pwd)"
CA_CRT="$OUT/ca/ca.crt"; CA_KEY="$OUT/ca/ca.key"
cd "$OUT/server"

if [ ! -f "$CA_KEY" ]; then
  echo "Creating CA…"
  openssl req -x509 -newkey rsa:4096 -sha256 -days "$DAYS_CA" -nodes \
    -keyout "$CA_KEY" -out "$CA_CRT" \
    -subj "/O=skylight-local/CN=skylight-local private CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" 2>/dev/null
  chmod 600 "$CA_KEY"
else
  echo "Using existing CA in $OUT"
fi

# leaf <file-stem> <dns-name> [<dns-name>...]
leaf() {
  local stem="$1"; shift
  if [ -f "$stem.crt" ]; then echo "  $stem.crt exists, skipping"; return; fi
  local san="" n
  for n in "$@"; do san="${san:+$san,}DNS:$n"; done
  openssl req -newkey rsa:2048 -nodes -keyout "$stem.key" -out "$stem.csr" \
    -subj "/CN=$1" 2>/dev/null
  openssl x509 -req -in "$stem.csr" -CA "$CA_CRT" -CAkey "$CA_KEY" -set_serial "0x$(openssl rand -hex 16)" \
    -out "$stem.crt" -days "$DAYS_LEAF" -sha256 -extfile <(printf '%s\n' \
      "basicConstraints=critical,CA:FALSE" \
      "keyUsage=critical,digitalSignature,keyEncipherment" \
      "extendedKeyUsage=serverAuth" \
      "subjectAltName=$san") 2>/dev/null
  rm -f "$stem.csr"
  chmod 644 "$stem.crt"; chmod 600 "$stem.key"
  echo "  $stem.crt  ($san)"
}

echo "Issuing server certificates…"
leaf app.ourskylight.com            app.ourskylight.com
leaf skylight-us-east-1.pushy.me    skylight-us-east-1.pushy.me
leaf launchdarkly                   clientsdk.launchdarkly.com clientstream.launchdarkly.com
[ -z "$WEB_HOST" ] || leaf "$WEB_HOST" "$WEB_HOST"

HASH="$(openssl x509 -inform PEM -subject_hash_old -noout -in "$CA_CRT")"
cat <<EOF

Done. Next:
  * Patch the APK so it trusts this CA:
      tools/patch-apk.sh --ca $CA_CRT com.skylight.apk
  * Or, on a rooted device, install it as a system CA named $HASH.0
    (see docs/SETUP.md, "Option B").
  * mosquitto runs as uid 1000 and must be able to read the pushy key:
      sudo chown 1000:1000 $OUT/server/skylight-us-east-1.pushy.me.*
EOF
