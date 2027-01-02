"""Fan access, safety policy, and Smart cooling controller. No GUI imports."""
import json
import math
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

# values of pwmN_enable in the kernel hwmon ABI as acer_wmi implements it
MAX, CUSTOM, AUTO = "0", "1", "2"
SMART = "smart"
MODES = (AUTO, SMART, CUSTOM, MAX)
PROFILES = ("balanced", "cool")

HOT_C = 85
COOL_C = 75
SAMPLE_SECONDS = 2
MIN_PERCENT = 30
FANS = (1, 2)

# Smart controller and safety timing (seconds since boot, including suspend)
AVERAGE_WINDOW_S = 10.0
SLOPE_WINDOW_S = 20.0
SLOPE_MIN_DT_S = 6.0
LEAD_SECONDS = 4.0
MAX_LEAD_C = 6.0
MAX_SLOPE_C_PER_S = 2.5
HOLD_SECONDS = 30.0
ACTIVE_HOLD_S = 20.0
MAX_HOLD_S = 20.0
MAX_EXIT_MARGIN_C = 3.0
STEP_UP_MAX_PCT = 12
STEP_DOWN_MAX_PCT = 8
SUSPEND_RESET_S = 30.0
CEILING_HOLD_S = 15.0
POWER_STAGE2_HOLD_S = 30.0
POWER_RETRY_BACKOFF_S = 30.0

# profile -> (engage_c, release_c, ((temp_c, percent), ...))
CURVES = {
    "balanced": (62, 55, ((62, 30), (68, 42), (74, 56), (78, 70), (82, 85), (85, 100))),
    "cool": (55, 48, ((55, 30), (61, 44), (67, 58), (72, 72), (77, 86), (80, 100))),
}


@dataclass
class Decision:
    fan: int
    requested_mode: str
    applied_mode: str
    applied_percent: int | None
    reason: str
    effective_temp: float | None
    rolling_avg: float | None
    slope_c_per_s: float
    hold_remaining_s: float
    at_hw_ceiling: bool


