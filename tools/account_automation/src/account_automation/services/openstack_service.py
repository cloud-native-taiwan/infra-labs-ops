# pragma: exclude file from coverage
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from functools import partial
from typing import Any, Protocol

import openstack
from openstack.connection import Connection

from infra_labs_common.openstack import ROUTER_INTERFACE_OWNER, SYSTEM_PORT_OWNERS
from infra_labs_common.retry import STANDARD_RETRY

from account_automation.config import AppConfig
from account_automation.models import DeletePreview, ResourceItem, SheetRow
from account_automation.services.keystone_accounts import (
    MANAGED_PROJECT_TAG,
    account_to_delete,
    owned_account,
)
from account_automation.services.rgw_admin import RgwAdminClient


LOGGER = logging.getLogger(__name__)
LOAD_BALANCER_EXTRA = "Load Balancer"
# Per-HTTP-request timeout for OpenStack APIs when clouds.yaml sets no
# api_timeout (keystoneauth's default is none: a dead endpoint hangs forever
# while holding the run lock). Generous, since timeouts feed STANDARD_RETRY.
OPENSTACK_API_TIMEOUT_SECONDS = 120.0


def connect(cloud: str) -> Connection:
    """``openstack.connect`` with a request timeout; clouds.yaml api_timeout wins."""
    conn = openstack.connect(cloud=cloud)
    if conn.session.timeout is None:
        conn.session.timeout = OPENSTACK_API_TIMEOUT_SECONDS
    return conn


class IncompleteDeletionError(RuntimeError):
    """Something could not be deleted, so the project was kept for a retry."""


class OpenStackService(Protocol):
    """OpenStack account operations keyed by username.

    Methods raise ``UnmanagedAccountError`` instead of touching a same-name
    Keystone object the tool did not create (rules in ``keystone_accounts``).
    ``delete_user_and_project`` raises ``IncompleteDeletionError`` when it had to
    keep the project, and ``preview_delete`` raises when any listing fails.
    """

    def user_exists(self, username: str) -> bool:
        ...

    def account_exists(self, username: str) -> bool:
        ...

    def create_user_and_project(self, row: SheetRow, password: str) -> None:
        ...

    def delete_user_and_project(self, username: str) -> None:
        ...

    def set_user_enabled(self, username: str, enabled: bool) -> None:
        ...

    def preview_delete(self, username: str) -> "DeletePreview":
        ...

    def log_project_resources(self, username: str) -> None:
        ...


