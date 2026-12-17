# iSCSI Session and `tgtd` Health Monitoring

This document is the source of truth for the reusable iSCSI initiator session
and bare-metal `tgtd` target health monitoring and alerting design. The host
textfile exporters and cron jobs live in the `genestack` repository
(`ansible/playbooks/custom_exporters.yml`), while the reusable Prometheus
alerting rules and `promtool` fixtures live here in `genestack-observability`
and are deployed by the Genestack Prometheus rules chart.

## Architecture and ownership

Two focused Python textfile exporters run every 5 minutes via cron on their
respective host groups and write atomically via `prometheus_client`
(`--output`) into `/opt/node_exporter/textfile_collector/`:

```text
Compute nodes (openstack_compute_nodes):
  iscsi_session_exporter.py --output /opt/node_exporter/textfile_collector/iscsi_sessions.prom
    --> prometheus-node-exporter (:9100/metrics)
    --> OTel DaemonSet Collector (job="node-exporter", k8s_node_name)
    --> Prometheus (node-iscsi-sessions rules) --> Alertmanager / Poundcake

Block storage nodes (cinder_storage_nodes):
  tgtd_health_exporter.py --output /opt/node_exporter/textfile_collector/tgtd_health.prom
    --> prometheus-node-exporter (:9100/metrics)
    --> OTel DaemonSet Collector (job="node-exporter", k8s_node_name)
    --> Prometheus (node-tgtd-health rules) --> Alertmanager / Poundcake
```

Key design invariants:

- **Role isolation and non-applicable nodes:** Each exporter first inspects
  `systemctl show <unit> -p LoadState --value`. If the unit is `not-found`
  (for example, a non-LVM storage worker without `tgt.service` or a non-iSCSI
  compute node without `iscsid.service`), the exporter exits cleanly emitting
  only `node_*_exporter_scrape_success 1` so no false-positive service-down
  alerts fire.
- **No false alerts on transient command timeouts:** External commands run
  with strict timeouts (`5s` for `systemctl`/`iscsiadm`/`tgtadm`, `15s` for
  `journalctl`). Because `write_to_textfile` rewrites the `.prom` file on every
  5-minute cron run, omitting gauges from a timed-out subcommand causes
  Prometheus to mark those series stale (`StaleNaN`) on the next scrape rather
  than injecting a synthetic `0`. Omitting `service_active` and
  `node_tgtd_restarts_total` on `systemctl` timeouts prevents false
  `service-down` (`== 0`) pages and synthetic `N -> 0 -> N` counter-reset
  (`increase()`) pages; omitting session, target, journal, and orphan gauges on
  `iscsiadm`, `tgtadm`, or `journalctl` timeouts prevents synthetic `0`
  dashboard dips and partial `stale_tgt_conf_missing_lv`-only orphan counts when
  `tgt.service` is active, while `node_*_exporter_scrape_success == 0` surfaces
  persistent timeout or deadlock conditions.
- **No blind spots on crashed `iscsid.service` or `tgt.service`:**
  `iscsi_session_exporter.py` inspects kernel sessions via
  `iscsiadm -m session -P 1` even when `iscsid.service` is `inactive` or
  `failed`, and falls back to `Persistent Portal:` when `Current Portal:` is
  empty or `:0,-1` during reconnects. When `tgt.service` is `inactive` or
  `failed`, `tgtd_health_exporter.py` skips only `tgtadm` while still
  reporting `node_tgtd_service_active 0`, `node_tgtd_restarts_total`,
  `node_tgtd_teardown_errors_15m`, and stale `/var/lib/cinder/volumes/*`
  persistence files.
- **Per-target orphan deduplication:** `tgtd_health_exporter.py` deduplicates
  `node_tgtd_orphan_target_info` and `node_tgtd_orphan_targets` per
  `target_iqn` with deterministic reason precedence (`missing_backing_store` >
  `no_backing_store_lun` > `stale_tgt_conf_missing_lv`), so an orphaned volume
  with both a live `tgtd` target entry and a stale `/var/lib/cinder/volumes/*`
  file is counted once rather than twice.
- **Atomic writes:** Both cron entries use `--output` (`write_to_textfile`),
  preventing zero-byte `.prom` truncation if Python or the virtualenv fails.

## Metric and label contract

All metrics are scraped by `prometheus-node-exporter` with `job="node-exporter"`
and carry `k8s_node_name`. `_created` series are disabled.

