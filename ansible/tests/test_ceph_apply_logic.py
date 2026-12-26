"""Tests for the drift-only selection in ceph-config/tasks/apply.yml, plus the
label reconciliation in labels.yml.

apply.yml loops over the audit's drift lists (ceph_config_present_mismatches,
ceph_config_absent_violations) instead of every desired entry. The mismatch
records redact `expected` for secret-named options, so the value to set is
looked up again in ceph_config_desired by (who, option).
"""

import unittest
from pathlib import Path

from conftest import evaluate, iter_tasks, load_yaml, trusted

ANSIBLE_DIR = Path(__file__).resolve().parents[1]
CEPH_TASKS_DIR = ANSIBLE_DIR / "roles/ceph-config/tasks"


class CephApplyLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tasks = {t["name"]: t for t in iter_tasks(load_yaml(CEPH_TASKS_DIR / "apply.yml"))}

    def test_changes_loop_over_drift_only(self) -> None:
        for name, loop in (
            ("Apply drifted present Ceph config entries", "{{ ceph_config_present_mismatches }}"),
            ("Remove still-present absent Ceph config entries", "{{ ceph_config_absent_violations }}"),
        ):
            with self.subTest(task=name):
                self.assertEqual(self.tasks[name]["loop"], loop)

    def test_value_lookup_ignores_redacted_expected(self) -> None:
        desired = [
            {
                "who": "global",
                "option": "rgw_keystone_admin_password",
                "state": "present",
                "value": "real",
            },
            {
                "who": "osd/host:openstack06",
                "option": "rgw_keystone_admin_password",
                "state": "present",
                "value": "other",
            },
        ]
        mismatch = {
            "who": "global",
            "option": "rgw_keystone_admin_password",
            "expected": "<redacted>",
        }
        task = self.tasks["Apply drifted present Ceph config entries"]
        value = evaluate("_value", {
            "ceph_config_desired": desired,
            "item": mismatch,
            **trusted({"_value": task["ansible.builtin.command"]["argv"][-1]}),
        })
        self.assertEqual(value, "real")

    def test_snapshot_redacts_secrets_and_keeps_the_rest(self) -> None:
        task = self.tasks["Build redacted pre-apply snapshot"]
        defaults = load_yaml(CEPH_TASKS_DIR.parent / "defaults/main.yml")
        secret = {"section": "global", "name": "rgw_keystone_admin_password", "mask": "", "value": "raw"}
        plain = {"section": "mon", "name": "public_network", "mask": "", "value": "x"}
        snapshot = evaluate("_ceph_snapshot_redacted", {
            **trusted(defaults),
            **trusted(task["ansible.builtin.set_fact"]),
            "ceph_live_config": [secret, plain],
        })
        self.assertEqual(snapshot, [plain, {**secret, "value": "<redacted>"}])


class CephLabelReconciliationTests(unittest.TestCase):
    def test_missing_and_extra_labels(self) -> None:
        (task,) = [
            t for t in load_yaml(CEPH_TASKS_DIR / "labels.yml")
            if t["name"] == "Build Ceph host label reconciliation list"
        ]
        (record,) = evaluate("_result", {
            "groups": {"mons": ["node1"], "osds": ["node1", "node2"], "rgws": ["node2"]},
            "cephadm_label_map": {"mons": ["mon", "_admin"], "osds": ["osd"], "rgws": ["rgw"], "gone": ["x"]},
            "ceph_current_host_labels": {"node1": ["osd", "stale", "_no_schedule"]},
            "ceph_label_reconciliation": [],
            "item": "node1",
            **trusted(task["vars"]),
            **trusted({"_result": task["ansible.builtin.set_fact"]["ceph_label_reconciliation"]}),
        })
        self.assertEqual(record["expected_labels"], ["_admin", "mon", "osd"])
        self.assertEqual(record["missing_labels"], ["_admin", "mon"])
        # Labels starting with "_" are cephadm's own and are never removed.
        self.assertEqual(record["extra_labels"], ["stale"])
