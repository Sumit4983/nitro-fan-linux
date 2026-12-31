## Summary

- What changed and why.

## Checklist

- [ ] `python3 -m unittest discover -s tests -t . -v`
- [ ] `python3 -m py_compile nitrofan/*.py tests/*.py data/nitro-fan`
- [ ] `sh -n install.sh && sh -n uninstall.sh`
- [ ] `shellcheck install.sh uninstall.sh`
- [ ] `desktop-file-validate data/io.github.sumit4983.NitroFan.desktop`
- [ ] `udevadm verify data/70-nitro-fan.rules`
- [ ] Safety-policy or Smart-controller behavior changes include regression tests
- [ ] User-facing copy matches actual hardware behavior (Firmware control, real RPM limits)

## Hardware verification

- Model / BIOS / kernel tested:
- Notes (or "logic/docs only, not tested on hardware"):