### Compute nodes (`iscsi_session_exporter.py` -> `iscsi_sessions.prom`)

| Metric | Type | Labels | Meaning |
|--------|------|--------|---------|
| `node_iscsid_service_active` | gauge | *(none)* | `1` if `iscsid.service` is `active`, `0` if inactive/failed (omitted on `not-found` or timeout). |
| `node_iscsi_sessions` | gauge | *(none)* | Total active iSCSI sessions parsed from `iscsiadm -m session -P 1`. |
| `node_iscsi_unhealthy_sessions` | gauge | *(none)* | Count of sessions where `session_state` or `conn_state` is not `LOGGED_IN` / `LOGGED IN`. |
| `node_iscsi_session_unhealthy` | gauge | `target_iqn`, `portal_ip`, `sid`, `session_state`, `conn_state` | `1` for each unhealthy/retrying session (bare IPv4/IPv6 in `portal_ip`). |
| `node_iscsi_orphan_login_rejected_5m` | gauge | *(none)* | `iscsid.service` journal lines matching `target not found` in the last 6m. |
| `node_iscsi_conn_errors_5m` | gauge | `error_code` | `iscsid.service` kernel connection errors in the last 6m (`1020` = TCP close, `1022` = NOP timeout). |
| `node_iscsi_exporter_scrape_success` | gauge | *(none)* | `1` if the scrape completed cleanly, else `0`. |

### Block storage nodes (`tgtd_health_exporter.py` -> `tgtd_health.prom`)

| Metric | Type | Labels | Meaning |
|--------|------|--------|---------|
| `node_tgtd_service_active` | gauge | *(none)* | `1` if `tgt.service` is `active`, `0` if inactive/failed (omitted on `not-found` or timeout). |
| `node_tgtd_targets` | gauge | *(none)* | Count of exported iSCSI targets from `tgtadm --lld iscsi --op show --mode target`. |
| `node_tgtd_sessions` | gauge | *(none)* | Count of active iSCSI I_T nexus sessions across exported tgtd targets. |
| `node_tgtd_orphan_targets` | gauge | *(none)* | Count of unique orphaned `target_iqn` targets or stale Cinder configs (deduplicated per `target_iqn`). |
| `node_tgtd_orphan_target_info` | gauge | `target_iqn`, `volume_id`, `reason` | `1` per unique orphaned `target_iqn` (`missing_backing_store` > `no_backing_store_lun` > `stale_tgt_conf_missing_lv` precedence across live `tgtd` targets and stale `/var/lib/cinder/volumes/*` files). |
| `node_tgtd_teardown_errors_15m` | gauge | *(none)* | `tgt.service` journal lines in the last 15m matching pre-crash teardown bugs (`still has it nexus`, `bug still have sessions`, `Cannot find event`). |
| `node_tgtd_restarts_total` | counter | *(none)* | `systemd` `NRestarts` counter for `tgt.service` (omitted on `systemctl` error/timeout). |
| `node_tgtd_exporter_scrape_success` | gauge | *(none)* | `1` if the scrape completed cleanly, else `0`. |

## Alert policy and Poundcake correlation

Warning alerts (`severity: warning`) route to Grafana and MS Teams only and
carry no Poundcake correlation labels. Critical alerts (`severity: critical`)
follow the repository's Poundcake correlation patterns (see
[`../alerts/prometheus-alerts/node/node-dm-path-info-multipath.yaml`](../alerts/prometheus-alerts/node/node-dm-path-info-multipath.yaml)):

- **Orphaned sessions and orphaned targets** use the **Root + Per-Path Child**
  pattern (`root_cause: 'true'` at `for: 15m` with `dispatch_delay_sec: '600'`,
  `dispatch_min_wait_sec: '90'`, and dynamic `expected_child_count: '{{ $value }}'`
  in annotations—never labels—paired with `correlation_scope: per_path` children
  at `for: 16m`) so Poundcake opens a single CORE ticket per node with all
  affected sessions or targets attached.
