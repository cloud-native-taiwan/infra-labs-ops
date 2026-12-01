"""Render-and-run tests for roles/base/templates/cpu-governor.service.j2.

Under amd-pstate-epp (amd_pstate=active from the grub role) only performance
and powersave exist, so other governors map to powersave + EPP; other drivers
keep cpu_governor. The ExecStart shell is run against a fake sysfs tree.
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

TEMPLATES = Path(__file__).resolve().parents[1] / "roles/base/templates"
SYSFS = "/sys/devices/system/cpu"


def _exec_start(cpu_governor: str) -> str:
    env = Environment(  # trim_blocks matches ansible.builtin.template's default
        loader=FileSystemLoader(TEMPLATES), undefined=StrictUndefined, trim_blocks=True
    )
    unit = env.get_template("cpu-governor.service.j2").render(cpu_governor=cpu_governor)
    unit = unit.replace("\\\n", " ")  # systemd joins backslash continuations
    (line,) = [l for l in unit.splitlines() if l.startswith("ExecStart=")]
    return line.removeprefix("ExecStart=").replace("$$", "$")  # systemd unescape


def _run(cpu_governor: str, driver: str) -> tuple[str, list[str]]:
    """Return (cpupower calls, EPP values written) on a fake 2-policy host."""
    with tempfile.TemporaryDirectory() as root:
        cpu = Path(root)
        (cpu / "cpu0/cpufreq").mkdir(parents=True)
        (cpu / "cpu0/cpufreq/scaling_driver").write_text(driver + "\n")
        for n in range(2):
            (cpu / f"cpufreq/policy{n}").mkdir(parents=True)
            (cpu / f"cpufreq/policy{n}/energy_performance_preference").write_text(
                "performance\n"
            )
        log = cpu / "cpupower.log"
        cmd = (
            _exec_start(cpu_governor)
            .replace(SYSFS, root)
            .replace("/usr/bin/cpupower", f"echo >>{log}")
        )
        subprocess.run(["/bin/sh", "-c", cmd], check=True)
        epp = [
            (cpu / f"cpufreq/policy{n}/energy_performance_preference")
            .read_text()
            .strip()
            for n in range(2)
        ]
        return log.read_text().strip(), epp


class CpuGovernorUnitTests(unittest.TestCase):
    def test_amd_pstate_epp_maps_schedutil_to_powersave_with_epp(self):
        calls, epp = _run("schedutil", "amd-pstate-epp")
        self.assertEqual(calls, "frequency-set -g powersave")
        self.assertEqual(epp, ["balance_performance"] * 2)

    def test_amd_pstate_epp_keeps_performance_without_epp_write(self):
        calls, epp = _run("performance", "amd-pstate-epp")
        self.assertEqual(calls, "frequency-set -g performance")
        self.assertEqual(epp, ["performance"] * 2)

    def test_other_drivers_keep_configured_governor(self):
        for driver in ("acpi-cpufreq", "intel_pstate"):
            calls, epp = _run("schedutil", driver)
            self.assertEqual(calls, "frequency-set -g schedutil", driver)
            self.assertEqual(epp, ["performance"] * 2, driver)


if __name__ == "__main__":
    unittest.main()
