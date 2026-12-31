# Installing DIAL on AWS - step by step

For: whoever installs DIAL. You do not need to know Kubernetes or CloudFormation.
Time: about 1-2 hours, mostly waiting for AWS. You can stop and run any command again; nothing is repeated twice.

## 0. Before you start (ask your AWS administrator)

Have these ready. If one is missing, the installer will tell you, but it is faster to prepare them first.

| What | Where to get it |
|---|---|
| An AWS account and **region** (for example `us-east-1`) | Your AWS administrator. Use the same region everywhere below. |
| Administrator-level access in that account | An IAM user or role with `AdministratorAccess` while you install. |
| An **active AWS Marketplace subscription** to DIAL in that account | AWS Marketplace -> Manage subscriptions. |
| A **domain** you can edit DNS for, e.g. `dial.example.com` | Your DNS administrator. |
| An **ACM certificate**, status *Issued*, in the **same account and region**, covering `*.dial.example.com` | AWS Certificate Manager -> Request certificate (wildcard) -> validate -> copy its ARN. |
| **Bedrock model access** for the models you want | AWS console -> Amazon Bedrock -> Model access -> enable. |

Full list with permissions: [PREREQUISITES.md](PREREQUISITES.md).

## 1. Open AWS CloudShell

1. Sign in to the AWS console with the account above and **select the region** (top right).
2. Click the CloudShell icon (`>_`) in the top bar and wait for the prompt.

CloudShell already has the AWS CLI and internet access. If the console tab is closed or the session times out, open
CloudShell again and continue from the step you were on: files in your home folder are kept.

## 2. Get the installer

```
git clone https://github.com/naya-technologies/naya-dial-aws-deployment.git
cd naya-dial-aws-deployment/installer
./dial-install install-tools
```

`install-tools` downloads `kubectl`, `helm` and `crane` into your home folder (checksum verified). To update the installer
later, run `git pull` in the same folder. Without internet access to GitHub, ask the vendor for the offline package
(`dial-install-<version>-offline-<arch>.tar.gz`), unpack it with `tar xzf` and skip `install-tools`.

## 3. Create the configuration

```
./dial-install init
```

Press Enter to accept a value in brackets. Type the DIAL version exactly as shown in AWS Marketplace.
For example, `v202612.5` selects chart `2026.12.5`. The installer checks whether your account can pull it.
Choose the region, domain and service host names. Each host defaults to `<service>.<your domain>`.
The editor opens under Chat at `/flows`. Provide the certificate ARN, choose the VPC and load balancer
exposure, and configure user sign-in.

