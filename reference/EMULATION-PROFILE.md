# Skylight Calendar Max — emulation profile
Captured from live device `XXXXGA00XXXX`, 2026-08-06.

## Display  (the numbers that matter most)
| | |
|---|---|
| Physical resolution | **2560 x 1440** |
| Density | **320 dpi** (xhdpi, density=2.0) |
| **Logical layout size** | **1280 x 720 dp**  ← the UI is designed against this |
| Refresh | 60 Hz, single mode |
| Orientation | landscape native (`installOrientation ROTATION_0`, `rotation 0`) |
| Brightness | max 500 nits, default 0.398 |
| HDR | none |
| Flags | FLAG_SECURE, FLAG_SUPPORTS_PROTECTED_BUFFERS |

## SoC / system
| | |
|---|---|
| SoC | Rockchip **RK3566** (`ro.board.platform=rk356x`, `ro.hardware=rk30board`) |
| Cores | 4 (Cortex-A55) |
| RAM | **4 GB** (MemTotal 3,994,280 kB) |
| ABI list | `arm64-v8a,armeabi-v7a,armeabi` |
| Dalvik heap | 512m |
| OpenGL ES | **3.2** (`0x30002`, `ro.opengles.version=196610`) |
| Vulkan | level 1, compute supported |
| Android | **13 / API 33** |

## Identity props (spoof these for device checks)
```
ro.product.brand=rockchip
ro.product.name=rk3566_27_max
ro.product.device=rk3566_27_max
ro.product.model=MAX
ro.product.manufacturer=HUAQIN
ro.product.cpu.abi=arm64-v8a
ro.sf.lcd_density=320
ro.build.version.release=13
ro.build.version.sdk=33
ro.build.fingerprint=rockchip/rk3566_27_max/rk3566_27_max:13/TQ3C.230805.001.B2/skylightOS-rk3566_27_max-user-release-keys-eng.root.20250606.183149:user/release-keys
ro.build.version.incremental=skylightOS-rk3566_27_max-user-release-keys-eng.root.20250606.183149
ro.serialno=XXXXGA00XXXX
```

## Declared hardware features (59 total; notable)
`touchscreen` + `multitouch.distinct`, `screen.landscape` + `screen.portrait`,
`sensor.light` (drives auto-brightness), `sensor.accelerometer`,
`bluetooth` + `bluetooth_le`, `vulkan.level=1` + `vulkan.compute`,
`opengles.aep`, `reqGlEsVersion=0x30002`.

**Note:** `android.hardware.camera` (front + external) and `android.hardware.microphone`
ARE declared, despite the spec sheet saying the Max has neither. That's the ODM's generic
build declaring capability — the app can't rely on it, which is consistent with the
QR-handoff-to-phone pattern for Photo/Talk capture.

## AVD creation
```bash
export ANDROID_HOME=/path/to/android-sdk   # e.g. /opt/homebrew/share/android-commandlinetools on macOS
avdmanager create avd -n skylight_max \
  -k "system-images;android-33;google_apis;arm64-v8a" -d pixel_tablet

# then in ~/.android/avd/skylight_max.avd/config.ini:
hw.lcd.width=2560
hw.lcd.height=1440
hw.lcd.density=320
hw.ramSize=4096
hw.cpu.ncore=4
hw.keyboard=yes
hw.gpu.enabled=yes
hw.gpu.mode=host
hw.initialOrientation=landscape
hw.sensors.light=yes
hw.sensors.orientation=yes
hw.camera.back=none
disk.dataPartition.size=8G
```

## Installing the app on the emulator
`com.skylight` declares `sharedUserId="android.uid.system"` and is platform-signed
(`CN=Skylight, EMAILADDRESS=dev@skylightframe.com`, cert MD5
`5d481434de8d04bbec81995c293eab17`). A stock AVD has a different platform key, so a
straight install fails. Options:
1. **Patch + resign** — drop `sharedUserId`, set `android:debuggable="true"`, resign with
   a local key. Installs and runs, but system-privileged calls (PackageInstaller,
   watchdog hooks, lock-task) throw SecurityException. **Gives JDWP + Frida → plaintext
   TLS without rooting the real device.**
2. Use a rooted/AOSP image and push to `/system/priv-app` — still needs a matching
   platform signature for `android.uid.system`, so generally not worth it.

Expect it to reach the activation splash and stall there without a provisioned identity;
that's the known blocker, not a config problem.

## Prefer the `privileged` build for emulation
The R2 archive has two variants per version. `-privileged-release-` is offered when
`apk_signing_key_md5` matches; `-rooted-release-` otherwise. The privileged variant is
the closer match to a normal (non-rooted) Android environment.
