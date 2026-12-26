"""Logic tests for verify-tuning.yml's ring-buffer and live RabbitMQ
queue-type checks.

The RabbitMQ check must mirror kolla-ansible's rabbitmq-ha-precheck durable-queue
assert (README prechecks skip that tag because reply queues are classic on
purpose): every queue that is not reply_* or *_fanout must be quorum.
"""

import json
import unittest
from pathlib import Path

from conftest import evaluate, iter_tasks, load_yaml, trusted

PLAYBOOK = Path(__file__).resolve().parents[1] / "playbooks" / "verify-tuning.yml"

# Shape of `rabbitmqctl list_queues --silent name type --formatter json`.
SAMPLE = json.dumps(
    [
        {"name": "conductor", "type": "quorum"},
        {"name": "compute.openstack05", "type": "quorum"},
        {"name": "reply_4f1c2b", "type": "classic"},
        {"name": "scheduler_fanout_9a8b", "type": "classic"},
        {"name": "cinder-volume", "type": "classic"},
    ]
)


def _live_task(name: str) -> dict:
    plays = load_yaml(PLAYBOOK)
    (play,) = [p for p in plays if p["name"] == "Verify RabbitMQ live cluster state"]
    (task,) = [t for t in iter_tasks(play["tasks"]) if t.get("name") == name]
    return task


ETHTOOL = """Ring parameters for eth0:
Pre-set maximums:
RX:             8192
RX Mini:        n/a
TX:             {max_tx}
Current hardware settings:
RX:             8192
RX Mini:        n/a
TX:             {cur_tx}
"""


class VerifyTuningRingTests(unittest.TestCase):
    def test_rx_and_tx_of_both_interfaces_must_be_at_max(self) -> None:
        tasks = {t["name"]: t for t in load_yaml(PLAYBOOK)[0]["tasks"]}
        self.assertEqual(tasks["Ring: get current settings"]["loop"],
                         ["{{ interface1 }}", "{{ interface2 }}"])
        check = tasks["Ring: assert RX and TX at max"]
        results = [
            {"item": "nic1", "stdout": ETHTOOL.format(max_tx=4096, cur_tx=1024)},
            {"item": "nic2", "stdout": ETHTOOL.format(max_tx=0, cur_tx=512)},
        ]
        items = evaluate(check["loop"].strip("{} "), {"ring_info": {"results": results}})
        outcome = {}
        for result, direction in items:
            env = {**trusted(check["vars"]), "item": [result, direction]}
            key = (result["item"], direction)
            outcome[key] = (evaluate(check["ansible.builtin.assert"]["that"], env)
                            if evaluate(check["when"], env) else "skipped")
        self.assertEqual(outcome, {("nic1", "RX"): True, ("nic1", "TX"): False,
                                   ("nic2", "RX"): True, ("nic2", "TX"): "skipped"})


class VerifyTuningRabbitMQTests(unittest.TestCase):
    def _facts(self) -> dict:
        task = _live_task("RabbitMQ live: parse queue types")
        facts = task["ansible.builtin.set_fact"]
        # Each fact is evaluated against stdout alone: set_fact cannot see a
        # sibling key from the same task.
        variables = trusted({"rmq_queues": {"stdout": SAMPLE, "rc": 0}})
        queue_list = evaluate(facts["rmq_queue_list"].strip("{} \n"), variables)
        offenders = evaluate(facts["rmq_service_queues_not_quorum"].strip("{} \n"), variables)
        return {"rmq_queue_list": queue_list, "offenders": offenders}

    def test_parses_rabbitmqctl_json_list(self) -> None:
        self.assertEqual(len(self._facts()["rmq_queue_list"]), 5)

    def test_only_durable_classic_queues_are_flagged(self) -> None:
        names = [q["name"] for q in self._facts()["offenders"]]
        self.assertEqual(names, ["cinder-volume"])

    def test_assert_uses_offender_list(self) -> None:
        task = _live_task("RabbitMQ live: assert service queues are quorum")
        self.assertIn("rmq_service_queues_not_quorum", str(task["ansible.builtin.assert"]["that"]))
