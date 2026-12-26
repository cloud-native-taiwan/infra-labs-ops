# control-plane-alert-collector

Deploys a per-host systemd timer that runs `control_plane_alert_collector.py`
periodically, writing the control-plane conditions that metrics express
poorly as Prometheus textfile gauges for node_exporter's `--collector.textfile`:

- **RabbitMQ partition / membership.** Each node's `cluster_status` lists only
  the peers it can reach, so one node's view can look healthy while the cluster
  is split. Every controller runs the collector and emits its OWN view of
  `running_nodes` / `partitions`; PromQL aggregates across nodes. On
  RabbitMQ 4.3 (kolla 2026.2) `partitions` is always empty and
  `cluster_partition_handling` has no effect, so `RabbitMQMembershipShrunk`
  (running nodes below expected) is the alert that catches a split
  ([ADR-0006](../../../docs/adr/0006-rabbitmq-messaging-topology.md)).
- **OVN missing/stale chassis + ovn-controller liveness.** Compares the SB-DB
  chassis set against the expected set (missing/stale) and probes each chassis
  host's LOCAL ovn-controller SB connection status via `ovn-appctl` (a stale
  Chassis row outlives a dead ovn-controller, so the probe must run locally --
  hence this role targets the `compute` group, not only controllers).
- **Keystone failed-auth volume** (controllers only). Counts 401 responses to
  `POST /v3/auth/tokens` in a bounded tail of the local
  `/var/log/kolla/keystone/keystone-uwsgi.log` within a trailing window
  (default 10 min). The per-account lockout policy emits no operator signal;
  this gauge makes a credential spray across accounts visible. The logged
  client IP is haproxy's internal address, so this is a volume-spike detector,
  not per-source attribution.

The logic deliberately mirrors `roles/health-gate/tasks/{rabbitmq,ovn}.yml`;
when either side changes, sync via the mapping table in
`docs/runbooks/control-plane-alerts.md` (R10).

**Fail-safe:** any CLI error or unexpected output emits only `*_check_failed 1`
and never a healthy value; the whole file is written atomically (temp+rename).
If the collector dies the file stops refreshing, caught by the
`ControlPlaneCollectorStale` alert.

Deploy: `ansible-playbook playbooks/setup-control-plane-alert-collector.yml`
(first enable the textfile collector in `kolla/globals.yml` and reconfigure
Kolla). Offline self-test: `python3 files/control_plane_alert_collector.py --check`.
