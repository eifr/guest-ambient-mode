# Guest Ambient DreamService (optional Android TV wrapper)

A tiny Kotlin Android TV app (no third-party dependencies) that registers a
native Android Daydream screensaver which simply hosts
`http://<pi-ip>:8000/tv` in a hardware-accelerated WebView.

Use this when you want:

- instant SSE-driven additions/removals (no playlist polling like Aerial Views)
- the full `/tv` UI: crossfades, Ken Burns, guest attribution, QR corner, clock
- a WebView cache disabled on the TV (`LOAD_NO_CACHE` + server `no-store`)

If you only need guest photos mixed into Aerial Views' 4K videos, use the
zero-code WebDAV path documented in the root README instead.

## Prerequisites

- Android SDK Platform 34 + Build Tools (Android Studio or command-line tools)
- JDK 17
- `adb` on your computer (Android platform-tools), TV and computer on the same LAN

> The scaffold is **not** compiled in this repository: no Android SDK is
> bundled. Open `tv-dreamservice/` in Android Studio, or run the Gradle commands
> below on a machine with the SDK installed (`ANDROID_HOME` / `local.properties`
> pointing at it).

## Build

The TV URL is baked in at build time via the `tvUrl` Gradle property:

```bash
cd tv-dreamservice

# No wrapper jar is committed. Generate one once if you don't have Gradle installed:
#   gradle wrapper --gradle-version 8.7

./gradlew -PtvUrl=http://192.168.1.50:8000/tv assembleDebug
# or: gradle -PtvUrl=http://192.168.1.50:8000/tv assembleDebug
```

If you omit `-PtvUrl`, the default is `http://192.168.1.50:8000/tv` — edit
`app/build.gradle.kts` or pass the property for your Pi's LAN IP/hostname.

Output: `app/build/outputs/apk/debug/app-debug.apk`

## Sideload and activate

Enable Developer options + USB/network debugging on the TV (Settings → System →
About → tap **Build** 7 times, then Settings → System → Developer options →
USB debugging). Note the TV's IP address.

```bash
adb connect 192.168.1.105:5555
adb install -r app/build/outputs/apk/debug/app-debug.apk

# Register as the system screensaver (Android TV / Google TV 12+)
adb shell settings put secure screensaver_components dev.guestambient.dream/.AmbientDreamService

# Verify
adb shell settings get secure screensaver_components
# -> dev.guestambient.dream/.AmbientDreamService

# Optional: time before the screensaver starts (ms). On Android TV 12+ the
# minimum accepted value is 360000 (6 minutes).
adb shell settings put system screen_off_timeout 600000
```

Test it: put the TV to sleep (or run
`adb shell am start -n dev.guestambient.dream/.AmbientDreamService` from a
debug context is not needed — use Settings → Screensaver preview if your
launcher shows one). Press **BACK** on the remote to dismiss the dream.

Revert to the stock screensaver:

```bash
adb shell settings delete secure screensaver_components
adb uninstall dev.guestambient.dream
```

## Notes

- Cleartext HTTP to the LAN is allowed via `res/xml/network_security_config.xml`.
  If your Pi is behind HTTPS (see root README), pass an `https://` URL and
  remove `usesCleartextTraffic` for stricter security.
- Android TV 14+ Chromecast/Google TV devices may use pairing-code ADB
  (`adb pair <ip>:<port>` then `adb connect <ip>:<port>`); see the root README.
- The screensaver only renders `/tv`; all privacy logic (ephemeral store, grace
  period purge, token refresh) stays on the Pi.
- TCL Google TV may additionally require enabling auto-launch for the app
  (`appops set dev.guestambient.dream AUTO_START allow` on Android 14+).
