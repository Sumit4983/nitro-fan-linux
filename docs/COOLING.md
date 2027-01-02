# Smart Cooling Algorithm

`nitrofan/core.py` implements an opt-in, transparent `Smart` mode alongside `Auto` (firmware), `Custom` (manual duty), and `Max` (100% hardware ceiling). It uses only the Python standard library and kernel `hwmon` temperature sensors—no `/proc` polling. CPU power step-down is off by default and only runs if explicitly enabled.

Fresh installs keep whatever `pwmN_enable` the hardware is currently using (falling back to `Auto`/`"2"`). `Smart` only activates when explicitly selected by the user.

## State Machine

Each fan runs an independent `Smart` state machine, with global safety overrides checked first on every `apply()`:

```mermaid
stateDiagram-v2
    [*] --> FirmwareIdle
    FirmwareIdle --> CustomCurve: "t_eff >= engage_c"
    CustomCurve --> MaxHold: "curve(t_eff) >= 100%"
    MaxHold --> CustomCurve: "t_eff <= max_c - 3C AND held >= 20s"
    MaxHold --> FirmwareIdle: "t_eff < release_c AND held >= 20s"
    CustomCurve --> CooldownHold: "t_eff < release_c AND elapsed < 20s"
    CooldownHold --> CustomCurve: "t_eff >= release_c"
    CooldownHold --> FirmwareIdle: "t_eff < release_c AND elapsed >= 20s"
    CustomCurve --> FirmwareIdle: "t_eff < release_c AND elapsed >= 20s"

    state SafetyOverride {
        [*] --> SafetyMax
        SafetyMax --> [*]: "CPU readable AND safety_avg < 75C AND held >= 30s"
    }

    FirmwareIdle --> SafetyOverride: "cpu is None OR safety_avg >= 85C"
    CustomCurve --> SafetyOverride: "cpu is None OR safety_avg >= 85C"
    CooldownHold --> SafetyOverride: "cpu is None OR safety_avg >= 85C"
    MaxHold --> SafetyOverride: "cpu is None OR safety_avg >= 85C"
```

When switching a fan's mode via `set_mode()` (or loading a different mode from `settings.json`), `reset_smart(fan)` clears `active_since`, `max_since`, and `last_duty` so stale hold state cannot carry over.

## Formulas

All timing uses a monotonic clock that includes suspend (`CLOCK_BOOTTIME` by default; injectable via `Fans(clock=...)` for deterministic testing).

### 1. Rolling 10-Second Average
On each `sample()` (nominal interval `SAMPLE_SECONDS = 2`):
- Append `(now, cpu)` to `cpu_samples`.
- Append `(now, max(cpu, gpu or 0))` to `safety_samples`.
- If `gpu is not None`, append `(now, gpu)` to `gpu_samples`.
- Prune entries strictly older than `now - AVERAGE_WINDOW_S` (`10.0s`), keeping the boundary sample at `now - 10.0s`.
- Arithmetic mean:

$$\overline{T}(t) = \frac{1}{|W|} \sum_{(t_i, T_i) \in W} T_i$$

### 2. Predictive `dT/dt` Slope Lead
Rolling averages (`cpu_avg`, `gpu_avg`) are recorded in 20-second slope windows (`SLOPE_WINDOW_S = 20.0`). Once a window spans at least `SLOPE_MIN_DT_S = 6.0`:

$$\text{slope} = \min\!\left(2.5,\; \max\!\left(0.0,\; \frac{\overline{T}_{\text{newest}} - \overline{T}_{\text{oldest}}}{t_{\text{newest}} - t_{\text{oldest}}}\right)\right)$$

$$\text{lead} = \min\!\left(6.0,\; \text{slope} \times 4.0\right)$$

$$T_{\text{eff,sensor}} = \overline{T}_{\text{sensor}} + \text{lead}_{\text{sensor}}$$

