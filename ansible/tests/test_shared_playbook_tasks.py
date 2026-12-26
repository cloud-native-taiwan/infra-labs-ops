"""Call sites of the task files in playbooks/tasks/ that several playbooks
import: each must keep its own condition, run_once and parameters."""

import json
import shlex
import unittest
from pathlib import Path

from conftest import evaluate, iter_tasks, load_yaml, render, trusted

ANSIBLE_DIR = Path(__file__).resolve().parents[1]
PLAYBOOKS = ANSIBLE_DIR / "playbooks"
SILENCE_ID = "3f1c2b4a-0000-4000-8000-000000000001"


def shared(name: str) -> list[dict]:
    return load_yaml(PLAYBOOKS / "tasks" / name)


def play_vars(playbook: str) -> dict:
    play = load_yaml(PLAYBOOKS / playbook)[0]
    variables: dict = {}
    for path in play.get("vars_files", []):
        variables |= load_yaml(PLAYBOOKS / path)
    return trusted({**variables, **play["vars"]})


def imports(playbook: str, name: str) -> list[dict]:
    """Statements loading tasks/<name>. All must be static imports: a skipped
    include_tasks would leave the file's registers undefined."""
    tasks = [t for t in iter_tasks(load_yaml(PLAYBOOKS / playbook)[0]["tasks"])
             if f"tasks/{name}" in (t.get("ansible.builtin.import_tasks"),
                                    t.get("ansible.builtin.include_tasks"))]
    assert all("ansible.builtin.import_tasks" in t for t in tasks), playbook
    return tasks


class CallSiteTests(unittest.TestCase):
    def test_conditions_and_run_once(self) -> None:
        numa = "'numa_local_oom_history' in {}_hazard_keys"
        controller = "inventory_hostname in groups['controller']"
        expected = {
            ("reboot.yml", "kernel-versions.yml"): [(None, None)],
            ("health-check.yml", "kernel-versions.yml"): [(None, None)],
            ("reboot.yml", "check-bond0.yml"): [(None, None)],
            ("health-check.yml", "check-bond0.yml"): [(None, None)],
            ("reboot.yml", "check-numa.yml"): [(numa.format("reboot"), None)],
            ("health-check.yml", "check-numa.yml"): [(numa.format("health_check"), None)],
            ("reboot.yml", "openstack-api-smoke.yml"): [(controller, None)],
            ("health-check.yml", "openstack-api-smoke.yml"): [(controller, None)],
            ("reboot.yml", "kolla-units.yml"): [(None, None)],
            ("cluster-startup.yml", "kolla-units.yml"): [(None, None)],
            ("reboot.yml", "alertmanager-silence-add.yml"): [(None, None)],
            ("cluster-shutdown.yml", "alertmanager-silence-add.yml"):
                [("not cluster_power_state.silence_id", True)],
            ("reboot.yml", "alertmanager-silence-expire.yml"): [([
                "alertmanager_silence.rc | default(1) == 0",
                "alertmanager_silence.stdout | default('') | trim | length > 0"], None)],
            ("cluster-startup.yml", "alertmanager-silence-expire.yml"):
                [("cluster_power_state.silence_id | length > 0", True)],
            ("cluster-shutdown.yml", "assert-no-lost-hosts.yml"): [(None, None)],
            ("cluster-startup.yml", "assert-no-lost-hosts.yml"): [(None, None)] * 2,
        }
        for (playbook, name), sites in expected.items():
            with self.subTest(playbook=playbook, file=name):
                self.assertEqual(
                    [(t.get("when"), t.get("run_once")) for t in imports(playbook, name)], sites
                )

    def test_command_timeouts(self) -> None:
        """health-check.yml sets no limit; every other caller sets 300 s."""
        for playbook, seconds in (("reboot.yml", 300), ("cluster-shutdown.yml", 300),
                                  ("cluster-startup.yml", 300), ("health-check.yml", 0)):
            for statement in iter_tasks(load_yaml(PLAYBOOKS / playbook)[0]["tasks"]):
                if not (path := statement.get("ansible.builtin.import_tasks")):
                    continue
                for task in load_yaml(PLAYBOOKS / path):
                    if task.keys() & {"ansible.builtin.command", "ansible.builtin.shell"}:
                        got = render(task["timeout"], play_vars(playbook))
                        self.assertEqual(int(got), seconds, (playbook, task["name"]))


