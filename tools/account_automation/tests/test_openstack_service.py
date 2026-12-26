from __future__ import annotations

import logging
from operator import attrgetter
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import openstack.exceptions
import pytest

from account_automation.models import ResourceQuota
from account_automation.services.keystone_accounts import MANAGED_PROJECT_TAG
from account_automation.services.openstack_service import (
    OPENSTACK_API_TIMEOUT_SECONDS,
    IncompleteDeletionError,
    OpenStackServiceImpl,
)
from account_automation.services.rgw_admin import RgwBucket


def _managed_project(name: str = "alice") -> SimpleNamespace:
    return SimpleNamespace(id="proj-1", name=name, tags=[MANAGED_PROJECT_TAG])


def _call_names(mock: MagicMock) -> list[str]:
    return [name for name, _, _ in mock.mock_calls]


# Every per-project listing, with the filter that keeps it off other tenants.
_ALL_TENANTS = {"project_id": "proj-1", "all_projects": True}
_PROJECT = {"project_id": "proj-1"}
PROJECT_LISTINGS: dict[str, dict[str, object]] = {
    "compute.servers": _ALL_TENANTS,
    "load_balancer.load_balancers": _PROJECT,
    "network.ips": _PROJECT,
    "network.routers": _PROJECT,
    "network.ports": _PROJECT,
    "block_storage.snapshots": _ALL_TENANTS,
    "block_storage.volumes": _ALL_TENANTS,
    "network.networks": _PROJECT,
    "network.security_groups": _PROJECT,
    "image.images": {"owner": "proj-1"},
}


class TestCreateUserAndProject:
    @pytest.fixture
    def new_account(self, mock_conn, keystone_roles):
        """Configure mocks for a fresh account (no existing user/project/role)."""
        project = _managed_project()
        user = SimpleNamespace(id="user-1", name="alice")
        mock_conn.identity.create_project.return_value = project
        mock_conn.identity.create_user.return_value = user
        return project, user

    def test_converts_ram_gb_to_mb_for_compute_quota(
        self, service, mock_conn, make_row, new_account,
    ):
        project, _ = new_account
        row = make_row(quota=ResourceQuota(vcpus=2, ram_gb=8, storage_gb=100))

        service.create_user_and_project(row, "pw")

        # RAM is entered in GB but Nova's quota is in MB: 8 GB -> 8192 MB.
        mock_conn.compute.update_quota_set.assert_called_once_with(
            project, cores=2, ram=8192,
        )
        mock_conn.block_storage.update_quota_set.assert_called_once_with(
            project, gigabytes=100,
        )

    def test_creates_project_and_user_and_assigns_member_role(
        self, service, mock_conn, make_row, new_account,
    ):
        service.create_user_and_project(make_row(), "pw")

        mock_conn.identity.create_project.assert_called_once()
        mock_conn.identity.create_user.assert_called_once()
        mock_conn.identity.assign_project_role_to_user.assert_called_once()

    def test_skips_quota_when_all_values_none(
        self, service, mock_conn, make_row, new_account,
    ):
        row = make_row(quota=ResourceQuota(vcpus=None, ram_gb=None, storage_gb=None))

        service.create_user_and_project(row, "pw")

        mock_conn.compute.update_quota_set.assert_not_called()
        mock_conn.block_storage.update_quota_set.assert_not_called()

    def test_assigns_lb_role_when_load_balancer_extra_present(
        self, service, mock_conn, make_row, new_account,
    ):
        row = make_row(
            quota=ResourceQuota(
                vcpus=1, ram_gb=1, storage_gb=1,
                extras=frozenset({"Load Balancer"}),
            ),
        )

        service.create_user_and_project(row, "pw")

        # Both the member role and the load-balancer role are resolved+assigned.
        assert mock_conn.identity.find_role.call_count == 2
        assert mock_conn.identity.assign_project_role_to_user.call_count == 2

    def test_raises_when_keystone_did_not_assign_the_role(
        self, service, mock_conn, make_row, new_account,
    ) -> None:
        # The SDK returns None and does not raise when Keystone rejects the PUT.
        mock_conn.identity.assign_project_role_to_user.side_effect = None

        with pytest.raises(RuntimeError, match="role member is not assigned"):
            service.create_user_and_project(make_row(), "pw")

        mock_conn.compute.update_quota_set.assert_not_called()

    def test_dry_run_skips_all_create_calls(self, make_service, mock_conn, make_row):
        svc = make_service(dry_run=True)

        svc.create_user_and_project(make_row(), "pw")

        mock_conn.identity.create_project.assert_not_called()
        mock_conn.identity.create_user.assert_not_called()
        mock_conn.compute.update_quota_set.assert_not_called()


