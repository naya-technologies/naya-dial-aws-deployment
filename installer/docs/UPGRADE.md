# Upgrading DIAL

A **release** is one named set of DIAL component versions (see [releases/README.md](../releases/README.md)).
You choose the release; the installer takes the chart, image, add-on, Kubernetes and database versions from it.

## For customers

1. Pick the release: `./dial-install releases` lists those in the package, or use any release id the vendor announces.
2. Set it in `dial.yaml` (`release: <id>`), or pass it once with `--release <id>`.
3. Run:

```
./dial-install check
./dial-install upgrade
```

If the release is newer than your installer package, the installer reads its definition from the platform chart
in AWS Marketplace, so you normally do **not** need to download a new package. You do need one when the
message says the release needs a newer installer.

`upgrade`:

- confirms credentials, the secret and access to the chart;
- shows the installed chart, the target chart, the release notes, and every configuration value that will change
  (secret values are never printed);
- prints the exact **rollback command** for the current revision;
- asks for confirmation, runs one `helm upgrade`, waits for the workloads and verifies the license.

If the release changed the infrastructure templates, `upgrade` stops and tells you to add `--with-infra`:

```
./dial-install upgrade --with-infra
```

If nothing differs, it says **Already up to date** and does nothing.

### An installation made by the earlier installer

```
./dial-install adopt                    # in an empty folder, in the installation's region
./dial-install check
./dial-install upgrade --with-infra
```

`adopt` finds the installation (one top stack with nested VPCStack, EKSStack, DatabaseStack...), reads its stacks and DIAL's live
settings, puts the secrets it finds (the encryption keys above all) into a new Secrets Manager secret `dial/<name>`, and writes `dial.yaml`.
Its network, cluster, database, cache, sign-in and bucket are used as they are; nothing is rebuilt and the earlier stacks are not changed.
`upgrade --with-infra` then adds what the earlier installer did not have: this installer's own IAM roles (next to the old ones), the
Deployment Manager repository, and the Flow Builder sign-in addresses on the existing Cognito app client.
If the cluster API is private, `adopt` tells you when to continue in a CloudShell inside the VPC, like `apply`.
`uninstall` does not remove an adopted installation; its stacks belong to the earlier installer.

### Settings you changed by hand

If someone changed a setting of the platform directly in the cluster (for example `helm upgrade --set ...`), `upgrade` keeps it and lists
it, as long as the new release still has that setting. The settings the installer manages itself always come from `dial.yaml` and the release.

### Add-ons

Add-ons are upgraded on their own, never by `upgrade`: `./dial-install add-ons upgrade <id>` (see [ADDONS.md](ADDONS.md)). Upgrading the platform keeps every
installed add-on registered in DIAL Core. The add-on commands refuse to run when the installed platform is not the release that `dial.yaml` selects, so
upgrade the platform first.

### Switching the database sign-in

`database.auth` can be changed on an installed environment: set it in `dial.yaml` and run `./dial-install upgrade`. Switching to `iam`
creates the PostgreSQL role first and then moves DIAL Admin to its IAM role; nothing else changes.

### Rolling back

Use the command printed before the upgrade, for example:

```
helm rollback dial 3 --namespace dial --kube-context dial-<name>
```

Helm restores the previous chart and values. Infrastructure changes made with `--with-infra` are not rolled back by Helm.

### Cluster access

Only the IAM principal that ran `apply` can use `kubectl` at first. List other administrators in
`kubernetes.admin_arns` before `apply`, or grant access later (run by someone who already has it):

```
./dial-install grant-access arn:aws:iam::<account>:role/<name>
```

## For the vendor: shipping a new DIAL version

See [releases/README.md](../releases/README.md). In short: build the chart (with `release.yaml` inside), tag it in
Marketplace with the release id (all image versions, add-ons included, are set in that chart), run `./dial-install verify-release`,
optionally add `releases/<id>.yaml` to the installer, bump `infra_revision` if a template changed, `make dist`, and test
`apply` then `upgrade` on a throw-away installation.

## Licensing

The platform uses PostgreSQL for licensing state. The installer runs the Core
database bootstrap before Helm. The chart defaults to an empty licensing store for
fresh installations. For a deliberate cutover from a populated Redis licensing
store, set `dial.core.env["aidial.licensing.postgres.migrationSource"]` to `redis`
in the desired chart values before the first PostgreSQL-backed Core startup.
Confirm that the Redis endpoint and product match the old deployment. An empty
source fails without recording a completed migration. Existing Core databases
written by the format-3 image require checkout reconciliation and a fresh
licensing store before rollout. Fresh installations start with zero capacity. Activate tiers in DIAL Admin under
**License Management** before onboarding users or API keys.
