# Changelog

All notable changes to Nitro Fan for Linux are documented here.
This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.2.2]

### Added
- Secondary chassis/system temperature monitoring (`temp3_input`) with a 10-second rolling average (`sys_t`, `sys_avg`, cleared on suspend), displayed inside **Cooling details**.
- Opt-in two-stage CPU power step-down (`PowerMitigator`, `"power_mitigate": false` by default, menu toggle **Step down CPU power at ceiling**): Stage 1 sets `EPP=balance_power` at hardware ceiling; Stage 2 (after 30s) sets `no_turbo=1` and `EPP=power` (fallback `balance_power`), with rollback on partial write errors and 30s retry backoff.
- Crash guard (`nitrofan/guard.py`) recovery for `~/.config/nitro-fan/power-state.json` on crash/`SIGKILL`, restricting restored paths to `no_turbo` and `energy_performance_preference` under `sys_root/devices/system/cpu`.
- Regression tests covering `temp3_input` tracking, two-stage power step-down, partial-write rollback/backoff, suspend/quit recovery, and crash-guard path confinement.

### Changed
- Documented `temp3_input` monitoring, opt-in two-stage power step-down, crash-guard recovery, and default udev privilege boundaries in [docs/COOLING.md](docs/COOLING.md).
- Added `.agents/` to `.gitignore`.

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
