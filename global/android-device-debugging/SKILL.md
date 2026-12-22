---
name: android-device-debugging
description: Debug an Android app on a physical device or emulator over adb without harming what is already installed. Covers checking what is on the device before an install, keeping one debug build and overwriting it, telling debug from signed release builds by the DEBUGGABLE flag, what data may be wiped, and reading logcat, exit reasons and the app's own telemetry files. Use before any adb install, uninstall, pm clear or on-device test run, and when reproducing or diagnosing an Android app's behavior on a device. Not for Android work that never touches a device, such as builds, unit tests or releases.
---

# android-device-debugging

The device is usually someone's own, with a signed release of the same app and real data on it. The rules below keep that safe and keep debug installs from piling up.

The project's `CLAUDE.md` or `AGENTS.md` comes first. It holds what this skill can't know: the application ids, the build flag for a debug build that sits beside a release, log tags, telemetry paths, and rules for reproducing its bugs. `<id>` below is an application id and `<prefix>` the part all of the project's ids share.

## 1. Pick the device

- `adb devices -l`. With more than one device, set `ANDROID_SERIAL=<serial>` for every command. `adb -s <serial>` isn't enough: Gradle's `install…`, `uninstall…` and `connected…AndroidTest` tasks don't see it and run on every connected device. If none is listed, or it says `unauthorized` or `offline`, ask the owner; don't restart things on the device.
- Serial numbers, device addresses and pairing codes are private. Keep them out of commits, PRs, issues and docs.

## 2. Look before you install

Do this before every install, including the ones a test run makes:

```sh
adb shell pm list packages <prefix>
adb shell dumpsys package <id> | grep -E '^ *(pkgF|f)lags=\['    # for each package listed
```

An app is a debug build when its flags include `DEBUGGABLE`, whatever its id. Without that flag, treat it as the signed release. Never decide from the id, the name or the icon: a debug build can sit under the base id, and a release under one that looks like a leftover.

## 3. One debug build, always overwritten

- Keep one debug build of the app on the device. Install with `adb install -r <apk>`, which replaces the one that is there. Never add a second beside it.
- Uninstall a debug build you find under any other id of the project (check the flag first), rather than keeping both.
- If the debug build can't share the release's id, use the build option the project has for that. Don't invent an `applicationIdSuffix` to get around an install error.
- The instrumentation APK (usually `<id>.test`) follows the same rule: one, matching the installed debug build. Uninstall a stale one.

When an install is refused:

| Error | Do |
|---|---|
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` (other signature) | Check the flag of the app that is there. A debug build: `adb uninstall <id>`, then install again. A release: stop, and build with the project's separate debug id. |
| `INSTALL_FAILED_VERSION_DOWNGRADE` | Over a debug build: `adb install -r -d <apk>`. Over a release: stop. |

Gradle's `connected…AndroidTest` tasks uninstall the app they tested when they finish, and `uninstall…` tasks remove it right away. Check which id they target before you run one.

## 4. Whose data it is

- **A debug build's data is disposable.** Clear it (`adb shell pm clear <id>`), overwrite it or lose it to an uninstall whenever a test needs that, without asking. Don't back it up, copy it aside or export it, and don't choose a slower approach because it keeps that data.
- **A signed release and its data belong to the user.** Never install over it, uninstall it, clear it, or change its settings. If a step seems to need that, stop and ask.

## 5. Collect evidence

Logcat, always bounded, so that a command ends:

```sh
adb logcat -d -v threadtime --pid="$(adb shell pidof -s <id>)"    # the running app, then exit
adb logcat -d -v threadtime -s <Tag>:V                            # one tag
adb logcat -d -b crash                                            # crashes, also of a process that is gone
timeout 60 adb logcat -v threadtime -T 1 -s <Tag>:V               # live, from now on, while you reproduce
```

- **Why the process died** (Android 11 and later): `adb shell dumpsys activity exit-info <id>`.
- **The app's own files**, on a debug build only: `adb shell run-as <id> ls files`, then `adb exec-out run-as <id> cat files/<name>`. A telemetry file the app keeps rewriting is often quicker to read than its log; read it a few times during the problem, not once after it.
- **More detail:** raise a library's log level in the debug build when the default hides the decision you are after, and revert that before you commit.
- Note the build, the steps and the time with every capture. Change one thing between two runs, and check that the problem still shows without your change before you call it fixed.

Logs can hold file names, addresses and account names. Quote only the lines that matter in a PR or issue.

## 6. When you're done

Leave the one debug build installed, stop any capture still running, and put back device settings you changed. Say in your report what is installed now, what you removed, and what you saw on the device as opposed to what only unit tests show.
