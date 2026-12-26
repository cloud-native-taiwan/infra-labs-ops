"""Behavioural tests for the drift-classification logic in ceph-config/tasks/audit.yml.

The audit task file builds four report buckets from a live ``ceph config dump``:
present-mismatch, absent-violation, audit-only, and unmanaged. The decision
expressions are pure Jinja (secret redaction, the folded ignore-pattern regex,
the who -> section/mask split, and the selectattr membership fold). This module
loads those expressions from audit.yml and the role's vars/main.yml and
evaluates them through Ansible's own templating engine, so a regression in
either file is caught here.

json_query itself (``community.general.json_query``) needs the optional jmespath
package, which is not part of the test virtualenv. The role only uses
``[?a=='x' && b!='y']`` filters, so ``resolve_json_queries`` evaluates the
shipped query string and applies that filter in Python.
"""

import re
import unittest
from pathlib import Path

from conftest import evaluate, load_yaml, named_tasks, trusted

ANSIBLE_DIR = Path(__file__).resolve().parents[1]
CEPH_CLUSTER_VARS = ANSIBLE_DIR / "group_vars/ceph_cluster.yml"
CEPH_ROLE = ANSIBLE_DIR / "roles/ceph-config"
AUDIT_TASKS = CEPH_ROLE / "tasks/audit.yml"

_JSON_QUERY_RE = re.compile(
    r"\{\{\s*(\w+)\s*\|\s*community\.general\.json_query\((.*)\)\s*\}\}", re.DOTALL
)
_CONDITION_RE = re.compile(r"(\w+)(==|!=)'([^']*)'")


def _json_query(live: list[dict], query: str) -> list[dict]:
    """Python mirror of a JMESPath ``[?a=='x' && b!='y']`` filter."""
    conditions = []
    for part in re.fullmatch(r"\[\?(.*)\]", query).group(1).split(" && "):
        conditions.append(_CONDITION_RE.fullmatch(part).groups())
    return [
        entry
        for entry in live
        if all((entry.get(key) == value) == (op == "==") for key, op, value in conditions)
    ]


def resolve_json_queries(variables: dict) -> dict:
    """Replace each json_query template in `variables` with its result."""
    resolved = dict(variables)
    for name, value in variables.items():
        match = _JSON_QUERY_RE.fullmatch(value.strip()) if isinstance(value, str) else None
        if match:
            source, query = match.groups()
            resolved[name] = _json_query(variables[source], evaluate(query, variables))
    return resolved


def ceph_role_vars() -> dict:
    """Role defaults plus role vars, as templates."""
    return {
        **trusted(load_yaml(CEPH_ROLE / "defaults/main.yml")),
        **trusted(load_yaml(CEPH_ROLE / "vars/main.yml")),
    }


class CephAuditLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cluster = load_yaml(CEPH_CLUSTER_VARS)
        cls.ignore_patterns = cluster["ceph_config_ignore_patterns"]
        cls.base = {
            **ceph_role_vars(),
            "ceph_config_ignore_patterns": cls.ignore_patterns,
            "ceph_config_desired": cluster["ceph_config_desired"],
            "ceph_config_audit_only": cluster["ceph_config_audit_only"],
        }
        cls.tasks = named_tasks(AUDIT_TASKS)
        cls.ignore_combined = evaluate(
            "_ignore_combined",
            {**cls.base, **trusted(cls.tasks["Build unmanaged entry list"]["vars"])},
        )

    def _variables(self, task: dict, entry: dict, live: list[dict]) -> dict:
        variables = {
            **self.base,
            **trusted(task.get("vars", {})),
            "item": entry,
            "ceph_live_config": live,
        }
        # The unmanaged loop's items are live entries: no `who`, no lookup.
        return resolve_json_queries(variables) if "who" in entry else variables

    def _record(self, task: dict, variables: dict) -> dict:
        """The entry the task's set_fact appends to its (empty) result list."""
        ((fact, template),) = task["ansible.builtin.set_fact"].items()
        (record,) = evaluate("_result", {**variables, fact: [], **trusted({"_result": template})})
        return record

    def test_who_splits_global_has_empty_mask(self):
        v = {**self.base, "item": {"who": "global"}}
        self.assertEqual(evaluate("ceph_config_item_section", v), "global")
        self.assertEqual(evaluate("ceph_config_item_mask", v), "")

    def test_who_splits_section_and_mask(self):
        v = {**self.base, "item": {"who": "osd/host:openstack06"}}
        self.assertEqual(evaluate("ceph_config_item_section", v), "osd")
        self.assertEqual(evaluate("ceph_config_item_mask", v), "host:openstack06")

    def test_lookup_separates_masked_from_unmasked_entries(self):
        unmasked = {"section": "osd", "name": "osd_memory_target", "mask": "", "value": "1"}
        masked = {**unmasked, "mask": "host:openstack06", "value": "2"}
        task = self.tasks["Build present mismatch list"]
        for who, expected in (("osd", unmasked), ("osd/host:openstack06", masked)):
            with self.subTest(who=who):
                v = self._variables(
                    task, {"who": who, "option": "osd_memory_target"}, [unmasked, masked]
                )
                self.assertEqual(v["ceph_config_item_matches"], [expected])

    def _present(self, entry: dict, live: list[dict]) -> dict:
        task = self.tasks["Build present mismatch list"]
        v = self._variables(task, entry, live)
        record = self._record(task, v)
        return {
            "mismatch": evaluate(task["when"], v),
            "actual": evaluate("ceph_present_actual", v),
            "expected_display": record["expected"],
            "actual_display": record["actual"],
        }

    def test_present_match_is_not_drift(self):
        entry = {"who": "global", "option": "public_network", "value": "192.168.114.0/24"}
        live = [{"section": "global", "name": "public_network", "mask": "", "value": "192.168.114.0/24"}]
        self.assertFalse(self._present(entry, live)["mismatch"])

    def test_present_wrong_value_is_drift(self):
        entry = {"who": "global", "option": "public_network", "value": "192.168.114.0/24"}
        live = [{"section": "global", "name": "public_network", "mask": "", "value": "10.0.0.0/8"}]
        result = self._present(entry, live)
        self.assertTrue(result["mismatch"])
        self.assertEqual(result["actual"], "10.0.0.0/8")
        self.assertEqual(result["expected_display"], "192.168.114.0/24")
        self.assertEqual(result["actual_display"], "10.0.0.0/8")

    def test_present_missing_is_drift(self):
        entry = {"who": "global", "option": "public_network", "value": "192.168.114.0/24"}
        result = self._present(entry, live=[])
        self.assertTrue(result["mismatch"])
        self.assertEqual(result["actual"], "__missing__")

    def test_present_secret_value_is_redacted_in_display(self):
        entry = {"who": "global", "option": "rgw_keystone_admin_password", "value": "s3cr3t"}
        live = [
            {"section": "global", "name": "rgw_keystone_admin_password", "mask": "", "value": "live-secret"}
        ]
        result = self._present(entry, live)
        self.assertEqual(result["expected_display"], "<redacted>")
        self.assertEqual(result["actual_display"], "<redacted>")

    def _absent_violation(self, entry: dict, live: list[dict]) -> bool:
        task = self.tasks["Build absent violation list"]
        return evaluate(task["when"], self._variables(task, entry, live))

    def test_absent_still_present_is_violation(self):
        entry = {"who": "mon", "option": "public_network"}
        live = [{"section": "mon", "name": "public_network", "mask": "", "value": "x"}]
        self.assertTrue(self._absent_violation(entry, live))

    def test_absent_gone_is_ok(self):
        entry = {"who": "mon", "option": "public_network"}
        self.assertFalse(self._absent_violation(entry, live=[]))

    def test_absent_display_redacts_only_secrets(self):
        task = self.tasks["Build absent violation list"]
        for option, shown in (("rgw_keystone_admin_password", "<redacted>"), ("public_network", "raw")):
            with self.subTest(option=option):
                entry = {"who": "global", "option": option}
                live = [{"section": "global", "name": option, "mask": "", "value": "raw"}]
                record = self._record(task, self._variables(task, entry, live))
                self.assertEqual(record["actual"], shown)

    def _audit_current(self, entry: dict, live: list[dict]):
        task = self.tasks["Build audit-only report"]
        v = self._variables(task, {"note": "n", **entry}, live)
        return self._record(task, v)["current"]

    def test_audit_only_present_shows_value(self):
        entry = {"who": "osd", "option": "bdev_ioring"}
        live = [{"section": "osd", "name": "bdev_ioring", "mask": "", "value": "false"}]
        self.assertEqual(self._audit_current(entry, live), "false")

    def test_audit_only_absent_shows_marker(self):
        entry = {"who": "osd", "option": "bdev_ioring"}
        self.assertEqual(self._audit_current(entry, live=[]), "__absent__")

    def test_audit_only_secret_present_is_redacted(self):
        entry = {"who": "global", "option": "rgw_keystone_admin_password"}
        live = [
            {"section": "global", "name": "rgw_keystone_admin_password", "mask": "", "value": "live-secret"}
        ]
        self.assertEqual(self._audit_current(entry, live), "<redacted>")

    def test_audit_only_secret_absent_is_not_redacted(self):
        # Redaction only triggers when the value is actually present.
        entry = {"who": "global", "option": "rgw_keystone_admin_password"}
        self.assertEqual(self._audit_current(entry, live=[]), "__absent__")

    def test_ignore_combined_folds_all_patterns(self):
        expected = "(?:" + ")|(?:".join(self.ignore_patterns) + ")"
        self.assertEqual(self.ignore_combined, expected)
        # Must remain a valid, start-anchored regex.
        re.compile(self.ignore_combined)

    def test_ignore_combined_matches_ephemeral_names(self):
        for name in ("container_image", "mgr/dashboard/foo", "osd_mclock_max_capacity_iops_hdd"):
            with self.subTest(name=name):
                self.assertTrue(
                    evaluate("name is match(_c)", {"name": name, "_c": self.ignore_combined})
                )

    def test_ignore_combined_ignores_managed_names(self):
        for name in ("public_network", "osd_memory_target"):
            with self.subTest(name=name):
                self.assertFalse(
                    evaluate("name is match(_c)", {"name": name, "_c": self.ignore_combined})
                )

    def _is_unmanaged(self, live_entry: dict) -> bool:
        task = self.tasks["Build unmanaged entry list"]
        v = self._variables(task, live_entry, [live_entry])
        return all(evaluate(condition, v) for condition in task["when"])

    def test_unmanaged_entry_is_flagged(self):
        entry = {"section": "global", "mask": "", "name": "some_unmanaged_option", "value": "1"}
        self.assertTrue(self._is_unmanaged(entry))

    def test_unmanaged_secret_is_redacted_in_display(self):
        task = self.tasks["Build unmanaged entry list"]
        for name, shown in (("some_api_token", "<redacted>"), ("some_unmanaged_option", "raw")):
            with self.subTest(name=name):
                entry = {"section": "global", "mask": "", "name": name, "value": "raw"}
                record = self._record(task, self._variables(task, entry, [entry]))
                self.assertEqual(record, {**entry, "value": shown})

    def test_desired_entry_is_not_unmanaged(self):
        entry = {"section": "global", "mask": "", "name": "public_network", "value": "192.168.114.0/24"}
        self.assertFalse(self._is_unmanaged(entry))

    def test_audit_only_entry_is_not_unmanaged(self):
        entry = {"section": "osd", "mask": "", "name": "bdev_ioring", "value": "false"}
        self.assertFalse(self._is_unmanaged(entry))

    def test_ignored_entry_is_not_unmanaged(self):
        entry = {"section": "global", "mask": "", "name": "container_image", "value": "quay.io/ceph"}
        self.assertFalse(self._is_unmanaged(entry))

    def test_masked_desired_entry_is_not_unmanaged(self):
        # who='osd/host:openstack06' must reconstruct from section+mask.
        entry = {"section": "osd", "mask": "host:openstack06", "name": "osd_memory_target", "value": "1"}
        self.assertFalse(self._is_unmanaged(entry))
