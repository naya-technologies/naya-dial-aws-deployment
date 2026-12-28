# Helm charts for DIAL (v2)

| Chart | Installed by | Purpose |
|---|---|---|
| `dial-platform` (published as `naya-helm-deployment`) | `dial-install` from the AWS Marketplace registry | Everything DIAL runs: Core, Chat, Admin, Themes, Bedrock adapter, QuickApps, App Controller, Deployment Manager, analytics (InfluxDB, Grafana, Superset), load balancer controller |
| `dial-cluster-base` | `dial-install` from inside the installer package | Cluster prerequisites: namespace, gp3 storage class, App Controller permissions, load balancer controller CRDs |

The separate installer applies the bundled Istio and Knative manifests using the Marketplace images
listed in the platform chart. The installer also carries the charts for Cilium and Cluster Autoscaler.

## Why two charts

DIAL is installed as **two Helm releases, on purpose**. The rule: what belongs to the cluster and outlives DIAL goes in
`dial-cluster-base`; everything DIAL itself runs goes in `dial-platform`.

| | `dial-cluster-base` | `dial-platform` |
|---|---|---|
| Contents | Namespace, gp3 StorageClass, App Controller Role/RoleBinding, load balancer controller CRDs | Every DIAL component, ingresses, analytics |
| Lifetime | Long. Resources carry `helm.sh/resource-policy: keep`. | Short. Upgraded, rolled back, even removed and reinstalled. |
| Shipped | Inside the installer package | Marketplace registry, validated by AWS with its default values |
| Installed | First, before Knative/Istio and DIAL | After the cluster base and the add-ons exist |

Why this is the right design:

1. **Ordering.** Helm cannot wait mid-release between CRDs/namespace and the objects that use them. The platform's `Ingress`
   objects need the load balancer CRDs and controller first, and the platform needs its namespace and StorageClass before any
   pod starts. Two releases give a guaranteed order: prerequisites, then the application.
2. **Data safety.** The namespace holds the volumes. If the platform release were rolled back or uninstalled in a single-release
   design, the namespace and CRDs would go with it, and with them every Ingress and volume claim. With two releases, rolling
   back DIAL can never remove the foundation.
3. **Marketplace constraints.** AWS validates and deploys the platform chart with its default values, so it should contain only
   the product. Cluster-level objects differ between clusters (an existing default StorageClass must not be taken over; the
   installer detects it and sets `STORAGE_CLASS_IS_DEFAULT`).
4. **Different rate of change.** The product changes every release and the prerequisites almost never do, so release diffs stay
   small and reviewable.
5. **Transparency.** Anyone auditing the cluster reads `dial-cluster-base` (four small templates) and sees exactly what DIAL asks
   of the cluster outside its own namespace.

What not to do: do not move a prerequisite into `dial-platform` because it is easier, and do not put product components into the
base chart. If an object is cluster-scoped, shared with other workloads, or must survive an uninstall of DIAL, it belongs in the
base chart; otherwise it belongs in the platform chart.

The installer manages the cluster add-ons outside the platform Helm release.

## The placeholder rule

The chart owns **all structure**: images, tags, probes, resources, node selectors, environment variable names.
Only values that differ per installation are written as a token:

```yaml
chat:
  env:
    APP_COGNITO_USER_POOL_ID: 'PLACEHOLDER_COGNITO_USER_POOL_ID'
  ingress:
    hosts: ['PLACEHOLDER_CHAT_PUBLIC_HOST']
```

- A token is `PLACEHOLDER_<NAME>` with `<NAME>` in `A-Z 0-9 _`. It may be the whole value or part of a string
  (`https://PLACEHOLDER_ADMIN_PUBLIC_HOST`).
- Every token is declared in `placeholders.yaml` (source and description). Nothing undeclared is allowed.
- `dial-install` reads the chart's own defaults (`helm show values`), replaces each token, and passes only the
  replaced entries as the values file. Everything else comes from the chart version being installed.