class TestPurgeProjectResources:
    def test_deletes_servers_with_force(self, service, mock_conn):
        server = SimpleNamespace(id="s1", name="web", status="ACTIVE")
        mock_conn.compute.servers.return_value = [server]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.compute.delete_server.assert_called_once_with("s1", force=True)
        mock_conn.compute.wait_for_delete.assert_called_once()

    def test_deletes_load_balancers_with_cascade(self, service, mock_conn):
        lb = SimpleNamespace(id="lb1", name="my-lb")
        mock_conn.load_balancer.load_balancers.return_value = [lb]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.load_balancer.delete_load_balancer.assert_called_once_with(
            "lb1", cascade=True,
        )
        mock_conn.load_balancer.wait_for_delete.assert_called_once()

    def test_deletes_floating_ips(self, service, mock_conn):
        fip = SimpleNamespace(id="fip1", name="1.2.3.4")
        mock_conn.network.ips.return_value = [fip]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.network.delete_ip.assert_called_once_with("fip1")

    def test_deletes_routers_after_clearing_routes_gateway_and_removing_interfaces(
        self, service, mock_conn,
    ):
        static_route = {"destination": "10.0.0.0/8", "nexthop": "192.168.1.1"}
        router = SimpleNamespace(id="r1", name="my-router", routes=[static_route])
        port = SimpleNamespace(id="p1", device_owner="network:router_interface")
        mock_conn.network.routers.return_value = [router]
        # First call is from _purge_routers (interface listing),
        # subsequent calls are from _delete_resources("ports", ...)
        mock_conn.network.ports.side_effect = [[port], []]

        service._purge_project_resources("proj-1", "alice")

        assert mock_conn.network.update_router.call_count == 2
        mock_conn.network.update_router.assert_has_calls([
            call(router, routes=[]),
            call(router, external_gateway_info=None),
        ])
        mock_conn.network.remove_interface_from_router.assert_called_once_with(
            router, port_id="p1",
        )
        mock_conn.network.delete_router.assert_called_once_with("r1")
        assert mock_conn.network.ports.call_args_list[0] == call(
            device_id="r1", device_owner="network:router_interface",
        )
        names = _call_names(mock_conn)
        assert names.index("network.remove_interface_from_router") < names.index(
            "network.delete_router"
        )

    def test_router_without_static_routes_skips_route_clear(self, service, mock_conn):
        router = SimpleNamespace(id="r1", name="my-router", routes=[])
        mock_conn.network.routers.return_value = [router]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.network.update_router.assert_called_once_with(
            router, external_gateway_info=None,
        )
        mock_conn.network.delete_router.assert_called_once_with("r1")

    def test_router_gateway_cleared_even_if_route_clear_fails(self, service, mock_conn):
        static_route = {"destination": "0.0.0.0/0", "nexthop": "103.122.117.254"}
        router = SimpleNamespace(id="r1", name="my-router", routes=[static_route])
        mock_conn.network.routers.return_value = [router]
        mock_conn.network.update_router.side_effect = [
            RuntimeError("routes update failed"),
            None,
        ]

        service._purge_project_resources("proj-1", "alice")

        assert mock_conn.network.update_router.call_count == 2
        mock_conn.network.delete_router.assert_called_once_with("r1")

    def test_skips_system_owned_ports(self, service, mock_conn):
        dhcp_port = SimpleNamespace(
            id="p1", name="dhcp-port", device_owner="network:dhcp",
        )
        user_port = SimpleNamespace(
            id="p2", name="user-port", device_owner="compute:nova",
        )
        mock_conn.network.ports.return_value = [dhcp_port, user_port]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.network.delete_port.assert_called_once_with("p2")

    def test_deletes_snapshots_before_volumes(self, service, mock_conn):
        snap = SimpleNamespace(id="snap1", name="my-snap", status="available")
        vol = SimpleNamespace(id="v1", name="my-vol", status="available", size=10)
        mock_conn.block_storage.snapshots.return_value = [snap]
        mock_conn.block_storage.volumes.return_value = [vol]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.block_storage.delete_snapshot.assert_called_once_with(
            "snap1", force=True,
        )
        mock_conn.block_storage.delete_volume.assert_called_once_with(
            "v1", force=True,
        )
        # Cinder refuses to delete a volume whose snapshots still exist.
        calls = mock_conn.block_storage.mock_calls
        assert (
            calls.index(call.delete_snapshot("snap1", force=True))
            < calls.index(call.wait_for_delete(snap))
            < calls.index(call.delete_volume("v1", force=True))
            < calls.index(call.wait_for_delete(vol))
        )

    def test_deletes_networks(self, service, mock_conn):
        net = SimpleNamespace(id="n1", name="my-net")
        mock_conn.network.networks.return_value = [net]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.network.delete_network.assert_called_once_with("n1")

    def test_skips_default_security_group(self, service, mock_conn):
        default_sg = SimpleNamespace(id="sg1", name="default")
        custom_sg = SimpleNamespace(id="sg2", name="custom-sg")
        mock_conn.network.security_groups.return_value = [default_sg, custom_sg]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.network.delete_security_group.assert_called_once_with("sg2")

    def test_deletes_images(self, service, mock_conn):
        img = SimpleNamespace(id="img1", name="my-image")
        mock_conn.image.images.return_value = [img]

        service._purge_project_resources("proj-1", "alice")

        mock_conn.image.delete_image.assert_called_once_with("img1")

    def test_continues_on_individual_resource_failure(self, service, mock_conn):
        server1 = SimpleNamespace(id="s1", name="fail-server")
        server2 = SimpleNamespace(id="s2", name="ok-server")
        mock_conn.compute.servers.return_value = [server1, server2]
        mock_conn.compute.delete_server.side_effect = [RuntimeError("boom"), None]

        with pytest.raises(IncompleteDeletionError, match="servers s1"):
            service._purge_project_resources("proj-1", "alice")

        assert mock_conn.compute.delete_server.call_count == 2

    def test_continues_on_list_failure(self, service, mock_conn):
        mock_conn.compute.servers.side_effect = RuntimeError("list failed")
        vol = SimpleNamespace(id="v1", name="vol", status="available", size=10)
        mock_conn.block_storage.volumes.return_value = [vol]

        with pytest.raises(IncompleteDeletionError, match="list servers"):
            service._purge_project_resources("proj-1", "alice")

        mock_conn.block_storage.delete_volume.assert_called_once_with(
            "v1", force=True,
        )

    def test_router_interface_removal_failure_continues(self, service, mock_conn):
        router = SimpleNamespace(id="r1", name="router", routes=None)
        port = SimpleNamespace(id="p1", name="", device_owner="network:router_interface")
        mock_conn.network.routers.return_value = [router]
        mock_conn.network.ports.return_value = [port]
        mock_conn.network.remove_interface_from_router.side_effect = RuntimeError(
            "interface removal failed",
        )

        # Should not raise: only the router's own deletion decides the outcome
        service._purge_project_resources("proj-1", "alice")

        mock_conn.network.remove_interface_from_router.assert_called_once()