- **Stable session and target identity across state/reason flaps:** Because
  `iscsid` continuously cycles `session_state` and `conn_state` (`FREE`,
  `IN_LOGIN`, `TRANSPORT WAIT`, `FAILED`) on orphaned targets, both
  `node-iscsi-orphan-session-root-critical` and
  `node-iscsi-orphan-session-critical` aggregate via
  `max by (k8s_node_name, target_iqn, portal_ip, sid)` so state flaps do not
  reset the `16m` child timer. Likewise, `node-tgtd-orphan-target-root-critical`
  (`max by (k8s_node_name, target_iqn)`) and `node-tgtd-orphan-target-critical`
  (`max by (k8s_node_name, target_iqn, volume_id)`) strip `reason` so
  `tgt.service` restarts or target teardowns transitioning
  `missing_backing_store` -> `no_backing_store_lun` ->
  `stale_tgt_conf_missing_lv` do not desynchronize Root (`15m`) and Child
  (`16m`) timers, while raw state and `reason` labels remain available on
  `node_iscsi_session_unhealthy` and `node_tgtd_orphan_target_info` for
  dashboards and ad-hoc queries.
- **Service-down and `tgtd` restart alerts** use **Node-Scoped Root**
  correlation (`correlation_key: 'node/{{ $labels.k8s_node_name }}'`,
  `correlation_scope: node`, `root_cause: 'true'`).

### Compute alerts (`alerts/prometheus-alerts/node/node-iscsi-sessions.yaml`)

| Alert | Severity | `for` | When it fires |
|-------|----------|-------|---------------|
| `node-iscsi-orphan-session-warning` | warning | `5m` | `node_iscsi_unhealthy_sessions > 0` or `node_iscsi_orphan_login_rejected_5m > 10`. |
| `node-iscsi-orphan-session-root-critical` | critical | `15m` | One or more distinct unhealthy `(target_iqn, portal_ip, sid)` sessions persist on a compute node (Poundcake root). |
| `node-iscsi-orphan-session-critical` | critical | `16m` | Per-session child attaching `portal`, `sid`, and `target` details to the root Order. |
| `node-iscsi-conn-errors-warning` | warning | `1m` | `iscsid` logged `1020` (TCP close) or `1022` (NOP timeout) connection errors in the last 6m. |
| `node-iscsid-service-down-critical` | critical | `5m` | `iscsid.service` is inactive/failed on a compute node with `iscsid` installed. |
| `node-iscsi-exporter-scrape-error-warning` | warning | `15m` | `iscsi_session_exporter.py` repeatedly failed or timed out (`scrape_success == 0`). |

### Block storage alerts (`alerts/prometheus-alerts/node/node-tgtd-health.yaml`)

| Alert | Severity | `for` | When it fires |
|-------|----------|-------|---------------|
| `node-tgtd-orphan-target-warning` | warning | `5m` | One or more orphaned `tgtd` targets or stale `/var/lib/cinder/volumes/*` configs exist. |
| `node-tgtd-orphan-target-root-critical` | critical | `15m` | One or more orphaned targets/configs persist on a storage node (Poundcake root). |
| `node-tgtd-orphan-target-critical` | critical | `16m` | Per-target child attaching `volume` and `target` details to the root Order. |
| `node-tgtd-teardown-errors-warning` | warning | `1m` | `tgt.service` logged pre-crash teardown/nexus errors in the last 15m. |
| `node-tgtd-restarted-critical` | critical | `0m` | `increase(node_tgtd_restarts_total[15m]) > 0` (immediate alert on `tgtd` crash/restart). |
| `node-tgtd-service-down-critical` | critical | `2m` | `tgt.service` is inactive/failed on a block storage node with `tgt` installed. |
| `node-tgtd-exporter-scrape-error-warning` | warning | `15m` | `tgtd_health_exporter.py` repeatedly failed or timed out (`scrape_success == 0`). |

## Rule ownership, deployment, and tests

The reusable rule sources are:

- [`../alerts/prometheus-alerts/node/node-iscsi-sessions.yaml`](../alerts/prometheus-alerts/node/node-iscsi-sessions.yaml)
- [`../alerts/prometheus-alerts/node/node-tgtd-health.yaml`](../alerts/prometheus-alerts/node/node-tgtd-health.yaml)

The `alerts` Helm chart discovers both files automatically and renders them as
native `PrometheusRule` resources deployed via `bin/install-prometheus-rules.sh`.

Matching `promtool` unit test fixtures live at:

- [`../tests/node-iscsi-sessions.test.yaml`](../tests/node-iscsi-sessions.test.yaml)
- [`../tests/node-tgtd-health.test.yaml`](../tests/node-tgtd-health.test.yaml)

