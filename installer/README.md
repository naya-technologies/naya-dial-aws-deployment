# DIAL Installer

Install and upgrade DIAL on AWS from one configuration file.

```
./dial-install init            # answer a few questions -> dial.yaml (and the secrets file)
./dial-install adopt           # an installation made by the earlier installer: take it over (rebuilds nothing)
./dial-install install-tools   # download kubectl, helm and crane into ~/.dial-install/bin
./dial-install check           # verify everything is ready (changes nothing)
./dial-install plan            # show what will be created (changes nothing)
./dial-install mirror          # stage the selected product and infrastructure images in your ECR
./dial-install apply           # build the infrastructure and install DIAL
./dial-install status          # stacks, installed version, DNS records to create
./dial-install upgrade         # move to a newer DIAL release later
./dial-install grant-access <iam-arn>   # give another admin access to the cluster
./dial-install uninstall       # remove everything this installation created (alias: remove)
./dial-install add-ons list    # optional add-ons (install | upgrade | remove)
./dial-install sleep           # stop nodes and database now (./dial-install wake starts them again)
./dial-install releases        # list the DIAL releases in this package
./dial-install verify-release  # vendor: every image of a release exists in the Marketplace registry
```

## Commands and options

Every command that reads `dial.yaml` accepts the same options:

