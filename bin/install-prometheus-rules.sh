#!/bin/bash

set -euo pipefail

GENESTACK_OBSERVABILITY_DIR="${GENESTACK_OBSERVABILITY_DIR:-/opt/genestack-observability}"
NAMESPACE="${NAMESPACE:-monitoring}"
GENESTACK_BASE_DIR="${GENESTACK_BASE_DIR:-${GENESTACK_DIR:-/opt/genestack}}"
GENESTACK_OVERRIDES_DIR="${GENESTACK_OVERRIDES_DIR:-${GENESTACK_CONFIG_DIR:-/etc/genestack}}"

RULES_CHART="${GENESTACK_OBSERVABILITY_DIR}/alerts"

# Use the same base and site override precedence as install-ovn-backup.sh.
ovn_backup_metrics_expected=false
for values_file in "$GENESTACK_BASE_DIR"/base-helm-configs/ovn-backup/*.yaml \
                   "$GENESTACK_OVERRIDES_DIR"/helm-configs/ovn-backup/*.yaml
do
  [[ -f "$values_file" ]] || continue
  enabled=$(yq eval '.prometheus.enabled | select(. != null)' "$values_file")
  if [[ -n "$enabled" ]]; then
    ovn_backup_metrics_expected="$enabled"
  fi
done

helm upgrade --install prometheus-rules \
  "${RULES_CHART}" \
  --namespace "${NAMESPACE}" \
  --create-namespace \
  --set "ovnBackupMetricsExpected=${ovn_backup_metrics_expected}" \
  --wait