class TestDeleteUserAndProjectCallsPurge:
    def test_purge_called_before_project_deletion(self, service, mock_conn):
        project = _managed_project()
        mock_conn.identity.projects.return_value = [project]
        mock_conn.compute.servers.return_value = [SimpleNamespace(id="s1", name="web")]
        mock_conn.image.images.return_value = [SimpleNamespace(id="img1", name="image")]

        service.delete_user_and_project("alice")

        mock_conn.identity.delete_project.assert_called_once_with(
            project, ignore_missing=False,
        )
        names = _call_names(mock_conn)
        delete_project = names.index("identity.delete_project")
        assert names.index("compute.delete_server") < delete_project
        assert names.index("image.delete_image") < delete_project

    def test_dry_run_skips_purge(self, make_service, mock_conn):
        svc = make_service(dry_run=True)

        svc.delete_user_and_project("alice")

        mock_conn.compute.servers.assert_not_called()
        mock_conn.identity.projects.assert_not_called()


class TestDeletionContract:
    @pytest.fixture(autouse=True)
    def _alice(self, mock_conn: MagicMock) -> None:
        mock_conn.identity.users.return_value = [SimpleNamespace(id="user-1", name="alice")]
        mock_conn.identity.projects.return_value = [_managed_project()]
        mock_conn.identity.role_assignments_filter.return_value = []
        mock_conn.identity.role_assignments.return_value = []

    @pytest.mark.parametrize("operation", ["delete_user_and_project", "preview_delete"])
    def test_listings_are_scoped_to_the_project(self, service, mock_conn, operation) -> None:
        getattr(service, operation)("alice")

        for path, filters in PROJECT_LISTINGS.items():
            attrgetter(path)(mock_conn).assert_called_once_with(**filters)

    @pytest.mark.parametrize("path", PROJECT_LISTINGS)
    def test_failed_listing_keeps_the_project(self, service, mock_conn, path) -> None:
        attrgetter(path)(mock_conn).side_effect = RuntimeError("api down")

        with pytest.raises(IncompleteDeletionError, match="could not list"):
            service.delete_user_and_project("alice")

        for other in PROJECT_LISTINGS:
            attrgetter(other)(mock_conn).assert_called_once()
        mock_conn.identity.delete_project.assert_not_called()

    @pytest.mark.parametrize("path", [*PROJECT_LISTINGS, "identity.group_users"])
    def test_failed_listing_fails_the_preview(self, service, mock_conn, caplog, path) -> None:
        mock_conn.identity.groups.return_value = [SimpleNamespace(id="g1", name="alice")]
        attrgetter(path)(mock_conn).side_effect = RuntimeError("api down")

        with pytest.raises(RuntimeError, match="api down"):
            service.preview_delete("alice")

        (warning,) = [m for m in caplog.messages if m.startswith("Failed to list")]
        assert "username=alice" in warning

    def test_inventory_log_continues_past_a_failed_listing(
        self, service, mock_conn, caplog,
    ) -> None:
        mock_conn.compute.servers.side_effect = RuntimeError("api down")
        mock_conn.image.images.return_value = [
            SimpleNamespace(id="img1", name="image", status="active"),
        ]

        with caplog.at_level(logging.INFO):
            service.log_project_resources("alice")

        assert [m for m in caplog.messages if m.startswith("Failed to list")] == [
            "Failed to list servers for username=alice"
        ]
        assert "servers=0" not in caplog.text
        assert "images: id=img1" in caplog.text

    def test_partial_failure_keeps_the_project_and_a_retry_completes(
        self, service, mock_conn,
    ) -> None:
        mock_conn.block_storage.volumes.return_value = [
            SimpleNamespace(id="v1", name="stuck"), SimpleNamespace(id="v2", name="ok"),
        ]
        mock_conn.block_storage.delete_volume.side_effect = [RuntimeError("busy"), None]
        mock_conn.image.images.return_value = [SimpleNamespace(id="img1", name="image")]

        with pytest.raises(IncompleteDeletionError, match=r"volumes v1 \(stuck\)"):
            service.delete_user_and_project("alice")

        assert mock_conn.block_storage.delete_volume.call_count == 2
        mock_conn.image.delete_image.assert_called_once_with("img1")
        mock_conn.identity.delete_user.assert_called_once()
        mock_conn.identity.delete_project.assert_not_called()

        # The first run already removed the user; only the tagged project is left.
        mock_conn.identity.users.return_value = []
        mock_conn.block_storage.volumes.return_value = [SimpleNamespace(id="v1", name="stuck")]
        mock_conn.block_storage.delete_volume.side_effect = None
        mock_conn.image.images.return_value = []

        service.delete_user_and_project("alice")

        mock_conn.identity.delete_user.assert_called_once()
        mock_conn.identity.delete_project.assert_called_once()

    def test_undeletable_router_keeps_the_project(self, service, mock_conn) -> None:
        mock_conn.network.routers.return_value = [
            SimpleNamespace(id="r1", name="router", routes=None),
        ]
        mock_conn.network.delete_router.side_effect = RuntimeError("in use")

        with pytest.raises(IncompleteDeletionError, match=r"routers r1 \(router\)"):
            service.delete_user_and_project("alice")

        mock_conn.identity.delete_project.assert_not_called()

    @pytest.mark.parametrize(
        ("method", "message"),
        [
            ("list_user_buckets", "could not list RGW buckets"),
            ("delete_bucket", "RGW bucket data"),
            ("delete_implicit_tenant_user", "RGW user"),
        ],
    )
    def test_rgw_failure_keeps_the_project(self, service, mock_conn, method, message) -> None:
        mock_rgw = _enable_rgw(service)
        mock_rgw.list_user_buckets.return_value = [
            RgwBucket(name="data", tenant="proj-1", num_objects=1, size_bytes=1),
        ]
        getattr(mock_rgw, method).side_effect = RuntimeError("rgw down")

        with pytest.raises(IncompleteDeletionError, match=message):
            service.delete_user_and_project("alice")

        mock_conn.identity.delete_project.assert_not_called()

    def test_skipped_system_resources_do_not_block_deletion(self, service, mock_conn) -> None:
        mock_conn.network.security_groups.return_value = [
            SimpleNamespace(id="sg1", name="default"),
        ]
        mock_conn.network.ports.return_value = [
            SimpleNamespace(id="p1", name="dhcp", device_owner="network:dhcp"),
        ]

        service.delete_user_and_project("alice")

        mock_conn.network.delete_security_group.assert_not_called()
        mock_conn.network.delete_port.assert_not_called()
        mock_conn.identity.delete_project.assert_called_once()


