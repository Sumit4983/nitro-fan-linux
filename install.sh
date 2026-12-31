#!/bin/sh
# Usage: ./install.sh [--force]   (--force: install on an untested model, at your own risk)
set -eu
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || exec sudo ./install.sh "$@"

if [ -r /sys/class/dmi/id/product_name ]; then
    model=$(cat /sys/class/dmi/id/product_name)
else
    model="unknown"
fi
case $model in
    "Nitro AN515-52") ;;
    *)
        if [ "${1:-}" != --force ]; then
            echo "Untested model: $model. Read CONTRIBUTING.md, or use --force at your own risk." >&2
            exit 1
        fi ;;
esac

for option in predator_v4 force_caps; do
    if ! modinfo -p acer_wmi | grep -q "^$option:"; then
        echo "This kernel's acer_wmi driver has no '$option' option. Nothing was changed." >&2
        exit 1
    fi
done

if ! /usr/bin/python3 -I -c 'import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Gsk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Adw, Gsk; Gsk.PathBuilder' 2>/dev/null; then
    echo "Missing GTK 4.14+. Run: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1" >&2
    exit 1
fi

for conf in /etc/modprobe.d/*.conf; do
    [ -f "$conf" ] || continue
    [ "$conf" = /etc/modprobe.d/nitro-fan.conf ] && continue
    if grep -Eq '^[[:space:]]*options[[:space:]]+acer[-_]wmi([[:space:]]|$)' "$conf"; then
        echo "Warning: $conf also sets options for acer_wmi and may override nitro-fan.conf." >&2
    fi
done

fresh_install=0
[ ! -e /usr/local/bin/nitro-fan ] && fresh_install=1
backup_dir=""

cleanup() {
    rc=$?
    trap - EXIT
    if [ "$fresh_install" -eq 1 ]; then
        echo "Installation failed. Undoing it." >&2
        ./uninstall.sh || true
        if [ -n "$backup_dir" ]; then
            rm -rf "$backup_dir"
        fi
    else
        if [ -n "$backup_dir" ]; then
            if [ -f "$backup_dir/nitro-fan.conf" ]; then
                install -m644 "$backup_dir/nitro-fan.conf" /etc/modprobe.d/nitro-fan.conf \
                    || echo "Warning: failed to restore /etc/modprobe.d/nitro-fan.conf." >&2
            else
                rm -f /etc/modprobe.d/nitro-fan.conf \
                    || echo "Warning: failed to remove /etc/modprobe.d/nitro-fan.conf." >&2
            fi
            if [ -f "$backup_dir/70-nitro-fan.rules" ]; then
                install -m644 "$backup_dir/70-nitro-fan.rules" /etc/udev/rules.d/70-nitro-fan.rules \
                    || echo "Warning: failed to restore /etc/udev/rules.d/70-nitro-fan.rules." >&2
            else
                rm -f /etc/udev/rules.d/70-nitro-fan.rules \
                    || echo "Warning: failed to remove /etc/udev/rules.d/70-nitro-fan.rules." >&2
            fi
            if [ -f "$backup_dir/nitro-fan" ]; then
                install -Dm755 "$backup_dir/nitro-fan" /usr/local/bin/nitro-fan \
                    || echo "Warning: failed to restore /usr/local/bin/nitro-fan." >&2
            fi
            if [ -d "$backup_dir/nitrofan" ]; then
                { mkdir -p /usr/local/lib/nitro-fan && rm -rf /usr/local/lib/nitro-fan/nitrofan \
                    && cp -a "$backup_dir/nitrofan" /usr/local/lib/nitro-fan/nitrofan; } \
                    || echo "Warning: failed to restore /usr/local/lib/nitro-fan/nitrofan." >&2
            fi
            rm -rf "$backup_dir"
        fi
        udevadm control --reload \
            || echo "Warning: failed to reload udev rules." >&2
        echo "Upgrade failed. Previous driver config, udev rule, launcher, and Python package were restored." >&2
    fi
    exit "$rc"
}

if [ "$fresh_install" -eq 0 ]; then
    backup_dir=$(mktemp -d)
    if [ -f /etc/modprobe.d/nitro-fan.conf ]; then
        cp -a /etc/modprobe.d/nitro-fan.conf "$backup_dir/nitro-fan.conf"
    fi
    if [ -f /etc/udev/rules.d/70-nitro-fan.rules ]; then
        cp -a /etc/udev/rules.d/70-nitro-fan.rules "$backup_dir/70-nitro-fan.rules"
    fi
    if [ -f /usr/local/bin/nitro-fan ]; then
        cp -a /usr/local/bin/nitro-fan "$backup_dir/nitro-fan"
    fi
    if [ -d /usr/local/lib/nitro-fan/nitrofan ]; then
        cp -a /usr/local/lib/nitro-fan/nitrofan "$backup_dir/nitrofan"
    fi
fi

trap cleanup EXIT
trap 'exit 1' INT TERM HUP
install -d /usr/local/lib/nitro-fan/nitrofan
rm -f /usr/local/lib/nitro-fan/nitrofan/*.py
install -m644 nitrofan/*.py /usr/local/lib/nitro-fan/nitrofan/
install -Dm755 data/nitro-fan /usr/local/bin/nitro-fan
rm -f /usr/local/share/applications/nitro-fan.desktop  # name used by the first version
install -Dm644 data/io.github.sumit4983.NitroFan.desktop /usr/local/share/applications/io.github.sumit4983.NitroFan.desktop
install -Dm644 data/io.github.sumit4983.NitroFan.svg /usr/local/share/icons/hicolor/scalable/apps/io.github.sumit4983.NitroFan.svg
install -m644 data/nitro-fan.conf /etc/modprobe.d/nitro-fan.conf
install -m644 data/70-nitro-fan.rules /etc/udev/rules.d/70-nitro-fan.rules

udevadm control --reload
modprobe -r acer_wmi 2>/dev/null || true
modprobe acer_wmi
hwmon_triggered=0
for d in /sys/devices/platform/acer-wmi/hwmon/hwmon*; do
    if [ -d "$d" ]; then
        udevadm trigger --action=change "$d"
        hwmon_triggered=1
    fi
done
if [ "$hwmon_triggered" -eq 0 ]; then
    udevadm trigger -s hwmon --action=change
fi
udevadm settle

dual_fan_ok=0
for d in /sys/devices/platform/acer-wmi/hwmon/hwmon*; do
    if [ -e "$d/pwm1_enable" ] && [ -e "$d/pwm2_enable" ]; then
        dual_fan_ok=1
        break
    fi
done
if [ "$dual_fan_ok" -ne 1 ]; then
    echo "The firmware did not expose dual-fan control (pwm1_enable and pwm2_enable)." >&2
    exit 1
fi

# only needed when the driver is loaded from the initramfs
kver=$(uname -r)
if command -v lsinitramfs >/dev/null && [ -f "/boot/initrd.img-$kver" ] && lsinitramfs "/boot/initrd.img-$kver" | grep -q 'acer-wmi'; then
    update-initramfs -u -k "$kver"
fi

if command -v update-desktop-database >/dev/null; then
    update-desktop-database /usr/local/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null; then
    gtk-update-icon-cache -f -t /usr/local/share/icons/hicolor || true
fi

if [ -n "$backup_dir" ]; then
    rm -rf "$backup_dir"
    backup_dir=""
fi
trap - EXIT
echo "Installed. Open 'Nitro Fan' from your applications, or run: nitro-fan"
if pgrep -f '^/usr/bin/python3 /usr/local/bin/nitro-fan' >/dev/null; then
    echo "The old version is still running. Choose Quit in its menu, then open Nitro Fan again."
fi