class OpenStackServiceImpl:
    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._conn: Connection = connect(config.openstack_cloud)
        self._rgw: RgwAdminClient | None = (
            RgwAdminClient(
                config.rgw_admin_url,
                config.rgw_admin_access_key,
                config.rgw_admin_secret_key,
                config.rgw_admin_region,
            )
            if config.rgw_admin_url
            else None
        )

    @STANDARD_RETRY
    def user_exists(self, username: str) -> bool:
        return self._owned_account(username)[0] is not None

    @STANDARD_RETRY
    def account_exists(self, username: str) -> bool:
        """True if the account's project exists, with or without its user."""
        # A stray user or group without a project raises in the ownership check.
        return self._owned_account(username)[1] is not None

    @STANDARD_RETRY
    def create_user_and_project(self, row: SheetRow, password: str) -> None:
        if self._config.dry_run:
            LOGGER.info(
                "Dry run enabled; skipping OpenStack create for username=%s",
                row.username,
            )
            return

        user, project, _ = self._owned_account(row.username)

        if project is None:
            LOGGER.info("Creating OpenStack project for username=%s", row.username)
            project = self._conn.identity.create_project(
                name=row.username,
                domain_id=self._config.openstack_domain_id,
                tags=[MANAGED_PROJECT_TAG],
            )
        else:
            LOGGER.info("OpenStack project already exists for username=%s", row.username)

        if user is None:
            LOGGER.info("Creating OpenStack user for username=%s", row.username)
            user = self._conn.identity.create_user(
                name=row.username,
                email=row.email,
                domain_id=self._config.openstack_domain_id,
                password=password,
            )
        else:
            LOGGER.info("OpenStack user already exists for username=%s", row.username)

        member_role = self._get_role(self._config.openstack_member_role)
        self._ensure_project_role(project, user, member_role, row.username)

        if LOAD_BALANCER_EXTRA in row.quota.extras:
            lb_role = self._get_role(self._config.openstack_lb_role)
            self._ensure_project_role(project, user, lb_role, row.username)

        ram_mb = row.quota.ram_gb * 1024 if row.quota.ram_gb is not None else None
        self._apply_quota(
            "compute",
            self._conn.compute.update_quota_set,
            project,
            row.username,
            cores=row.quota.vcpus,
            ram=ram_mb,
        )
        self._apply_quota(
            "block storage",
            self._conn.block_storage.update_quota_set,
            project,
            row.username,
            gigabytes=row.quota.storage_gb,
        )

    @STANDARD_RETRY
    def delete_user_and_project(self, username: str) -> None:
        if self._config.dry_run:
            LOGGER.info(
                "Dry run enabled; skipping OpenStack delete for username=%s",
                username,
            )
            return

        account = account_to_delete(self._conn, username, self._config.openstack_domain_id)
        if account is None:
            LOGGER.info("Nothing to delete for username=%s: no project or group", username)
            return
        user, project, group = account
        if group is None:
            LOGGER.info("OpenStack group already absent for username=%s", username)
        else:
            self._remove_all_group_members(group, username)
            LOGGER.info("Deleting OpenStack group for username=%s", username)
            self._conn.identity.delete_group(group, ignore_missing=False)

        if user is None:
            LOGGER.info("OpenStack user already absent for username=%s", username)
        else:
            self._remove_user_project_roles(user, project, username)
            if self._user_has_other_project_roles(user, project):
                LOGGER.info(
                    "Retaining OpenStack user for username=%s; has remaining role(s)",
                    username,
                )
            else:
                LOGGER.info("Deleting OpenStack user for username=%s", username)
                self._conn.identity.delete_user(user, ignore_missing=False)

        self._purge_project_resources(project.id, username)
        LOGGER.info("Deleting OpenStack project for username=%s", username)
        self._conn.identity.delete_project(project, ignore_missing=False)

    @STANDARD_RETRY
    def set_user_enabled(self, username: str, enabled: bool) -> None:
        if self._config.dry_run:
            LOGGER.info(
                "Dry run enabled; skipping OpenStack set enabled=%s for username=%s",
                enabled,
                username,
            )
            return

        user, _, _ = self._owned_account(username)
        if user is None:
            LOGGER.warning(
                "OpenStack user not found for username=%s; cannot set enabled=%s",
                username,
                enabled,
            )
            return

        LOGGER.info(
            "Setting OpenStack user enabled=%s for username=%s", enabled, username
        )
        self._conn.identity.update_user(user, enabled=enabled)

    @STANDARD_RETRY
    def preview_delete(self, username: str) -> DeletePreview:
        account = account_to_delete(self._conn, username, self._config.openstack_domain_id)
        if account is None:  # delete_user_and_project would be a no-op
            return DeletePreview(username=username, user_found=False, project_found=False)
        user, project, group = account
        group_members = (
            self._list_or_warn(
                "group_members", partial(self._collect_group_members, group), username,
            )
            if group
            else ()
        )
        user_has_other_roles = (
            user is not None and self._user_has_other_project_roles(user, project)
        )

        resources = {
            resource_type: self._list_or_warn(resource_type, list_items, username)
            for resource_type, list_items in self._project_resource_listings(project.id).items()
        }
        return DeletePreview(
            username=username,
            user_found=user is not None,
            project_found=True,
            user_has_other_roles=user_has_other_roles,
            group_found=group is not None,
            group_members=group_members,
            **resources,
        )

    def log_project_resources(self, username: str) -> None:
        try:
            # Ownership check first: never inventory a foreign account into logs.
            _, project, group = self._owned_account(username)
            if group is not None:
                self._log_resources(
                    "group_members", partial(self._collect_group_members, group), username,
                )

            if project is None:
                LOGGER.info(
                    "No project found for username=%s, skipping resource log",
                    username,
                )
                return

            for resource_type, list_items in self._project_resource_listings(project.id).items():
                self._log_resources(resource_type, list_items, username)
        except Exception:
            LOGGER.warning(
                "Failed to log project resources for username=%s",
                username,
                exc_info=True,
            )

    def _log_resources(
        self,
        resource_type: str,
        list_items: Callable[[], tuple[ResourceItem, ...]],
        username: str,
    ) -> None:
        try:
            items = self._list_or_warn(resource_type, list_items, username)
        except Exception:
            return
        LOGGER.info(
            "Pre-deletion inventory for username=%s: %s=%d",
            username,
            resource_type,
            len(items),
        )
        for item in items:
            LOGGER.info(
                "  %s: id=%s name=%s (%s)",
                resource_type,
                item.id,
                item.name,
                item.extra,
            )

    def _purge_project_resources(self, project_id: str, username: str) -> None:
        """Delete all resources in a project before deleting the project itself.

        Deletion order respects resource dependencies:
        servers (wait) -> load balancers (wait) -> floating IPs -> routers
        (gateway cleared, interfaces removed) -> ports -> snapshots (wait)
        -> volumes (wait) -> networks -> security groups -> images -> object storage

        Types marked (wait) use wait_for_delete() because their teardown is
        asynchronous; without waiting the next step may still see them and fail
        (Cinder refuses to delete a volume that still has snapshots).

        Every resource is attempted; raises ``IncompleteDeletionError`` at the
        end if anything could not be listed or deleted.
        """
        LOGGER.info("Purging project resources for username=%s", username)
        failures: list[str] = []

        def _del_server(s: Any) -> None:
            self._conn.compute.delete_server(s.id, force=True)
            self._conn.compute.wait_for_delete(s)

        def _del_lb(lb: Any) -> None:
            self._conn.load_balancer.delete_load_balancer(lb.id, cascade=True)
            self._conn.load_balancer.wait_for_delete(lb)

        def _del_snapshot(snap: Any) -> None:
            self._conn.block_storage.delete_snapshot(snap.id, force=True)
            self._conn.block_storage.wait_for_delete(snap)

        def _del_volume(v: Any) -> None:
            self._conn.block_storage.delete_volume(v.id, force=True)
            self._conn.block_storage.wait_for_delete(v)

        failures += self._delete_resources(
            "servers",
            lambda: self._conn.compute.servers(
                project_id=project_id, all_projects=True,
            ),
            _del_server,
            username,
        )

        failures += self._delete_resources(
            "load_balancers",
            lambda: self._conn.load_balancer.load_balancers(
                project_id=project_id,
            ),
            _del_lb,
            username,
        )

        failures += self._delete_resources(
            "floating_ips",
            lambda: self._conn.network.ips(project_id=project_id),
            lambda fip: self._conn.network.delete_ip(fip.id),
            username,
        )

        failures += self._purge_routers(project_id, username)

        failures += self._delete_resources(
            "ports",
            lambda: self._conn.network.ports(project_id=project_id),
            lambda p: self._conn.network.delete_port(p.id),
            username,
            skip_fn=lambda p: (p.device_owner or "") in SYSTEM_PORT_OWNERS,
        )

        failures += self._delete_resources(
            "snapshots",
            lambda: self._conn.block_storage.snapshots(
                project_id=project_id, all_projects=True,
            ),
            _del_snapshot,
            username,
        )

        failures += self._delete_resources(
            "volumes",
            lambda: self._conn.block_storage.volumes(
                project_id=project_id, all_projects=True,
            ),
            _del_volume,
            username,
        )

        failures += self._delete_resources(
            "networks",
            lambda: self._conn.network.networks(project_id=project_id),
            lambda n: self._conn.network.delete_network(n.id),
            username,
        )

        failures += self._delete_resources(
            "security_groups",
            lambda: self._conn.network.security_groups(project_id=project_id),
            lambda sg: self._conn.network.delete_security_group(sg.id),
            username,
            skip_fn=lambda sg: sg.name == "default",
        )

        failures += self._delete_resources(
            "images",
            lambda: self._conn.image.images(owner=project_id),
            lambda img: self._conn.image.delete_image(img.id),
            username,
        )

        failures += self._purge_object_storage(project_id, username)

        if failures:
            raise IncompleteDeletionError(
                f"Project {project_id} was not deleted, resources remain: "
                + "; ".join(failures)
            )

    def _delete_resources(
        self,
        label: str,
        list_fn: Callable[[], Iterable[Any]],
        delete_fn: Callable[[Any], None],
        username: str,
        *,
        skip_fn: Callable[[Any], bool] | None = None,
    ) -> list[str]:
        """Delete every listed item; return a description of each failure."""
        try:
            items = list(list_fn())
        except Exception:
            LOGGER.warning(
                "Failed to list %s for username=%s", label, username, exc_info=True,
            )
            return [f"could not list {label}"]

        failures: list[str] = []
        for item in items:
            item_name = getattr(item, "name", None) or item.id
            if skip_fn is not None and skip_fn(item):
                LOGGER.info("Skipping %s %s for username=%s", label, item_name, username)
                continue
            try:
                LOGGER.info("Deleting %s %s for username=%s", label, item_name, username)
                delete_fn(item)
            except Exception:
                LOGGER.warning(
                    "Failed to delete %s %s for username=%s",
                    label,
                    item_name,
                    username,
                    exc_info=True,
                )
                failures.append(f"could not delete {label} {item.id} ({item_name})")
        return failures

    def _purge_routers(self, project_id: str, username: str) -> list[str]:
        """Delete all routers; return a description of each one that remains."""
        try:
            routers = list(self._conn.network.routers(project_id=project_id))
        except Exception:
            LOGGER.warning(
                "Failed to list routers for username=%s", username, exc_info=True,
            )
            return ["could not list routers"]

        failures: list[str] = []
        for router in routers:
            router_name = router.name or router.id

            # Clear static routes before clearing gateway; the gateway removal
            # is rejected (400) if any route's nexthop is on the gateway network.
            if getattr(router, "routes", None):
                try:
                    LOGGER.info(
                        "Clearing static routes on %s for username=%s",
                        router_name,
                        username,
                    )
                    self._conn.network.update_router(router, routes=[])
                except Exception:
                    LOGGER.warning(
                        "Failed to clear routes on router %s for username=%s",
                        router_name,
                        username,
                        exc_info=True,
                    )

            # Clear external gateway (prevents 409 on delete)
            try:
                LOGGER.info(
                    "Clearing external gateway on %s for username=%s",
                    router_name,
                    username,
                )
                self._conn.network.update_router(
                    router, external_gateway_info=None,
                )
            except Exception:
                LOGGER.warning(
                    "Failed to clear gateway on router %s for username=%s",
                    router_name,
                    username,
                    exc_info=True,
                )

            try:
                ports = list(self._conn.network.ports(
                    device_id=router.id,
                    device_owner=ROUTER_INTERFACE_OWNER,
                ))
            except Exception:
                LOGGER.warning(
                    "Failed to list interfaces for router %s for username=%s",
                    router_name,
                    username,
                    exc_info=True,
                )
                ports = []

            for port in ports:
                try:
                    LOGGER.info(
                        "Removing router interface %s from %s for username=%s",
                        port.id,
                        router_name,
                        username,
                    )
                    self._conn.network.remove_interface_from_router(
                        router, port_id=port.id,
                    )
                except Exception:
                    LOGGER.warning(
                        "Failed to remove interface %s from router %s for username=%s",
                        port.id,
                        router_name,
                        username,
                        exc_info=True,
                    )

            try:
                LOGGER.info(
                    "Deleting router %s for username=%s", router_name, username,
                )
                self._conn.network.delete_router(router.id)
            except Exception:
                LOGGER.warning(
                    "Failed to delete router %s for username=%s",
                    router_name,
                    username,
                    exc_info=True,
                )
                failures.append(f"could not delete routers {router.id} ({router_name})")
        return failures

    def _owned_account(self, username: str) -> tuple[Any, Any, Any]:
        return owned_account(self._conn, username, self._config.openstack_domain_id)

    @staticmethod
    def _list_or_warn(
        resource_type: str,
        list_items: Callable[[], tuple[ResourceItem, ...]],
        username: str,
    ) -> tuple[ResourceItem, ...]:
        try:
            return list_items()
        except Exception:
            LOGGER.warning(
                "Failed to list %s for username=%s", resource_type, username, exc_info=True,
            )
            raise

    @staticmethod
    def _list_resource(
        list_fn: Callable[[], Iterable[Any]],
        transform: Callable[[Any], ResourceItem],
    ) -> tuple[ResourceItem, ...]:
        return tuple(transform(item) for item in list_fn())

    def _collect_group_members(self, group: Any) -> tuple[ResourceItem, ...]:
        return self._list_resource(
            lambda: self._conn.identity.group_users(group),
            lambda u: ResourceItem(
                id=u.id,
                name=u.name or "",
                extra=getattr(u, "email", "") or "",
            ),
        )

    def _project_resource_listings(
        self,
        project_id: str,
    ) -> dict[str, Callable[[], tuple[ResourceItem, ...]]]:
        return {
            "servers": partial(
                self._list_resource,
                lambda: self._conn.compute.servers(project_id=project_id, all_projects=True),
                lambda s: ResourceItem(id=s.id, name=s.name, extra=s.status or ""),
            ),
            "volumes": partial(
                self._list_resource,
                lambda: self._conn.block_storage.volumes(
                    project_id=project_id,
                    all_projects=True,
                ),
                lambda v: ResourceItem(
                    id=v.id,
                    name=v.name or "",
                    extra=f"{v.status}, {v.size}GB" if v.status else "",
                ),
            ),
            "networks": partial(
                self._list_resource,
                lambda: self._conn.network.networks(project_id=project_id),
                lambda n: ResourceItem(id=n.id, name=n.name or "", extra=n.status or ""),
            ),
            "ports": partial(
                self._list_resource,
                lambda: self._conn.network.ports(project_id=project_id),
                lambda p: ResourceItem(
                    id=p.id,
                    name=p.name or "",
                    extra=p.device_owner or "",
                ),
            ),
            "routers": partial(
                self._list_resource,
                lambda: self._conn.network.routers(project_id=project_id),
                lambda r: ResourceItem(id=r.id, name=r.name or "", extra=r.status or ""),
            ),
            "floating_ips": partial(
                self._list_resource,
                lambda: self._conn.network.ips(project_id=project_id),
                lambda f: ResourceItem(
                    id=f.id,
                    name=getattr(f, "floating_ip_address", "") or "",
                    extra=f.status or "",
                ),
            ),
            "security_groups": partial(
                self._list_resource,
                lambda: self._conn.network.security_groups(project_id=project_id),
                lambda sg: ResourceItem(
                    id=sg.id,
                    name=sg.name or "",
                    extra="default" if sg.name == "default" else "",
                ),
            ),
            "snapshots": partial(
                self._list_resource,
                lambda: self._conn.block_storage.snapshots(
                    project_id=project_id,
                    all_projects=True,
                ),
                lambda snap: ResourceItem(
                    id=snap.id,
                    name=snap.name or "",
                    extra=snap.status or "",
                ),
            ),
            "load_balancers": partial(
                self._list_resource,
                lambda: self._conn.load_balancer.load_balancers(project_id=project_id),
                lambda lb: ResourceItem(
                    id=lb.id,
                    name=lb.name or "",
                    extra=getattr(lb, "vip_address", "") or "",
                ),
            ),
            "images": partial(
                self._list_resource,
                lambda: self._conn.image.images(owner=project_id),
                lambda img: ResourceItem(
                    id=img.id,
                    name=img.name or "",
                    extra=img.status or "",
                ),
            ),
            "object_containers": partial(self._collect_object_storage, project_id),
        }

    def _collect_object_storage(
        self, project_id: str,
    ) -> tuple[ResourceItem, ...]:
        """Collect RGW buckets for preview/inventory via the admin API."""
        if self._rgw is None:
            return ()
        buckets = self._rgw.list_user_buckets(project_id)
        return tuple(
            ResourceItem(
                id=b.name,
                name=b.name,
                extra=f"{b.num_objects} objects, {b.size_bytes} bytes",
            )
            for b in buckets
        )

    def _purge_object_storage(self, project_id: str, username: str) -> list[str]:
        """Delete all RGW buckets and the implicit-tenant user for a project.

        Returns a description of each failure.
        """
        if self._rgw is None:
            return []
        try:
            buckets = self._rgw.list_user_buckets(project_id)
        except Exception:
            LOGGER.warning(
                "Failed to list RGW buckets for project %s username=%s, skipping RGW cleanup",
                project_id, username, exc_info=True,
            )
            return ["could not list RGW buckets"]
        failures: list[str] = []
        for bucket in buckets:
            try:
                LOGGER.info(
                    "Deleting RGW bucket %s for username=%s", bucket.name, username,
                )
                self._rgw.delete_bucket(bucket.name, tenant=bucket.tenant)
            except Exception:
                failures.append(f"could not delete RGW bucket {bucket.name}")
                LOGGER.warning(
                    "Failed to delete RGW bucket %s for username=%s",
                    bucket.name, username, exc_info=True,
                )
        if failures:
            LOGGER.warning(
                "Skipping RGW user deletion for project %s username=%s: not all buckets were deleted",
                project_id, username,
            )
            return failures
        try:
            LOGGER.info(
                "Deleting RGW implicit-tenant user for project %s username=%s",
                project_id,
                username,
            )
            self._rgw.delete_implicit_tenant_user(project_id)
        except Exception:
            LOGGER.warning(
                "Failed to delete RGW implicit-tenant user for project %s username=%s",
                project_id,
                username,
                exc_info=True,
            )
            failures.append("could not delete RGW user")
        return failures

    def _get_role(self, role_name: str) -> Any:
        role = self._conn.identity.find_role(role_name, ignore_missing=True)
        if role is None:
            raise LookupError(f"OpenStack role not found: {role_name}")
        return role

    def _remove_all_group_members(self, group: Any, username: str) -> None:
        members = list(self._conn.identity.group_users(group))
        for member in members:
            LOGGER.info(
                "Removing user %s from group for username=%s",
                member.name,
                username,
            )
            try:
                self._conn.identity.remove_user_from_group(member, group)
            except openstack.exceptions.NotFoundException:
                LOGGER.info(
                    "User %s already removed from group for username=%s",
                    member.name,
                    username,
                )

    def _user_has_other_project_roles(self, user: Any, target_project: Any) -> bool:
        return any(
            (getattr(a, "scope", None) or {}).get("project", {}).get("id") != target_project.id
            for a in self._conn.identity.role_assignments(user_id=user.id)
            if (getattr(a, "scope", None) or {}).get("project") is not None
        )

    def _remove_user_project_roles(self, user: Any, project: Any, username: str) -> None:
        """Remove all role assignments for a user on a specific project.

        Uses role_assignments_filter which returns Role objects (with .id),
        not RoleAssignment objects. Raises if any role is still assigned.
        """
        roles = list(
            self._conn.identity.role_assignments_filter(user=user, project=project),
        )
        for role in roles:
            LOGGER.info(
                "Removing OpenStack project role %s for username=%s",
                role.id,
                username,
            )
            try:
                self._conn.identity.unassign_project_role_from_user(
                    project,
                    user,
                    role.id,
                )
            except openstack.exceptions.NotFoundException:
                LOGGER.info(
                    "Role %s already removed on project for username=%s",
                    role.id,
                    username,
                )
        if not roles:
            return
        # The SDK hides a rejected unassign (no return value, no exception).
        remaining = [
            role.id
            for role in self._conn.identity.role_assignments_filter(user=user, project=project)
        ]
        if remaining:
            raise IncompleteDeletionError(
                f"Project {project.id} was not deleted, user {user.id} still has "
                f"role(s) on it: {', '.join(remaining)}"
            )

    def _apply_quota(
        self,
        label: str,
        update_fn: Callable[..., Any],
        project: Any,
        username: str,
        **values: int | None,
    ) -> None:
        present = {key: value for key, value in values.items() if value is not None}
        if not present:
            LOGGER.info(
                "Skipping %s quota for username=%s; using project defaults",
                label,
                username,
            )
            return
        LOGGER.info(
            "Updating %s quota for username=%s keys=%s",
            label,
            username,
            sorted(present),
        )
        update_fn(project, **present)

    def _ensure_project_role(
        self,
        project: Any,
        user: Any,
        role: Any,
        username: str,
    ) -> None:
        if self._conn.identity.validate_user_has_project_role(project, user, role):
            LOGGER.info(
                "OpenStack role %s already assigned for username=%s",
                role.name,
                username,
            )
            return

        LOGGER.info(
            "Assigning OpenStack role %s for username=%s",
            role.name,
            username,
        )
        self._conn.identity.assign_project_role_to_user(project, user, role)
        # The SDK hides a rejected assignment (no return value, no exception).
        if not self._conn.identity.validate_user_has_project_role(project, user, role):
            raise RuntimeError(
                f"OpenStack role {role.name} is not assigned for username={username} "
                "after the assignment request"
            )
