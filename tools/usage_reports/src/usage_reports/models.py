from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class ResourceKind(StrEnum):
    INSTANCE = "instance"
    STORAGE = "storage"


@dataclass(frozen=True)
class ResourceCost:
    kind: ResourceKind
    resource_id: str
    name: str
    specs: str
    hours: float
    cost: float
    status: str = ""


@dataclass(frozen=True)
class ProjectMembership:
    """Result of resolving a project's members.

    ``unresolved_user_ids`` holds users whose lookup failed transiently after
    retries -- they are NOT silently dropped: the caller surfaces them so the
    run reports an incomplete recipient list and exits non-zero.
    """

    members: tuple["ProjectMember", ...] = ()
    unresolved_user_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProjectUsage:
    project_id: str
    project_name: str
    resources: tuple[ResourceCost, ...] = ()

    @property
    def total_cost(self) -> float:
        return round(sum(r.cost for r in self.resources), 4)


@dataclass(frozen=True)
class ProjectMember:
    user_name: str
    email: str


@dataclass(frozen=True)
class ReportPeriod:
    year: int
    month: int
    begin_utc: datetime
    end_utc: datetime

    @property
    def label(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"
