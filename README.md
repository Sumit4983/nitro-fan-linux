# Nitro Fan for Linux

Fan control for Acer Nitro laptops on Linux, using the `acer_wmi` driver already in the kernel.
No third-party kernel module, no raw embedded-controller writes, and Secure Boot stays on.

![Nitro Fan window](docs/screenshot.png)
*Screenshot currently shows the v0.1 layout until updated on a live desktop.*

- Live CPU/GPU temperature and fan RPM, with animated fans (animation speed is scaled down)
- Per-fan modes: **Firmware**, **Smart** (`Balanced` / `Cool`), **Custom** (30–100%), and **Max**,
  with quick shortcuts for both fans
- Five-minute temperature graph and live Smart decision details
- Remembers your settings and keeps running when you close the window, with a system tray icon to
  open it, switch modes, or quit. **Start at login** is in the window menu (off by default) and
  writes `~/.config/autostart/io.github.sumit4983.NitroFan.desktop`.
  (GNOME shows tray icons only with an AppIndicator extension; Ubuntu includes one.)

> **Tested on one model only: Acer Nitro 5 AN515-52 (BIOS V1.28, Ubuntu, kernel 7.0).**
> It is untested on every other laptop, and the installer refuses them unless you use `--force`.
>
> **Use at your own risk.** This forces driver features the kernel does not enable for your model.
> No warranty. It is not affiliated with or endorsed by Acer.

## Modes

On a fresh install, fans follow the current hardware state (defaulting to **Firmware**); **Smart**
only runs when you select it.

| Mode | Kernel value (`pwmN_enable`) | Behavior |
|---|---|---|
| **Firmware** | `2` | Hands control to the laptop's own firmware curve while keeping 85°C heat protection active (quitting turns protection off) |
| **Smart** | `smart` (uses `2`, `1`, or `0`) | `Balanced` / `Cool` profiles: stays in **Firmware** when cool, then ramps gradually (`+12%` / `-8%` per 2s tick) using a 10s rolling average, `dT/dt` lead, CPU/GPU cross-coupling, and cooldown hold |
| **Custom** | `1` | Fixed duty cycle from 30% to 100% |
| **Max** | `0` | Forces maximum firmware fan speed (100%) |

Full state machine, formulas, and thresholds: [docs/COOLING.md](docs/COOLING.md).

## Resource footprint

Measured on Ubuntu 26.04.1 LTS (kernel 7.0, Acer Nitro 5 AN515-52):

| Configuration | `VmRSS` | `PSS` | `RssAnon` | Threads | NVIDIA GL libs |
|---|---:|---:|---:|---:|---|
| `core.py` engine only (`~0.1%` CPU / 2s tick) | 14.2 MB | — | — | 1 | No |
| Minimal GTK4 window (`default` GL renderer) | 163.6 MB | 51.3 MB | 38.0 MB | 12 | Yes |
| Minimal GTK4 window (`GSK_RENDERER=cairo`) | 71.7 MB | 26.8 MB | 21.5 MB | 7 | No |
| Earlier live `nitro-fan` (`60 FPS` 3× fan anim) | 199.4 MB | 72.8 MB | 53.0 MB | 17 | Yes |

Enable **Low-memory mode** in the window menu (or set `"low_memory": true` in
`~/.config/nitro-fan/settings.json`) to turn off fan-wheel animation immediately and switch GTK to
the software `cairo` renderer on next launch. Fan animation otherwise runs at 24 FPS (`2×`
bilinear texture) and pauses automatically when the window is unfocused or hidden.

## Supported hardware

| Model | BIOS | Kernel | Status |
|---|---|---|---|
| Nitro AN515-52 | V1.28 | 7.0 (Ubuntu) | Tested |

Requires both fans to be exposed (`pwm1_enable` and `pwm2_enable`). Other models: see
[CONTRIBUTING.md](CONTRIBUTING.md).

## Install

