"""Tests for the assertions in ceph-config/tasks/verify.yml, fed with
controlled `ceph config dump` fixtures.
"""

import unittest

from conftest import evaluate, named_tasks, trusted
from test_ceph_audit_logic import CEPH_ROLE, ceph_role_vars, resolve_json_queries

PRESENT = "Assert present Ceph config entries match"
ABSENT = "Assert absent Ceph config entries are gone"
RATIO = "Assert Ceph autotune memory target ratio"
AUTOTUNE = "Assert osd_memory_target_autotune is enabled"
FLOOR = "Assert per-OSD memory targets stay above 2 GiB"


def _live(section: str, name: str, value: str, mask: str = "") -> dict:
    return {"section": section, "name": name, "value": value, "mask": mask}


class CephVerifyLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tasks = named_tasks(CEPH_ROLE / "tasks/verify.yml")

    def _variables(self, name: str, live: list[dict], item: dict | None) -> dict:
        variables = {
            **(ceph_role_vars() if item else {}),
            **trusted(self.tasks[name].get("vars", {})),
            "ceph_live_config": live,
        }
        return resolve_json_queries({**variables, "item": item} if item else variables)

    def _passes(self, name: str, live: list[dict], item: dict | None = None) -> bool:
        """Like assert: conditions in order, stopping at the first false one."""
        variables = self._variables(name, live, item)
        conditions = self.tasks[name]["ansible.builtin.assert"]["that"]
        return all(evaluate(condition, variables) for condition in conditions)

    def test_present_entry(self) -> None:
        item = {"who": "global", "option": "public_network", "value": "192.168.114.0/24"}
        good = _live("global", "public_network", "192.168.114.0/24")
        self.assertTrue(self._passes(PRESENT, [good], item))
        self.assertFalse(self._passes(PRESENT, [], item), "missing")
        self.assertFalse(self._passes(PRESENT, [{**good, "value": "10.0.0.0/8"}], item), "mismatch")

    def test_present_compares_as_strings(self) -> None:
        item = {"who": "global", "option": "osd_pool_default_size", "value": 3}
        self.assertTrue(self._passes(PRESENT, [_live("global", "osd_pool_default_size", "3")], item))

    def test_present_masked_entry(self) -> None:
        item = {"who": "osd/host:openstack06", "option": "osd_memory_target", "value": "2"}
        masked = _live("osd", "osd_memory_target", "2", mask="host:openstack06")
        self.assertTrue(self._passes(PRESENT, [_live("osd", "osd_memory_target", "1"), masked], item))
        self.assertFalse(self._passes(PRESENT, [_live("osd", "osd_memory_target", "2")], item))

    def test_present_secret_is_compared_raw(self) -> None:
        item = {"who": "global", "option": "rgw_keystone_admin_password", "value": "right"}
        for value, expected in (("right", True), ("wrong", False), ("<redacted>", False)):
            with self.subTest(value=value):
                live = [_live("global", "rgw_keystone_admin_password", value)]
                self.assertIs(self._passes(PRESENT, live, item), expected)

    def test_absent_entry(self) -> None:
        item = {"who": "mon", "option": "public_network"}
        self.assertTrue(self._passes(ABSENT, [], item))
        self.assertTrue(self._passes(ABSENT, [_live("global", "public_network", "x")], item))
        self.assertFalse(self._passes(ABSENT, [_live("mon", "public_network", "x")], item))

    def test_loops_cover_each_desired_state(self) -> None:
        desired = [{"option": "a", "state": "present"}, {"option": "b", "state": "absent"}]
        for name, expected in ((PRESENT, desired[:1]), (ABSENT, desired[1:])):
            with self.subTest(task=name):
                variables = {"ceph_config_desired": desired, **trusted({"_loop": self.tasks[name]["loop"]})}
                self.assertEqual(evaluate("_loop", variables), expected)

    def test_autotune_ratio_is_fixed(self) -> None:
        option = "mgr/cephadm/autotune_memory_target_ratio"
        self.assertTrue(self._passes(RATIO, [_live("mgr", option, "0.100000")]))
        self.assertFalse(self._passes(RATIO, [_live("mgr", option, "0.200000")]))
        self.assertFalse(self._passes(RATIO, []))

    def test_osd_autotune_is_fixed(self) -> None:
        option = "osd_memory_target_autotune"
        self.assertTrue(self._passes(AUTOTUNE, [_live("osd", option, "true")]))
        self.assertFalse(self._passes(AUTOTUNE, [_live("osd", option, "false")]))
        self.assertFalse(self._passes(AUTOTUNE, [_live("osd", option, "true", mask="host:openstack06")]))
        self.assertFalse(self._passes(AUTOTUNE, []))

    def test_per_osd_memory_floor(self) -> None:
        at_floor = _live("osd.1", "osd_memory_target", "2147483648")
        below = _live("osd.2", "osd_memory_target", "2147483647")
        self.assertTrue(self._passes(FLOOR, [at_floor]))
        self.assertFalse(self._passes(FLOOR, [at_floor, below]))

    def test_per_osd_memory_floor_skips_without_overrides(self) -> None:
        when = self.tasks[FLOOR]["when"]
        section_wide = _live("osd", "osd_memory_target", "1")
        self.assertFalse(evaluate(when, self._variables(FLOOR, [section_wide], None)))
        per_osd = _live("osd.1", "osd_memory_target", "1")
        self.assertTrue(evaluate(when, self._variables(FLOOR, [per_osd], None)))
