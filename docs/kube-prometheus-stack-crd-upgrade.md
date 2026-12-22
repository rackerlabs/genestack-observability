# Upgrade kube-prometheus-stack CRDs

Run these steps on the Genestack overseer in the same Bash shell. The
Prometheus Operator CRDs are shared by all namespaces in the cluster.

## 1. Choose the next chart version

```bash
kubectl config current-context
kubectl version
helm list -A --filter '^kube-prometheus-stack$'
```

Review the [upstream upgrade notes](https://github.com/prometheus-community/helm-charts/blob/main/charts/kube-prometheus-stack/UPGRADE.md)
at the target chart tag. Check Kubernetes compatibility, values changes, and
required intermediate upgrades. Repeat this procedure for each required version.

## 2. Back up and download the CRDs

Replace `<chart-version>` with the version for this upgrade step. Keep the
backup directory private.

```bash
target_chart_version='<chart-version>'
umask 077
work_dir=$(mktemp -d) || exit 1
cp /etc/genestack/helm-chart-versions.yaml "$work_dir/" || exit 1

kubectl get crds -o json | jq -r '
  .items[] | select(.spec.group == "monitoring.coreos.com") | .metadata.name
' > "$work_dir/crd-names.txt"
test -s "$work_dir/crd-names.txt" || exit 1
while IFS= read -r crd; do
  kubectl get crd "$crd" -o yaml > "$work_dir/$crd.crd.yaml" || exit 1
  kubectl get "$crd" -A -o yaml > "$work_dir/$crd.objects.yaml" || exit 1
done < "$work_dir/crd-names.txt"

helm pull kube-prometheus-stack --repo https://prometheus-community.github.io/helm-charts \
  --version "$target_chart_version" --destination "$work_dir" || exit 1
manifest="$work_dir/target-crds.yaml"
helm show crds "$work_dir/kube-prometheus-stack-$target_chart_version.tgz" > "$manifest" || exit 1
```

If the chart has no bundled CRDs, save the manifests from its matching
Prometheus Operator release to `$manifest`. Confirm the file contains only
the expected `monitoring.coreos.com` CRDs. If a target CRD drops a version
listed in the live CRD's `.status.storedVersions`, follow the
[Kubernetes storage version migration procedure](https://kubernetes.io/docs/tasks/extend-kubernetes/custom-resources/custom-resource-definition-versioning/#upgrade-existing-objects-to-a-new-stored-version)
before applying it.

## 3. Apply the CRDs

```bash
crd_manager=genestack-kube-prometheus-crds
kubectl apply --server-side --dry-run=server --field-manager="$crd_manager" -f "$manifest"
```

Resolve any errors before continuing. If the dry run reports field ownership
conflicts and you intend to transfer ownership, repeat the dry run with
`--force-conflicts`. Use the same flag when applying after that dry run succeeds.

```bash
kubectl apply --server-side --field-manager="$crd_manager" -f "$manifest" &&
  kubectl wait --for=condition=Established --timeout=60s -f "$manifest"
```

## 4. Upgrade and verify the release

Set `charts.kube-prometheus-stack` in `/etc/genestack/helm-chart-versions.yaml`
to the same chart version. Run the installer to use the site's Helm overrides
and Kustomize configuration.

```bash
/opt/genestack-observability/bin/install-kube-prometheus-stack.sh --atomic --wait --timeout 10m
helm list -n monitoring --filter '^kube-prometheus-stack$'
kubectl get prometheus,alertmanager -n monitoring
```

Confirm the new chart version is deployed, enabled workloads are ready, and
expected Prometheus targets are up. The applied CRDs persist after a Helm
rollback. Check operator compatibility before rolling back.
