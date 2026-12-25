from dataclasses import dataclass
from datetime import date
from enum import StrEnum, auto


class Status(StrEnum):
    APPROVED = auto()
    ACTIVE = auto()
    EXPIRING = auto()
    EXPIRED = auto()
    PENDING_DELETE = auto()
    READY_TO_DELETE = auto()
    RENEWAL = auto()
    DELETED = auto()


@dataclass(frozen=True)
class ResourceQuota:
    vcpus: int | None
    ram_gb: int | None
    storage_gb: int | None
    extras: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ResourceItem:
    id: str
    name: str
    extra: str = ""


@dataclass(frozen=True)
class DeletePreview:
    username: str
    user_found: bool
    project_found: bool
    user_has_other_roles: bool = False
    group_found: bool = False
    group_members: tuple[ResourceItem, ...] = ()
    servers: tuple[ResourceItem, ...] = ()
    volumes: tuple[ResourceItem, ...] = ()
    networks: tuple[ResourceItem, ...] = ()
    ports: tuple[ResourceItem, ...] = ()
    routers: tuple[ResourceItem, ...] = ()
    floating_ips: tuple[ResourceItem, ...] = ()
    security_groups: tuple[ResourceItem, ...] = ()
    snapshots: tuple[ResourceItem, ...] = ()
    load_balancers: tuple[ResourceItem, ...] = ()
    images: tuple[ResourceItem, ...] = ()
    object_containers: tuple[ResourceItem, ...] = ()


RESOURCE_FIELDS: tuple[tuple[str, str], ...] = (
    ("servers", "Servers"),
    ("volumes", "Volumes"),
    ("networks", "Networks"),
    ("ports", "Ports"),
    ("routers", "Routers"),
    ("floating_ips", "Floating IPs"),
    ("security_groups", "Security Groups"),
    ("snapshots", "Volume Snapshots"),
    ("load_balancers", "Load Balancers"),
    ("images", "Images"),
    ("object_containers", "Object Store Containers"),
)


@dataclass(frozen=True)
class SheetRow:
    row_number: int
    timestamp: str
    name: str
    username: str
    email: str
    purpose: str
    duration_raw: str
    quota: ResourceQuota
    status: Status | None
    expiry_date: date | None
    expiry_email_sent_at: date | None
    delete_preview_sent_at: date | None = None


@dataclass(frozen=True)
class RowUpdate:
    row_number: int
    status: Status | None = None
    expiry_date: date | None = None
    expiry_email_sent_at: date | None = None
    delete_preview_sent_at: date | None = None
    # Explicit channel to blank the ExpiryEmailSentAt cell (the "None means skip"
    # serializer cannot otherwise write an empty value). Renewal uses this to
    # re-arm the warning cycle.
    clear_expiry_email_sent_at: bool = False
    # Same for DeletePreviewSentAt. Set by the orchestrator, not by processors.
    clear_delete_preview_sent_at: bool = False


@dataclass(frozen=True)
class ProcessingResult:
    row: "SheetRow | InvalidRow"
    update: RowUpdate | None
    success: bool
    message: str

    @classmethod
    def skip(cls, row: SheetRow) -> "ProcessingResult":
        return cls(row=row, update=None, success=True, message="")

    @classmethod
    def failure(cls, row: "SheetRow | InvalidRow", message: str) -> "ProcessingResult":
        return cls(row=row, update=None, success=False, message=message)


@dataclass(frozen=True)
class InvalidRow:
    """A sheet row that must not be acted on.

    Repositories return one in place of a SheetRow when a cell cannot be
    parsed; the orchestrator also builds one for a row that fails validation
    or shares its username with another row.
    It carries only what is needed to gate and report it and to clear a stale
    delete preview, so it cannot be handed to a processor by mistake.
    """

    row_number: int
    username: str
    status: Status | None
    reason: str
    # The DeletePreviewSentAt cell is not empty (it may still not hold a date).
    has_delete_preview: bool = False


@dataclass(frozen=True)
class RunOutcome:
    results: tuple[ProcessingResult, ...]
    invalid: tuple[InvalidRow, ...]
