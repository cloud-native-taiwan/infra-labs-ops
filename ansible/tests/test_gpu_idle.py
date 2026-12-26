"""Tests for the gpu-idle role: the libvirt hook and the holder's safety gates."""

import importlib.machinery
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ansible.inventory.manager import InventoryManager
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template
from conftest import load_yaml

ANSIBLE_DIR = Path(__file__).resolve().parents[1]
ROLE_DIR = ANSIBLE_DIR / "roles/gpu-idle"

_loader = importlib.machinery.SourceFileLoader("gpu_idle_hook", str(ROLE_DIR / "files/qemu"))
_spec = importlib.util.spec_from_loader("gpu_idle_hook", _loader)
hook = importlib.util.module_from_spec(_spec)
_loader.exec_module(hook)


def domain(*addresses):
    devices = "".join(
        "<hostdev mode='subsystem' type='pci' managed='yes'><source>"
        f"<address domain='0x0000' bus='0x{bus}' slot='0x00' function='0x0'/>"
        "</source><address type='pci' domain='0x0000' bus='0x05' slot='0x00' function='0x0'/>"
        "</hostdev>"
        for bus in addresses
    )
    return f"<domain><devices><disk type='network'/>{devices}</devices></domain>"


class HookTests(unittest.TestCase):
    def run_hook(self, operation, suboperation, xml, returncodes=(0, 0)):
        processes = [mock.Mock(**{"wait.return_value": rc}) for rc in returncodes]
        with mock.patch.object(hook.subprocess, "Popen", side_effect=processes) as run:
            rc = hook.main(["qemu", "instance-1", operation, suboperation, "-"], xml)
        return rc, [tuple(call.args[0][-3:]) for call in run.call_args_list]

    def test_start_yields_only_the_requested_card(self):
        self.assertEqual(
            self.run_hook("prepare", "begin", domain("81")), (0, [("yield", "0000:81:00.0", "instance-1")])
        )

    def test_stop_reclaims_every_card(self):
        self.assertEqual(
            self.run_hook("release", "end", domain("81", "c4")),
            (0, [("reclaim", "0000:81:00.0", "instance-1"), ("reclaim", "0000:c4:00.0", "instance-1")]),
        )

    def test_failed_yield_aborts_the_guest_start(self):
        rc, _ = self.run_hook("prepare", "begin", domain("81", "c4"), returncodes=(1, 0))
        self.assertEqual(rc, 1)

    def test_other_operations_and_plain_guests_are_ignored(self):
        self.assertEqual(self.run_hook("started", "begin", domain("81")), (0, []))
        self.assertEqual(self.run_hook("prepare", "begin", domain()), (0, []))
        self.assertEqual(self.run_hook("reconnect", "begin", ""), (0, []))


class HolderGateTests(unittest.TestCase):
    """`gpu-idle-vm free` decides whether systemd starts, skips (1) or retries (255) a holder."""

    ADDRESS = "0000:81:00.0"
    STUBS = {
        "docker": '[ "$1" = inspect ] || exit "$HOOK_RC"',
        "date": "echo 2",
        "stat": "echo 1",
        "find": 'printf "%s" "$HOLDER"',
        "readlink": '[ -n "$GROUP" ] && echo "/groups/$GROUP"',
    }

    def free(self, *, claimed: bool = False, hook_rc: int = 0, holder: str = "", group: str = "26") -> int:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            for name, body in self.STUBS.items():
                stub = root / "bin" / name
                stub.write_text(f"#!/bin/bash\n{body}\n")
                stub.chmod(0o755)
            run_dir = root / "run"
            run_dir.mkdir()
            if claimed:
                (run_dir / f"{self.ADDRESS}.claimed").write_text("instance-1")
            templar = Templar(
                loader=DataLoader(),
                variables={
                    "gpu_idle_dir": tmp,
                    "gpu_idle_qemu_image": "image",
                    "gpu_idle_disk": "disk",
                    "gpu_idle_reset_method": "",
                },
            )
            text = templar.template(trust_as_template((ROLE_DIR / "templates/gpu-idle-vm.j2").read_text()))
            script = root / "gpu-idle-vm"
            script.write_text(text.replace("/run/gpu-idle", str(run_dir)))
            script.chmod(0o755)
            env = {
                "PATH": f"{root}/bin:/usr/bin:/bin",
                "HOOK_RC": str(hook_rc),
                "HOLDER": holder,
                "GROUP": group,
            }
            return subprocess.run([script, "free", self.ADDRESS], env=env, check=False).returncode

    def test_free_card_with_a_live_hook_starts(self):
        self.assertEqual(self.free(), 0)

    def test_claimed_card_is_skipped_until_it_is_reclaimed(self):
        self.assertEqual(self.free(claimed=True, hook_rc=1), 1)

    def test_anything_uncertain_is_retried_and_never_started(self):
        for case in ({"hook_rc": 1}, {"holder": "/proc/1/fd/3"}, {"group": ""}):
            with self.subTest(case):
                self.assertEqual(self.free(**case), 255)

    def test_holders_stop_and_start_with_libvirt(self):
        unit = (ROLE_DIR / "templates/gpu-idle@.service.j2").read_text()
        libvirt = "kolla-nova_libvirt-container.service"
        for setting in ("After", "PartOf", "WantedBy"):
            line = next(line for line in unit.splitlines() if line.startswith(f"{setting}="))
            self.assertIn(libvirt, line)