After choosing password or IAM authentication for DIAL Admin, review **Infrastructure configuration**.
At `Would you like to change these settings? [y/N]` press Enter to keep the proposed values.
Type `y` to edit PostgreSQL version, minimum and maximum ACU, instance types, group sizes and core
disk size. Press Enter at any field to keep its suggested value. Review the updated table and
press Enter to confirm or type `n` to edit again. Both paths save the settings in `dial.yaml`.
See [capacity settings](CONFIGURATION.md#network-and-capacity-validation).

Choose analytics, Desktop support, [sleep and wake scheduling](SLEEP_WAKE.md), image storage and
group names. Supply an existing secret ARN or let the installer create `dial/<name>` with random
passwords and keys in AWS Secrets Manager. On success, only its ARN goes into `dial.yaml`.

New clusters have a **private EKS API** even when the application load balancer is public.
Make sure you can [continue from inside the VPC](#continuing-with-a-private-cluster-api)
or a connected network. To enable public API access explicitly, set `kubernetes.public_endpoint: true` in `dial.yaml`.

**Cilium** installs before the first worker starts. For private EKS, the installer first creates
the control plane, grants access and stages the Cilium images. If this shell cannot reach Kubernetes,
follow the printed instructions inside the VPC. The installer applies the bundled Cilium chart and
checks the agent and operator images before returning to the outside shell for node creation.
Use the same command in a connected shell if both networks are reachable there.

The wizard asks whether to create VPC endpoints for AWS services when your account owns the VPC
and you have a choice. For an existing VPC, choose **Yes** if the installer should complete a partial set.
It checks the endpoints that are already available and creates only what is missing. For example, if your
network team supplies S3, STS and both ECR interfaces, the installer can add Bedrock without changing them.
Review the services and route tables in `./dial-install plan`. Choose **No** to leave all connectivity
to your network team. An incompatible endpoint must be fixed by its owner before you proceed.
For a new VPC without public subnets, the installer creates the endpoints automatically.
For a shared VPC, the network owner provides access. The Cognito sign-in domain still needs outbound HTTPS.

### If the secret could not be created from here

When the place you run `init` cannot reach Secrets Manager, `init` says so and writes `dial-secrets.json` instead, with the
command to run from a place that can:

```
aws secretsmanager create-secret --name dial/<name> --secret-string file://dial-secrets.json --region <region>
```

Paste the ARN it answers with after `arn:` under `secrets:` in `dial.yaml`, then `rm dial-secrets.json`.

Never change the secret's values after DIAL is installed.

## 4. Check everything

```
./dial-install check
```

Each line starts with `[ OK ]`, `[WARN]`, `[TODO]` or `[FAIL]`. For every `[FAIL]` or `[TODO]` the line below it says
what to do. Fix it and run `check` again until you see **All checks passed**. `check` never changes anything in AWS.

## 5. See what will happen

```
./dial-install plan
```

Lists what will be created and the host names that will be used. Nothing is changed.

## 6. Install

```
./dial-install apply
```

Type `y` when asked. The installer then:

1. creates the network, cluster, database, cache and sign-in in AWS (about 30-45 minutes);
2. stages the selected product and infrastructure images in your ECR, verifying their digests,
3. prepares the cluster and installs DIAL (10-20 minutes).

Keep the CloudShell tab open. If the connection drops, open CloudShell and run `./dial-install apply` again: it resumes.
To preview every command without running it: `./dial-install apply --dry-run`.

**Faster image copy (optional).** Copying the images is the only step that depends on your network speed. In
CloudShell it takes a few minutes. If you run the installer from a slower machine, open CloudShell (same account and
region), clone the repository and copy `dial.yaml` there, and run `./dial-install mirror` there first. `apply` then finds the images
already present and skips the copy. `mirror` copies the images and does nothing else.

Running from your own computer instead of CloudShell: add `--profile <name>` to the commands (or set
`AWS_PROFILE`), and keep `-c <file>` if the configuration has another name.

## 7. Create the DNS records

When it finishes, the installer prints lines like:

```
chat.dial.example.com    -> k8s-dialxxxx-1234567890.us-east-1.elb.amazonaws.com
admin.dial.example.com   -> k8s-dialxxxx-1234567890.us-east-1.elb.amazonaws.com
...
```

In your DNS, create a **CNAME** record for each line (in Route 53 you can use an **Alias to Application Load Balancer**).
You can print them again at any time: `./dial-install status`. DNS can take up to 30 minutes to appear.

## 8. First sign-in

The installer ends with a summary: the address of every interface (Chat, Admin, Flow Builder, the DIAL API, Themes, Grafana and
Superset), the DNS records to create for the load balancer, and the first sign-in:

```
  First sign-in
    Open        https://admin.<your domain>
    User name   admin@dial.ai
    Password    <unique temporary password printed by the installer>
```

When `FULL_ADMIN` has no members, a new installation creates `admin@dial.ai` in Cognito.
The user pool requires a password change at first sign-in. The installer sends no email.
Core checks the user pool issuer, the account identifier and group membership.
The initial administrator can open Users and activate licenses before an ordinary registry entry exists.

**Protect the temporary password.** The installer prints it and can keep it in local logs and the versioned
S3 progress object. The storage template retains noncurrent versions for up to 90 days after replacement.
Restrict access to these files and S3 versions. Change the password promptly. Reset it in Cognito if exposed.

Register users in DIAL Admin. For Cognito-managed users, assign their Cognito groups. For SAML users, use the
[groups in your identity provider](CONFIGURATION.md#saml-groups). Test sign-in and permissions separately.
The developer group has Studio access.
Once a permanent administrator can sign in, you can retire the initial account.
A repeated setup with existing administrators keeps their memberships. An upgrade creates no new administrator.

## 9. DIAL X Desktop (optional)

If you answered yes to supporting the DIAL Desktop application (`features.desktop_app: true`), the installer also writes `<name>.dialx.json` next to
`dial.yaml` and prints it. Give that file to your users: in DIAL X Desktop they choose New connection, Import file, pick the file, Save, and click the
connection to sign in. After you create the DNS records (step 7) run `./dial-install status` once: it checks the file again against your live
environment. Details: [CONFIGURATION.md](CONFIGURATION.md#dial-desktop-application).

## Continuing with a private cluster API

Nothing changes in what you type. When the cluster can only be reached from inside its VPC, `./dial-install apply` does everything it can
from your ordinary CloudShell (infrastructure, copying the images), then prints exactly what to do:

```
  1. AWS console > CloudShell > Actions > Create VPC environment
       Name / VPC / Subnet / Security group   (the values are printed for you)
  2. In that new CloudShell, paste:
       cd ~ && rm -rf dial-install dial-install.tar.gz && aws s3 cp s3://dial-storage-.../dial-install.tar.gz . && tar xzf dial-install.tar.gz
       cd dial-install && ./dial-install apply
```

S3 supplies the installer, configuration and chart. The VPC shell still needs DNS and HTTPS access
to STS, S3, the regional EKS service, the cluster API, Secrets Manager and the regional Cognito API
(`cognito-idp.<region>.amazonaws.com`). Allow `cognito-idp:DescribeUserPoolClient` for the installer.
The browser also needs the sign-in domain and a route to the SAML provider when applicable.

Use the commands printed at each handoff. With Cilium, the first VPC visit prepares networking.
The next visit installs the platform and verifies the workers. A handoff message indicates a pending
stage even if the command exits successfully. Complete the last step in the ordinary CloudShell.

## A new CloudShell

CloudShell may delete your files (a VPC environment always does). Nothing is lost: `dial.yaml` and the progress of a command are kept in
your installation's S3 bucket. In a new CloudShell, clone the repository again (step 2) and run the command you want; it finds your installation
and asks to use it.

## Running `apply` again

Run `./dial-install apply` again with the same account, region, installer, release and configuration.
After the storage stack is ready, the installer saves progress in the installation bucket. It checks
the saved settings before skipping completed stages. It retries an interrupted stage, including image
copy and cluster access setup. It waits for ongoing stack updates and stops on ownership conflicts.

If you stopped before progress was saved, an existing stack alone does not authorize an update.
Review the plan and confirm the operation. If all stacks exist, progress is missing and the private
cluster API is unreachable, check the release from a connected shell first. Use `apply --continue`
only if you need to repeat preparation and hand it over to the VPC. This still requires confirmation.
The installer checks Helm before installing the platform. A deployed release is left in place.

If you are switching shells, follow the printed instructions. The file may move, but the resolved
configuration must match. The return command restores the original arguments, including the profile
and configuration path. A renewed session of the same IAM role can resume. If a different identity
would receive cluster-admin on a retry, the installer asks for explicit approval even with `--yes`.
Use the original role if the new identity should not be granted access.
Before making changes in Kubernetes, the installer verifies the saved cluster ARN and API endpoint.
If the saved record is unreadable or belongs to another configuration, resolve the discrepancy before retrying.
For an interrupted installation made with an earlier package that did not record the settings,
use that package with the exact original command and unchanged configuration.

## If CloudShell logs you out in the middle

CloudShell sessions last a limited time, and the installation can take longer. Nothing is lost: CloudFormation keeps creating what it was
asked to create. Open CloudShell again, go to the installer folder and run:

```
./dial-install apply --continue
```

It shows what is done and which stage to run next. Adding `--continue` leaves saved progress intact.
In `~/.dial-install/logs/`, `install.log` keeps what the screen showed and `install-detail.log` keeps every detail (for debugging).

## If something fails

- Read the message: it says what to fix. Then run the same command again.
- `./dial-install status` shows what exists and which version is installed.
- Common problems and fixes: [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
- To ask for help, send the output of `./dial-install check` and `./dial-install status` (they never print secrets).

## Later

- **Optional add-ons (AI Brain, AI RAG, ...):** [ADDONS.md](ADDONS.md) (`./dial-install add-ons list`, then `install <id>`). Install them after DIAL works and you can sign in.
- **New DIAL version:** [UPGRADE.md](UPGRADE.md) (`./dial-install upgrade`).
- **More administrators for the cluster:** `./dial-install grant-access <iam-arn>`.
- **Remove an installation:** [UNINSTALL.md](UNINSTALL.md) (`./dial-install uninstall`).
- **Every command and option:** [../README.md](../README.md#commands-and-options).
- **Settings you can change:** [CONFIGURATION.md](CONFIGURATION.md).