class TestSafeUserDeletion:
    @pytest.fixture()
    def alice_user(self):
        return SimpleNamespace(id="user-1", name="alice")

    @pytest.fixture()
    def alice_project(self):
        return _managed_project()

    def test_user_deleted_when_no_other_project_roles(
        self, service, mock_conn, alice_user, alice_project,
    ):
        target_role = SimpleNamespace(id="member-role")
        mock_conn.identity.users.return_value = [alice_user]
        mock_conn.identity.projects.return_value = [alice_project]
        mock_conn.identity.role_assignments_filter.side_effect = [[target_role], []]
        mock_conn.identity.role_assignments.return_value = []

        service.delete_user_and_project("alice")

        mock_conn.identity.unassign_project_role_from_user.assert_called_once_with(
            alice_project,
            alice_user,
            "member-role",
        )
        mock_conn.identity.delete_user.assert_called_once_with(
            alice_user,
            ignore_missing=False,
        )

    def test_user_retained_when_has_other_project_roles(
        self, service, mock_conn, alice_user, alice_project,
    ):
        target_role = SimpleNamespace(id="member-role")
        other_assignment = SimpleNamespace(
            role={"id": "other-role"},
            scope={"project": {"id": "proj-2"}},
        )
        mock_conn.identity.users.return_value = [alice_user]
        mock_conn.identity.projects.return_value = [alice_project]
        mock_conn.identity.role_assignments_filter.side_effect = [[target_role], []]
        mock_conn.identity.role_assignments.return_value = [other_assignment]

        service.delete_user_and_project("alice")

        mock_conn.identity.unassign_project_role_from_user.assert_called_once_with(
            alice_project,
            alice_user,
            "member-role",
        )
        mock_conn.identity.delete_user.assert_not_called()
        mock_conn.identity.delete_project.assert_called_once_with(
            alice_project,
            ignore_missing=False,
        )

    def test_user_absent_skips_deletion(
        self, service, mock_conn, alice_project, caplog,
    ):
        mock_conn.identity.projects.return_value = [alice_project]

        with caplog.at_level(logging.INFO):
            service.delete_user_and_project("alice")

        mock_conn.identity.delete_user.assert_not_called()
        assert "OpenStack user already absent for username=alice" in caplog.text
        mock_conn.identity.delete_project.assert_called_once_with(
            alice_project,
            ignore_missing=False,
        )

    def test_user_roles_removed_from_target_project(
        self, service, mock_conn, alice_user, alice_project,
    ):
        role_one = SimpleNamespace(id="member-role")
        role_two = SimpleNamespace(id="lb-role")
        mock_conn.identity.users.return_value = [alice_user]
        mock_conn.identity.projects.return_value = [alice_project]
        mock_conn.identity.role_assignments_filter.side_effect = [[role_one, role_two], []]
        mock_conn.identity.role_assignments.return_value = []

        service.delete_user_and_project("alice")

        mock_conn.identity.unassign_project_role_from_user.assert_has_calls([
            call(alice_project, alice_user, "member-role"),
            call(alice_project, alice_user, "lb-role"),
        ])
        assert mock_conn.identity.unassign_project_role_from_user.call_count == 2
        mock_conn.identity.delete_user.assert_called_once_with(
            alice_user,
            ignore_missing=False,
        )

    def test_role_removal_continues_on_not_found(
        self, service, mock_conn, alice_user, alice_project,
    ):
        stale_role = SimpleNamespace(id="stale-role")
        mock_conn.identity.users.return_value = [alice_user]
        mock_conn.identity.projects.return_value = [alice_project]
        mock_conn.identity.role_assignments_filter.side_effect = [[stale_role], []]
        mock_conn.identity.role_assignments.return_value = []
        mock_conn.identity.unassign_project_role_from_user.side_effect = (
            openstack.exceptions.NotFoundException()
        )

        service.delete_user_and_project("alice")

        mock_conn.identity.unassign_project_role_from_user.assert_called_once()
        mock_conn.identity.delete_user.assert_called_once_with(
            alice_user,
            ignore_missing=False,
        )

    def test_raises_when_keystone_did_not_remove_the_role(
        self, service, mock_conn, alice_user, alice_project,
    ) -> None:
        # The SDK returns None and does not raise when Keystone rejects the DELETE.
        mock_conn.identity.users.return_value = [alice_user]
        mock_conn.identity.projects.return_value = [alice_project]
        mock_conn.identity.role_assignments_filter.return_value = [
            SimpleNamespace(id="member-role"),
        ]
        mock_conn.identity.role_assignments.return_value = []

        with pytest.raises(IncompleteDeletionError, match="member-role"):
            service.delete_user_and_project("alice")

        mock_conn.identity.delete_user.assert_not_called()
        mock_conn.identity.delete_project.assert_not_called()

    def test_domain_scoped_roles_ignored_for_retention_check(
        self, service, mock_conn, alice_user, alice_project,
    ):
        target_role = SimpleNamespace(id="member-role")
        domain_assignment = SimpleNamespace(
            role={"id": "domain-role"},
            scope={"domain": {"id": "domain-1"}},
        )
        mock_conn.identity.users.return_value = [alice_user]
        mock_conn.identity.projects.return_value = [alice_project]
        mock_conn.identity.role_assignments_filter.side_effect = [[target_role], []]
        mock_conn.identity.role_assignments.return_value = [domain_assignment]

        service.delete_user_and_project("alice")

        mock_conn.identity.delete_user.assert_called_once_with(
            alice_user,
            ignore_missing=False,
        )

    @pytest.mark.parametrize("other_roles", [[], [SimpleNamespace(
        role={"id": "member-role"}, scope={"project": {"id": "proj-2"}},
    )]])
    def test_user_without_same_name_project_is_left_untouched(
        self, service, mock_conn, alice_user, other_roles,
    ):
        # No owned project: the tool cannot prove the user is its own (a service
        # user, or one a prior delete retained), so deleting is a no-op that
        # leaves the user alone -- and a retry after a failed sheet write completes.
        mock_conn.identity.users.return_value = [alice_user]
        mock_conn.identity.role_assignments.return_value = other_roles

        service.delete_user_and_project("alice")

        mock_conn.identity.unassign_project_role_from_user.assert_not_called()
        mock_conn.identity.delete_user.assert_not_called()
        mock_conn.identity.delete_project.assert_not_called()


