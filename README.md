# MacIsland Notch

Enable Apple’s native Dynamic Island and adapt it to a MacBook’s physical notch. MacIsland Notch patches `MenuBarAgent` and stock HUD providers in memory—with outward-rounded shoulders, proper camera clearance, and full native restoration on external monitors—without adding a separate overlay app or modifying system binaries.

## Supported features

### Compact Notch & Dual-Activity Mitosis

Adapts Apple’s native `CenterHUD` around the physical camera housing while preserving Apple’s liquid mitosis and absorption spring transitions when a second background activity splits out (`noObstruction`) or merges back in.

<p align="center">
  <img src="docs/images/compact-notch.png" width="620" alt="Compact Dynamic Notch wrapping a live activity around the MacBook camera cutout" />
  <br />
  <img src="docs/images/dual-activity-mitosis.png" width="620" alt="Dual-activity mitosis with primary notched island and detached circular secondary bubble" />
</p>

### Now Playing (`MediaRemoteUIService`)

Keeps Apple’s native controls and artwork while aligning album art, metadata, audio waveform, and scrubber cleanly around and below the camera cutout.

<p align="center">
  <img src="docs/images/music-now-playing.png" width="620" alt="Expanded Now Playing platter inside the MacBook Dynamic Notch" />
</p>

### Clock (`ClockAngel`)

Widens expanded Timer, Alarm, and Stopwatch platters (`522pt`) so dual controls and multi-hour `H:MM:SS` countdowns fit without clipping.

<p align="center">
  <img src="docs/images/clock-timer.png" width="620" alt="Expanded Clock timer countdown with left-wing controls and unclipped H:MM:SS digits" />
</p>

### Live Activities & iPhone Continuity (`ActivityUIServices`)

Upgrades shrunken floating-pill Live Activities to full notched width (`470pt` at `1.0x` scale) on the built-in display while restoring stock geometry on external displays.

<p align="center">
  <img src="docs/images/live-activity.png" width="620" alt="Expanded iPhone Continuity Live Activity rendered at full notched wing width" />
</p>

### System HUDs, Battery Banners, Screen Recording & Hosted Notifications

Preserves native widths for Volume/Brightness HUDs (`309pt`), widens `ControlCenter` charging (`220pt`) and low-battery (`300pt`) banners to wrap cleanly around the camera housing, expands Screen Recording (`screencaptureui`) Live Activities to `420pt` at native height so elapsed time and Stop fit cleanly on opposite sides of the notch, lifts `HostedSceneMetricsMaximumContentWidth` to Apple's full wing budget (`569pt` on a `220pt` notch) for wide compact/expanded banners such as AirPods, and keeps `AirDropUI` incoming share cards snug (`274pt`) with top previews pushed below the camera cutout.

<p align="center">
  <img src="docs/images/system-hud.png" width="620" alt="Native macOS Brightness HUD inside the Dynamic Notch" />
</p>

### Multi-Display Spotlight (`Campo` / `Siri AI`)

Uses Apple’s hardware Dynamic Island path on displays with a notch while keeping Spotlight detached and normal on external monitors. Top-edge clicks on the flat upper pixel row are forwarded seamlessly into the island window.

## Requirements

- Apple Silicon MacBook with a notch (`arm64e` and `arm64e.x1` slices detected automatically)
- **macOS 27.3 / 27.4 beta, build `26C5035r`, `26C5047e`, `26C5056a`, `26C60`, `26D5036g`, or `26D5036l`** (other builds are rejected by default; pass `--allow-unverified` or set `MACISLAND_ALLOW_UNVERIFIED_BUILD=1` to opt in on an unverified build)
- Xcode / Apple developer tools with `arm64e` / `arm64e.x1` Swift compiler and macOS 27.2 SDK or later
- SIP debugging disabled (`csrutil enable --without debug` with `sudo DevToolsSecurity -enable` and `_developer` group membership, or `csrutil disable`; `amfi_get_out_of_my_way=0x1` is **not** required)

## Install

Run as your normal user (**without `sudo`**):

