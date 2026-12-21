# tools

Scripts that aren't part of the server itself. Each one's header comment is the
detailed documentation.

| | |
|---|---|
| `patch-apk.sh` | Patch your copy of the Skylight frame app so it installs on ordinary Android, optionally bundling your CA. See below. |
| `make-certs.sh` | Create a private CA and certificates for every hostname the frame uses. See [docs/SETUP.md](../docs/SETUP.md). |
| `frame-orientation.sh` | Rotate the frame's display over adb. |
| `build-frame-rotate.sh` / `install-frame-rotate.sh` | Build and install **Rotate Frame**, a four-button app that rotates the display from the frame itself. |
| `dev-venv.sh` | Build a venv that matches CI (Python 3.12). Use one per checkout. |
| `dump_openapi.py` | Regenerate `openapi.json` after changing a route or model; then `cd web && bun run codegen`. A test fails if it drifts. |
| `setup-keycloak.py` | Configure a Keycloak realm for the web app (clients and roles). Only needed if you use OIDC sign-in. |
| `generate_holidays.py` | Regenerate `data/us_holidays.ics`. |
| `extract-web-api-client.py` | Research tool: list the API calls in a downloaded copy of Skylight's web bundle. |

## `patch-apk.sh`

```
tools/patch-apk.sh [--ca certs/ca/ca.crt] [--keystore my.keystore ...] [-o out.apk] com.skylight.apk
adb install -g --no-incremental out.apk
```

You supply `com.skylight.apk` 26.20.0 (versionCode 22909), pulled from a frame
you own: `adb pull $(adb shell pm path com.skylight | cut -d: -f2)`. The APK is
Skylight's software and is never committed here.

It makes these changes:

1. **Removes `sharedUserId="android.uid.system"`.** Otherwise the APK won't install
   (`INSTALL_FAILED_SHARED_USER_INCOMPATIBLE`), because only Skylight can sign with
   the platform key that user ID requires.
2. **Network-id check.** `WifiInfo.getNetworkId()` returns `-1` to apps without
   privileged Wi-Fi access, so the app never believes it is connected. The
   comparison constant becomes `-0x2`.
3. **Forces `isWifiEnabled()` to true.**
4. **Drops the `TRANSPORT_WIFI` requirement**, so Ethernet works.
5. **`--ca`:** bundles your CA and a `network_security_config` trusting it, so the
   device doesn't need root. `--trust-user-cas` also trusts CAs installed in Settings.

It needs apktool, a JDK, Android build-tools (`zipalign` and `apksigner`, found on
`PATH` or under `$ANDROID_HOME`), Python 3 and OpenSSL. It signs with
`~/.android/debug.keystore` unless you pass `--keystore`. **Keep that key:** a
different key forces an uninstall, which un-pairs the frame.

## `frame-orientation.sh`

```
tools/frame-orientation.sh status
tools/frame-orientation.sh portrait            # 90°
tools/frame-orientation.sh portrait-flipped    # 270°
tools/frame-orientation.sh landscape           # 0°
tools/frame-orientation.sh landscape-flipped   # 180°
tools/frame-orientation.sh flip                # turn the current one around
tools/frame-orientation.sh portrait --device 192.168.1.50:5555
```

This changes a system setting; the APK isn't touched. The app only enforces its own
orientation on Skylight's 15" hardware and follows the system everywhere else.
Touch rotates with the display, and the setting survives a reboot.

## `build-frame-rotate.sh` / `install-frame-rotate.sh`

```
tools/install-frame-rotate.sh --device 192.168.1.50:5555 --launch   # builds if needed
```

`build-frame-rotate.sh` drives `aapt2`, `javac`/`d8` and `apksigner` directly, with
no Gradle. The install script grants `WRITE_SETTINGS` through `appops` and checks
it worked. That's a special permission: declaring it does nothing, and `pm grant`
refuses it.
