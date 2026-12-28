# Upgrading DIAL

A **release** is one named set of DIAL component versions (see [releases/README.md](../releases/README.md)).
You choose the release; the installer takes the chart, image, add-on, Kubernetes and database versions from it.

## For customers

After a private-cluster handoff, declining the platform upgrade closes the saved attempt.
Any infrastructure changes already made with `--with-infra` remain in place. A connectivity
or permission failure keeps progress for retry with the same settings.

Keep your existing `dial.yaml`. If it omits `kubernetes.public_endpoint`, an infrastructure upgrade
keeps the previous EKS API access setting. Before changing it to `false`, verify that the operator
can reach the private API from the VPC or a connected network.

1. Pick the release: `./dial-install releases` lists those in the package, or use any release id the vendor announces.
2. Set it in `dial.yaml` (`release: <id>`), or pass it once with `--release <id>`.
3. Run:

```
./dial-install check
./dial-install upgrade
```

### Service key registration

For releases that declare `installer.coreServiceKeyRegistration`, an installation
with User Management uses the Core JDBC bootstrap to register the existing Admin
and Evaluation keys for API-key accounting. Keep the original installation secret.
The installer derives the Evaluation credential only when Evaluation is enabled.
There is no additional wizard input. User roles and model access remain unchanged.

Use the matching installer, chart and Core image for the upgrade. An unchanged
release with no planned changes skips database preparation. The bootstrap must
confirm registration before the applications are upgraded. If confirmation fails,
check the original secret, the selected Core image and access to the Job logs.
Rerunning with different credentials cannot replace the registered pair.

### Release 2026.12.5

Finish any interrupted operation with its original package. Resolve pending Flow Builder
reviews in the old editor before upgrading. Existing requests do not move into DIAL Admin.
Check any retained Chat, QuickApps and Flows backend overrides and keep the installation secret.

For an installation on 2026.12.4, select `release: 2026.12.5` in `dial.yaml` and run
`./dial-install check` followed by `./dial-install upgrade` with installer 2.2.4.
Both releases use infrastructure revision 7. For revision 6, follow the Cognito and hostname
guidance under [2026.12.4](#release-2026124) and use `upgrade --with-infra` for the new target.

Review new requests under **Approvals** in DIAL Admin. A flow with a DIAL Input can submit
its application and file together. **Approval can clear the destination folder's own access
rules.** A combined request can target the public root. Decline requests that would remove
required restrictions. For file-only submissions, use folder names without spaces or
non-ASCII characters. The editor can hide the Draft/Published switch when one list is empty.

### Release 2026.12.4

Use installer 2.2.3. Complete any interrupted command with its original package first.
Review retained image and endpoint overrides for Chat, QuickApps and the Flows backend.
For an installation on infrastructure revision 6, select `release: 2026.12.4` in
`dial.yaml` and run `./dial-install check` followed by `./dial-install upgrade --with-infra`.
Revision 7 updates the managed Cognito client. It keeps the backend sign-in callback
and adds the Chat editor's sign-out URL. Adopted clients keep existing customer URLs.

Save work in the old editor before upgrading. Helm removes the standalone editor and its
Ingress. The new address is `https://<chat-host>/flows`. Keep `domain.hosts.flows-core`
when using custom hostnames. The installer accepts an existing `domain.hosts.flows`
but ignores it for this release. Keep the old DNS settings available for rollback.
Helm rollback alone does not restore Cognito URLs. Restore the prior infrastructure
settings from the original package if you return to the standalone editor.

The backend now uses the Admin service key for monitoring and as its fallback API key.
Keep the installation secret unchanged. An optional search add-on owns the web search
toolset ID. With no provider, the installer clears the search setting on upgrade.

### Release 2026.12.3

Use installer 2.2.2 with its bundled image list. Finish any interrupted operation with the
original package and settings first. If User Management is enabled, keep PostgreSQL licensing
and JDBC bootstrap. Review any retained Core image, SPEC_STRING or Evaluation overrides
before the upgrade. The installer stops if they conflict with service key registration.

Infrastructure revision 6 is unchanged. For revision 5 or earlier, review the
[network and identity changes](#release-2026121) and run `./dial-install upgrade --with-infra`.
Keep the existing User Management setting unless you intend to change admission.

### Release 2026.12.1

Use installer 2.2.1 with the matching image list. Finish any interrupted 2.2.0 command using the
original 2.2.0 package, configuration and arguments first. An upgrade from infrastructure revision 5 or earlier
requires `--with-infra`. Check both selected subnets, endpoint ownership and the Cognito sign-in path before
starting the upgrade. A previous installer-owned Cognito interface endpoint is retained with private DNS
disabled. Review the effect on other users of that VPC first. Existing endpoint ingress rules managed by the
links stack stay in that stack. A fresh installation creates the rule before starting workers.

For SAML, add [the explicit group mapping](CONFIGURATION.md#saml-groups). Verify the pool tier, review previously
stored group values and revoke old sessions before enabling the trigger. Confirm that the initial local
administrator retains access after sign-in and token refresh. The updated SAML trigger forwards all
original group names and adds the mapped DIAL roles. Before upgrading, review which groups the IdP
releases, especially names that grant privileged access such as `admin` and `FULL_ADMIN`.
A platform rollback alone cannot undo a pool or
network change. For earlier revisions the stack update also grants Deployment Manager read access to its
local MCP proxy repository.

An omitted `features.user_management` preserves existing admission. Register users before explicitly enabling it.
If the existing services have different admission settings, the installer stops for an explicit choice.

The upgrade rechecks the App Controller service account and, when necessary, updates `dial-cluster-base`
to remove permission to create Secrets and Jobs. This requires the ability to check effective permissions
for the service account. Existing Code Apps should not be redeployed. A redeploy stops the previous instance
before attempting the disabled build. The Python Interpreter uses a new pool for the new image.
Finish active Python sessions before upgrading.

The ordinary platform upgrade leaves the installed Istio, Knative, Cilium and autoscaler versions unchanged.
An add-on requires the installed platform version to match the selected release, including inside a closed VPC.
Review cluster component upgrades independently. A platform Helm rollback alone does not restore a separate
cluster-base revision or infrastructure permissions. Removing the SAML configuration from an existing
federated stack stops the infrastructure preflight. A migration to native-only sign-in needs separate
planning to remove the previous provider, triggers and role grants safely.

If the release changed the infrastructure templates, `upgrade` stops and tells you to add `--with-infra`:

**Review the infrastructure changes before running this command.** With this option, the installer
applies the infrastructure before asking about the Helm upgrade. Declining that prompt leaves any
completed CloudFormation changes in place.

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

See [releases/README.md](../releases/README.md) for chart packaging, image verification and release testing.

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
