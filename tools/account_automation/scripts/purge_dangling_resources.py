#!/usr/bin/env python3
"""Purge OpenStack resources orphaned from deleted Keystone projects.

Enumerates servers, load balancers, floating IPs, routers, ports, snapshots,
volumes, networks, security groups and images (plus RGW buckets and users, see
below) across all tenants and deletes any whose project_id no longer exists in
Keystone.  Other resource types, ``default`` security groups and system-owned
ports are not reported.  Meant as a one-shot admin remediation tool -- use
``account-automation delete`` for normal lifecycle.

Requires the ``account-automation`` package to be installed (``uv sync`` or
``pip install -e .`` from the ``tools/account_automation`` directory), plus
the shared library: ``pip install --no-deps -e ../infra_labs_common``
(deliberately undeclared as a dependency -- it must never resolve from PyPI).

Requires cloud-admin credentials with all_projects access (system-scoped or
a cloud-admin user).  Configure via ``clouds.yaml`` and pass ``--cloud``.

Ceph RadosGW buckets are purged when ``--rgw-admin-url`` and
``--rgw-admin-access-key`` are supplied together with the admin secret.  The
secret is never accepted on the command line (``ps`` and shell history leak it):
supply it via the ``RGW_ADMIN_SECRET`` environment variable, or point
``--secret-file`` at a file containing it.  ``--rgw-admin-url`` must be HTTPS
(loopback exempt); the client fails closed rather than signing admin
credentials over cleartext.  The RGW admin API discovers all orphaned
implicit-tenant accounts automatically without needing a ``--project-id`` hint.

Safety: orphan status is re-verified against live Keystone immediately before
the delete loop.  Any project that reappeared since the scan is skipped, and
the run aborts if the re-check returns zero active projects (an empty set
would otherwise mark every project an orphan).  A project listing can also be
incomplete (a Keystone list limit), so each project is looked up by ID right
before its purge, in a dry run too.  Unless Keystone answers that it does not
exist, the project is skipped and reported as an error.

Exit status: 0 only when every resource type could be listed, every project
was confirmed gone and every requested deletion succeeded.  If something could not be listed, the script
reports the scan as incomplete, still purges what it did find, and exits 1.

Usage:
    python purge_dangling_resources.py --dry-run
    python purge_dangling_resources.py --cloud mycloud --dry-run
    python purge_dangling_resources.py --project-id <orphaned-project-id> --dry-run
    RGW_ADMIN_SECRET=SECRET python purge_dangling_resources.py --force \\
        --rgw-admin-url https://rgw.example.com \\
        --rgw-admin-access-key ACCESS
    python purge_dangling_resources.py --force \\
        --rgw-admin-url https://rgw.example.com \\
        --rgw-admin-access-key ACCESS \\
        --secret-file /run/secrets/rgw_admin_secret
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import openstack
from openstack.connection import Connection

from infra_labs_common.openstack import ROUTER_INTERFACE_OWNER, SYSTEM_PORT_OWNERS

from account_automation.services.rgw_admin import RgwAdminClient, RgwBucket


LOGGER = logging.getLogger(__name__)

# Purge must follow dependency order; collection order is irrelevant.
_PURGE_ORDER = (
    "servers",
    "load_balancers",
    "floating_ips",
    "routers",       # handled separately (gateway clear + interface removal)
    "ports",
    "snapshots",
    "volumes",
    "networks",
    "security_groups",
    "images",
)


def _get_valid_project_ids(conn: Connection) -> frozenset[str]:
    return frozenset(p.id for p in conn.identity.projects())


def _collect_dangling(
    conn: Connection,
    valid_projects: frozenset[str],
    rgw: RgwAdminClient | None = None,
) -> tuple[dict[str, dict[str, list[Any]]], list[str]]:
    """Return ({orphaned_project_id: {resource_type: [items]}}, [what could not be listed])."""
    result: dict[str, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))

    def _add(pid: str | None, rtype: str, item: Any) -> None:
        if pid and pid not in valid_projects:
            result[pid][rtype].append(item)

    failed = _scan(conn, _add)

    if rgw is not None:
        failed += _scan_rgw(rgw, valid_projects, result)

    return {pid: dict(rtypes) for pid, rtypes in result.items()}, failed


def _scan(
    conn: Connection,
    add: Any,
) -> list[str]:
    """Pass every listed resource to *add*; return the types that could not be listed."""
    failed: list[str] = []
    _try_collect(
        failed,
        "servers",
        lambda: conn.compute.servers(all_projects=True),
        lambda s: s.project_id,
        add,
    )
    _try_collect(
        failed,
        "load_balancers",
        lambda: conn.load_balancer.load_balancers(),
        lambda lb: lb.project_id,
        add,
    )
    _try_collect(
        failed,
        "floating_ips",
        lambda: conn.network.ips(),
        lambda fip: fip.project_id,
        add,
    )
    _try_collect(
        failed,
        "routers",
        lambda: conn.network.routers(),
        lambda r: r.project_id,
        add,
    )
    _try_collect(
        failed,
        "ports",
        lambda: (p for p in conn.network.ports() if (p.device_owner or "") not in SYSTEM_PORT_OWNERS),
        lambda p: p.project_id,
        add,
    )
    _try_collect(
        failed,
        "snapshots",
        lambda: conn.block_storage.snapshots(all_projects=True),
        lambda s: s.project_id,
        add,
    )
    _try_collect(
        failed,
        "volumes",
        lambda: conn.block_storage.volumes(all_projects=True),
        lambda v: v.project_id,
        add,
    )
    _try_collect(
        failed,
        "networks",
        lambda: conn.network.networks(),
        lambda n: n.project_id,
        add,
    )
    _try_collect(
        failed,
        "security_groups",
        lambda: (sg for sg in conn.network.security_groups() if sg.name != "default"),
        lambda sg: sg.project_id,
        add,
    )
    # Images use `owner` (not project_id) as the tenant identifier.
    _try_collect(
        failed,
        "images",
        lambda: conn.image.images(),
        lambda img: img.owner,
        add,
    )
    return failed


def _try_collect(
    failed: list[str],
    label: str,
    list_fn: Any,
    pid_fn: Any,
    add: Any,
) -> None:
    try:
        for item in list_fn():
            add(pid_fn(item), label, item)
    except Exception:
        LOGGER.warning("Failed to list %s -- skipping", label, exc_info=True)
        failed.append(label)


def _scan_rgw(
    rgw: RgwAdminClient,
    valid_projects: frozenset[str],
    result: dict[str, dict[str, list[Any]]],
) -> list[str]:
    """Discover RGW buckets owned by orphaned implicit-tenant users.

    Returns what could not be listed.
    """
    try:
        uids = rgw.list_implicit_tenant_uids()
    except Exception:
        LOGGER.warning("Failed to list RGW users -- skipping", exc_info=True)
        return ["RGW users"]
    failed: list[str] = []
    for uid in uids:
        project_id = uid.split("$")[0]
        if project_id in valid_projects:
            continue
        try:
            buckets = rgw.list_user_buckets(project_id)
        except Exception:
            LOGGER.warning("Failed to list buckets for orphaned RGW user %s, skipping", uid, exc_info=True)
            failed.append(f"RGW buckets of {uid}")
            continue
        result[project_id]["rgw_users"].append(uid)
        for bucket in buckets:
            result[project_id]["object_containers"].append(bucket)
    return failed


def _safe_delete(label: str, item: Any, delete_fn: Any, dry_run: bool) -> bool:
    """Delete one item. Returns False if that failed."""
    item_name = getattr(item, "name", None) or item.id
    if dry_run:
        LOGGER.info("Would delete %s %s", label, item_name)
        return True
    LOGGER.info("Deleting %s %s", label, item_name)
    try:
        delete_fn()
    except Exception:
        LOGGER.warning("Failed to delete %s %s", label, item_name, exc_info=True)
        return False
    return True


def _purge_routers(conn: Connection, routers: list[Any], dry_run: bool) -> bool:
    """Delete all routers. Returns True if all succeeded."""
    all_ok = True
    for router in routers:
        router_name = router.name or router.id
        if dry_run:
            LOGGER.info("Would delete router %s", router_name)
            continue

        # Clear static routes before clearing gateway; the gateway removal
        # is rejected (400) if any route's nexthop is on the gateway network.
        if getattr(router, "routes", None):
            try:
                LOGGER.info("Clearing static routes on router %s", router_name)
                conn.network.update_router(router, routes=[])
            except Exception:
                LOGGER.warning("Failed to clear routes on router %s", router_name, exc_info=True)

        # Clear external gateway first to avoid 409 on delete.
        try:
            LOGGER.info("Clearing external gateway on router %s", router_name)
            conn.network.update_router(router, external_gateway_info=None)
        except Exception:
            LOGGER.warning("Failed to clear gateway on router %s", router_name, exc_info=True)

        try:
            ifaces = list(conn.network.ports(
                device_id=router.id,
                device_owner=ROUTER_INTERFACE_OWNER,
            ))
        except Exception:
            LOGGER.warning("Failed to list interfaces for router %s", router_name, exc_info=True)
            ifaces = []

        for port in ifaces:
            try:
                LOGGER.info("Removing interface %s from router %s", port.id, router_name)
                conn.network.remove_interface_from_router(router, port_id=port.id)
            except Exception:
                LOGGER.warning(
                    "Failed to remove interface %s from router %s", port.id, router_name,
                    exc_info=True,
                )

        try:
            LOGGER.info("Deleting router %s", router_name)
            conn.network.delete_router(router.id)
        except Exception:
            all_ok = False
            LOGGER.warning("Failed to delete router %s", router_name, exc_info=True)
    return all_ok


def _purge_rgw_buckets(
    rgw: RgwAdminClient,
    project_id: str,
    buckets: list[RgwBucket],
    dry_run: bool,
) -> bool:
    """Delete all RGW buckets. Returns True if all succeeded."""
    all_ok = True
    for bucket in buckets:
        if dry_run:
            LOGGER.info("Would delete RGW bucket %s (project %s)", bucket.name, project_id)
            continue
        try:
            LOGGER.info("Deleting RGW bucket %s (project %s)", bucket.name, project_id)
            rgw.delete_bucket(bucket.name, tenant=bucket.tenant)
        except Exception:
            all_ok = False
            LOGGER.warning("Failed to delete RGW bucket %s", bucket.name, exc_info=True)
    return all_ok


def _purge_rgw_users(
    rgw: RgwAdminClient,
    project_id: str,
    uids: list[str],
    dry_run: bool,
) -> bool:
    """Delete all RGW users. Returns True if all succeeded."""
    all_ok = True
    for uid in uids:
        if dry_run:
            LOGGER.info("Would delete RGW user %s (project %s)", uid, project_id)
            continue
        try:
            LOGGER.info("Deleting RGW user %s (project %s)", uid, project_id)
            rgw.delete_user(uid)
        except Exception:
            all_ok = False
            LOGGER.warning("Failed to delete RGW user %s", uid, exc_info=True)
    return all_ok


def _purge_project(
    conn: Connection,
    project_id: str,
    resources: dict[str, list[Any]],
    dry_run: bool,
    rgw: RgwAdminClient | None = None,
) -> bool:
    """Delete the project's resources in order. Returns True if all succeeded."""
    LOGGER.info("Purging orphaned project %s", project_id)
    all_ok = True

    def _del_server(i: Any) -> None:
        conn.compute.delete_server(i.id, force=True)
        conn.compute.wait_for_delete(i)

    def _del_lb(i: Any) -> None:
        conn.load_balancer.delete_load_balancer(i.id, cascade=True)
        conn.load_balancer.wait_for_delete(i)

    def _del_snapshot(i: Any) -> None:
        conn.block_storage.delete_snapshot(i.id, force=True)
        conn.block_storage.wait_for_delete(i)

    def _del_volume(i: Any) -> None:
        conn.block_storage.delete_volume(i.id, force=True)
        conn.block_storage.wait_for_delete(i)

    dispatch: dict[str, Any] = {
        "servers": _del_server,
        "load_balancers": _del_lb,
        "floating_ips": lambda i: conn.network.delete_ip(i.id),
        "ports": lambda i: conn.network.delete_port(i.id),
        "snapshots": _del_snapshot,
        "volumes": _del_volume,
        "networks": lambda i: conn.network.delete_network(i.id),
        "security_groups": lambda i: conn.network.delete_security_group(i.id),
        "images": lambda i: conn.image.delete_image(i.id),
    }

    for rtype in _PURGE_ORDER:
        items = resources.get(rtype, [])
        if not items:
            continue

        if rtype == "routers":
            all_ok = _purge_routers(conn, items, dry_run) and all_ok
            continue

        delete_fn = dispatch[rtype]
        for item in items:
            all_ok = _safe_delete(rtype[:-1], item, lambda i=item: delete_fn(i), dry_run) and all_ok

    if rgw is not None:
        rgw_buckets = resources.get("object_containers", [])
        buckets_ok = _purge_rgw_buckets(rgw, project_id, rgw_buckets, dry_run)
        all_ok = all_ok and buckets_ok
        rgw_users = resources.get("rgw_users", [])
        if rgw_users and buckets_ok:
            all_ok = _purge_rgw_users(rgw, project_id, rgw_users, dry_run) and all_ok
        elif rgw_users:
            LOGGER.warning(
                "Skipping RGW user deletion for project %s: not all buckets were deleted",
                project_id,
            )
    return all_ok


