import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nitrofan.core import (
    AUTO,
    AVERAGE_WINDOW_S,
    CEILING_HOLD_S,
    CUSTOM,
    HOLD_SECONDS,
    MAX,
    MAX_HOLD_S,
    POWER_RETRY_BACKOFF_S,
    POWER_STAGE2_HOLD_S,
    PROFILES,
    SAMPLE_SECONDS,
    SMART,
    SUSPEND_RESET_S,
    Fans,
    boottime,
)


class FakeClock:
    def __init__(self, start=0.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


class SafetyPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dev = self.root / "devices/platform/acer-wmi/hwmon/hwmon5"
        self.dev.mkdir(parents=True)
        for name, value in {"pwm1_enable": AUTO, "pwm2_enable": AUTO, "pwm1": "0",
                            "pwm2": "0", "temp1_input": "60000"}.items():
            (self.dev / name).write_text(value)
        self.clock = FakeClock(0.0)
        self.fans = Fans(self.root, clock=self.clock)

    def modes(self):
        return [(self.dev / f"pwm{n}_enable").read_text() for n in (1, 2)]

    def duties(self):
        return [int((self.dev / f"pwm{n}").read_text()) for n in (1, 2)]

    def set_temps(self, cpu, gpu=None):
        (self.dev / "temp1_input").write_text(str(int(cpu * 1000)))
        gpu_path = self.dev / "temp2_input"
        if gpu is None:
            gpu_path.unlink(missing_ok=True)
        else:
            gpu_path.write_text(str(int(gpu * 1000)))

    def tick(self, cpu, gpu=None, dt=SAMPLE_SECONDS):
        self.clock.advance(dt)
        self.set_temps(cpu, gpu)
        self.fans.sample()
        self.fans.apply()
        return self.modes()

    def at(self, celsius, samples=int(AVERAGE_WINDOW_S // SAMPLE_SECONDS), gpu=None):
        for _ in range(samples):
            self.tick(celsius, gpu=gpu)
        return self.modes()

    def set_modes(self, cpu_fan, gpu_fan):
        self.fans.set_mode(1, cpu_fan)
        self.fans.set_mode(2, gpu_fan)

    def test_hot_boosts_both_fans_until_cool_enough(self):
        self.set_modes(CUSTOM, AUTO)
        self.assertEqual(self.at(84), [CUSTOM, AUTO])
        # Need 6 ticks (12s) at 85C so the boundary 84C sample (at now - 10s) drops out
        self.assertEqual(self.at(85, 6), [MAX, MAX])
        self.assertEqual(self.at(75, int(HOLD_SECONDS // SAMPLE_SECONDS)), [MAX, MAX])
        self.assertEqual(self.at(74), [CUSTOM, AUTO])

    def test_short_spike_does_not_boost(self):
        self.at(66)
        self.assertEqual(self.at(95, 1), [AUTO, AUTO])
        self.assertEqual(self.at(66), [AUTO, AUTO])

    def test_sustained_heat_boosts_within_ten_seconds(self):
        self.at(66)
        self.assertEqual(self.at(95, 5), [MAX, MAX])

    def test_boost_is_held_so_the_fans_do_not_cycle(self):
        self.at(90)
        hold_ticks = int(HOLD_SECONDS // SAMPLE_SECONDS)
        self.assertEqual(self.at(60, hold_ticks - 1), [MAX, MAX])
        self.assertEqual(self.at(60, 1), [AUTO, AUTO])

    def test_settings_survive_a_restart(self):
        path = self.root / "config/settings.json"
        self.set_modes(CUSTOM, MAX)
        self.fans.percent = {1: 45.0, 2: 80.0}
        self.fans.save(path)
        again = Fans(self.root, clock=self.clock)
        again.load(path)
        self.assertEqual((again.mode, again.percent), (self.fans.mode, self.fans.percent))

    def test_bad_settings_are_ignored(self):
        path = self.root / "settings.json"
        for text in ("", "[]", "{}", '{"1": ["9", 50], "2": ["1", 5]}', '{"1": ["1", "x"]}'):
            path.write_text(text)
            self.fans.load(path)
            self.assertEqual(self.fans.mode, {1: AUTO, 2: AUTO})

    def test_unreadable_temperature_means_max(self):
        self.set_modes(CUSTOM, CUSTOM)
        (self.dev / "temp1_input").unlink()
        self.clock.advance(SAMPLE_SECONDS)
        self.fans.sample()
        self.fans.apply()
        self.assertEqual(self.modes(), [MAX, MAX])
        self.assertEqual(self.fans.decisions[1].reason, "safety_blind")
        self.assertEqual(self.fans.decisions[2].reason, "safety_blind")

    def test_each_fan_has_its_own_speed_with_a_floor(self):
        self.set_modes(CUSTOM, CUSTOM)
        self.fans.percent = {1: 100, 2: 5}
        self.fans.apply()
        self.assertEqual((self.dev / "pwm1").read_text(), "255")
        self.assertEqual((self.dev / "pwm2").read_text(), str(round(30 * 2.55)))

    def test_failed_write_leaves_fans_at_max(self):
        self.set_modes(CUSTOM, CUSTOM)
        (self.dev / "pwm2").unlink()
        (self.dev / "pwm2").mkdir()  # makes the duty write fail
        with self.assertRaises(OSError):
            self.fans.apply()
        self.assertEqual(self.modes(), [MAX, MAX])
        self.assertEqual(self.fans.decisions[1].reason, "safety_write_error")
        self.assertEqual(self.fans.decisions[2].reason, "safety_write_error")

    def test_restore_returns_to_firmware_control(self):
        self.set_modes(MAX, MAX)
        self.fans.apply()
        self.fans.restore()
        self.assertEqual(self.modes(), [AUTO, AUTO])

    def test_coretemp_and_k10temp_selected_over_lower_acer_temp(self):
        (self.dev / "temp1_input").write_text("50000")
        for hwmon, driver, millic in (("hwmon1", "coretemp", "72000"), ("hwmon2", "k10temp", "79000")):
            sensor = self.root / "class/hwmon" / hwmon
            sensor.mkdir(parents=True)
            (sensor / "name").write_text(driver)
            (sensor / "temp1_input").write_text(millic)
        self.assertEqual(self.fans.cpu_temp(), 79)

    def test_gpu_temp_can_trigger_boost(self):
        self.set_modes(CUSTOM, AUTO)
        self.at(55, samples=5, gpu=90)
        self.assertEqual(self.modes(), [MAX, MAX])
        self.assertTrue(self.fans.boosting)

    def test_zero_and_negative_and_corrupt_utf8_sysfs_treated_as_unreadable(self):
        for raw in (b"0", b"-5000", b"\xff\xfe"):
            (self.dev / "temp1_input").write_bytes(raw)
            (self.dev / "temp2_input").write_bytes(raw)
            self.assertIsNone(self.fans.cpu_temp())
            self.assertIsNone(self.fans.gpu_temp())

    def test_single_fan_device_reports_unavailable_and_clears_boosting(self):
        self.set_modes(CUSTOM, CUSTOM)
        self.at(95, samples=5)
        self.assertTrue(self.fans.boosting)
        (self.dev / "pwm2_enable").unlink()
        self.assertIsNone(self.fans.device())
        self.fans.apply()
        self.assertFalse(self.fans.boosting)
        self.assertEqual(self.fans.decisions[1].reason, "unavailable")

    def test_restore_attempts_all_fans_when_first_fails(self):
        self.set_modes(MAX, MAX)
        self.fans.apply()
        (self.dev / "pwm1_enable").unlink()
        (self.dev / "pwm1_enable").mkdir()  # makes restoring fan 1 fail
        with self.assertRaises(OSError):
            self.fans.restore()
        self.assertEqual((self.dev / "pwm2_enable").read_text(), AUTO)

    def test_bad_settings_rejects_bool_nan_inf_over_100_and_keeps_percent(self):
        path = self.root / "settings.json"
        self.set_modes(CUSTOM, CUSTOM)
        self.fans.percent = {1: 55.0, 2: 65.0}
        for bad in (
            '{"1": ["0", true], "2": ["0", false]}',
            '{"1": ["0", NaN], "2": ["0", Infinity]}',
            '{"1": ["0", -Infinity], "2": ["0", 101]}',
            '{"1": ["0", 29], "2": ["0", "70"]}',
            '{"1": ["0", null], "2": ["9", 70]}',
        ):
            path.write_text(bad)
            self.fans.load(path)
            self.assertEqual(self.fans.mode, {1: CUSTOM, 2: CUSTOM})
            self.assertEqual(self.fans.percent, {1: 55.0, 2: 65.0})

    def test_apply_recovers_after_external_reset_to_auto(self):
        self.set_modes(CUSTOM, CUSTOM)
        self.fans.percent = {1: 60.0, 2: 80.0}
        self.fans.apply()
        (self.dev / "pwm1_enable").write_text(AUTO)
        (self.dev / "pwm1").write_text("0")
        self.fans.apply()
        self.assertEqual(self.modes(), [CUSTOM, CUSTOM])
        self.assertEqual((self.dev / "pwm1").read_text(), str(round(60.0 * 255 / 100)))

    # --- Phase 2: Smart cooling algorithm tests ---

    def test_smart_stays_in_firmware_auto_when_cool(self):
        self.set_modes(SMART, SMART)
        self.assertEqual(self.at(50, samples=6, gpu=48), [AUTO, AUTO])
        self.assertEqual(self.fans.decisions[1].reason, "firmware_idle")
        self.assertEqual(self.fans.decisions[2].reason, "firmware_idle")
        self.assertIsNone(self.fans.decisions[1].applied_percent)
        self.assertIsNone(self.fans.decisions[2].applied_percent)

    def test_smart_engages_proactively_below_85c_on_balanced_and_earlier_on_cool(self):
        # Balanced engages at 62C
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        self.assertEqual(self.at(59, samples=6, gpu=45), [AUTO, AUTO])
        self.assertEqual(self.at(68, samples=16, gpu=45), [CUSTOM, AUTO])
        self.assertGreaterEqual(self.fans.decisions[1].applied_percent, 30)
        self.assertLess(self.fans.decisions[1].applied_percent, 100)
        # Fresh instance on cool (engages at 55C): steady 58C must engage fan 1 proactively
        cool_clock = FakeClock(0.0)
        self.set_temps(58, gpu=45)
        cool_fans = Fans(self.root, clock=cool_clock)
        cool_fans.set_mode(1, SMART)
        cool_fans.set_mode(2, SMART)
        cool_fans.set_profile("cool")
        for _ in range(6):
            cool_clock.advance(SAMPLE_SECONDS)
            cool_fans.sample()
            cool_fans.apply()
        self.assertEqual(self.modes(), [CUSTOM, AUTO])
        self.assertGreaterEqual(cool_fans.decisions[1].applied_percent, 30)

    def test_smart_short_spike_does_not_engage(self):
        self.set_modes(SMART, SMART)
        self.at(55, samples=6, gpu=45)
        # Single 80C spike on a 55C rolling average stays below 62C engage
        self.assertEqual(self.tick(80, gpu=45), [AUTO, AUTO])
        self.assertEqual(self.at(55, samples=6, gpu=45), [AUTO, AUTO])

    def test_smart_slope_lead_preramps_before_steady_threshold(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        # Stabilize at 50C so slope window starts clean
        self.at(50, samples=6, gpu=40)
        # Ramp CPU steadily (54 -> 58 -> 62 -> 66 -> 69): rolling avg stays < 62C,
        # while positive slope pushes effective_temp >= 62C to pre-ramp!
        engaged_with_lead = False
        for temp in (56, 60, 64, 68, 72):
            self.tick(temp, gpu=40)
            d1 = self.fans.decisions[1]
            if d1.applied_mode == CUSTOM and d1.rolling_avg < 62.0:
                self.assertEqual(d1.reason, "smart_slope_lead")
                self.assertGreater(d1.slope_c_per_s, 0.0)
                engaged_with_lead = True
                break
        self.assertTrue(engaged_with_lead, "Expected slope lead to pre-ramp before rolling avg hit 62C")

    def test_smart_cross_couples_hot_gpu_to_cpu_fan_and_hot_cpu_to_gpu_fan(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        # Hot GPU (76C), cool CPU (50C): GPU - 4 = 72C engages CPU fan (fan 1)
        self.assertEqual(self.at(50, samples=6, gpu=76), [CUSTOM, CUSTOM])
        self.assertEqual(self.fans.decisions[1].reason, "smart_cross_couple")
        self.assertEqual(self.fans.decisions[2].reason, "smart_curve")
        # Hot CPU (78C), cool GPU (50C): settle past slope lead; CPU - 8 = 70C engages GPU fan (fan 2)
        self.fans.reset_smart(1)
        self.fans.reset_smart(2)
        self.assertEqual(self.at(78, samples=26, gpu=50), [CUSTOM, CUSTOM])
        self.assertEqual(self.fans.decisions[1].reason, "smart_curve")
        self.assertEqual(self.fans.decisions[2].reason, "smart_cross_couple")

    def test_smart_cross_coupling_handles_missing_gpu_temp(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        # GPU missing, steady CPU at 76C -> CPU - 8 = 68C >= 62C engages GPU fan too
        self.assertEqual(self.at(76, samples=26, gpu=None), [CUSTOM, CUSTOM])
        self.assertIsNone(self.fans.decisions[2].rolling_avg)
        self.assertEqual(self.fans.decisions[2].reason, "smart_cross_couple")
        self.assertAlmostEqual(self.fans.decisions[2].effective_temp, 68.0, delta=0.5)

    def test_smart_hysteresis_band_holds_floor_then_returns_to_firmware_after_hold(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")  # engage 62, release 55, floor 30
        # Engage at 64C
        self.assertEqual(self.at(64, samples=6, gpu=45), [CUSTOM, AUTO])
        # Drop into hysteresis band [55, 62): stays active at floor 30% even past ACTIVE_HOLD_S
        self.assertEqual(self.at(58, samples=12, gpu=45), [CUSTOM, AUTO])
        self.assertEqual(self.fans.decisions[1].applied_percent, 30)
        # Drop below release (55C): holds at floor until ACTIVE_HOLD_S elapses
        self.fans.reset_smart(1)
        self.assertEqual(self.at(64, samples=6, gpu=45), [CUSTOM, AUTO])
        engaged_t = self.fans._smart_active_since[1]
        for _ in range(5):
            self.tick(48, gpu=45)
        self.assertLess(self.clock() - engaged_t, 20.0)
        self.assertEqual(self.fans.decisions[1].applied_mode, CUSTOM)
        self.assertEqual(self.fans.decisions[1].applied_percent, 30)
        self.assertEqual(self.fans.decisions[1].reason, "smart_cooldown_hold")
        self.assertGreater(self.fans.decisions[1].hold_remaining_s, 0.0)
        # Finish ACTIVE_HOLD_S (20s): returns to firmware AUTO
        while self.clock() - engaged_t < 20.0:
            self.tick(48, gpu=45)
        self.assertEqual(self.modes()[0], AUTO)
        self.assertEqual(self.fans.decisions[1].reason, "firmware_idle")

    def test_smart_max_exit_waits_hold_and_margin(self):
        # Use Cool profile (max_c = 80, exit <= 77C) so Smart MAX is reachable below 85C safety
        self.set_modes(SMART, SMART)
        self.fans.set_profile("cool")
        # Ramp up gradually at 81C until Smart reaches MAX
        self.assertEqual(self.at(81, samples=10, gpu=45)[0], MAX)
        max_since = self.fans._smart_max_since[1]
        self.assertIsNotNone(max_since)
        # Drop to 78C (above 80 - 3 = 77C) and wait past MAX_HOLD_S: stays in MAX
        while self.clock() - max_since < MAX_HOLD_S + 2:
            self.tick(78, gpu=45)
        self.assertEqual(self.fans.decisions[1].applied_mode, MAX)
        self.assertEqual(self.fans.decisions[1].reason, "smart_max_hold")
        # Now drop to 76C (<= 77C): after rolling avg settles <= 77C, exits MAX to CUSTOM
        self.assertEqual(self.at(76, samples=6, gpu=45)[0], CUSTOM)
        # Also verify hold time: re-enter MAX, then immediately cool to 65C -> stays MAX until MAX_HOLD_S
        while self.fans.decisions[1].applied_mode != MAX:
            self.tick(81, gpu=45)
        max_since = self.fans._smart_max_since[1]
        self.at(65, samples=6, gpu=45)
        self.assertLess(self.clock() - max_since, MAX_HOLD_S)
        self.assertEqual(self.fans.decisions[1].applied_mode, MAX)
        self.assertEqual(self.fans.decisions[1].reason, "smart_max_hold")
        while self.clock() - max_since < MAX_HOLD_S:
            self.tick(65, gpu=45)
        self.assertEqual(self.fans.decisions[1].applied_mode, CUSTOM)

    def test_smart_ramp_up_and_down_are_rate_limited(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        # Engage on an already-warm 80C CPU: must step UP gradually (<= 12%/tick), not slam to 100%
        self.at(50, samples=6, gpu=40)
        self.fans.reset_smart(1)
        prev = None
        saw_up_limit = False
        for _ in range(12):
            self.tick(80, gpu=40)
            cur = self.fans.decisions[1].applied_percent
            if cur is not None:
                if prev is not None:
                    self.assertLessEqual(cur - prev, 12)
                    if cur > prev:
                        saw_up_limit = True
                prev = cur
        self.assertTrue(saw_up_limit)
        # Settle at steady 78C -> 70%
        self.at(78, samples=26, gpu=40)
        self.assertEqual(self.fans.decisions[1].applied_percent, 70)
        # Drop suddenly to 62C (raw curve 30%): step down must be <= 8% per tick
        prev = self.fans.decisions[1].applied_percent
        saw_down_limit = False
        for _ in range(12):
            self.tick(62, gpu=40)
            cur = self.fans.decisions[1].applied_percent
            self.assertLessEqual(prev - cur, 8)
            if cur < prev and cur > 30:
                saw_down_limit = True
            prev = cur
        self.assertTrue(saw_down_limit)

    def test_smart_mode_switch_resets_stale_hold_state(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("cool")
        # Engage fan 1 into MAX hold (81C on cool profile)
        self.at(81, samples=10, gpu=45)
        self.assertEqual(self.fans.decisions[1].applied_mode, MAX)
        # Cool down rolling avg while switching away and back
        self.fans.set_mode(1, AUTO)
        self.at(50, samples=6, gpu=45)
        # Switching back to SMART must not resume stale MAX hold
        self.fans.set_mode(1, SMART)
        self.tick(50, gpu=45)
        self.assertEqual(self.fans.decisions[1].applied_mode, AUTO)
        self.assertEqual(self.fans.decisions[1].reason, "firmware_idle")

    def test_suspend_time_jump_resets_window_without_slope_spike(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        self.at(50, samples=6, gpu=45)
        # Simulate laptop suspend/resume (> SUSPEND_RESET_S jump)
        self.tick(59, gpu=45, dt=SUSPEND_RESET_S + 5.0)
        d1 = self.fans.decisions[1]
        self.assertEqual(d1.slope_c_per_s, 0.0)
        self.assertEqual(d1.applied_mode, AUTO)
        self.assertEqual(d1.reason, "firmware_idle")

    def test_default_clock_counts_time_spent_suspended(self):
        self.assertIs(Fans(self.root).clock, boottime)
        with mock.patch("time.clock_gettime", return_value=42.0) as gettime:
            self.assertEqual(boottime(), 42.0)
        gettime.assert_called_once_with(time.CLOCK_BOOTTIME)

    def test_unexpected_error_forces_max_and_next_step_recovers(self):
        self.set_modes(CUSTOM, AUTO)
        self.tick(60)
        failure = RuntimeError("unexpected")
        self.assertIs(self.fans.run_guarded(mock.Mock(side_effect=failure)), failure)
        self.assertEqual(self.modes(), [MAX, MAX])
        self.assertIsNone(self.fans.run_guarded(self.fans.apply))
        self.assertEqual(self.modes(), [CUSTOM, AUTO])

    def test_guard_returns_fans_to_firmware_after_sigkill(self):
        self.set_modes(CUSTOM, MAX)
        self.tick(60)
        app = subprocess.Popen(
            [sys.executable, "-c",
             "import sys, time\n"
             "from nitrofan import guard\n"
             "g = guard.start(sys.argv[1])\n"
             "print(g.pid, flush=True)\n"
             "time.sleep(60)", str(self.root)],
            stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parent.parent)
        self.addCleanup(app.stdout.close)
        self.addCleanup(app.wait)
        self.addCleanup(app.kill)
        self.assertTrue(app.stdout.readline().strip().isdigit())
        time.sleep(0.3)
        self.assertEqual(self.modes(), [CUSTOM, MAX])
        app.send_signal(signal.SIGKILL)
        deadline = time.monotonic() + 10
        while self.modes() != [AUTO, AUTO] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.modes(), [AUTO, AUTO])

    def test_safety_override_beats_smart_and_reports_hw_ceiling(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        # Sustained 88C triggers safety_hot across both fans
        self.at(88, samples=6, gpu=45)
        self.assertEqual(self.modes(), [MAX, MAX])
        self.assertEqual(self.fans.decisions[1].reason, "safety_hot")
        self.assertEqual(self.fans.decisions[2].reason, "safety_hot")
        self.assertFalse(self.fans.decisions[1].at_hw_ceiling)
        # Hold >= CEILING_HOLD_S at >= HOT_C with both fans at MAX -> reports hw ceiling
        start = self.fans.ceiling_since
        self.assertIsNotNone(start)
        while self.clock() - start < CEILING_HOLD_S:
            self.tick(88, gpu=45)
        self.assertTrue(self.fans.decisions[1].at_hw_ceiling)
        self.assertTrue(self.fans.decisions[2].at_hw_ceiling)

    def test_blind_sensor_after_hot_does_not_report_hw_ceiling(self):
        self.set_modes(SMART, SMART)
        self.fans.set_profile("balanced")
        self.at(88, samples=6, gpu=45)
        self.assertGreaterEqual(self.fans.cpu_avg, 85.0)
        self.assertIsNotNone(self.fans.ceiling_since)
        (self.dev / "temp1_input").unlink()
        for _ in range(int(CEILING_HOLD_S // SAMPLE_SECONDS) + 2):
            self.clock.advance(SAMPLE_SECONDS)
            self.fans.sample()
            self.fans.apply()
        self.assertIsNone(self.fans.cpu)
        self.assertIsNone(self.fans.ceiling_since)
        for fan in (1, 2):
            self.assertEqual(self.fans.decisions[fan].reason, "safety_blind")
            self.assertFalse(self.fans.decisions[fan].at_hw_ceiling)

    def test_smart_profile_persists_and_loads_backward_compatibly(self):
        path = self.root / "config/settings.json"
        # Save with cool profile and SMART mode
        self.set_modes(SMART, AUTO)
        self.fans.set_profile("cool")
        self.fans.save(path)
        again = Fans(self.root, clock=self.clock)
        again.load(path)
        self.assertEqual(again.mode, {1: SMART, 2: AUTO})
        self.assertEqual(again.profile, "cool")
        # Legacy JSON without "profile" still loads modes & preserves valid profile
        path.write_text('{"1": ["1", 55], "2": ["0", 70]}')
        legacy = Fans(self.root, clock=self.clock)
        legacy.load(path)
        self.assertEqual(legacy.mode, {1: CUSTOM, 2: MAX})
        self.assertEqual(legacy.percent, {1: 55, 2: 70})
        self.assertIn(legacy.profile, PROFILES)
        self.assertEqual(legacy.profile, "balanced")

    def test_bad_smart_profile_ignored_on_load(self):
        path = self.root / "settings.json"
        self.fans.set_profile("cool")
        for bad in (
            '{"1": ["smart", 60], "2": ["2", 70], "profile": "turbo"}',
            '{"1": ["smart", 60], "2": ["2", 70], "profile": 123}',
            '{"1": ["smart", 60], "2": ["2", 70], "profile": null}',
        ):
            path.write_text(bad)
            self.fans.load(path)
            self.assertEqual(self.fans.mode, {1: SMART, 2: AUTO})
            self.assertEqual(self.fans.profile, "cool")

    def test_device_and_cpu_sensor_cache_invalidate_on_renumber(self):
        hwmon4 = self.root / "class/hwmon/hwmon4"
        hwmon4.mkdir(parents=True)
        (hwmon4 / "name").write_text("coretemp")
        (hwmon4 / "temp1_input").write_text("71000")
        self.assertEqual(self.fans.device(), self.dev)
        self.assertEqual(self.fans.cpu_temp(), 71)
        hwmon7 = self.root / "devices/platform/acer-wmi/hwmon/hwmon7"
        self.dev.rename(hwmon7)
        hwmon9 = self.root / "class/hwmon/hwmon9"
        hwmon4.rename(hwmon9)
        (hwmon9 / "temp1_input").write_text("74000")
        self.assertEqual(self.fans.device(), hwmon7)
        self.assertEqual(self.fans.cpu_temp(), 74)

    def test_low_memory_persists_and_rejects_non_bool(self):
        path = self.root / "config/settings.json"
        self.assertFalse(self.fans.low_memory)
        self.fans.set_low_memory(True)
        self.fans.save(path)
        again = Fans(self.root, clock=self.clock)
        again.load(path)
        self.assertTrue(again.low_memory)
        for bad in (
            '{"1": ["2", 70], "2": ["2", 70], "low_memory": "true"}',
            '{"1": ["2", 70], "2": ["2", 70], "low_memory": 1}',
            '{"1": ["2", 70], "2": ["2", 70], "low_memory": null}',
        ):
            path.write_text(bad)
            again.load(path)
            self.assertTrue(again.low_memory)

    def test_sys_temp_tracks_temp3_and_resets_after_suspend(self):
        (self.dev / "temp3_input").write_text("56000")
        self.tick(50)
        self.assertEqual(self.fans.sys_t, 56)
        self.assertAlmostEqual(self.fans.sys_avg, 56.0, delta=0.1)
        (self.dev / "temp3_input").write_text("78000")
        self.tick(80)
        self.assertEqual(self.fans.sys_t, 78)
        self.assertAlmostEqual(self.fans.sys_avg, 67.0, delta=0.1)
        # Suspend jump clears rolling average before recording new reading
        (self.dev / "temp3_input").write_text("50000")
        self.tick(50, dt=SUSPEND_RESET_S + 5.0)
        self.assertEqual(self.fans.sys_t, 50)
        self.assertAlmostEqual(self.fans.sys_avg, 50.0, delta=0.1)

    def test_power_mitigate_steps_down_at_ceiling_and_restores_on_cool_or_disable(self):
        no_turbo = self.root / "devices/system/cpu/intel_pstate/no_turbo"
        no_turbo.parent.mkdir(parents=True)
        no_turbo.write_text("0")
        epp = self.root / "devices/system/cpu/cpu0/cpufreq/energy_performance_preference"
        epp.parent.mkdir(parents=True)
        epp.write_text("balance_performance")
        (epp.parent / "energy_performance_available_preferences").write_text(
            "default performance balance_performance balance_power power")
        state_file = self.root / "power-state.json"
        self.fans.power.state_path = state_file

        self.set_modes(SMART, SMART)
        self.fans.set_power_mitigate(True)
        self.at(88, samples=6, gpu=45)
        self.assertFalse(self.fans.power_mitigating)
        start = self.fans.ceiling_since
        while self.clock() - start < CEILING_HOLD_S:
            self.tick(88, gpu=45)
        # Stage 1: balance_power, turbo still enabled
        self.assertTrue(self.fans.power_mitigating)
        self.assertEqual(self.fans.power.stage, 1)
        self.assertEqual(no_turbo.read_text(), "0")
        self.assertEqual(epp.read_text(), "balance_power")
        self.assertTrue(state_file.exists())

        # Stage 2 after POWER_STAGE2_HOLD_S: turbo off + EPP power
        stage1_t = self.fans.power.stage_since
        while self.clock() - stage1_t < POWER_STAGE2_HOLD_S:
            self.tick(88, gpu=45)
        self.assertEqual(self.fans.power.stage, 2)
        self.assertEqual(no_turbo.read_text(), "1")
        self.assertEqual(epp.read_text(), "power")

        # Cooling below COOL_C after HOLD_SECONDS restores original values
        self.at(70, samples=int(HOLD_SECONDS // SAMPLE_SECONDS) + 2, gpu=45)
        self.assertFalse(self.fans.power_mitigating)
        self.assertEqual(self.fans.power.stage, 0)
        self.assertEqual(no_turbo.read_text(), "0")
        self.assertEqual(epp.read_text(), "balance_performance")
        self.assertFalse(state_file.exists())

        # Re-engage stage 1 and verify disabling power_mitigate restores immediately
        self.at(88, samples=6, gpu=45)
        start = self.fans.ceiling_since
        while self.clock() - start < CEILING_HOLD_S:
            self.tick(88, gpu=45)
        self.assertEqual(self.fans.power.stage, 1)
        self.fans.set_power_mitigate(False)
        self.assertFalse(self.fans.power_mitigating)
        self.assertEqual(epp.read_text(), "balance_performance")
        self.assertFalse(state_file.exists())

    def test_power_mitigate_rolls_back_partial_write_and_backs_off(self):
        epp0 = self.root / "devices/system/cpu/cpu0/cpufreq/energy_performance_preference"
        epp1 = self.root / "devices/system/cpu/cpu1/cpufreq/energy_performance_preference"
        epp0.parent.mkdir(parents=True)
        epp1.parent.mkdir(parents=True)
        epp0.write_text("balance_performance")
        epp1.write_text("balance_performance")

        orig_write_text = Path.write_text

        def fail_epp1(path_self, data, *args, **kwargs):
            if path_self == epp1:
                raise PermissionError(13, "Permission denied", str(path_self))
            return orig_write_text(path_self, data, *args, **kwargs)

        self.set_modes(SMART, SMART)
        self.fans.set_power_mitigate(True)
        self.at(88, samples=6, gpu=45)
        start = self.fans.ceiling_since
        with mock.patch.object(Path, "write_text", fail_epp1):
            while self.clock() - start < CEILING_HOLD_S:
                self.tick(88, gpu=45)
        # Rolled back cpu0, recorded error, stayed at stage 0, backed off retry
        self.assertFalse(self.fans.power_mitigating)
        self.assertEqual(self.fans.power.stage, 0)
        self.assertEqual(epp0.read_text(), "balance_performance")
        self.assertEqual(epp1.read_text(), "balance_performance")
        self.assertIsNotNone(self.fans.power_mitigate_error)
        self.assertAlmostEqual(self.fans.power._retry_after, self.clock() + POWER_RETRY_BACKOFF_S, delta=0.1)

    def test_power_mitigate_restores_on_restore_and_suspend(self):
        epp = self.root / "devices/system/cpu/cpu0/cpufreq/energy_performance_preference"
        epp.parent.mkdir(parents=True)
        epp.write_text("balance_performance")
        self.set_modes(SMART, SMART)
        self.fans.set_power_mitigate(True)
        self.at(88, samples=6, gpu=45)
        start = self.fans.ceiling_since
        while self.clock() - start < CEILING_HOLD_S:
            self.tick(88, gpu=45)
        self.assertEqual(epp.read_text(), "balance_power")
        self.fans.restore()
        self.assertFalse(self.fans.power_mitigating)
        self.assertEqual(epp.read_text(), "balance_performance")

        # Re-engage and verify suspend jump restores power state
        self.at(88, samples=6, gpu=45)
        start = self.fans.ceiling_since
        while self.clock() - start < CEILING_HOLD_S:
            self.tick(88, gpu=45)
        self.assertEqual(epp.read_text(), "balance_power")
        self.tick(50, dt=SUSPEND_RESET_S + 5.0)
        self.assertFalse(self.fans.power_mitigating)
        self.assertEqual(epp.read_text(), "balance_performance")

    def test_guard_restores_power_state_after_sigkill_and_ignores_outside_paths(self):
        import json
        no_turbo = self.root / "devices/system/cpu/intel_pstate/no_turbo"
        no_turbo.parent.mkdir(parents=True)
        no_turbo.write_text("1")
        outside = self.root / "outside_no_turbo"
        outside.write_text("keep")
        state_file = self.root / "power-state.json"
        state_file.write_text(json.dumps({
            str(no_turbo.resolve()): "0",
            str(outside.resolve()): "overwrite",
        }))
        app = subprocess.Popen(
            [sys.executable, "-c",
             "import sys, time\n"
             "from nitrofan import guard\n"
             "g = guard.start(sys.argv[1], sys.argv[2])\n"
             "print(g.pid, flush=True)\n"
             "time.sleep(60)", str(self.root), str(state_file)],
            stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parent.parent)
        self.addCleanup(app.stdout.close)
        self.addCleanup(app.wait)
        self.addCleanup(app.kill)
        self.assertTrue(app.stdout.readline().strip().isdigit())
        time.sleep(0.2)
        app.send_signal(signal.SIGKILL)
        deadline = time.monotonic() + 10
        while no_turbo.read_text() != "0" and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(no_turbo.read_text(), "0")
        self.assertEqual(outside.read_text(), "keep")
        self.assertFalse(state_file.exists())

    def test_power_mitigate_persists_and_rejects_non_bool(self):
        path = self.root / "config/settings.json"
        self.assertFalse(self.fans.power_mitigate)
        self.fans.set_power_mitigate(True)
        self.fans.save(path)
        again = Fans(self.root, clock=self.clock)
        again.load(path)
        self.assertTrue(again.power_mitigate)
        for bad in (
            '{"1": ["2", 70], "2": ["2", 70], "power_mitigate": "true"}',
            '{"1": ["2", 70], "2": ["2", 70], "power_mitigate": 1}',
            '{"1": ["2", 70], "2": ["2", 70], "power_mitigate": null}',
        ):
            path.write_text(bad)
            again.load(path)
            self.assertTrue(again.power_mitigate)


if __name__ == "__main__":
    unittest.main()