- If a chart uses a token the installer cannot fill, the install stops **before** anything is changed.
- Booleans cannot hold a token. Feature switches that must be booleans (`superset.enabled`,
  `deployment-manager.enabled`) are set by the installer; the same features are string tokens inside env maps.

Every image reference is a **concrete** Marketplace reference (the Marketplace validates the chart with its default values), and the
chart declares in one place which registry that is: `installer.registry`. `dial-install` replaces that registry with
`registry.source` when it differs, or with the customer's own ECR when the images were copied there. To publish from another AWS
account, publish the images and chart there and change `registry.source` (installer or `dial.yaml`); the chart stays as it is.

## Optional value sets

`installer.profiles.<name>.values` holds value sets that `dial-install` merges on request. Today: `rdsIam`, used with
`database.auth: iam` - DIAL Admin signs in to the database with its IAM role (service account annotation, `datasourceAuth: aws`,
CA bundle mount, no password).

`installer.coreDatabaseBootstrap: jdbc` runs database provisioning and Flyway
before Helm, using the Core image selected in the chart. The same Job prepares
the Admin IAM login when enabled. Legacy bootstrap uses the PostgreSQL client
image pinned in the release manifest (`addons.rds_iam_bootstrap_image`).

For an unreleased checkout, run the installer from `installer/` with your
local `dial.yaml`. The licensing image tags marked `preloadedImages` must
already be present in the deployment account's ECR registry.

```bash
./dial-install check --chart ../charts/dial-platform
./dial-install apply --chart ../charts/dial-platform
```

Never put a real secret, an account id, a region or a host name in `values.yaml`.

## Image versions

Every image reference in `values.yaml` is a full Marketplace reference with its tag, and the section `installer.addons`
lists two Istio and seven Knative images for `dial-install`. The platform templates do not deploy these services.
`./dial-install verify-release` checks Marketplace references. The installer catalog pins Cluster Autoscaler
for new clusters and Cilium for the optional overlay network. AI RAG has its own add-on entry.
These four images come from ECR Public.

## Embedded Flow Builder and web search

Chart 2026.12.5 serves the editor in Chat at `/flows`. Keep `flows-core` for the API,
the internal application runner and the schema. The seller still lists the standalone
frontend, but the chart and the installer use only the other 37 image variants.

Leave `global.webSearchToolsetId` empty unless a DIAL search toolset is available.
The chart passes this ID to Chat, QuickApps and the Flows backend. When using
`dial-install`, the [optional provider](../installer/docs/ADDONS.md#optional-web-search)
controls the value.

## Releasing a chart

1. Change templates/values. Add every new token to `placeholders.yaml` **and** to
   `installer/src/dial_install/values/placeholders.py` (how to compute it).
2. Update `release.yaml` (the release manifest that ships inside the chart) and set `version` in `Chart.yaml`
   to the release id. Copy the same file to `installer/releases/<id>.yaml`.
3. `make test` (runs `helm lint`, renders both charts with the generated values, and fails if a placeholder is
   left, undeclared, unfilled, or if the embedded manifest differs from `installer/releases/<id>.yaml`).
4. Merge to `main`, then push a git tag equal to the release id (for example `2026.12.4`). The workflow
   `.github/workflows/marketplace-helm-chart.yml` publishes only `dial-platform` to the Marketplace ECR as
   `naya-helm-deployment:<tag>`. Before it pushes, `.github/scripts/check_chart_release.py` must pass. It requires:
   - the tag to equal `version` in `Chart.yaml` and `release` and `chart.version` in `release.yaml`;
   - `installer/releases/<tag>.yaml` to exist and be the same document as `charts/dial-platform/release.yaml`;
   - `image_lock_sha256` to be the SHA-256 of `installer/releases/<tag>.images.yaml`.

   Run it locally before tagging: `python3 .github/scripts/check_chart_release.py <tag>`. A tag already in ECR is never
   overwritten. The workflow does not submit the product version: do that in AWS Marketplace as before.
   `make package` and `make push REGISTRY=...` still work for a manual push.
