# reference/ — what the device actually does

Everything here is **observed**, not designed. When this repo and your intuition
disagree about the wire format, this directory wins.

| file | what it is |
|---|---|
| `API-REFERENCE.md` | the `hq/` endpoints, as seen |
| `api-schemas.json` | the client's own request/response serialisers |
| `captures/README.md` | how the (unpublished) raw capture was taken, and its known gaps |
| `feature-bundles.json` | free vs Plus entitlement payloads, verbatim |
| `flags.json` | LaunchDarkly flag dump |
| `EMULATION-PROFILE.md` | the AVD that behaves like the device |

## The binaries live outside this repo

APKs and decompiled sources are **not committed** and never will be — they are
Skylight's copyrighted binaries. Pull the APK off a frame you own
(`adb shell pm path com.skylight`, then `adb pull`), patch it with
`tools/patch-apk.sh`, and decompile it yourself with jadx if you want to read
the client.

**There is no firmware image.** The eMMC reports `Read Secure Mode: enabled` and
everything outside the bootloader region reads back as `0xCC` filler. It is also
beside the point: Skylight ships updates as **APK pushes** via
`hq/status_reports`, not OS images, so the APKs *are* the shipped software.

## Reading the client is often faster than reading captures

The generated kotlinx serializers are the contract the device enforces, and a
capture only shows you the cases that happened to occur:

```
<your-jadx-output>/sources/com/skylight/source/network/features/<area>/models/response/
```

- **Presence** — `.k("field", true)` optional, `.k("field", false)` **required**
- **Nullability** — in `childSerializers()`, `ev.a.c(x)` is **nullable**; a bare
  serializer (`s2Var`, `i.f20450a`, `Foo$$serializer.INSTANCE`) is **not**

A field can be optional *and* reject `null` — so a missing thing must be an
**absent key**, never `{"data": null}`. One bad value fails the **whole list**,
not one row, which surfaces as a blank screen or "Couldn't save changes" even
though the server returned 200 and committed. That has cost real hours; see
`routers/meals.py::_rel_required` for a worked example.