| Option | Meaning |
|---|---|
| `-c`, `--config <file>` | Configuration file (default `dial.yaml` in the current folder). |
| `--profile <name>` | AWS CLI profile to use (default: the CLI's default credentials; CloudShell needs none). |
| `--release <id>` | Use this DIAL release instead of `release:` in the file (see `releases`). |
| `--chart <dir>` | Vendor: use a local chart directory (it must contain `release.yaml`) instead of the registry, to test a release before publishing it. |

| Command | What it does | Changes AWS? | Extra options |
|---|---|---|---|
| `init` | Asks a few questions, writes `dial.yaml`, and creates the Secrets Manager secret itself (`dial-secrets.json` only if that is not possible). Never overwrites a config. | No | none |
| `adopt` | Takes over an installation made by the earlier installer: finds it, reads its stacks and the live DIAL settings, creates the secret `dial/<name>` from them and writes `dial.yaml`. Nothing is rebuilt; continue with `upgrade --with-infra`. Details: [docs/UPGRADE.md](docs/UPGRADE.md#an-installation-made-by-the-earlier-installer). | Creates the secret, grants you cluster access | `--stack <name>`, `--region <region>`, `-c`, `--profile`, `-y` |
| `install-tools` | Downloads `kubectl`, `helm` and `crane` (checksum verified). Not needed with the `-offline-` package. | No | none |
| `check` | Verifies tools, credentials, secret, certificate, chart, quotas, images. | No | common |
| `plan` | Lists the stacks and platform changes `apply` will make. | No | common |
| `mirror` | Copies the selected images to your ECR. Matching digests are skipped. | ECR only | common, `--allow-missing-images N` for older releases without digest pins |
| `apply` | Creates infrastructure, copies images and installs DIAL. [Resume after interruption](docs/INSTALL.md#running-apply-again). | Yes | `-y/--yes` skip confirmation, `--dry-run` print commands, `--continue` allow repeating preparation if the private API is unreachable and progress is missing, `--allow-missing-images N` allow up to N missing images (affected components stay down) |
| `status` | Shows the stacks, the installed chart version and the DNS records to create. With `features.desktop_app` it also checks and recreates the DIAL X Desktop connection file. | No | common |
| `upgrade` | Moves an installed DIAL to the release in this package. | Yes | `-y/--yes`, `--dry-run`, `--with-infra` also update the CloudFormation stacks |
| `grant-access <arn>` | Gives an IAM user or role cluster-admin through an EKS access entry. | EKS only | common |
| `uninstall` (alias `remove`) | Removes everything this installation created, in an order that cannot get stuck, and checks at the end that nothing is left. Asks you to type the installation name. Details: [docs/UNINSTALL.md](docs/UNINSTALL.md). | **Deletes** | `-y/--yes`, `--dry-run`, `--keep-images` keep the mirrored images, `--keep-secret`, `--keep-snapshot` keep the final database snapshot |
| `add-ons` (alias `addons`) | `list`, `install <id>`, `upgrade <id>`, `remove <id>`: optional products (AI Brain, ...) from Naya's registry, installed next to the platform. Details: [docs/ADDONS.md](docs/ADDONS.md). | `install`, `upgrade`, `remove` change the cluster and your ECR | `-y/--yes`, `--dry-run`; `install`/`upgrade`: `--version <tag>` (use the catalog version for pinned add-ons), `--model <id>`, `--instance-type <type>`, `--nodes <n>`, `--no-dedicated-nodes` (settings of add-ons that have them); `remove`: `--keep-images` |
| `sleep`, `wake` | Starts the state machine `<name>-sleep` or `<name>-wake` and waits: nodes and database stop or start. Details: [docs/SLEEP_WAKE.md](docs/SLEEP_WAKE.md). | Yes (stops / starts) | `-y/--yes`, `--dry-run` |
| `releases` | Lists the releases in this package. | No | none |
| `verify-release` | Vendor: checks that every image of a release exists in the Marketplace registry. | No | common (`--chart <dir>`: check a local chart before publishing) |

Typical order: `init` -> `install-tools` -> `check` -> `plan` -> (`mirror`) -> `apply` -> DNS -> sign in -> (`add-ons install <id>`).
To remove an installation use `uninstall`; see [docs/UNINSTALL.md](docs/UNINSTALL.md).

Runs in AWS CloudShell or any Linux/macOS shell with the AWS CLI. Needs only Python 3.9+.
No `pip install`: clone the repository and run it. The `-offline-<arch>` package (for machines without internet access) also contains
`kubectl`, `helm` and `crane`, so it works on a machine without internet access (only AWS endpoints are needed).

## Start here

| You want to... | Read |
|---|---|
| Install DIAL | [docs/INSTALL.md](docs/INSTALL.md) |
| Know what you need first | [docs/PREREQUISITES.md](docs/PREREQUISITES.md) |
| Change a setting | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| Install a newer DIAL release | [docs/UPGRADE.md](docs/UPGRADE.md) |
| Understand or publish a release | [releases/README.md](releases/README.md) |
| Fix a problem | [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) |
| Install an optional add-on | [docs/ADDONS.md](docs/ADDONS.md) |
| Sleep at night, wake in the morning | [docs/SLEEP_WAKE.md](docs/SLEEP_WAKE.md) |
| Remove an installation | [docs/UNINSTALL.md](docs/UNINSTALL.md) |
| Install an optional add-on (AI Brain, AI RAG, ...) | [docs/ADDONS.md](docs/ADDONS.md) |
| Maintain or extend the installer | [docs/DEVELOPING.md](docs/DEVELOPING.md) |

## What it builds

| Layer | Created by | Notes |
|---|---|---|
| Network | `network/create` or `network/existing-vpc` | New VPC, or your own (including RAM-shared) |
| VPC endpoints | `endpoints/create` or `endpoints/none` | Reuse compatible customer endpoints and create missing ones, or leave connectivity to the VPC owner |
| Storage, cache, database | `storage`, `cache`, `database` | S3 + ECR, ElastiCache Serverless, Aurora PostgreSQL Serverless v2 |
| Cluster | `compute/eks` | EKS, core, dynamic and system node groups, IAM roles for service accounts |
| Sign-in | `identity/cognito` | Cognito users, or SAML federated through Cognito |
| Add-ons (optional) | `./dial-install add-ons`, catalog in [addons/](addons/) | Products from Naya's registry, each its own Helm release; see [docs/ADDONS.md](docs/ADDONS.md) |
| Sleep / wake | `<name>-sleep-wake` stacks, end of `apply` | Two Step Functions state machines, their Lambda and optional schedules; see [docs/SLEEP_WAKE.md](docs/SLEEP_WAKE.md) |
| Cluster prerequisites | Helm chart `dial-cluster-base` (inside this package) | Namespace, storage class, permissions, CRDs |
| Images | `registry/ecr-mirror` | Copies platform and cluster images into your ECR. See [image prerequisites](docs/PREREQUISITES.md). |
| Platform | Helm chart `naya-helm-deployment` from the AWS Marketplace registry | The DIAL umbrella chart; sources in [../charts](../charts/README.md) |

Every layer is a small module. See [docs/DEVELOPING.md](docs/DEVELOPING.md).

## Safety properties

- `check`, `plan` and `status` never change anything. `apply --dry-run` prints every command without running it.
- The wizard can create the installation secret or use an existing one. By default, `uninstall` deletes the configured secret in either case. Use `--keep-secret` to retain it.
- Helm is never run with `--wait`; readiness is verified separately with clear messages.
- Every AWS call carries an explicit region; every kubectl/helm call carries an explicit context.
- CloudFormation owns infrastructure state. Keep installer logs, the S3 progress object and its previous versions private.
  They can contain the first administrator's temporary password. See [first sign-in](docs/INSTALL.md).
- A private cluster API: the same command runs in two places (your CloudShell, then a CloudShell inside the VPC) and prints what to do.
- Review the release notes before upgrading. Helm removes workloads retired by the new chart.
  `uninstall` checks installation ownership and asks you to type the installation name.

## Installer 2.2.6

`init` shows the proposed Aurora and EKS settings after you choose the database sign-in method.
Press Enter to accept all settings or type `y` to edit them. The wizard saves your choices in
`dial.yaml` and `plan` shows the resulting capacity before installation.

For release 2026.12.5, the defaults are Aurora PostgreSQL 17.9 with 1–128 ACU and six workers
across three groups. Review [capacity settings](docs/CONFIGURATION.md#network-and-capacity-validation)
before applying an existing file that omits these values. Finish interrupted runs with the
original installer and configuration.

## Release 2026.12.5 (installer 2.2.4)

Chat adds JSON import and export for application drafts in Studio. Flow Builder groups
versions by folder and sends publication requests to DIAL Admin under **Approvals**.
QuickApps improves Claude conversations that continue after Python works with files.

Before upgrading, review [pending requests and folder permissions](docs/UPGRADE.md#release-2026125).
Upgrading from 2026.12.4 keeps infrastructure revision 7 and the existing installation secret.

## Release 2026.12.4 (installer 2.2.3)

Open Flow Builder at `https://<chat-host>/flows`. The editor runs in Chat. The backend keeps
its API and sign-in host. The platform uses 37 Marketplace image variants, including the existing
Core 2026.12.3. Keep the original installation secret. Flows now shares the Admin service key.

For an existing installation, read [the upgrade steps](docs/UPGRADE.md#release-2026124)
before updating Cognito and switching the editor. Search controls are hidden until an optional
web search provider is configured. This package does not include a search provider.

## Release 2026.12.3 (installer 2.2.2)

With User Management enabled, the installer registers the service keys used by Admin and Chat
and, when enabled, by Evaluation and Metrics. Core excludes these registered keys from the
customer API key count. Customer API keys and user seats still require their existing licenses.

The chart and Core use 2026.12.3. Chat displays the product version even though its image and
the other 36 unchanged image variants retain their original tags. Keep the installation secret
and review [the upgrade steps](docs/UPGRADE.md#release-2026123) before upgrading.

## Release 2026.12.1 (installer 2.2.1)

Installer 2.2.1 can complete a partial set of endpoints in an existing VPC. It also checks the saved
configuration and stack identities when resuming. Finish an interrupted 2.2.0 installation with its
original package and arguments before switching packages. See [recovery](docs/INSTALL.md#running-apply-again).

The installer checks for an active DIAL X license and readable usage in the installation Region before creating
infrastructure. For a private network, verify both subnet routes and the Cognito sign-in path described in the
[prerequisites](docs/PREREQUISITES.md). SAML installations need an explicit [group mapping](docs/CONFIGURATION.md#saml-groups).
Review [infrastructure revision 6](docs/UPGRADE.md#release-2026121) before changing an existing installation.

The platform chart includes User Management, Flow Builder, Evaluation, File Processing and pooled Python sessions.
New Code App builds are disabled. A saved Code App may still exist, but its build will fail.
Deployment Manager keeps its own build permissions. RAG is an [optional add-on](docs/ADDONS.md).

The 38 Marketplace image variants include Istio and Knative. A new cluster also gets Cluster Autoscaler
from [ECR Public](docs/PREREQUISITES.md), even with the default fixed node counts. Cilium and AI RAG
use the same public registry when selected.

Use the installer that matches the chart. Run `./dial-install check` before installing and read the
[upgrade instructions](docs/UPGRADE.md) before changing an existing deployment.
