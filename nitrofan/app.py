"""GTK4 window."""
import json
import os
import signal
import sys
import traceback
from collections import deque
from pathlib import Path


def _early_config_path():
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "nitro-fan/settings.json"


def _apply_low_memory_renderer():
    if "GSK_RENDERER" in os.environ:
        return
    try:
        saved = json.loads(_early_config_path().read_text())
    except (OSError, UnicodeDecodeError, ValueError):
        return
    if isinstance(saved, dict) and saved.get("low_memory") is True:
        os.environ["GSK_RENDERER"] = "cairo"


_apply_low_memory_renderer()

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gsk, Gtk

try:
    from gi.repository import GLibUnix
    _signal_add = GLibUnix.signal_add
except ImportError:
    _signal_add = GLib.unix_signal_add

from .core import (
    AUTO, COOL_C, CUSTOM, HOT_C, MAX, MIN_PERCENT, PROFILES,
    SAMPLE_SECONDS, SMART, Fans,
)
from . import guard
from .tray import Tray

APP_ID = "io.github.sumit4983.NitroFan"
SETTINGS = Path(GLib.get_user_config_dir()) / "nitro-fan/settings.json"
POWER_STATE = Path(GLib.get_user_config_dir()) / "nitro-fan/power-state.json"
AUTOSTART = Path(GLib.get_user_config_dir()) / f"autostart/{APP_ID}.desktop"
AUTOSTART_ENTRY = """[Desktop Entry]
Type=Application
Name=Nitro Fan
Exec=/usr/local/bin/nitro-fan --background
"""

# Real fans turn ~100 times a second, which a screen cannot show: scale down.
FULL_RPM = 6100
FULL_TURNS_PER_SECOND = 1.6
BLADES = 11
PICTURE_SCALE = 2
MIN_FRAME_SECONDS = 1 / 24  # smooth enough while avoiding 60 FPS CPU burn

# measured from NitroSense screenshots
RED = "#e60000"
DARK_RED = "#6f0000"
ORANGE_DARK = "#ff9a3c"
ORANGE_LIGHT = "#c45a00"
MODE_NAMES = {AUTO: "Firmware", SMART: "Smart", CUSTOM: "Custom", MAX: "Max"}
PROFILE_NAMES = {"balanced": "Balanced", "cool": "Cool"}
CSS = f"""
@define-color accent_bg_color {RED};
@define-color accent_fg_color #ffffff;
:root {{ --accent-bg-color: {RED}; --accent-fg-color: #ffffff; }}
togglebutton:checked, button.toggle:checked {{ background: {RED}; color: #ffffff; }}
togglebutton.overridden:checked, button.toggle.overridden:checked {{
    background: #5f5f63;
    color: #ffffff;
}}
scale > trough > highlight {{ background: {RED}; }}
scale:disabled > trough > highlight {{ background: {DARK_RED}; }}
"""


def gpu_color():
    return ORANGE_DARK if Adw.StyleManager.get_default().get_dark() else ORANGE_LIGHT


def _color(spec):
    rgba = Gdk.RGBA()
    rgba.parse(spec)
    return rgba


def _circle(radius):
    path = Gsk.PathBuilder.new()
    path.add_circle(Graphene.Point().init(0, 0), radius)
    return path.to_path()


def _blade():
    path = Gsk.PathBuilder.new()
    path.move_to(-4, -19)
    path.cubic_to(0, -38, 8, -55, 30, -56)
    path.cubic_to(36, -55, 41, -51, 44, -46)
    path.cubic_to(26, -45, 15, -32, 15, -13)
    path.close()
    return path.to_path()


def _gradient(snapshot, path, radius, *colors):
    """Fill path with a top-left to bottom-right gradient."""
    stops = []
    for index, spec in enumerate(colors):
        stop = Gsk.ColorStop()
        stop.offset = index / (len(colors) - 1)
        stop.color = _color(spec)
        stops.append(stop)
    snapshot.push_fill(path, Gsk.FillRule.WINDING)
    snapshot.append_linear_gradient(
        Graphene.Rect().init(-radius, -radius, 2 * radius, 2 * radius),
        Graphene.Point().init(-radius * 0.7, -radius * 0.7),
        Graphene.Point().init(radius * 0.7, radius * 0.7), stops)
    snapshot.pop()