class TestPreviewDeleteUserHasOtherRoles:
    def test_true_when_other_project_assignment(self, service, mock_conn):
        user = SimpleNamespace(id="user-1", name="alice")
        project = _managed_project()
        other_assignment = SimpleNamespace(
            scope={"project": {"id": "proj-2"}},
        )
        mock_conn.identity.users.return_value = [user]
        mock_conn.identity.projects.return_value = [project]
        mock_conn.identity.role_assignments.return_value = [other_assignment]

        result = service.preview_delete("alice")

        assert result.user_has_other_roles is True

    def test_false_when_only_target_project(self, service, mock_conn):
        user = SimpleNamespace(id="user-1", name="alice")
        project = _managed_project()
        target_assignment = SimpleNamespace(
            scope={"project": {"id": "proj-1"}},
        )
        mock_conn.identity.users.return_value = [user]
        mock_conn.identity.projects.return_value = [project]
        mock_conn.identity.role_assignments.return_value = [target_assignment]

        result = service.preview_delete("alice")

        assert result.user_has_other_roles is False

    def test_false_when_user_not_found(self, service, mock_conn):
        project = _managed_project()
        mock_conn.identity.projects.return_value = [project]

        result = service.preview_delete("alice")

        assert result.user_has_other_roles is False


def _enable_rgw(service: OpenStackServiceImpl) -> MagicMock:
    mock_rgw = MagicMock()
    service._rgw = mock_rgw
    return mock_rgw