Before `6.0s` of data exist, `slope = 0.0` and `lead = 0.0`. Cooling (negative slopes) never subtracts from the target temperature.

### 3. Cross-Coupling
Both fans share a heat-pipe thermal envelope, so a hot neighbor pulls the other fan up:

- **Fan 1 (CPU):** `t_eff = max(cpu_eff, gpu_eff - 4.0)` (ignoring `gpu_eff` when missing).
- **Fan 2 (GPU):** `t_eff = max(gpu_eff, cpu_eff - 8.0)`. If GPU temperature is unavailable, `t_eff = cpu_eff - 8.0` and the fan reports `reason="smart_cross_couple"` when engaged.

### 4. Gradual Ramp-Rate Limiting
While in `CUSTOM` (including `smart_cooldown_hold`), duty ramps gradually so fans accelerate and slow down smoothly instead of surging:
- **Ramp up:** at most `STEP_UP_MAX_PCT = 12` percentage points per 2-second tick (first active tick starts at most at `floor_pct + STEP_UP_MAX_PCT`), entering native `MAX` (`pwmN_enable = "0"`) only once duty reaches `100%`. Global safety overrides (`safety_hot`, `safety_blind`) still jump to `MAX` immediately.
- **Ramp down:** at most `STEP_DOWN_MAX_PCT = 8` percentage points per tick, clamped to `[MIN_PERCENT, 100]` (`MIN_PERCENT = 30`).

## Profiles

Duty between curve points uses piecewise-linear interpolation, rounded to the nearest integer percent. Below `engage_c` while already active (inside `[release_c, engage_c)`), the target holds at the curve floor.

### Balanced (default)
- `engage_c = 62°C`, `release_c = 55°C`, floor = `30%`, `max_c = 85°C`

| Effective Temp (°C) | Target Duty (%) | Kernel Mode |
|---:|---:|---|
| `< 62` (idle) | Firmware | `Auto` (`"2"`) |
| `62` | `30%` | `Custom` (`"1"`) |
| `68` | `42%` | `Custom` (`"1"`) |
| `74` | `56%` | `Custom` (`"1"`) |
| `78` | `70%` | `Custom` (`"1"`) |
| `82` | `85%` | `Custom` (`"1"`) |
| `≥ 85` | `100%` | `Max` (`"0"`) |

### Cool
- `engage_c = 55°C`, `release_c = 48°C`, floor = `30%`, `max_c = 80°C`

| Effective Temp (°C) | Target Duty (%) | Kernel Mode |
|---:|---:|---|
| `< 55` (idle) | Firmware | `Auto` (`"2"`) |
| `55` | `30%` | `Custom` (`"1"`) |
| `61` | `44%` | `Custom` (`"1"`) |
| `67` | `58%` | `Custom` (`"1"`) |
| `72` | `72%` | `Custom` (`"1"`) |
| `77` | `86%` | `Custom` (`"1"`) |
| `≥ 80` | `100%` | `Max` (`"0"`) |

## Firmware Handoff for Quiet Idle

On the Acer Nitro 5 AN515-52, `Custom` mode cannot spin the fans below roughly `4600 RPM`. Leaving a fan in `Custom` at `30–40%` during light desktop use would be louder than firmware control. Therefore, `Smart` keeps cool fans in `Auto` (`pwmN_enable = "2"`, `reason="firmware_idle"`) and only switches to `Custom` once `t_eff >= engage_c`.

Once engaged, the fan stays active for at least `ACTIVE_HOLD_S = 20.0` seconds before it can release back to `Auto` below `release_c`. Exiting `Max` requires both `t_eff <= max_c - 3.0°C` and at least `MAX_HOLD_S = 20.0` seconds in `Max`.

## Safety Overrides

Safety overrides apply in **every** mode (`Auto`, `Smart`, `Custom`, and `Max`):