def _draw_housing(snapshot):
    _gradient(snapshot, _circle(74), 74, "#8a8a90", "#3a3a3e", "#66666c")
    _gradient(snapshot, _circle(69), 69, "#08080a", "#252528")
    snapshot.rotate(45)
    for _ in range(4):
        snapshot.save()
        snapshot.translate(Graphene.Point().init(0, -71.5))
        snapshot.append_fill(_circle(1.8), Gsk.FillRule.WINDING, _color("#1a1a1c"))
        snapshot.restore()
        snapshot.rotate(90)


def _draw_blades(snapshot):
    blade, edge = _blade(), Gsk.Stroke.new(0.8)
    for _ in range(BLADES):
        _gradient(snapshot, blade, 60, "#ff4040", RED, DARK_RED)
        snapshot.append_stroke(blade, edge, _color("rgba(255,140,140,0.55)"))
        snapshot.rotate(360 / BLADES)


def _draw_hub(snapshot):
    _gradient(snapshot, _circle(23), 23, "#5a5a60", "#121214")
    snapshot.append_stroke(_circle(17), Gsk.Stroke.new(2), _color(RED))
    _gradient(snapshot, _circle(13), 13, "#d8d8de", "#55555c", "#2a2a2e")


class FanWheel(Gtk.Widget):
    def __init__(self):
        super().__init__(
            width_request=150, height_request=150, hexpand=True,
            accessible_role=Gtk.AccessibleRole.PRESENTATION,
        )
        self.rpm = 0
        self.angle = 0.0
        self.last_frame = None
        self.pictures = None
        self.low_memory = False
        self.add_tick_callback(self.on_frame)

    def set_low_memory(self, enabled):
        self.low_memory = bool(enabled)
        if self.low_memory:
            self.last_frame = None

    def on_frame(self, _widget, clock):
        if self.low_memory or not self.rpm or not self.get_mapped():
            self.last_frame = None
            return GLib.SOURCE_CONTINUE
        root = self.get_root()
        if root is not None and not root.is_active():
            self.last_frame = None
            return GLib.SOURCE_CONTINUE
        now = clock.get_frame_time() / 1e6
        if self.last_frame is None:
            self.last_frame = now
            return GLib.SOURCE_CONTINUE
        elapsed = now - self.last_frame
        if elapsed < MIN_FRAME_SECONDS:
            return GLib.SOURCE_CONTINUE
        self.last_frame = now
        settings = Gtk.Settings.get_default()
        animate = settings is not None and settings.props.gtk_enable_animations
        if animate:
            turns = self.rpm / FULL_RPM * FULL_TURNS_PER_SECOND
            self.angle = (self.angle + turns * 360 * elapsed) % 360
            self.queue_draw()
        return GLib.SOURCE_CONTINUE

    def picture(self, draw):
        """Draw a part once, enlarged. Redrawing its curves every frame costs far more CPU."""
        size = 150 * PICTURE_SCALE
        snapshot = Gtk.Snapshot()
        snapshot.scale(PICTURE_SCALE, PICTURE_SCALE)
        snapshot.translate(Graphene.Point().init(75, 75))
        draw(snapshot)
        return self.get_native().get_renderer().render_texture(
            snapshot.to_node(), Graphene.Rect().init(0, 0, size, size))

    def do_snapshot(self, snapshot):
        if self.pictures is None:
            self.pictures = [self.picture(d) for d in (_draw_housing, _draw_blades, _draw_hub)]
        width, height = self.get_width(), self.get_height()
        snapshot.translate(Graphene.Point().init(width / 2, height / 2))
        scale = min(width, height) / 150
        snapshot.scale(scale, scale)
        area = Graphene.Rect().init(-75, -75, 150, 150)
        # only the blades turn: the light on the housing and hub stays still
        for texture, angle in zip(self.pictures, (0, self.angle, 0)):
            snapshot.save()
            snapshot.rotate(angle)
            snapshot.append_scaled_texture(texture, Gsk.ScalingFilter.LINEAR, area)
            snapshot.restore()