class TestRgwPurge:
    def test_deletes_buckets_via_rgw_admin(self, service, mock_conn):
        mock_rgw = _enable_rgw(service)
        mock_rgw.list_user_buckets.return_value = [
            RgwBucket(name="bucket-a", tenant="proj-1", num_objects=3, size_bytes=2048),
            RgwBucket(name="bucket-b", tenant="proj-1", num_objects=0, size_bytes=0),
        ]

        service._purge_object_storage("proj-1", "alice")

        mock_rgw.list_user_buckets.assert_called_once_with("proj-1")
        assert mock_rgw.mock_calls[-3:] == [
            call.delete_bucket("bucket-a", tenant="proj-1"),
            call.delete_bucket("bucket-b", tenant="proj-1"),
            call.delete_implicit_tenant_user("proj-1"),
        ]

    def test_skips_when_rgw_not_configured(self, service, mock_conn):
        # _rgw is None by default (no RGW URL in config)
        assert service._rgw is None
        mock_conn.identity.projects.return_value = [_managed_project()]

        with patch("requests.Session.request") as rgw_request:
            service.preview_delete("alice")
            service.delete_user_and_project("alice")

        rgw_request.assert_not_called()

    def test_skips_user_deletion_on_bucket_delete_failure(self, service, mock_conn):
        mock_rgw = _enable_rgw(service)
        mock_rgw.list_user_buckets.return_value = [
            RgwBucket(name="bad", tenant="proj-1", num_objects=1, size_bytes=100),
            RgwBucket(name="good", tenant="proj-1", num_objects=0, size_bytes=0),
        ]
        mock_rgw.delete_bucket.side_effect = [RuntimeError("delete failed"), None]

        service._purge_object_storage("proj-1", "alice")

        assert mock_rgw.delete_bucket.call_count == 2
        mock_rgw.delete_implicit_tenant_user.assert_not_called()

    def test_no_buckets_still_deletes_rgw_user(self, service, mock_conn):
        mock_rgw = _enable_rgw(service)
        mock_rgw.list_user_buckets.return_value = []

        service._purge_object_storage("proj-1", "alice")

        mock_rgw.delete_bucket.assert_not_called()
        mock_rgw.delete_implicit_tenant_user.assert_called_once_with("proj-1")

    def test_continues_on_rgw_user_delete_failure(self, service, mock_conn):
        mock_rgw = _enable_rgw(service)
        mock_rgw.list_user_buckets.return_value = []
        mock_rgw.delete_implicit_tenant_user.side_effect = RuntimeError("delete failed")

        service._purge_object_storage("proj-1", "alice")

        mock_rgw.delete_implicit_tenant_user.assert_called_once_with("proj-1")

    def test_skips_all_on_bucket_list_failure(self, service, mock_conn):
        mock_rgw = _enable_rgw(service)
        mock_rgw.list_user_buckets.side_effect = RuntimeError("RGW unavailable")

        service._purge_object_storage("proj-1", "alice")

        mock_rgw.delete_bucket.assert_not_called()
        mock_rgw.delete_implicit_tenant_user.assert_not_called()


