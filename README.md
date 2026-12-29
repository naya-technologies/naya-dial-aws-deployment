# DIAL on AWS

Install [DIAL](https://dialx.ai) on your own AWS account from the AWS Marketplace listing, with one configuration
file and a handful of commands. You run it yourself from **AWS CloudShell**; nothing needs to be installed on your
computer.

## What you get

- A private EKS cluster, Aurora PostgreSQL database, ElastiCache Redis, Cognito sign-in (or your SAML provider),
  load balancer with your certificate, and the DIAL platform on top.
- The product images copied into **your own** private ECR registry.
- Optional **add-ons** (AI Brain, AI RAG, Bedrock Guardrail interceptor, ...) that you install, upgrade and remove one by one with `./dial-install add-ons`.
- Sleep and wake: two Step Functions state machines stop the nodes and the database at night and start them in the morning, on a
  schedule you choose or by hand ([installer/docs/SLEEP_WAKE.md](installer/docs/SLEEP_WAKE.md)).
- Later upgrades with one command, and a clean removal with one command.

Typical time: 1-2 hours, mostly waiting for AWS.

## Commands

Run everything in AWS CloudShell, in the account and region where DIAL runs. What to prepare first:
[installer/docs/PREREQUISITES.md](installer/docs/PREREQUISITES.md).

### Installation

```
git clone https://github.com/naya-technologies/naya-dial-aws-deployment.git
cd naya-dial-aws-deployment/installer
./dial-install install-tools   # downloads kubectl, helm and crane
./dial-install init            # answer the questions; writes dial.yaml and creates the secret
./dial-install check           # fix every [FAIL] / [TODO], run again until it passes
./dial-install plan            # shows what will be created; changes nothing
./dial-install apply           # creates everything and installs DIAL
```

Then create the DNS records the installer prints and open `https://chat.<your domain>`.
Every step in detail: **[installer/docs/INSTALL.md](installer/docs/INSTALL.md)**.

### Upgrade

```
cd naya-dial-aws-deployment/installer
git pull                                       # the newest installer and releases
./dial-install releases                        # the DIAL versions you can move to
./dial-install check --release <version>       # nothing changes; fix every [FAIL]
./dial-install upgrade --release <version>     # shows what changes, asks, then upgrades
```

Use `./dial-install upgrade --release <version> --with-infra` when the command says the release also changes the infrastructure.
Instead of `--release` you can set `release:` in `dial.yaml`. Details and rollback: **[installer/docs/UPGRADE.md](installer/docs/UPGRADE.md)**.

## Optional add-ons

Beyond the base platform there are optional products from Naya's own registry. They are part of the same tool:

```
./dial-install add-ons list                 # what exists, and what is installed in your environment
./dial-install add-ons install <addon name>  # copies the images into your ECR, installs, registers in DIAL Core
./dial-install add-ons upgrade <addon name>  # the newest version
./dial-install add-ons remove <addon name>   # removes everything the add-on created
```

Each add-on gets its own Helm release, its own images in your ECR and, where it needs one (AI RAG), its own node group, and never changes the
platform's version. Details, settings and flags: **[installer/docs/ADDONS.md](installer/docs/ADDONS.md)**.

## Documentation

| I want to... | Read |
|---|---|
| Install DIAL, step by step | [installer/docs/INSTALL.md](installer/docs/INSTALL.md) |
| Know what to prepare first | [installer/docs/PREREQUISITES.md](installer/docs/PREREQUISITES.md) |
| Change a setting (network, sizes, sign-in, Cilium...) | [installer/docs/CONFIGURATION.md](installer/docs/CONFIGURATION.md) |
| Install an optional add-on (AI Brain, ...) | [installer/docs/ADDONS.md](installer/docs/ADDONS.md) |
| Move to a newer DIAL version | [installer/docs/UPGRADE.md](installer/docs/UPGRADE.md) |
| Fix a problem | [installer/docs/TROUBLESHOOTING.md](installer/docs/TROUBLESHOOTING.md) |
| Remove everything | [installer/docs/UNINSTALL.md](installer/docs/UNINSTALL.md) |
| See every command and option | [installer/README.md](installer/README.md) |
| Work on the installer itself | [installer/docs/DEVELOPING.md](installer/docs/DEVELOPING.md) |

## Repository layout

```
installer/   the dial-install tool: CLI, CloudFormation modules, tests, documentation
charts/      Helm charts installed by the tool (dial-platform, dial-cluster-base)
```

Run the tests with `make -C installer test`.
