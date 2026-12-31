# Changelog

All notable changes to Nitro Fan for Linux are documented here.
This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.2.1]

### Added
- Crash guard process that returns the fans to the firmware if the app crashes or is killed.
- Automated tag-triggered GitHub Release workflow (`.github/workflows/release.yml`) validating tag, `__version__`, and changelog notes before publishing.

### Fixed
- An unexpected error no longer ends heat protection silently: both fans go to Max and the app keeps running.
- The suspend/resume reset now works: the clock includes time spent suspended.
- The fan pictures are drawn again: the window used a GTK scaling filter name that does not exist.
- CI now checks the shell syntax of `uninstall.sh`, not only `install.sh`.

## [0.2.0]

### Added
- Opt-in **Smart** cooling engine (`Balanced` and `Cool` profiles) with firmware idle handoff, 10-second rolling temperature average, predictive `dT/dt` slope lead, CPU/GPU cross-coupling, gradual ramp-up/down limits (`+12%` / `-8%` per tick), cooldown hold, suspend/resume reset, and a hardware-ceiling indicator.
- **Low-memory mode** toggle in the window menu (`"low_memory": true` in `settings.json`): pauses fan-wheel animation immediately and switches GTK to `GSK_RENDERER=cairo` on next launch so NVIDIA/Vulkan GL drivers are not loaded.
- Transparent live fan state and decision details in the window, plus **Hide to tray (keeps running)** and clarified **Quit app (return fans to firmware)** wording.
- `hwmon` path caching in `nitrofan/core.py` (with automatic invalidation on renumber/reload).
- Algorithm documentation in [docs/COOLING.md](docs/COOLING.md).
- Tray D-Bus unit tests in [tests/test_tray.py](tests/test_tray.py).
- GitHub issue templates (`.github/ISSUE_TEMPLATE/`), PR template (`.github/PULL_REQUEST_TEMPLATE.md`), and expanded `.gitignore`.

### Changed
- Renamed **Auto** to **Firmware** across the app and docs to reflect that it delegates control to laptop firmware.
- Hardened `install.sh` (dual-fan verification for `pwm1_enable` and `pwm2_enable`, upgrade backup/rollback, isolated `-I` dependency check, `acer[-_]wmi` conflict warning) and `uninstall.sh` (stopping running process, guarded `initrd` check, config/autostart reminder).
- Hardened `data/70-nitro-fan.rules` to scope permissions safely to `acer` hwmon PWM files for the `sudo` group.
- Improved accessibility and light-theme contrast in the GTK UI.
- Hardened CI (`.github/workflows/ci.yml`) with SHA-pinned actions, `persist-credentials: false`, timeouts, Python 3.12/3.14 core test matrix, system `gi` tray tests, shell/desktop/udev checks.

### Fixed
- Guarded tray D-Bus property lookups and unknown menu entry callbacks in `nitrofan/tray.py`.

## [0.1.0]

### Added
- Initial prototype using the in-kernel `acer_wmi` driver (`predator_v4=1 force_caps=0x1c00`).
- Per-fan **Firmware** (then called Auto), **Custom** (30–100%), and **Max** controls with live temperature/RPM readout and 5-minute graph.
- System tray icon via StatusNotifierItem/dbusmenu and optional login autostart.
- Thermal safety overrides (85°C sustained heat, blind sensor, write failure) and fake-`/sys` unit tests.