class TestRgwPreview:
    def test_buckets_included_in_preview(self, service, mock_conn):
        mock_rgw = _enable_rgw(service)
        mock_rgw.list_user_buckets.return_value = [
            RgwBucket(name="data", tenant="proj-1", num_objects=5, size_bytes=2048),
        ]
        user = SimpleNamespace(id="user-1", name="alice")
        project = _managed_project()
        mock_conn.identity.users.return_value = [user]
        mock_conn.identity.projects.return_value = [project]
        mock_conn.identity.role_assignments.return_value = []

        result = service.preview_delete("alice")

        assert len(result.object_containers) == 1
        assert result.object_containers[0].name == "data"
        assert "5 objects" in result.object_containers[0].extra

    def test_preview_empty_when_rgw_not_configured(self, service, mock_conn):
        user = SimpleNamespace(id="user-1", name="alice")
        project = _managed_project()
        mock_conn.identity.users.return_value = [user]
        mock_conn.identity.projects.return_value = [project]
        mock_conn.identity.role_assignments.return_value = []

        result = service.preview_delete("alice")

        assert result.object_containers == ()


class TestConnectTimeout:
    def test_fills_default_timeout_when_clouds_yaml_sets_none(self, make_service, mock_conn):
        mock_conn.session.timeout = None
        make_service()

        assert mock_conn.session.timeout == OPENSTACK_API_TIMEOUT_SECONDS

    def test_keeps_api_timeout_from_clouds_yaml(self, make_service, mock_conn):
        mock_conn.session.timeout = 30.0
        make_service()

        assert mock_conn.session.timeout == 30.0