class Graph(Gtk.Widget):
    """CPU (solid) and GPU (dashed) temperature over the last five minutes."""
    SAMPLES = 300 // SAMPLE_SECONDS
    LOW, HIGH = 30, 100
    TICKS = (30, 50, 70, 100)

    def __init__(self):
        super().__init__(
            height_request=128, hexpand=True,
            accessible_role=Gtk.AccessibleRole.IMG,
        )
        self.history = deque(maxlen=self.SAMPLES)

    def add(self, cpu, gpu):
        self.history.append((cpu, gpu))
        cpu_text = f"{cpu}°C" if cpu is not None else "unavailable"
        gpu_text = f"{gpu}°C" if gpu is not None else "unavailable"
        self.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [f"Temperature history, last 5 minutes. CPU {cpu_text}, GPU {gpu_text}. Safety threshold {HOT_C}°C."],
        )
        self.queue_draw()

    def do_snapshot(self, snapshot):
        width, height = self.get_width(), self.get_height()
        axis_h = self.create_pango_layout("30°").get_pixel_size()[1]
        left, top = 40, max(10, axis_h // 2 + 1)
        bottom = height - axis_h - 6

        def y(celsius):
            part = (min(max(celsius, self.LOW), self.HIGH) - self.LOW) / (self.HIGH - self.LOW)
            return bottom - part * (bottom - top)

        text = self.get_color()
        for celsius in self.TICKS:
            layout = self.create_pango_layout(f"{celsius}°")
            snapshot.save()
            snapshot.translate(Graphene.Point().init(0, y(celsius) - layout.get_pixel_size()[1] / 2))
            snapshot.append_layout(layout, text)
            snapshot.restore()
            snapshot.append_color(_color("rgba(128,128,128,0.35)"),
                                  Graphene.Rect().init(left, y(celsius), width - left, 1))

        hot_y = y(HOT_C)
        hot_path = Gsk.PathBuilder.new()
        hot_path.move_to(left, hot_y)
        hot_path.line_to(width, hot_y)
        hot_stroke = Gsk.Stroke.new(1.5)
        hot_stroke.set_dash([4, 4])
        snapshot.append_stroke(hot_path.to_path(), hot_stroke, _color("rgba(230,0,0,0.45)"))
        hot_layout = self.create_pango_layout(f"{HOT_C}°")
        hot_w, hot_h = hot_layout.get_pixel_size()
        snapshot.save()
        snapshot.translate(Graphene.Point().init(width - hot_w, hot_y - hot_h - 1))
        snapshot.append_layout(hot_layout, _color("rgba(230,0,0,0.75)"))
        snapshot.restore()

        axis_y = bottom + 4
        for text_label, right_align in (("-5m", False), ("now", True)):
            layout = self.create_pango_layout(text_label)
            x = (width - layout.get_pixel_size()[0]) if right_align else left
            snapshot.save()
            snapshot.translate(Graphene.Point().init(x, axis_y))
            snapshot.append_layout(layout, text)
            snapshot.restore()

        step = (width - left) / (self.SAMPLES - 1)
        for index, spec, dashes in ((1, gpu_color(), [5, 3]), (0, RED, [])):
            path = Gsk.PathBuilder.new()
            drawing = False
            for age, reading in enumerate(reversed(self.history)):
                if reading[index] is None:
                    drawing = False
                    continue
                (path.line_to if drawing else path.move_to)(width - age * step, y(reading[index]))
                drawing = True
            stroke = Gsk.Stroke.new(2)
            stroke.set_dash(dashes)
            snapshot.append_stroke(path.to_path(), stroke, _color(spec))


class Window(Adw.ApplicationWindow):
    def __init__(self, app, fans):
        super().__init__(application=app, title="Nitro Fan", default_width=640,
                         resizable=False)
        self.fans = fans
        self._batching = False
        self.apply_error = None
        self.save_error = ""
        self.ui_error = ""
        self.info_note = ""

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(18)

        self.temp = Gtk.Label(css_classes=["title-1"])
        box.append(self.temp)

        both = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        both.append(Gtk.Label(label="Both fans:"))
        both_group = Gtk.Box(css_classes=["linked"])
        both_group.update_property([Gtk.AccessibleProperty.LABEL], ["Both fans mode"])
        self.both_buttons = {}
        for text, mode in (("Firmware", AUTO), ("Smart", SMART), ("Max", MAX)):
            button = Gtk.ToggleButton(label=text)
            button.connect("clicked", self.on_both, mode)
            self.both_buttons[mode] = button
            both_group.append(button)
        both.append(both_group)
        box.append(both)

        self.profile_row = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        self.profile_row.append(Gtk.Label(label="Smart profile"))
        profile_box = Gtk.Box(css_classes=["linked"])
        profile_box.update_property([Gtk.AccessibleProperty.LABEL], ["Smart profile"])
        self.profile_buttons = {}
        first = None
        for prof in PROFILES:
            button = Gtk.ToggleButton(label=PROFILE_NAMES.get(prof, prof.title()))
            if first is None:
                first = button
            else:
                button.set_group(first)
            button.set_active(prof == fans.profile)
            button.connect("toggled", self.on_profile, prof)
            self.profile_buttons[prof] = button
            profile_box.append(button)
        self.profile_row.append(profile_box)
        box.append(self.profile_row)

        row = Gtk.Box(homogeneous=True, spacing=24)
        self.wheels, self.rpm_labels, self.override_labels = [], [], []
        self.scales, self.buttons = [], []
        for number, name in enumerate(("CPU fan", "GPU fan"), start=1):
            column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            wheel = FanWheel()
            wheel.set_low_memory(fans.low_memory)
            label = Gtk.Label()
            override = Gtk.Label(css_classes=["caption", "dim-label"])
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, MIN_PERCENT, 100, 5)
            scale.set_value(fans.percent[number])
            scale.set_draw_value(True)
            scale.set_format_value_func(lambda _s, value: f"{value:.0f}%")
            scale.update_property([Gtk.AccessibleProperty.LABEL], [f"{name} speed"])
            scale.connect("value-changed", self.on_percent, number)
            modes = Gtk.Box(css_classes=["linked"])
            modes.update_property([Gtk.AccessibleProperty.LABEL], [f"{name} mode"])
            buttons = {}
            for text, mode in (("Firmware", AUTO), ("Smart", SMART), ("Custom", CUSTOM), ("Max", MAX)):
                button = Gtk.ToggleButton(label=text)
                if buttons:
                    button.set_group(buttons[AUTO])
                buttons[mode] = button
                button.set_active(mode == fans.mode[number])
                button.connect("toggled", self.on_mode, number, mode)
                modes.append(button)
            title = Gtk.Label(label=name, css_classes=["heading"])
            for widget in (wheel, title, label, override, modes, scale):
                column.append(widget)
            self.wheels.append(wheel)
            self.rpm_labels.append(label)
            self.override_labels.append(override)
            self.scales.append(scale)
            self.buttons.append(buttons)
            row.append(column)
        box.append(row)
        self.controls = (both, self.profile_row, row)

        box.append(Gtk.Label(
            label="Firmware: laptop controls speed, 85°C protection stays on. Quit turns protection off.\n"
                  "Smart: proactive curve with quiet idle handoff. Custom/Max: manual (≥30%).\n"
                  "Tested on AN515-52 only (15–20s spool lag, ~6122 RPM max).",
            wrap=True, justify=Gtk.Justification.CENTER, css_classes=["caption", "dim-label"]))

        self.legend = Gtk.Label(
            use_markup=True, xalign=0, css_classes=["caption"],
            label=self._legend_markup())
        box.append(self.legend)
        self.graph = Graph()
        box.append(self.graph)

        style_manager = Adw.StyleManager.get_default()
        self._theme_handler = style_manager.connect("notify::dark", self.on_theme_changed)
        self.connect("destroy", lambda *_: style_manager.disconnect(self._theme_handler))

        details_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        details_box.set_margin_top(6)
        self.detail_labels = {}
        for number in (1, 2):
            detail = Gtk.Label(xalign=0, selectable=True, wrap=True,
                               css_classes=["caption", "monospace"])
            self.detail_labels[number] = detail
            details_box.append(detail)
        self.sys_detail_label = Gtk.Label(xalign=0, selectable=True, wrap=True,
                                          css_classes=["caption", "monospace"])
        details_box.append(self.sys_detail_label)
        details_box.append(Gtk.Label(
            label="Algorithm math & limits: docs/COOLING.md",
            xalign=0, css_classes=["caption", "dim-label"]))
        box.append(Gtk.Expander(label="Cooling details", child=details_box))

        view = Adw.ToolbarView(content=box)
        header = Adw.HeaderBar()
        menu = Gio.Menu()
        menu.append("Start at login", "app.autostart")
        menu.append("Low-memory mode", "app.low_memory")
        menu.append("Step down CPU power at ceiling", "app.power_mitigate")
        menu.append("Hide to tray (keeps running)", "app.hide")
        menu.append("Quit app (return fans to firmware)", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Menu"))
        view.add_top_bar(header)
        self.banner = Adw.Banner()
        view.add_top_bar(self.banner)
        self.set_content(view)
        self.connect("close-request", self.on_close)
        self.saved = None
        self.told = False
        self.graph.add(fans.cpu, fans.gpu)
        self.refresh()
        self.save()
        GLib.timeout_add_seconds(SAMPLE_SECONDS, self.tick)

    def _legend_markup(self):
        return (f'Last 5 minutes   <span foreground="{RED}">━━</span> CPU   '
                f'<span foreground="{gpu_color()}">╍╍</span> GPU')

    def on_theme_changed(self, *_args):
        self.legend.set_label(self._legend_markup())
        self.graph.queue_draw()

    def on_close(self, _window):
        """Keep protecting the laptop after the window closes."""
        self.set_visible(False)
        if not self.told:
            self.told = True
            note = Gio.Notification.new("Nitro Fan is still running in the tray")
            note.set_body("Closing the window keeps your settings and heat protection active. "
                          "Quit to return fans to laptop firmware.")
            note.add_button("Quit app", "app.quit")
            self.get_application().send_notification("background", note)
        return True

    def tick(self):
        # GLib drops a timer whose callback raises, which would silently end heat protection
        error = self.fans.run_guarded(self.update)
        if error is not None:
            traceback.print_exception(error)
            self.banner.set_title(f"Internal error, both fans set to Max: {error}")
            self.banner.set_revealed(True)
        return GLib.SOURCE_CONTINUE

    def update(self):
        self.fans.sample()
        self.graph.add(self.fans.cpu, self.fans.gpu)
        self.refresh()
        self.save()

    def set_io_error(self, message):
        self.ui_error = message or ""
        self._update_banner(self.fans.device() is not None)

    def set_low_memory(self, enabled):
        self.fans.set_low_memory(enabled)
        for wheel in self.wheels:
            wheel.set_low_memory(enabled)
        using_cairo = os.environ.get("GSK_RENDERER") == "cairo"
        if enabled and not using_cairo:
            self.info_note = "Low-memory mode: animation off. Reopen Nitro Fan to switch to the software renderer."
        elif not enabled and using_cairo:
            self.info_note = "Low-memory mode off: animation on. Reopen Nitro Fan to use the default renderer."
        else:
            self.info_note = ""
        self.save()
        self._update_banner(self.fans.device() is not None)

    def set_power_mitigate(self, enabled):
        self.fans.set_power_mitigate(enabled)
        self.save()
        self._update_banner(self.fans.device() is not None)

    def save(self):
        current = (dict(self.fans.mode), dict(self.fans.percent),
                   self.fans.profile, self.fans.low_memory, self.fans.power_mitigate)
        if current != self.saved:
            try:
                self.fans.save(SETTINGS)
            except OSError as error:
                print(f"nitro-fan: could not save settings: {error}", file=sys.stderr)
                self.save_error = f"Could not save settings: {error}"
                self._update_banner(self.fans.device() is not None)
            else:
                self.saved = current
                if self.save_error:
                    self.save_error = ""
                    self._update_banner(self.fans.device() is not None)

    def on_mode(self, button, number, mode):
        if button.get_active():
            self.fans.set_mode(number, mode)
            if not self._batching:
                self.refresh()

    def on_profile(self, button, prof):
        if button.get_active():
            self.fans.set_profile(prof)
            self.refresh()

    def on_both(self, _button, mode):
        if self.fans.device() is None:
            return
        self._batching = True
        try:
            for number, buttons in enumerate(self.buttons, start=1):
                self.fans.set_mode(number, mode)
                buttons[mode].set_active(True)
        finally:
            self._batching = False
        self.refresh()

    def on_percent(self, scale, number):
        self.fans.percent[number] = scale.get_value()
        self.refresh()

    def _update_banner(self, available):
        fans = self.fans
        if not available:
            message = "Fan control is not available. Verify both fans are exposed and run install.sh, then reopen."
        elif isinstance(self.apply_error, PermissionError):
            message = "Permission denied writing fan controls. Confirm you are in the 'sudo' group and log out/in again."
        elif self.apply_error is not None:
            message = f"Could not set the fans: {self.apply_error}"
        elif fans.boosting and fans.cpu is None:
            message = "No CPU temperature reading: both fans forced to Max."
        elif fans.power_mitigating:
            stage_desc = "EPP balance_power" if fans.power.stage == 1 else "turbo off + EPP power"
            message = f"At hardware max RPM: CPU power stepped down (stage {fans.power.stage}: {stage_desc}) until below {COOL_C}°C."
        elif any(d.at_hw_ceiling for d in fans.decisions.values()):
            extra = f" Power step-down failed: {fans.power_mitigate_error}" if fans.power_mitigate_error else ""
            message = f"At hardware maximum RPM: sustained high temperature cannot be reduced further by fan speed alone.{extra}"
        elif fans.boosting:
            message = f"Heat protection active (10s avg ≥ {HOT_C}°C): both fans forced to Max until below {COOL_C}°C."
        elif self.save_error:
            message = self.save_error
        elif self.ui_error:
            message = self.ui_error
        elif self.info_note:
            message = self.info_note
        else:
            message = ""
        self.banner.set_title(message)
        self.banner.set_revealed(bool(message))

    def _format_decision(self, name, decision):
        if decision is None:
            return f"{name}: no data yet"
        applied = MODE_NAMES.get(decision.applied_mode, decision.applied_mode)
        if decision.applied_mode == CUSTOM and decision.applied_percent is not None:
            applied = f"{applied} ({decision.applied_percent}%)"
        avg = f"{decision.rolling_avg:.1f}°C" if decision.rolling_avg is not None else "--"
        eff = f"{decision.effective_temp:.1f}°C" if decision.effective_temp is not None else "--"
        return (
            f"{name}: Applied={applied}  Reason={decision.reason}\n"
            f"  10s avg={avg}  Slope={decision.slope_c_per_s:.2f}°C/s  "
            f"Effective={eff}  Hold={decision.hold_remaining_s:.0f}s"
        )

    def refresh(self):
        fans = self.fans
        available = fans.device() is not None
        for widget in self.controls:
            widget.set_sensitive(available)
        self.profile_row.set_visible(any(m == SMART for m in fans.mode.values()))
        for mode_key, btn in self.both_buttons.items():
            btn.set_active(all(m == mode_key for m in fans.mode.values()))
        for number, scale in enumerate(self.scales, start=1):
            scale.set_sensitive(available and fans.mode[number] == CUSTOM)
        self.apply_error = None
        try:
            fans.apply()
        except OSError as error:
            self.apply_error = error
        self._update_banner(available)

        cpu, gpu, sys_t = fans.cpu, fans.gpu, fans.sys_t
        label_text = f"CPU {cpu}°C" if cpu is not None else "CPU --"
        if gpu is not None:
            label_text = f"{label_text}   GPU {gpu}°C"
        self.temp.set_label(label_text)
        sys_avg = f"{fans.sys_avg:.1f}°C" if fans.sys_avg is not None else "--"
        sys_cur = f"{sys_t}°C" if sys_t is not None else "--"
        if fans.power_mitigating:
            mit_state = f"stage {fans.power.stage}"
        else:
            mit_state = "on" if fans.power_mitigate else "off"
        if fans.power_mitigate_error:
            mit_state = f"{mit_state} ({fans.power_mitigate_error})"
        self.sys_detail_label.set_label(
            f"System (temp3): {sys_cur}  10s avg={sys_avg}  Power step-down={mit_state}")
        for number, name, wheel, label, override, mode_buttons in zip(
                (1, 2), ("CPU fan", "GPU fan"),
                self.wheels, self.rpm_labels, self.override_labels, self.buttons):
            rpm = fans.rpm(number)
            wheel.rpm = rpm or 0
            label.set_label(f"{rpm} RPM" if rpm is not None else "-- RPM")
            decision = fans.decisions.get(number)
            overridden = fans.boosting and fans.mode[number] != MAX
            if overridden:
                override_text = "Forced → Max"
            elif decision is not None and decision.reason == "safety_write_error" and fans.mode[number] != MAX:
                override_text = "Forced → Max"
                overridden = True
            elif decision is not None and decision.requested_mode == SMART:
                if decision.applied_mode == MAX:
                    override_text = "Smart → Max"
                elif decision.applied_mode == CUSTOM and decision.applied_percent is not None:
                    override_text = f"Smart → {decision.applied_percent}%"
                else:
                    override_text = "Smart → Firmware"
            else:
                override_text = ""
            override.set_label(override_text)
            for mode_key, btn in mode_buttons.items():
                if overridden and mode_key == fans.mode[number]:
                    btn.add_css_class("overridden")
                else:
                    btn.remove_css_class("overridden")
            self.detail_labels[number].set_label(self._format_decision(name, decision))


def main():
    app = Adw.Application(application_id=APP_ID)
    background = "--background" in sys.argv[1:]
    fans = window = tray = crash_guard = None

    def on_autostart(action, value):
        try:
            if value.get_boolean():
                AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
                AUTOSTART.write_text(AUTOSTART_ENTRY)
            else:
                AUTOSTART.unlink(missing_ok=True)
            action.set_state(value)
        except OSError as error:
            message = f"Could not change start at login: {error}"
            print(f"nitro-fan: {message}", file=sys.stderr)
            if window is not None:
                window.set_io_error(message)
        else:
            if window is not None:
                window.set_io_error("")

    def on_low_memory(action, value):
        enabled = value.get_boolean()
        action.set_state(value)
        if window is not None:
            window.set_low_memory(enabled)
        elif fans is not None:
            fans.set_low_memory(enabled)

    def on_power_mitigate(action, value):
        enabled = value.get_boolean()
        action.set_state(value)
        if window is not None:
            window.set_power_mitigate(enabled)
        elif fans is not None:
            fans.set_power_mitigate(enabled)

    def startup(app):
        nonlocal fans, crash_guard
        try:
            crash_guard = guard.start(power_state_path=POWER_STATE)
        except OSError as error:
            print(f"nitro-fan: could not start the crash guard: {error}", file=sys.stderr)
        fans = Fans(power_state_path=POWER_STATE)
        fans.load(SETTINGS)
        hide_action = Gio.SimpleAction.new("hide", None)
        hide_action.connect("activate", lambda *_: window.on_close(None) if window is not None else None)
        app.add_action(hide_action)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: app.quit())
        app.add_action(quit_action)
        autostart = Gio.SimpleAction.new_stateful(
            "autostart", None, GLib.Variant.new_boolean(AUTOSTART.exists()))
        autostart.connect("change-state", on_autostart)
        app.add_action(autostart)
        low_memory = Gio.SimpleAction.new_stateful(
            "low_memory", None, GLib.Variant.new_boolean(fans.low_memory))
        low_memory.connect("change-state", on_low_memory)
        app.add_action(low_memory)
        power_mitigate = Gio.SimpleAction.new_stateful(
            "power_mitigate", None, GLib.Variant.new_boolean(fans.power_mitigate))
        power_mitigate.connect("change-state", on_power_mitigate)
        app.add_action(power_mitigate)
        Gtk.Window.set_default_icon_name(APP_ID)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def activate(app):
        nonlocal background, window, tray
        if window is None:
            window = Window(app, fans)
            if app.get_dbus_connection():
                tray = Tray(app.get_dbus_connection(), APP_ID, "Nitro Fan", (
                    ("Show Nitro Fan window", app.activate),
                    ("Both fans: Firmware", lambda: window.on_both(None, AUTO)),
                    ("Both fans: Smart", lambda: window.on_both(None, SMART)),
                    ("Both fans: Max", lambda: window.on_both(None, MAX)),
                    ("Quit app (return fans to firmware)", app.quit)))
            if background:
                background = False
                return
        app.withdraw_notification("background")
        window.present()

    def shutdown(app):
        app.withdraw_notification("background")
        if window is not None:
            window.save()
        if fans is not None:
            try:
                fans.restore()
            except OSError as error:
                print(f"nitro-fan: could not restore firmware fan control: {error}",
                      file=sys.stderr)

    app.connect("startup", startup)
    app.connect("activate", activate)
    app.connect("shutdown", shutdown)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        _signal_add(GLib.PRIORITY_DEFAULT, number, app.quit)
    app.run()


if __name__ == "__main__":
    main()