Validate YAML formatting, Helm rendering, PromQL syntax, and all synthetic
alert test cases from this repository's root:

```shell
yamllint -c .yamllint.yml \
  alerts/prometheus-alerts/node/node-iscsi-sessions.yaml \
  alerts/prometheus-alerts/node/node-tgtd-health.yaml \
  tests/node-iscsi-sessions.test.yaml \
  tests/node-tgtd-health.test.yaml

for pair in \
  "prometheus-alerts/node/node-iscsi-sessions.yaml:tests/node-iscsi-sessions.test.yaml" \
  "prometheus-alerts/node/node-tgtd-health.yaml:tests/node-tgtd-health.test.yaml"; do
  src="${pair%%:*}"
  tst="${pair##*:}"
  tmp="$(mktemp -d)"
  helm template prometheus-rules alerts --namespace monitoring | \
    yq "select(.kind == \"PrometheusRule\" and .metadata.annotations.\"genestack.io/rule-source\" == \"${src}\") | .spec" \
    > "${tmp}/rules.yaml"
  RULES_FILE="${tmp}/rules.yaml" yq '.rule_files = [strenv(RULES_FILE)]' "${tst}" > "${tmp}/test.yaml"
  promtool check rules "${tmp}/rules.yaml"
  promtool test rules "${tmp}/test.yaml"
  rm -rf "${tmp}"
done
```

## Live validation and operator runbook

### Verifying exporter output on hosts

```shell
# Compute node
sudo /opt/prometheus_custom_exporters/venv/bin/python \
  /opt/prometheus_custom_exporters/exporters/iscsi_session_exporter.py
curl -s http://127.0.0.1:9100/metrics | grep -E '^(node_iscsi|node_textfile_scrape_error)'

# Block storage node
sudo /opt/prometheus_custom_exporters/venv/bin/python \
  /opt/prometheus_custom_exporters/exporters/tgtd_health_exporter.py
curl -s http://127.0.0.1:9100/metrics | grep -E '^(node_tgtd|node_textfile_scrape_error)'
```

### Useful PromQL queries

```promql
# Active unhealthy compute sessions with live state labels
node_iscsi_session_unhealthy{job="node-exporter"} == 1

# Orphaned tgtd targets or stale Cinder persistence files
node_tgtd_orphan_target_info{job="node-exporter"} == 1

# Recent tgtd restarts across block storage nodes
increase(node_tgtd_restarts_total{job="node-exporter"}[1h]) > 0

# Any pending or firing alerts from these rule groups
ALERTS{group_name=~"node-(iscsi-sessions|tgtd-health)",alertstate=~"pending|firing"}
```

### Triage and remediation steps

1. **`node-iscsi-orphan-session-*` (Compute node):**
   - Inspect live session state and `iscsid` errors:
     ```shell
     sudo iscsiadm -m session -P 3
     sudo journalctl -u iscsid.service --since "30 minutes ago" --no-pager
     ```
   - Verify the target IQN is no longer attached to any running libvirt/QEMU VM
     (`virsh list` / `virsh domblklist <domain>`) and not backed by an active
     Cinder volume before logging out and deleting the stale Open-iSCSI node
     record (`iscsiadm -m node -T <iqn> -p <portal>:3260 -u` followed by `-o delete`).
2. **`node-tgtd-orphan-target-*` (Block storage node):**
   - Inspect live targets, LVM volumes, and persistence files:
     ```shell
     sudo tgtadm --lld iscsi --op show --mode target
     sudo lvs
     ls -la /var/lib/cinder/volumes/
     ```
   - Confirm the volume does not exist in Cinder (`openstack volume show <id>`)
     before removing a stale `/var/lib/cinder/volumes/<file>` config or tearing
     down an orphaned `tgtd` target (`tgtadm --lld iscsi --op delete --mode target --tid <tid>`).
3. **`node-tgtd-teardown-errors-warning` or `node-tgtd-restarted-critical`:**
   - Review `journalctl -u tgt.service --since "30 minutes ago"` and
     `journalctl -t cinder-volume --since "30 minutes ago"` to identify the
     volume teardown that stalled or crashed `tgtd`, then check connected
     compute nodes for `dm-*` I/O errors (`dmesg -T | grep -iE 'iscsi|multipath|I/O error'`).