Targets Debian/Ubuntu desktops with Python 3, GTK 4.14+, libadwaita, the `sudo` group, and
`initramfs-tools`:

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
git clone https://github.com/Sumit4983/nitro-fan-linux.git
cd nitro-fan-linux
./install.sh
```

On non-Debian/Ubuntu distros, adjust the `sudo` group in
[data/70-nitro-fan.rules](data/70-nitro-fan.rules) and package names to match your system.

The installer asks for `sudo` and copies files from your clone into system folders. Read
[install.sh](install.sh) first. To remove it: `./uninstall.sh`
(your settings stay in `~/.config/nitro-fan` and autostart stays at
`~/.config/autostart/io.github.sumit4983.NitroFan.desktop`; turn off **Start at login** first).

## Safety

| Situation | What happens |
|---|---|
| CPU, or GPU when it reports a temperature, averages 85°C or more over 10 seconds | Max fans for at least 30 seconds, until the average is below 75°C |
| CPU temperature cannot be read | Max fans |
| Writing a fan setting fails | Both fans are set to max, as far as the driver allows |
| Unexpected error inside the app | Both fans are set to max, and the app tries again 2 seconds later |
| App crashed or killed (`SIGKILL`) | A separate guard process gives control back to the laptop's firmware |
| Window closed | The app keeps running, with your settings and this protection |
| App quit, or stopped by SIGINT/SIGTERM/SIGHUP | The laptop's firmware controls the fans again; the app's protection is off |
| Custom slider | Cannot go below 30% |

CPU temperatures are read from `coretemp` (Intel) or `k10temp` (AMD) hwmon sensors plus
`acer-wmi`'s `temp1_input`, taking the highest reading.

**Limits:**

- Spikes shorter than a few seconds are ignored on purpose: CPUs jump to 90°C and back within a
  second, and reacting to that made the fans surge. The CPU's own thermal throttling still applies.
- On the tested AN515-52, low Custom speeds stay well above silent (earlier measurements showed
  ~4600 RPM at 30%; ~4054 RPM observed at 43% in Smart), up to ~6122 RPM at Max. A fan takes
  15–20 seconds to slow down or spool.
- Fan speed cannot push fans past the hardware ceiling (~6122 RPM on AN515-52). If CPU temperature
  stays at or above 85°C at Max, software fan control has no headroom left; clean vents, replace
  thermal paste, improve airflow, or lower workload/power limits.
- The protection runs only while the app is running. If the app crashes or is killed with `SIGKILL`,
  a small guard process returns the fans to the firmware. If the guard is killed too, the last fan
  mode stays: reopen the app and quit it, or reboot.
- The installer replaces the capabilities `acer_wmi` detects (`force_caps=0x1c00`), so other
  features of that driver, such as wireless or backlight handling, may stop working. Reading
  `/sys/firmware/acpi/platform_profile` may also return `EIO` (Input/output error) on some models
  under `force_caps=0x1c00`.
- Members of the `sudo` group can write fan settings directly, bypassing the app.

## How it works

`install.sh` sets two `acer_wmi` options and a udev rule. The driver then exposes
`pwm1_enable`/`pwm2_enable` (`0` max, `1` custom, `2` firmware), `pwm1`/`pwm2`, and fan RPM under
`/sys/devices/platform/acer-wmi/hwmon/`.

| File | Contains |
|---|---|
| [nitrofan/core.py](nitrofan/core.py) | sysfs access, Smart cooling engine, and safety policy |
| [nitrofan/app.py](nitrofan/app.py) | GTK window, live details, and fan animation |
| [nitrofan/guard.py](nitrofan/guard.py) | returns the fans to the firmware if the app dies |
| [nitrofan/tray.py](nitrofan/tray.py) | system tray icon (StatusNotifierItem / dbusmenu) |
| [data/](data) | launcher, desktop entry, icon, driver options, udev rule |
| [docs/COOLING.md](docs/COOLING.md) | Smart cooling state machine, formulas, and hardware limits |
| [tests/test_core.py](tests/test_core.py) | safety policy and Smart controller tests on a fake `/sys` |
| [tests/test_tray.py](tests/test_tray.py) | D-Bus tray unit tests |

Run tests: `python3 -m unittest discover -s tests -t . -v`

## License

[MIT](LICENSE)