class SilenceTests(unittest.TestCase):
    def _run(self, playbook: str, name: str) -> tuple[str, list[str]]:
        (statement,) = imports(playbook, name)
        (task,) = shared(name)
        self.assertIs(task["ignore_errors"], True)
        self.assertIs(task["failed_when"], False)
        # The callers read the result under this name (silence id, rc).
        self.assertEqual(task["register"], {
            "alertmanager-silence-add.yml": "alertmanager_silence",
            "alertmanager-silence-expire.yml": "alertmanager_silence_expire"}[name])
        variables = {
            **play_vars(playbook), **trusted(statement["vars"]),
            "groups": {"controller": ["openstack01"]},
            "inventory_hostname": "openstack05",
            "hostvars": {"openstack05": {"ansible_host": "192.0.2.25"}},
            "alertmanager_silence": {"rc": 0, "stdout": f"{SILENCE_ID}\n"},
            "cluster_power_state": {"silence_id": SILENCE_ID},
        }
        command = render(task["ansible.builtin.shell"], variables)
        # The container's NUL-separated cmdline must reach tr unescaped.
        self.assertIn(r"""sh -c "tr '\0' '\n' < /proc/1/cmdline" """.strip(), command)
        words = shlex.split(command.replace("\\\n", " "))
        return render(task["delegate_to"], variables), words[words.index("silence") + 1:]

    def test_add(self) -> None:
        self.assertEqual(self._run("reboot.yml", "alertmanager-silence-add.yml"), ("openstack01", [
            "add", "--author", "rolling-reboot", "--duration", "2h",
            "--comment", "rolling reboot openstack05",
            "instance=~(192.0.2.25|openstack05)(:[0-9]+)?"]))
        self.assertEqual(self._run("cluster-shutdown.yml", "alertmanager-silence-add.yml"), ("openstack01", [
            "add", "--author", "cluster-power", "--duration", "12h",
            "--comment", "full cluster shutdown", 'alertname=~".+"']))

    def test_expire(self) -> None:
        for playbook in ("reboot.yml", "cluster-startup.yml"):
            self.assertEqual(self._run(playbook, "alertmanager-silence-expire.yml"),
                             ("openstack01", ["expire", SILENCE_ID]), playbook)


class CheckTests(unittest.TestCase):
    def test_bond0_must_be_up_at_the_shared_mtu(self) -> None:
        check = shared("check-bond0.yml")[-1]
        mtu = load_yaml(ANSIBLE_DIR / "group_vars/all.yml")["bond0_mtu"]
        self.assertEqual(mtu, 9000)
        for state, link_mtu, ok in (("UP", 9000, True), ("DOWN", 9000, False), ("UP", 1500, False)):
            env = {**trusted(check["vars"]), "bond0_mtu": mtu, "bond0_link_raw": {
                "stdout": json.dumps([{"operstate": state, "mtu": link_mtu}])}}
            self.assertIs(all(evaluate(c, env) for c in check["ansible.builtin.assert"]["that"]), ok)

    def test_only_reboot_warns_about_the_scheduler(self) -> None:
        check = shared("check-numa.yml")[-1]["ansible.builtin.assert"]
        for playbook, tail in (
            ("reboot.yml", "VM OOMs; do not return this host to the scheduler."),
            ("health-check.yml", "VM OOMs."),
        ):
            (statement,) = imports(playbook, "check-numa.yml")
            env = {**statement.get("vars", {}), "inventory_hostname": "openstack04",
                   "numa_nodes": {"stdout": "4\n"}}
            self.assertFalse(evaluate(check["that"][0], env))
            self.assertTrue(render(check["fail_msg"], env).endswith(tail), playbook)

    def test_api_smoke_runs_as_the_deploy_user_on_the_deploy_host(self) -> None:
        (task,) = shared("openstack-api-smoke.yml")
        self.assertIs(task["become"], False)
        self.assertEqual(task["delegate_to"], "{{ groups['deploy_host'][0] }}")

    def test_lost_host_check_runs_once(self) -> None:
        (task,) = shared("assert-no-lost-hosts.yml")
        self.assertIs(task["run_once"], True)
        (cond,) = task["ansible.builtin.assert"]["that"]
        everyone = {"ansible_play_hosts_all": ["a", "b"]}
        self.assertTrue(evaluate(cond, {**everyone, "ansible_play_hosts": ["b", "a"]}))
        self.assertFalse(evaluate(cond, {**everyone, "ansible_play_hosts": ["a"]}))
