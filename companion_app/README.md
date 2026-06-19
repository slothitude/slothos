# SlothOS Companion App

Godot 4.5 Android app that acts as a Bluetooth relay between the
RG35XX H device and the internet / Lappy. The device connects to the
phone over Bluetooth SPP (RFCOMM channel 3); the phone runs HTTP
requests, GPS lookups, and Ollama relay calls on the device's behalf,
returning results over the same BT channel.

This is **Phase A** of the SlothOS pen-test handheld build. See the
plan in `../` for the full architecture.

## What it does

- Connects to the device's SPP server (channel 3, paired).
- Forwards `http_get` / `http_post` requests and replies with
  `http_response`.
- Answers `gps_request` with `gps_response` (lat / lng / accuracy).
- Forwards `lappy_relay` calls to Lappy (default 192.168.0.33:11434
  for Ollama, :8444 for the ROM server).
- Logs every relayed request in a scrolling panel for owner
  oversight — the companion is a network bridge, not a remote shell.

## Build

### Prerequisites

- Godot 4.5 (editor + templates).
- Android Studio or standalone Gradle + Android SDK 34.
- A debug and/or release keystore (see below).

### 1. Install Android build template

In the Godot editor with this project open:
`Project → Install Android Build Template`. This creates
`android/build/` in the project.

### 2. Drop in the Java plugin

Copy the plugin sources into the build template's source tree:

```bash
cp -r plugin/android/src/main/java/com \
    android/build/src/main/java/
cp plugin/android/src/main/AndroidManifest.xml \
    android/build/src/main/AndroidManifest.plugin.xml
# Merge the plugin manifest's permissions into the template's
# AndroidManifest.xml (or just append).
```

Add the plugin dependency to `android/build/build.gradle`:

```gradle
dependencies {
    // ... existing deps ...
    compileOnly "org.godotengine:godot:4.5.0"
}
```

### 3. Keystore

Generate one (one-time):

```bash
keytool -keyalg RSA -genkeypair -alias slothos \
    -keystore slothos-debug.keystore -storepass slothos \
    -keypass slothos -validity 10000 -dname "CN=SlothOS"
```

Then in Godot: `Project → Export → Android (APK) → Keystore → Debug`
→ browse to the keystore, enter the password.

### 4. Export

`Project → Export → Android (APK) → Export Project`. The APK lands in
`export/SlothOSCompanion.apk`. Side-load onto the phone:

```bash
adb install -r export/SlothOSCompanion.apk
```

## Use

1. On the phone's Bluetooth settings, pair the SlothOS device (PIN is
   auto-approved by the device's `BluezAgent.py`).
2. Open the companion app. Enter the device's BDADDR
   (`bluetoothctl devices` on the device prints it).
3. Tap **Connect**. The status icon turns green.
4. Verify from the device:

   ```bash
   ssh root@192.168.0.77 "echo '{\"id\":\"t1\",\"type\":\"http_get\",\"url\":\"https://ifconfig.me\"}' | python3 /usr/local/slothos/bt_gamepad/spp_send.py"
   ```

   Expected: the phone logs `[RX] http_get id=t1`, makes the request
   over mobile data, and the device prints the phone's mobile IP.

## Risk notes

The Android plugin model in Godot 4 has changed several times (4.0,
4.2, 4.4, 4.5). If the plugin does not register (the companion shows
"plugin not available"), verify:

- The plugin's meta-data block in `AndroidManifest.xml` is present in
  the **merged** manifest (check `android/build/AndroidManifest.xml`
  after Godot's gradle build).
- `SlothOSPluginEntry` is in the final APK
  (`unzip -l SlothOSCompanion.apk | grep SlothOSPluginEntry`).
- The Godot version matches `compileOnly "org.godotengine:godot:X.Y.Z"`
  in `plugin/android/build.gradle`.

The GDScript side degrades to a mock mode if the plugin is missing, so
the UI is testable in the Godot editor on desktop.