def boottime():
    """Monotonic seconds including suspend, which time.monotonic() leaves out on Linux."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _text(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _number(path):
    try:
        return int(_text(path))
    except (TypeError, ValueError):
        return None


def _prune(samples, cutoff):
    while samples and samples[0][0] < cutoff:
        samples.popleft()


def _mean(samples):
    return sum(value for _, value in samples) / len(samples) if samples else None


def _slope_lead(avgs):
    if len(avgs) < 2:
        return 0.0, 0.0
    dt = avgs[-1][0] - avgs[0][0]
    if dt < SLOPE_MIN_DT_S:
        return 0.0, 0.0
    raw = (avgs[-1][1] - avgs[0][1]) / dt
    slope = min(MAX_SLOPE_C_PER_S, max(0.0, raw))
    lead = min(MAX_LEAD_C, slope * LEAD_SECONDS)
    return slope, lead


def _curve_percent(temp_c, points):
    if temp_c <= points[0][0]:
        return points[0][1]
    if temp_c >= points[-1][0]:
        return 100
    for (t0, p0), (t1, p1) in zip(points, points[1:]):
        if t0 <= temp_c <= t1:
            ratio = (temp_c - t0) / (t1 - t0)
            return round(p0 + ratio * (p1 - p0))
    return 100


class PowerMitigator:
    """Opt-in two-stage CPU power step-down when fans are stuck at hardware max RPM.

    Stage 1: EPP -> balance_power (keeps turbo bursts, lower sustained heat).
    Stage 2: no_turbo -> 1 and EPP -> power (after POWER_STAGE2_HOLD_S in stage 1).
    Rolls back partial writes and persists originals so guard.py can restore after SIGKILL.
    """

    def __init__(self, sys_root, state_path=None):
        self.sys = Path(sys_root)
        self.state_path = Path(state_path) if state_path is not None else None
        self.enabled = False
        self.stage = 0
        self.stage_since = None
        self.error = None
        self._retry_after = 0.0
        self._saved = {}  # Path -> original text

    @property
    def active(self):
        return self.stage > 0

    def _no_turbo_path(self):
        return self.sys / "devices/system/cpu/intel_pstate/no_turbo"

    def _epp_paths(self):
        return sorted(self.sys.glob("devices/system/cpu/cpu*/cpufreq/energy_performance_preference"))

    def _persist_state(self):
        if self.state_path is None:
            return
        try:
            if not self._saved:
                self.state_path.unlink(missing_ok=True)
                return
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".new")
            tmp.write_text(json.dumps({str(k.resolve()): v for k, v in self._saved.items()}))
            tmp.replace(self.state_path)
        except OSError:
            pass

    def _apply_targets(self, targets):
        newly_saved = {}
        try:
            for path, value in targets:
                cur = _text(path)
                if cur is None or cur == value:
                    continue
                if path not in self._saved:
                    newly_saved[path] = cur
                path.write_text(value)
                self._saved.setdefault(path, cur)
        except OSError as error:
            # Roll back writes from this attempt so cores never stay in a mixed state.
            for path, prev in newly_saved.items():
                try:
                    path.write_text(prev)
                except OSError:
                    pass
                self._saved.pop(path, None)
            self._persist_state()
            self.error = f"{path.name}: {error}"
            return False
        self._persist_state()
        self.error = None
        return True

    def _stage_targets(self, target_stage):
        targets = []
        if target_stage == 1:
            for epp in self._epp_paths():
                avail = (_text(epp.parent / "energy_performance_available_preferences") or "").split()
                if not avail or "balance_power" in avail:
                    targets.append((epp, "balance_power"))
        elif target_stage == 2:
            no_turbo = self._no_turbo_path()
            if no_turbo.exists():
                targets.append((no_turbo, "1"))
            for epp in self._epp_paths():
                avail = (_text(epp.parent / "energy_performance_available_preferences") or "").split()
                pref = "power" if (not avail or "power" in avail) else (
                    "balance_power" if "balance_power" in avail else None)
                if pref is not None:
                    targets.append((epp, pref))
        return targets

    def set_enabled(self, enabled):
        if not isinstance(enabled, bool):
            return
        self.enabled = enabled
        self._retry_after = 0.0
        if not enabled:
            self.error = None
            if self.active or self._saved:
                self.restore()

    def step(self, now, at_ceiling, can_restore):
        if not at_ceiling:
            self._retry_after = 0.0
            if can_restore and (self.active or self._saved):
                self.restore()
            return
        if not self.enabled or now < self._retry_after:
            return
        if self.stage == 0:
            stage1_targets = self._stage_targets(1)
            next_stage = 1 if stage1_targets else 2
            targets = stage1_targets if next_stage == 1 else self._stage_targets(2)
            if not targets:
                return
            if self._apply_targets(targets):
                self.stage = next_stage
                self.stage_since = now
            else:
                self._retry_after = now + POWER_RETRY_BACKOFF_S
        elif self.stage == 1 and self.stage_since is not None and (now - self.stage_since) >= POWER_STAGE2_HOLD_S:
            targets = self._stage_targets(2)
            if not targets:
                return
            if self._apply_targets(targets):
                self.stage = 2
                self.stage_since = now
            else:
                self._retry_after = now + POWER_RETRY_BACKOFF_S

    def restore(self):
        errors = []
        for path, prev in list(self._saved.items()):
            try:
                path.write_text(prev)
            except OSError as error:
                errors.append(f"{path.name}: {error}")
            else:
                del self._saved[path]
        self._persist_state()
        if not self._saved:
            self.stage = 0
            self.stage_since = None
        if errors:
            self.error = errors[0]
        else:
            self.error = None


class Fans:
    def __init__(self, sys_root="/sys", clock=boottime, power_state_path=None):
        self.sys = Path(sys_root)
        self.clock = clock
        self.power = PowerMitigator(self.sys, state_path=power_state_path)
        self.hot = False
        self.hot_since = None
        self.ceiling_since = None
        self.last_sample_t = None
        self.cpu_samples = deque()
        self.gpu_samples = deque()
        self.sys_samples = deque()
        self.safety_samples = deque()
        self.cpu_avgs = deque()
        self.gpu_avgs = deque()
        self.cpu_avg = None
        self.gpu_avg = None
        self.sys_t = None
        self.sys_avg = None
        self.safety_avg = None
        self.cpu_slope = 0.0
        self.gpu_slope = 0.0
        self.cpu_lead = 0.0
        self.gpu_lead = 0.0
        self.boosting = False
        self.profile = "balanced"
        self.low_memory = False
        self.percent = dict.fromkeys(FANS, 70)
        self.decisions = {}
        self._device_cache = None
        self._cpu_sensors_cache = None
        self._smart_active_since = dict.fromkeys(FANS, None)
        self._smart_max_since = dict.fromkeys(FANS, None)
        self._smart_last_duty = dict.fromkeys(FANS, None)
        d = self.device()
        self.mode = {}
        for fan in FANS:
            current = _text(d / f"pwm{fan}_enable") if d else None
            self.mode[fan] = current if current in (MAX, CUSTOM) else AUTO
        self.sample()

    def reset_smart(self, fan):
        """Clear per-fan Smart hysteresis, hold timers, and rate-limit state."""
        self._smart_active_since[fan] = None
        self._smart_max_since[fan] = None
        self._smart_last_duty[fan] = None

    def set_mode(self, fan, mode):
        """Change a fan's requested mode, resetting Smart state on change."""
        if fan not in FANS or mode not in MODES:
            return
        if mode != self.mode[fan]:
            self.mode[fan] = mode
            self.reset_smart(fan)

    def set_profile(self, profile):
        """Select a valid Smart cooling profile."""
        if isinstance(profile, str) and profile in PROFILES:
            self.profile = profile

    def set_low_memory(self, enabled):
        """Toggle low-memory preference (static fan wheels + software renderer on next launch)."""
        if isinstance(enabled, bool):
            self.low_memory = enabled

    @property
    def power_mitigate(self):
        return self.power.enabled

    @property
    def power_mitigating(self):
        return self.power.active

    @property
    def power_mitigate_error(self):
        return self.power.error

    def set_power_mitigate(self, enabled):
        """Toggle opt-in CPU power step-down when fans stay at Max and temps remain hot."""
        self.power.set_enabled(enabled)

    def device(self):
        # hwmonN is renumbered across reboots and driver reloads; cache until invalidated
        cached = self._device_cache
        if cached is not None and all((cached / f"pwm{fan}_enable").exists() for fan in FANS):
            return cached
        found = sorted(self.sys.glob("devices/platform/acer-wmi/hwmon/hwmon*"))
        if found and all((found[0] / f"pwm{fan}_enable").exists() for fan in FANS):
            self._device_cache = found[0]
            return found[0]
        self._device_cache = None
        return None

    def rpm(self, fan):
        d = self.device()
        return _number(d / f"fan{fan}_input") if d else None

    def _cpu_sensors(self):
        cached = self._cpu_sensors_cache
        if cached and all(
            p.exists() and _text(p.parent / "name") in ("coretemp", "k10temp") for p in cached
        ):
            return cached
        paths = [p.parent / "temp1_input" for p in self.sys.glob("class/hwmon/hwmon*/name")
                 if _text(p) in ("coretemp", "k10temp")]
        self._cpu_sensors_cache = paths
        return paths

    def cpu_temp(self):
        """Highest CPU reading in °C, or None if no sensor answers."""
        paths = list(self._cpu_sensors())
        d = self.device()
        if d:
            paths.append(d / "temp1_input")
        readings = [value // 1000 for value in map(_number, paths) if value is not None and value > 0]
        return max(readings, default=None)

    def gpu_temp(self):
        d = self.device()
        value = _number(d / "temp2_input") if d else None
        return value // 1000 if value is not None and value > 0 else None

    def sys_temp(self):
        """Secondary chassis/system temperature (temp3_input) in °C, or None."""
        d = self.device()
        value = _number(d / "temp3_input") if d else None
        return value // 1000 if value is not None and value > 0 else None

    def _reset_after_suspend(self):
        if self.power.active or self.power._saved:
            self.power.restore()
        self.cpu_samples.clear()
        self.gpu_samples.clear()
        self.sys_samples.clear()
        self.safety_samples.clear()
        self.cpu_avgs.clear()
        self.gpu_avgs.clear()
        self.cpu_avg = None
        self.gpu_avg = None
        self.sys_avg = None
        self.safety_avg = None
        self.cpu_slope = 0.0
        self.gpu_slope = 0.0
        self.cpu_lead = 0.0
        self.gpu_lead = 0.0
        self.hot = False
        self.hot_since = None
        self.ceiling_since = None
        for fan in FANS:
            self.reset_smart(fan)

    def sample(self):
        """Read temperatures and update rolling windows, slopes, and safety latch."""
        now = float(self.clock())
        if self.last_sample_t is not None and (now - self.last_sample_t) > SUSPEND_RESET_S:
            self._reset_after_suspend()
        self.last_sample_t = now

        self.cpu, self.gpu, self.sys_t = self.cpu_temp(), self.gpu_temp(), self.sys_temp()
        if self.sys_t is not None:
            self.sys_samples.append((now, self.sys_t))
            _prune(self.sys_samples, now - AVERAGE_WINDOW_S)
            self.sys_avg = _mean(self.sys_samples)
        if self.cpu is None:
            return

        self.cpu_samples.append((now, self.cpu))
        self.safety_samples.append((now, max(self.cpu, self.gpu or 0)))
        if self.gpu is not None:
            self.gpu_samples.append((now, self.gpu))

        cutoff = now - AVERAGE_WINDOW_S
        _prune(self.cpu_samples, cutoff)
        _prune(self.gpu_samples, cutoff)
        _prune(self.safety_samples, cutoff)

        self.cpu_avg = _mean(self.cpu_samples)
        self.gpu_avg = _mean(self.gpu_samples)
        self.safety_avg = _mean(self.safety_samples)

        slope_cutoff = now - SLOPE_WINDOW_S
        if self.cpu_avg is not None:
            self.cpu_avgs.append((now, self.cpu_avg))
            _prune(self.cpu_avgs, slope_cutoff)
        if self.gpu_avg is not None:
            self.gpu_avgs.append((now, self.gpu_avg))
            _prune(self.gpu_avgs, slope_cutoff)

        self.cpu_slope, self.cpu_lead = _slope_lead(self.cpu_avgs)
        self.gpu_slope, self.gpu_lead = _slope_lead(self.gpu_avgs)

        if (len(self.safety_samples) < 2
                or (self.safety_samples[-1][0] - self.safety_samples[0][0]) < (AVERAGE_WINDOW_S - SAMPLE_SECONDS)):
            return
        if self.safety_avg >= HOT_C and not self.hot:
            self.hot = True
            self.hot_since = now
        elif (self.hot
              and self.safety_avg < COOL_C
              and self.hot_since is not None
              and (now - self.hot_since) >= HOLD_SECONDS):
            self.hot = False
            self.hot_since = None

    def _effective_inputs(self, fan):
        cpu_eff = self.cpu_avg + self.cpu_lead if self.cpu_avg is not None else None
        gpu_eff = self.gpu_avg + self.gpu_lead if self.gpu_avg is not None else None
        if fan == 1:
            own_eff = cpu_eff
            own_no_lead = self.cpu_avg
            other_eff = (gpu_eff - 4.0) if gpu_eff is not None else None
            if other_eff is not None and (own_eff is None or other_eff > own_eff):
                return other_eff, own_no_lead, self.gpu_slope, True
            return own_eff, own_no_lead, self.cpu_slope, False
        own_eff = gpu_eff
        own_no_lead = self.gpu_avg
        other_eff = (cpu_eff - 8.0) if cpu_eff is not None else None
        if own_eff is None:
            return other_eff, None, self.cpu_slope, True
        if other_eff is not None and other_eff > own_eff:
            return other_eff, own_no_lead, self.cpu_slope, True
        return own_eff, own_no_lead, self.gpu_slope, False

    def _smart_target(self, fan, now, t_eff, own_no_lead, slope, cross_coupled):
        engage_c, release_c, points = CURVES[self.profile]
        max_c = points[-1][0]
        floor_pct = points[0][1]

        active_since = self._smart_active_since[fan]
        if active_since is None:
            if t_eff is not None and t_eff >= engage_c:
                active_since = now
                self._smart_active_since[fan] = now
                self._smart_max_since[fan] = None
                self._smart_last_duty[fan] = None
            else:
                return AUTO, None, "firmware_idle", 0.0

        max_since = self._smart_max_since[fan]
        last_duty = self._smart_last_duty[fan]

        if max_since is not None:
            if t_eff <= max_c - MAX_EXIT_MARGIN_C and (now - max_since) >= MAX_HOLD_S:
                self._smart_max_since[fan] = None
                max_since = None
            else:
                hold_rem = max(0.0, MAX_HOLD_S - (now - max_since))
                self._smart_last_duty[fan] = 100
                return MAX, 100, "smart_max_hold", hold_rem

        if t_eff < release_c:
            elapsed = now - active_since
            if elapsed >= ACTIVE_HOLD_S:
                self.reset_smart(fan)
                return AUTO, None, "firmware_idle", 0.0
            duty = floor_pct if last_duty is None or floor_pct >= last_duty else max(
                floor_pct, last_duty - STEP_DOWN_MAX_PCT)
            duty = min(max(duty, MIN_PERCENT), 100)
            self._smart_last_duty[fan] = duty
            return CUSTOM, duty, "smart_cooldown_hold", max(0.0, ACTIVE_HOLD_S - elapsed)

        raw_pct = floor_pct if t_eff < engage_c else _curve_percent(t_eff, points)

        if cross_coupled:
            reason = "smart_cross_couple"
        elif (slope > 0.0
              and own_no_lead is not None
              and t_eff >= engage_c
              and (own_no_lead < engage_c or _curve_percent(own_no_lead, points) < raw_pct)):
            reason = "smart_slope_lead"
        else:
            reason = "smart_curve"

        if last_duty is None:
            duty = min(raw_pct, floor_pct + STEP_UP_MAX_PCT)
        elif raw_pct > last_duty:
            duty = min(raw_pct, last_duty + STEP_UP_MAX_PCT)
        elif raw_pct < last_duty:
            duty = max(raw_pct, last_duty - STEP_DOWN_MAX_PCT)
        else:
            duty = raw_pct
        duty = min(max(duty, MIN_PERCENT), 100)
        self._smart_last_duty[fan] = duty
        if duty >= 100:
            self._smart_max_since[fan] = now
            return MAX, 100, reason, 0.0
        return CUSTOM, duty, reason, 0.0

    def load(self, path):
        """Use saved modes, speeds, and profile. Invalid or missing fields are ignored."""
        try:
            saved = json.loads(Path(path).read_text())
            if not isinstance(saved, dict):
                return
        except (OSError, UnicodeDecodeError, ValueError):
            return
        for fan in FANS:
            try:
                mode, percent = saved[str(fan)]
            except (KeyError, TypeError, ValueError):
                continue
            if (mode in MODES
                    and isinstance(percent, (int, float))
                    and not isinstance(percent, bool)
                    and math.isfinite(percent)
                    and MIN_PERCENT <= percent <= 100):
                if mode != self.mode[fan]:
                    self.reset_smart(fan)
                self.mode[fan], self.percent[fan] = mode, percent
        profile = saved.get("profile")
        if isinstance(profile, str) and profile in PROFILES:
            self.profile = profile
        low_memory = saved.get("low_memory")
        if isinstance(low_memory, bool):
            self.low_memory = low_memory
        power_mitigate = saved.get("power_mitigate")
        if isinstance(power_mitigate, bool):
            self.power.set_enabled(power_mitigate)

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_suffix(".new")
        payload = {str(fan): [self.mode[fan], self.percent[fan]] for fan in FANS}
        payload["profile"] = self.profile
        payload["low_memory"] = self.low_memory
        payload["power_mitigate"] = self.power_mitigate
        new.write_text(json.dumps(payload))
        new.replace(path)

    def apply(self):
        """Write each fan's mode, or max when hot or blind. Raises OSError if a write fails."""
        now = float(self.clock())
        d = self.device()
        if not d:
            self.boosting = False
            self.ceiling_since = None
            self.decisions = {
                fan: Decision(
                    fan=fan,
                    requested_mode=self.mode[fan],
                    applied_mode=AUTO,
                    applied_percent=None,
                    reason="unavailable",
                    effective_temp=None,
                    rolling_avg=self.cpu_avg if fan == 1 else self.gpu_avg,
                    slope_c_per_s=0.0,
                    hold_remaining_s=0.0,
                    at_hw_ceiling=False,
                )
                for fan in FANS
            }
            return

        guard = self.cpu is None or self.hot
        self.boosting = guard and any(mode != MAX for mode in self.mode.values())
        hot_hold_rem = (
            max(0.0, HOLD_SECONDS - (now - self.hot_since))
            if self.hot and self.hot_since is not None else 0.0
        )

        planned = {}
        for fan in FANS:
            req = self.mode[fan]
            rolling = self.cpu_avg if fan == 1 else self.gpu_avg
            t_eff, own_no_lead, slope, cross_coupled = self._effective_inputs(fan)
            if self.cpu is None:
                planned[fan] = (MAX, 100, "safety_blind", t_eff, rolling, slope, 0.0)
            elif self.hot:
                planned[fan] = (MAX, 100, "safety_hot", t_eff, rolling, slope, hot_hold_rem)
            elif req == SMART:
                target, pct, reason, hold_rem = self._smart_target(
                    fan, now, t_eff, own_no_lead, slope, cross_coupled)
                planned[fan] = (target, pct, reason, t_eff, rolling, slope, hold_rem)
            elif req == CUSTOM:
                pct = round(min(max(self.percent[fan], MIN_PERCENT), 100))
                planned[fan] = (CUSTOM, pct, "manual_custom", t_eff, rolling, slope, 0.0)
            elif req == MAX:
                planned[fan] = (MAX, 100, "manual_max", t_eff, rolling, slope, 0.0)
            else:
                planned[fan] = (AUTO, None, "firmware_manual", t_eff, rolling, slope, 0.0)

        all_max = all(planned[fan][0] == MAX for fan in FANS)
        if (self.cpu is not None and self.cpu_avg is not None
                and self.cpu_avg >= HOT_C and all_max):
            if self.ceiling_since is None:
                self.ceiling_since = now
        else:
            self.ceiling_since = None
        at_ceiling_now = (
            self.ceiling_since is not None and (now - self.ceiling_since) >= CEILING_HOLD_S
        )
        can_restore = (not self.hot and self.cpu_avg is not None and self.cpu_avg < COOL_C)
        self.power.step(now, at_ceiling_now, can_restore)

        self.decisions = {
            fan: Decision(
                fan=fan,
                requested_mode=self.mode[fan],
                applied_mode=target,
                applied_percent=pct,
                reason=reason,
                effective_temp=t_eff,
                rolling_avg=rolling,
                slope_c_per_s=slope,
                hold_remaining_s=hold_rem,
                at_hw_ceiling=(target == MAX and at_ceiling_now),
            )
            for fan, (target, pct, reason, t_eff, rolling, slope, hold_rem) in planned.items()
        }

        try:
            for fan in FANS:
                target, pct = planned[fan][0], planned[fan][1]
                # keep pwmN_enable written before pwmN until verified on live AN515-52
                if _text(d / f"pwm{fan}_enable") != target:
                    (d / f"pwm{fan}_enable").write_text(target)
                if target == CUSTOM:
                    raw_pct = pct if self.mode[fan] == SMART else min(max(self.percent[fan], MIN_PERCENT), 100)
                    duty = str(round(raw_pct * 255 / 100))
                    if _text(d / f"pwm{fan}") != duty:
                        (d / f"pwm{fan}").write_text(duty)
        except OSError:
            # a half-applied custom speed could be too slow, so fail towards max
            self.force_max()
            for fan in FANS:
                prev = self.decisions[fan]
                self.decisions[fan] = Decision(
                    fan=fan,
                    requested_mode=prev.requested_mode,
                    applied_mode=MAX,
                    applied_percent=100,
                    reason="safety_write_error",
                    effective_temp=prev.effective_temp,
                    rolling_avg=prev.rolling_avg,
                    slope_c_per_s=prev.slope_c_per_s,
                    hold_remaining_s=prev.hold_remaining_s,
                    at_hw_ceiling=prev.at_hw_ceiling,
                )
            raise

    def force_max(self):
        """Set every fan to max, as far as the driver allows. Never raises OSError."""
        d = self.device()
        if not d:
            return
        for fan in FANS:
            try:
                (d / f"pwm{fan}_enable").write_text(MAX)
            except OSError:
                pass

    def run_guarded(self, step):
        """Run step. If it fails unexpectedly, force max and return the error instead of raising."""
        try:
            step()
        except Exception as error:
            self.force_max()
            return error
        return None

    def restore(self):
        """Hand the fans back to the firmware and restore any power step-down."""
        if self.power.active or self.power._saved:
            self.power.restore()
        d = self.device()
        if not d:
            return
        last_error = None
        for fan in FANS:
            try:
                (d / f"pwm{fan}_enable").write_text(AUTO)
            except OSError as error:
                last_error = error
        if last_error is not None:
            raise last_error