def _confirm_gone(conn: Connection, project_id: str) -> bool:
    """True only if Keystone answers that *project_id* does not exist; else log an error."""
    try:
        conn.identity.get_project(project_id)
    except openstack.exceptions.NotFoundException:
        return True
    except Exception:
        LOGGER.exception("Skipping project %s: could not confirm that it is gone", project_id)
        return False
    LOGGER.error(
        "Skipping project %s: it exists in Keystone, so the project listing was incomplete",
        project_id,
    )
    return False


def _purge_confirmed(
    conn: Connection,
    dangling: dict[str, dict[str, list[Any]]],
    dry_run: bool,
    rgw: RgwAdminClient | None,
) -> list[str]:
    """Purge each project confirmed gone. Returns the projects skipped or not fully purged."""
    return [
        pid
        for pid in sorted(dangling)
        if not (
            _confirm_gone(conn, pid)
            and _purge_project(conn, pid, dangling[pid], dry_run=dry_run, rgw=rgw)
        )
    ]


def _resolve_rgw_secret(
    args: argparse.Namespace, parser: argparse.ArgumentParser,
) -> str:
    """Read the RGW admin secret from --secret-file or RGW_ADMIN_SECRET."""
    if args.secret_file:
        try:
            return Path(args.secret_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            parser.error(f"Failed to read --secret-file {args.secret_file}: {exc}")
    return os.environ.get("RGW_ADMIN_SECRET", "").strip()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--cloud", default="openstack",
        help="OpenStack cloud name from clouds.yaml (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="List dangling resources without deleting anything",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Skip confirmation prompt (required in non-TTY environments)",
    )
    parser.add_argument(
        "--project-id", metavar="ID",
        help="Only purge resources belonging to this specific orphaned project ID",
    )
    parser.add_argument(
        "--rgw-admin-url", metavar="URL", default="",
        help="Ceph RadosGW admin API base URL (enables RGW bucket purge)",
    )
    parser.add_argument(
        "--rgw-admin-access-key", metavar="KEY", default="",
        help="S3 access key for the RGW admin API",
    )
    parser.add_argument(
        "--secret-file", metavar="PATH", default="",
        help=(
            "File containing the RGW admin S3 secret key. Alternative to the "
            "RGW_ADMIN_SECRET environment variable. The secret is never taken "
            "on the command line (it would leak via ps)."
        ),
    )
    parser.add_argument(
        "--rgw-admin-region", metavar="REGION", default="",
        help="AWS region name used in Sig V4 credential scope (default: empty)",
    )
    args = parser.parse_args()

    rgw_admin_secret = ""
    if args.rgw_admin_url:
        if not args.rgw_admin_access_key:
            parser.error("--rgw-admin-access-key is required with --rgw-admin-url")
        rgw_admin_secret = _resolve_rgw_secret(args, parser)
        if not rgw_admin_secret:
            parser.error(
                "RGW admin secret required with --rgw-admin-url: set the "
                "RGW_ADMIN_SECRET environment variable or pass --secret-file PATH"
            )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    conn = openstack.connect(cloud=args.cloud)

    rgw: RgwAdminClient | None = None
    if args.rgw_admin_url:
        rgw = RgwAdminClient(
            args.rgw_admin_url,
            args.rgw_admin_access_key,
            rgw_admin_secret,
            args.rgw_admin_region,
        )
        LOGGER.info("RGW admin API enabled at %s", args.rgw_admin_url)

    LOGGER.info("Fetching active project IDs from Keystone...")
    valid_projects = _get_valid_project_ids(conn)
    LOGGER.info("Found %d active projects", len(valid_projects))

    LOGGER.info("Scanning for dangling resources (this may take a while)...")
    dangling, unlisted = _collect_dangling(conn, valid_projects, rgw=rgw)
    exit_code = 0
    found = "No dangling resources found"
    if unlisted:
        LOGGER.error("Scan incomplete: could not list %s", ", ".join(unlisted))
        exit_code = 1
        found = "Nothing found in the parts that could be listed"

    if args.project_id:
        if args.project_id not in dangling:
            LOGGER.info("%s for project %s", found, args.project_id)
            sys.exit(exit_code)
        dangling = {args.project_id: dangling[args.project_id]}

    if not dangling:
        LOGGER.info(found)
        sys.exit(exit_code)

    total = sum(
        len(items)
        for resources in dangling.values()
        for items in resources.values()
    )
    LOGGER.info("Found %d dangling resources across %d orphaned projects:", total, len(dangling))
    for pid in sorted(dangling):
        counts = {k: len(v) for k, v in dangling[pid].items() if v}
        LOGGER.info("  %s  %s", pid, counts)

    if args.dry_run:
        LOGGER.info("Dry run -- listing what would be deleted:")
        skipped = _purge_confirmed(conn, dangling, dry_run=True, rgw=rgw)
        if skipped:
            LOGGER.error("Not confirmed gone, would be skipped: %s", ", ".join(skipped))
            exit_code = 1
        sys.exit(exit_code)

    if not args.force:
        if not sys.stdin.isatty():
            LOGGER.error("Non-interactive environment detected. Pass --force to delete without a prompt.")
            sys.exit(1)
        answer = input(
            f"\nPermanently delete {total} resources from {len(dangling)} orphaned projects? [y/N] ",
        )
        if answer.strip().lower() != "y":
            LOGGER.info("Aborted")
            sys.exit(exit_code)

    # Re-verify orphan status immediately before deleting: a project could have
    # been recreated between the scan and now, which would make its resources
    # live again. Skip any project that reappeared in Keystone.
    live_projects = _get_valid_project_ids(conn)
    if not live_projects:
        LOGGER.error(
            "Re-verification returned zero active projects; aborting purge "
            "(an empty set would mark every project an orphan)"
        )
        sys.exit(1)
    resurfaced = sorted(pid for pid in dangling if pid in live_projects)
    if resurfaced:
        LOGGER.warning(
            "Skipping %d project(s) that reappeared in Keystone since the scan: %s",
            len(resurfaced), resurfaced,
        )
        dangling = {pid: r for pid, r in dangling.items() if pid not in live_projects}
    if not dangling:
        LOGGER.info("Nothing left to purge after re-verification")
        sys.exit(exit_code)

    failed_projects = _purge_confirmed(conn, dangling, dry_run=False, rgw=rgw)
    if failed_projects:
        LOGGER.error(
            "Purge incomplete: project(s) skipped or with failed deletions: %s; "
            "fix the cause and run again",
            ", ".join(failed_projects),
        )
        sys.exit(1)

    LOGGER.info("Done")
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
