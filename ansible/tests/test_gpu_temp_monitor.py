"""Tests for the GPU fan monitor: one fan floor from both the T10 (iDRAC) and the V710 (amd-smi)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "playbooks/files/gpu_temp_monitor.sh"
CSV_HEADER = "echo gpu,edge_temperature,hotspot_temperature,vram_temperature"


class GpuTempMonitorTest(unittest.TestCase):
    def run_once(self, t10: str, v710: str | None = None, gim: bool = True) -> list[str]:
        """Run one loop and return the fan speeds it set; v710 is the CSV row, None makes amd-smi fail."""
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            calls = bin_dir / "calls"
            stubs = {
                "racadm": f'if [ "$1" = set ]; then echo "$3" >> {calls}; '
                f'else echo "PrimaryGPUTemp                {t10}"; fi',
                "amd-smi": "exit 1" if v710 is None else f"{CSV_HEADER}\necho {v710}\n",
                "logger": "exit 0",
                "sleep": "kill $PPID",
            }
            for name, body in stubs.items():
                stub = bin_dir / name
                stub.write_text(f"#!/bin/sh\n{body}\n")
                stub.chmod(0o755)
            # ${level,,} needs bash 4, which macOS does not ship as /bin/bash.
            subprocess.run(
                ["bash", str(SCRIPT)],
                env={
                    "PATH": f"{tmp}:{os.environ['PATH']}",
                    "GIM_MODULE": tmp if gim else f"{tmp}/absent",
                },
                capture_output=True,
                timeout=20,
                check=False,
            )
            return calls.read_text().split() if calls.exists() else []

    def test_fan_floor(self) -> None:
        cases = [
            ("both cool", ("45C", "0,29,34,40"), ["255"]),
            ("hot T10", ("85C", "0,29,34,40"), ["78"]),
            ("warm V710 hotspot", ("45C", "0,70,90,80"), ["60"]),
            ("hot V710 memory", ("45C", "0,70,80,94"), ["78"]),
            ("V710 unreadable does not lower the fans", ("45C", None), []),
            ("V710 unreadable still cools a hot T10", ("85C", None), ["78"]),
            ("V710 unreadable makes a warm T10 count as hot", ("81C", None), ["78"]),
            ("amd-smi output of a failed run is ignored", ("45C", "0,29,34,40; exit 1 #"), []),
            ("V710 reports no numbers", ("45C", "0,N/A,N/A,N/A"), []),
            ("iDRAC unreadable does not lower the fans", ("NA", "0,29,34,40"), []),
            ("iDRAC unreadable still cools a hot V710", ("NA", "0,70,95,80"), ["78"]),
        ]
        for name, args, expected in cases:
            with self.subTest(name):
                self.assertEqual(self.run_once(*args), expected)

    def test_without_gim_only_the_t10_counts(self) -> None:
        self.assertEqual(self.run_once("45C", None, gim=False), ["255"])


if __name__ == "__main__":
    unittest.main()
