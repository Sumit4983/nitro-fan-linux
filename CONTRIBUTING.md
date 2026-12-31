# Contributing

## Adding a laptop model

1. Run `./install.sh --force`. It undoes itself if the firmware does not expose dual-fan control
   (`pwm1_enable` and `pwm2_enable`).
2. Verify all four modes (**Firmware**, **Smart**, **Custom**, and **Max**): record observed RPMs
   for both fans (`fan1_input`, `fan2_input`), and confirm choosing **Quit** returns control to
   **Firmware**.
3. Check that wireless (Wi-Fi, Bluetooth, rfkill) and screen/keyboard backlight still work with
   `force_caps=0x1c00`.
4. Check `cat /sys/firmware/acpi/platform_profile` and note its output (or `EIO` if it errors).
5. File a report using the [laptop model template](.github/ISSUE_TEMPLATE/laptop_model.yml) or open
   a pull request adding your model to the `case` in [install.sh](install.sh) and the table in
   [README.md](README.md), with your `product_name`, BIOS version, `uname -r`, distro, RPMs, and
   hardware checks above.

To undo at any time: `./uninstall.sh`

## Code changes

Run the checks before opening a pull request:

```sh
python3 -m unittest discover -s tests -t . -v
python3 -m py_compile nitrofan/*.py tests/*.py data/nitro-fan
sh -n install.sh && sh -n uninstall.sh
shellcheck install.sh uninstall.sh
desktop-file-validate data/io.github.sumit4983.NitroFan.desktop
udevadm verify data/70-nitro-fan.rules
```

Changes to the safety policy or Smart cooling controller need a regression test in
[tests/test_core.py](tests/test_core.py).