```bash
curl -fsSL https://raw.githubusercontent.com/aloedawn/MacIsland-Notch/main/install.sh | bash
```

The installer detects the active `arm64e` or `arm64e.x1` slice, builds and signs the libraries locally, then installs them under `~/Library/MacIsland`. It restarts `MenuBarAgent` and registers a per-user LaunchAgent named `com.macisland.loader`. It stops if the active slice is ambiguous or if it would overwrite unmanaged files.

The watcher listens for provider connections and checks again every 30 seconds. AirDrop and FaceTime get a 120-second grace period for their initial prompts. Automatic retries are limited to three attempts per component in 15 minutes, including after a menu bar restart.

The installer keeps the previous files in memory only while an upgrade is in progress. It writes an `installation.plist` receipt with file ownership information and the original values of the preferences it changes. This lets removal restore each affected preference domain, even if access to the MenuBar group changes between installs. A successful upgrade retires the legacy `notch-backup` directory when it contains only the old receipt. If it contains original user files, uninstall the old version first to restore them.

To test on an unverified macOS build (relying on runtime structural checks and the loader's 3-per-15-minute reapply cap; persisted for both the LaunchAgent and manual `loader.py` runs until reinstalled without it):

```bash
curl -fsSL https://raw.githubusercontent.com/aloedawn/MacIsland-Notch/main/install.sh | bash -s -- --allow-unverified
```

## Usage & Removal

Run diagnostics (including executable slice, SIP/LLDB, displays, providers, and live scene-audit flags), control scene-audit telemetry, check loader status, or manually reapply provider layouts:

```bash
/usr/bin/python3 ~/Library/MacIsland/loader.py --doctor
/usr/bin/python3 ~/Library/MacIsland/loader.py --audit enable   # or disable / status / clear
/usr/bin/python3 ~/Library/MacIsland/loader.py --status
/usr/bin/python3 ~/Library/MacIsland/loader.py --providers-only
```

Verify the local build without installing or changing preferences:

```bash
curl -fsSL https://raw.githubusercontent.com/aloedawn/MacIsland-Notch/main/install.sh | bash -s -- --check
```

Remove managed files and restore the original preference values with this command.

```bash
curl -fsSL https://raw.githubusercontent.com/aloedawn/MacIsland-Notch/main/install.sh | bash -s -- --uninstall
```

## Development

Edit the sources under `src/` and rebuild the single-file installer before committing. The loader delegates process discovery to `mi_processes.py`, retry limits and persistence to `mi_state.py`, monitoring to `mi_watch.py`, and scene analysis to `mi_diagnostics.py`.

```bash
python3 scripts/build_installer.py
python3 scripts/build_installer.py --check
python3 -m unittest discover -s tests
```

CI checks the installer and Python tests on Linux. The macOS job runs the portable Swift layout probe and isolated preference tests. The native framework probes also run locally on supported Apple Silicon builds.

`python3 scripts/validate_build.py` checks a candidate build. Adding `--live` authorizes a reinstall and interactive scene audit after the preflight and test gates. The audit reads only new records and restores the previous logging state. Applying support requires a passing report for the same build and commit.

## Credits

Based on [MakrSas/MacIsland](https://github.com/MakrSas/MacIsland/tree/a54047f69eceb4eaabd4f80034166fe23c8a0e7e) (`a54047f69eceb4eaabd4f80034166fe23c8a0e7e`) with upstream native discovery credited to [@itspdfu](https://x.com/itspdfu). Not affiliated with Apple. Loader safety and NSScreen signature checks were informed by [mtaipan/MacIsland](https://github.com/mtaipan/MacIsland/commit/918774cd924bd8192346932299e1b96b66a177ab), [lovefromrimu/Notch2Island](https://github.com/lovefromrimu/Notch2Island), and [ljmng7/DynamicEnabler](https://github.com/ljmng7/DynamicEnabler).


## License

[MIT + NO CLAUDE (MITNC-1.0)](LICENSE).
See [LICENSE-SCOPE.md](LICENSE-SCOPE.md) for third-party and upstream exclusions.
