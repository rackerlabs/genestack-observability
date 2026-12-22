# Upgrade kube-prometheus-stack CRDs

Use this procedure for an existing Genestack release on Helm 3. Prometheus
Operator CRDs are cluster-scoped, so inventory any other releases that use
`monitoring.coreos.com` before changing their shared schemas. Helm 3 does
not update CRDs shipped in a chart's `crds/` directory during a release
upgrade. [Helm CRD lifecycle](https://helm.sh/docs/chart_best_practices/custom_resource_definitions/)

## Plan the upgrade path

On the overseer, identify the installed chart and operator versions, and
check the Kubernetes server version.

```bash
kubectl config current-context
kubectl version
helm list --all-namespaces -o json |
  jq -r '.[] | select(.chart | startswith("kube-prometheus-stack-"))
    | [.namespace, .name, .chart, .app_version] | @tsv'
helm history kube-prometheus-stack --namespace monitoring
```

Choose the next chart version using the upgrade notes at that chart's
release tag. Read the sections between the installed and planned versions
for required intermediate releases, Kubernetes or Helm version requirements,
and values changes. If the notes call for an intermediate release, repeat
the CRD and Helm upgrade steps for each required release. Confirm that the
Kubernetes version and any other operator sharing the CRDs support each step.
[Upstream upgrade notes](https://github.com/prometheus-community/helm-charts/blob/main/charts/kube-prometheus-stack/UPGRADE.md)

For older releases, compare the live CRDs' `.spec.versions` and
`.status.storedVersions` with the next release's CRDs. If a stored version is
absent from the proposed definition, follow Kubernetes' storage-version
migration procedure before removing it. A metadata edit alone does not
migrate stored objects. If the existing installation predates the
`kube-prometheus-stack` chart or uses an older Kubernetes API for CRDs,
follow the upstream migration instructions for that installation first.
[Kubernetes CRD version migration](https://kubernetes.io/docs/tasks/extend-kubernetes/custom-resources/custom-resource-definition-versioning/)

## Back up the live state and get the target CRDs

Set `target_chart_version` to the next chart version selected above. Run
these commands and the following sections in the same Bash shell on the
overseer. Record the current scrape targets and health as a baseline. Keep the
backup directory private since it can contain site configuration.

```bash
: "${target_chart_version:?Set target_chart_version to the next chart version}"
umask 077
work_dir=$(mktemp -d)
release=kube-prometheus-stack
namespace=monitoring

cp -p /etc/genestack/helm-chart-versions.yaml "$work_dir/before-chart-versions.yaml"
helm get values "$release" -n "$namespace" -o yaml > "$work_dir/before-values.yaml"
kubectl get crds -o json | jq -r '
  .items[] | select(.spec.group == "monitoring.coreos.com") | .metadata.name
' > "$work_dir/live-crd-names.txt"
test -s "$work_dir/live-crd-names.txt" || exit 1
while IFS= read -r crd; do
  kubectl get crd "$crd" -o yaml > "$work_dir/$crd.crd.yaml" || exit 1
  kubectl get "$crd" --all-namespaces -o yaml > "$work_dir/$crd.objects.yaml" || exit 1
done < "$work_dir/live-crd-names.txt"

helm pull "$release" --repo https://prometheus-community.github.io/helm-charts \
  --version "$target_chart_version" --destination "$work_dir" || exit 1
chart="$work_dir/$release-$target_chart_version.tgz"
helm show chart "$chart"
helm show crds "$chart" > "$work_dir/target-crds.yaml"
```

Confirm the backup completed for every installed CRD. Check the downloaded
chart's `kubeVersion` and `appVersion` for the Kubernetes constraint and
Prometheus Operator version. If `helm show crds` returns no CRDs, obtain the
manifests from the exact operator release linked in that version's upgrade
notes and use them as `target-crds.yaml`. Review that this file contains only
the expected `monitoring.coreos.com` CRDs. Newly introduced CRDs may be
absent from the live inventory.

## Dry-run, apply, and verify the CRDs

```bash
crd_manifest="$work_dir/target-crds.yaml"
crd_manager=genestack-kube-prometheus-crds

kubectl apply --server-side --dry-run=server \
  --field-manager="$crd_manager" -f "$crd_manifest"
```

If the dry run succeeds, apply the same file without `--dry-run=server`.

```bash
kubectl apply --server-side --field-manager="$crd_manager" -f "$crd_manifest"
```

If the dry run reports field-ownership conflicts, inspect the conflicting
fields and managers. Coordinate with the existing manager before changing
ownership. Where the ownership transfer is intentional, repeat the dry run
with `--force-conflicts`, review the result, then remove `--dry-run=server`
to apply. Schema, validation, and storage-version errors need to be resolved
before proceeding.

```bash
kubectl wait --for=condition=Established --timeout=60s -f "$crd_manifest"
kubectl get -f "$crd_manifest" -o yaml > "$work_dir/after-crds.yaml"
```

Compare the live schemas and served and storage versions with the target
manifests. Confirm that existing CRDs kept their UIDs and that their custom
resources are still listed. Establishment alone only confirms registration.

## Upgrade the Helm release and verify the rollout

Once the CRDs are verified, set `charts.kube-prometheus-stack` to the
selected version in `/etc/genestack/helm-chart-versions.yaml`. Bootstrap
preserves the site-owned pin. Run the component installer to use the
existing Helm overrides and Kustomize post-renderer.

```bash
/opt/genestack-observability/bin/install-kube-prometheus-stack.sh \
  --atomic --wait --timeout 10m
helm -n "$namespace" list --filter '^kube-prometheus-stack$'
kubectl -n "$namespace" get prometheus,alertmanager
```

Confirm the operator and the site's enabled workloads have rolled out.
Compare Prometheus scrape targets with the pre-upgrade baseline and wait
for a fresh successful scrape of the expected endpoints. If Helm rolls back,
the manually applied CRDs remain. Check the previous operator's compatibility
with the upgraded CRDs before any retry or rollback. Deleting a CRD deletes
its custom resources.

See the [96.9.1 lab upgrade](genestack-observability-deployment.md#upgrade-kube-prometheus-stack-from-7830-to-9691)
for the field conflicts encountered and the kubelet verification commands.
