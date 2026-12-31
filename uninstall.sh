#!/bin/sh
set -eu
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || exec sudo ./uninstall.sh

pattern='^/usr/bin/python3 /usr/local/bin/nitro-fan'
if pgrep -f "$pattern" >/dev/null; then
    pkill -TERM -f "$pattern" || true
    i=0
    while [ "$i" -lt 3 ] && pgrep -f "$pattern" >/dev/null; do
        sleep 1
        i=$((i + 1))
    done
    if pgrep -f "$pattern" >/dev/null; then
        echo "Warning: nitro-fan is still running; stop it before rebooting." >&2
    fi
fi

for file in /sys/devices/platform/acer-wmi/hwmon/hwmon*/pwm[12]_enable; do
    if [ -w "$file" ]; then echo 2 > "$file" || true; fi
done

rm -rf /usr/local/lib/nitro-fan
rm -f /usr/local/bin/nitro-fan /usr/local/share/applications/nitro-fan.desktop \
    /usr/local/share/applications/io.github.sumit4983.NitroFan.desktop \
    /usr/local/share/icons/hicolor/scalable/apps/io.github.sumit4983.NitroFan.svg \
    /etc/modprobe.d/nitro-fan.conf /etc/udev/rules.d/70-nitro-fan.rules
udevadm control --reload
reloaded=yes
{ modprobe -r acer_wmi && modprobe acer_wmi; } || reloaded=no
kver=$(uname -r)
if command -v lsinitramfs >/dev/null && [ -f "/boot/initrd.img-$kver" ] && lsinitramfs "/boot/initrd.img-$kver" | grep -q 'acer-wmi'; then
    update-initramfs -u -k "$kver"
fi
if [ "$reloaded" = no ]; then
    echo "Files removed, but acer_wmi could not be reloaded. Reboot to restore stock settings." >&2
    exit 1
fi
echo "Removed. The stock driver settings are restored."
echo "Note: ~/.config/nitro-fan and ~/.config/autostart/io.github.sumit4983.NitroFan.desktop remain; turn off Start at login or remove them if not needed."