class RoleTests(unittest.TestCase):
    def test_holders_run_only_while_libvirt_has_the_hook(self):
        tasks = load_yaml(ROLE_DIR / "tasks/holders.yml")
        run = next(t for t in tasks if t["name"].startswith("Run holders"))["ansible.builtin.systemd"]
        templar = Templar(loader=DataLoader())
        for rc, expected in ((0, (True, "started")), (1, (False, "stopped"))):
            templar.available_variables = {"gpu_idle_hook_live": {"rc": rc}}
            rendered = tuple(templar.template(trust_as_template(run[k])) for k in ("enabled", "state"))
            self.assertEqual(rendered, expected)

    def test_hook_is_installed_after_the_script_it_calls(self):
        names = [t["name"] for t in load_yaml(ROLE_DIR / "tasks/holders.yml")]
        self.assertLess(names.index("Install holder script"), names.index("Install libvirt hook"))

    def test_only_unlisted_cards_are_retired(self):
        tasks = load_yaml(ROLE_DIR / "tasks/main.yml")
        retire = next(t for t in tasks if t["name"].startswith("Retire"))
        templar = Templar(loader=DataLoader())
        for address, retired in (("0000:81:00.0", False), ("0000:c4:00.0", True)):
            templar.available_variables = {
                "gpu_idle_devices": ["0000:81:00.0"],
                "item": {"path": f"/etc/systemd/system/x.wants/gpu-idle@{address}.service"},
            }
            self.assertIs(templar.evaluate_conditional(trust_as_template(retire["when"])), retired)

    def test_qemu_is_not_installed_on_the_host(self):
        self.assertNotIn("qemu-system", (ROLE_DIR / "tasks/holders.yml").read_text())

    def test_holders_use_the_deployed_kolla_image(self):
        kolla = load_yaml(ANSIBLE_DIR.parent / "kolla/globals.yml")
        self.assertEqual(
            load_yaml(ROLE_DIR / "defaults/main.yml")["gpu_idle_qemu_image"],
            f"{kolla['docker_registry']}/{kolla['docker_namespace']}"
            f"/nova-libvirt:{kolla['openstack_release']}",
        )

    def test_kolla_mounts_the_hook_on_every_host_with_holders(self):
        inventory = InventoryManager(
            loader=DataLoader(), sources=[str(ANSIBLE_DIR.parent / "kolla/multinode")]
        )
        group = inventory.groups["gpu-idle"]
        hook_dir = load_yaml(ROLE_DIR / "defaults/main.yml")["gpu_idle_hook_dir"]
        self.assertEqual(
            group.vars["nova_libvirt_extra_volumes"], [f"{hook_dir}:/etc/libvirt/hooks:ro"]
        )
        with_holders = {
            path.stem
            for path in (ANSIBLE_DIR / "host_vars").glob("*.yml")
            if load_yaml(path).get("gpu_idle_devices")
        }
        self.assertEqual({host.name for host in group.get_hosts()}, with_holders)


if __name__ == "__main__":
    unittest.main()
