"""Shared helpers for the ansible structure tests."""

from collections.abc import Iterator
from pathlib import Path

import yaml
from ansible.inventory.manager import InventoryManager
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template


def load_yaml(path: Path) -> object:
    with path.open() as handle:
        return yaml.safe_load(handle)


def named_tasks(path: Path) -> dict[str, dict]:
    """Tasks of a task file by name."""
    return {task["name"]: task for task in load_yaml(path)}


def iter_tasks(tasks: list[dict]) -> Iterator[dict]:
    """Yield every task, descending into block/rescue/always."""
    for task in tasks:
        yield task
        for key in ("block", "rescue", "always"):
            yield from iter_tasks(task.get(key, []))


def expand_tasks(tasks: list[dict]) -> Iterator[dict]:
    """iter_tasks for a playbook, with each import_tasks followed by the
    tasks of the imported file (paths are relative to playbooks/)."""
    playbooks = Path(__file__).resolve().parents[1] / "playbooks"
    for task in iter_tasks(tasks):
        yield task
        if imported := task.get("ansible.builtin.import_tasks"):
            yield from expand_tasks(load_yaml(playbooks / imported))


def inventory_groups(path: Path) -> dict[str, list[str]]:
    """Return group -> host list using Ansible's own inventory parser."""
    inventory = InventoryManager(loader=DataLoader(), sources=[str(path)])
    return inventory.get_groups_dict()


def role_names(play: dict) -> list[str]:
    """Role names a play applies, whether listed as strings or dicts."""
    return [r["role"] if isinstance(r, dict) else r for r in play.get("roles", [])]


def trusted(variables: dict) -> dict:
    """Mark string vars as templates, as ansible-core 2.19+ does for vars
    loaded from a playbook or role (plain test strings are not templated)."""
    return {k: trust_as_template(v) if isinstance(v, str) else v for k, v in variables.items()}


def render(text: str, variables: dict) -> str:
    """Render a template string like Ansible."""
    return Templar(loader=DataLoader(), variables=variables).template(trust_as_template(text))


def evaluate(expr: str, variables: dict) -> object:
    """Evaluate a bare Jinja expression (e.g. a task's `until`) like Ansible."""
    return Templar(loader=DataLoader(), variables=variables).evaluate_expression(
        trust_as_template(expr)
    )
