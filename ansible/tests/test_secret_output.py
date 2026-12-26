"""Role tasks that handle secrets must not print them (-v or --check --diff)."""

import unittest
from pathlib import Path

from conftest import iter_tasks, load_yaml

ROLES_DIR = Path(__file__).resolve().parents[1] / "roles"
RAW_DUMP_VARS = ("_ceph_config_dump", "ceph_live_config")
COMMAND_MODULES = ("ansible.builtin.command", "ansible.builtin.shell", "ansible.builtin.raw")


def ceph_tasks(name: str) -> list[dict]:
    return list(iter_tasks(load_yaml(ROLES_DIR / "ceph-config/tasks" / name)))


def raw_dump_carriers(tasks: list[dict]) -> list[dict]:
    """set_fact echoes its value under -v; loop items and `register` do too."""
    return [
        t for t in tasks
        if any(
            name in str([t.get("ansible.builtin.set_fact"), t.get("loop")])
            for name in RAW_DUMP_VARS
        )
    ]


class SecretOutputTests(unittest.TestCase):
    def test_ceph_verify_hides_raw_config_dump(self) -> None:
        shared = ceph_tasks("config-dump.yml")
        dumps = [
            t for t in shared
            if t.get("ansible.builtin.command", {}).get("argv", [])[-4:-2] == ["config", "dump"]
        ]
        carriers = raw_dump_carriers(shared)
        self.assertTrue(dumps)
        self.assertTrue(carriers)
        for name in ("audit.yml", "apply.yml", "verify.yml"):
            tasks = ceph_tasks(name)
            carriers += raw_dump_carriers(tasks)
            with self.subTest(file=name):
                self.assertIn(
                    "config-dump.yml", [t.get("ansible.builtin.import_tasks") for t in tasks]
                )
                commands = [t[m] for t in tasks for m in COMMAND_MODULES if m in t]
                self.assertNotIn("dump", str(commands), "must use config-dump.yml")
        for task in dumps + carriers:
            with self.subTest(task=task["name"]):
                self.assertIs(task.get("no_log"), True)

    def test_ceph_verify_failures_stay_visible_without_raw_dump(self) -> None:
        tasks = load_yaml(ROLES_DIR / "ceph-config/tasks/verify.yml")
        for task in (t for t in tasks if "ansible.builtin.assert" in t):
            with self.subTest(task=task["name"]):
                self.assertNotIn("no_log", task)
                for name in RAW_DUMP_VARS:
                    self.assertNotIn(name, task["ansible.builtin.assert"]["fail_msg"])

    def test_mail_password_file_is_never_diffed(self) -> None:
        tasks = load_yaml(ROLES_DIR / "mail/tasks/main.yml")
        (task,) = [
            t for t in tasks
            if t.get("ansible.builtin.copy", {}).get("dest") == "/etc/exim4/passwd.client"
        ]
        self.assertIs(task.get("diff"), False)
