# Releases

A **release** is one named, complete set of DIAL component versions. You manage the release;
the installer takes every version from it. The customer only chooses the release.

```yaml
# dial.yaml
release: 2026.10.1     # or `latest`
```

## What a release pins

The platform chart contains product image references. The installer ships the matching
`releases/2026.12.4.images.yaml` with digests for 37 Marketplace image variants across 35
repositories, including the nine Istio and Knative images in `installer.addons`.
The release ID identifies the chart and the version shown in Chat. Each image keeps the
tag and digest of its last build. In 2026.12.4 Chat, QuickApps and the Flows backend change.
The seller still lists the separate Flows frontend. This chart embeds the editor in Chat, so
the chart, installer mirrors and lock file omit that image.
The same file pins three ECR Public images. The installer copies Cluster Autoscaler for every
new cluster and both Cilium images when Cilium is selected.
The optional public RAG image has a separate digest in `addons/ai-rag/addon.yaml`.

The manifest in the chart and `releases/<id>.yaml` must agree.

| Key | Meaning |
|---|---|
| `release` | The release id. For releases published in Marketplace this is the chart tag. |
| `chart.version` | Platform umbrella chart version (equal to the release id). |
| `kubernetes.default_version`, `database.engine_version` | Infrastructure versions tied to this release. |
| `addons.*` | Upstream versions of the add-on software the installer runs or downloads (autoscaler Helm chart, `istioctl`, Knative manifests). |
| `infra_revision` | Bump when any CloudFormation template under `modules/` changes. `upgrade` then requires `--with-infra`. |
| `min_installer_version` | Older installers refuse the release and ask for a newer package. |
| `image_lock_sha256` | SHA-256 of the corresponding `<id>.images.yaml` file in the installer. |
| `notes` | Shown to the customer before an upgrade. |

Static settings (node groups, models, `registry.source`) live in `installer.yaml`.

## Where the installer finds a release

1. `releases/<id>.yaml` inside the package (works offline). `releases/index.yaml` lists them and names `latest`.
2. Otherwise, the file `release.yaml` at the root of the platform chart tagged `<id>` in the Marketplace registry.

A chart with a pinned image list requires an installer that carries that exact list.
A missing or mismatched list stops the operation.

## Preparing a release

1. Set the platform tags, chart version and `release.yaml`. Update the matching installer manifest,
   image inventory, SHA-256, release index and Marketplace URI list. Increment `infra_revision` after a template change.
2. Run `make -C installer test` and `make -C charts package` from the repository root.
3. After the product images are published, use `./dial-install verify-release --chart ../charts/dial-platform -c dial.yaml`
   from the installer directory. Check both the product and infrastructure registries with `./dial-install check`.
4. Package the installer with `make -C installer dist`. Validate the chart and installer together on
   a clean installation and an upgrade from the prior version before distributing them.