1. **Blind sensor (`cpu is None`)** — Both fans are forced to `Max` immediately (`reason="safety_blind"`).
2. **Sustained heat (`safety_avg >= 85°C`)** — Once the 10-second safety window spans at least `8.0s` (`AVERAGE_WINDOW_S - SAMPLE_SECONDS`), both fans are forced to `Max` for at least `HOLD_SECONDS = 30.0` seconds **and** until `safety_avg < 75°C` (`reason="safety_hot"`).
3. **Sysfs write failure (`OSError`)** — Both fans are failed toward `Max` (`reason="safety_write_error"`), and the `OSError` is re-raised.
4. **Device unavailable (`device() is None`)** — Clears `boosting`, resets the hardware ceiling timer, and records `reason="unavailable"`.

### Hardware Ceiling Flag
If the rolling CPU average stays at or above `HOT_C = 85°C` while both fans are commanded to `Max` for at least `CEILING_HOLD_S = 15.0` seconds, `Decision.at_hw_ceiling` becomes `True`.

### Secondary Sensor (`temp3_input`)
`Fans.sys_temp()` monitors `acer-wmi`'s `temp3_input` with a 10-second rolling average (`sys_t`, `sys_avg`). It is shown inside **Cooling details** (not the hero header) as a chassis thermal-soak indicator and does not trigger fan overrides.

### Opt-in Ceiling Power Step-Down (`power_mitigate`)
When **Step down CPU power at ceiling** is enabled (off by default, stored as `"power_mitigate"` in `settings.json`):
1. **Stage 1 (`at_hw_ceiling`):** sets `cpufreq/energy_performance_preference` to `balance_power`.
2. **Stage 2 (still `at_hw_ceiling` after `POWER_STAGE2_HOLD_S = 30.0s`):** sets `intel_pstate/no_turbo = 1` and `energy_performance_preference` to `power` (fallback `balance_power`).
3. **Restore:** restores original values when `not hot` and `cpu_avg < COOL_C` (`75°C`), when toggled off, on suspend reset, on quit (`restore()`), or on crash/`SIGKILL` via `guard.py` reading `~/.config/nitro-fan/power-state.json` (paths are validated under `sys_root/devices/system/cpu`).
4. **Failure handling:** partial writes from a failed step are rolled back so cores are not left in mixed EPP states, the error is surfaced cleanly, and retries back off for `POWER_RETRY_BACKOFF_S = 30.0s`.

`data/70-nitro-fan.rules` intentionally does **not** grant write access to `intel_pstate/no_turbo` or `energy_performance_preference` by default. Without a separate udev rule or elevated permissions, enabling `power_mitigate` reports permission denied without crashing.

## Suspend / Resume Reset

If the monotonic clock jumps by more than `SUSPEND_RESET_S = 30.0` seconds between consecutive `sample()` calls (for example, after laptop suspend/resume), all rolling sample buffers, slope windows, safety latch timers, ceiling tracking, and per-fan `Smart` state are cleared before recording the new sample. This prevents stale pre-suspend temperatures or elapsed time from triggering false slope leads or instant hold expiration.

## AN515-52 Measured Limits & Reality Check

- **Minimum `Custom` RPM:** ~`4600 RPM` (low percentages are not silent).
- **Maximum RPM:** ~`6122 RPM` (`Max` / `100%`).
- **Spool lag:** roughly `15–20 seconds` from command write to steady RPM—this is why `Smart` pairs a 10-second rolling average with a 4-second predictive slope lead and gradual `+12%` / `-8%` per-tick ramp limits.

Fan control alone cannot beat the physical cooling ceiling of the heatsink, heat pipes, dust level, thermal paste condition, and ambient air temperature. Once both fans are at `Max` (~6122 RPM) and CPU temperature remains `≥ 85°C` (`at_hw_ceiling=True`), software fan speed has zero remaining headroom; further temperature reduction requires lower workload/power limits, improved airflow, or physical maintenance.
