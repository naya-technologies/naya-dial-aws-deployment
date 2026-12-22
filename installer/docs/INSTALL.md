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
| The package `dial-install-<version>.tar.gz` | From the vendor. |

Full list with permissions: [PREREQUISITES.md](PREREQUISITES.md).

## 1. Open AWS CloudShell

1. Sign in to the AWS console with the account above and **select the region** (top right).
2. Click the CloudShell icon (`>_`) in the top bar and wait for the prompt.

CloudShell already has the AWS CLI and internet access. If the console tab is closed or the session times out, open
CloudShell again and continue from the step you were on: files in your home folder are kept.

## 2. Upload and unpack the installer

1. In CloudShell choose **Actions -> Upload file** and select the package you were given.
2. Run:

```
tar xzf dial-install-*.tar.gz
cd dial-install-*/
./dial-install install-tools        # skip this if the package name contains "offline"
```

`install-tools` downloads `kubectl`, `helm` and `crane` into your home folder (checksum verified). The **offline** package
already contains them and needs no internet access at all, only access to AWS.

## 3. Create the configuration

```
./dial-install init
```

Answer the questions; press Enter to accept the value in brackets. The DIAL version has no default: type the version exactly as the product page in AWS Marketplace shows it (for example `v202611.1`); the installer turns it into the chart tag (`2026.11.1`) and checks that it exists there and that your account can pull it. You will be asked for the region, the domain, the
host name of every service (chat, admin, core, themes, grafana, superset, flows; the Flow Builder backend `flows-core` is named from `flows` by itself: the proposal is `<service>.<your domain>`, and you can
choose any other name for each one), the certificate ARN, whether to create a new network or use an existing one, whether the application is internal or public,
how users sign in, and whether to support the DIAL Desktop application, and whether the environment should sleep and wake on a schedule ([SLEEP_WAKE.md](SLEEP_WAKE.md)). At the end it writes `dial.yaml` (your configuration, safe to read and edit) and creates the secret `dial/<name>` in AWS Secrets
Manager with random passwords and keys, then puts its ARN in `dial.yaml`. Nothing secret is written to disk.

New clusters have a **private EKS API** even when the application load balancer is public.
Make sure you can [continue from inside the VPC](#continuing-with-a-private-cluster-api)
or a connected network. To enable public API access explicitly, set `kubernetes.public_endpoint: true` in `dial.yaml`.

**Cilium** installs before the first worker starts. With a private API, run `apply` from a network that
can reach both the cluster and the AWS services and registries used by the installer. The normal
CloudShell handoff for Amazon VPC CNI happens after this step.

The wizard asks whether to create VPC endpoints for AWS services when your account owns the VPC
and you have a choice. Choose **No** if your network team already provides these endpoints.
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
region), upload the package and `dial.yaml`, and run `./dial-install mirror` there first. `apply` then finds the images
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
       aws s3 cp s3://dial-storage-.../dial-install.tar.gz . && tar xzf dial-install.tar.gz && cd dial-install && ./dial-install apply
```

That CloudShell needs no internet: everything it needs was put in your installation's S3 bucket. When it is done it tells you to go back
to the ordinary CloudShell and run `./dial-install apply` once more to finish. `upgrade` and `add-ons` work the same way.

## A new CloudShell

CloudShell may delete your files (a VPC environment always does). Nothing is lost: `dial.yaml` and the progress of a command are kept in
your installation's S3 bucket. In a new CloudShell, unpack the installer and run the command you want; it finds your installation
and asks to use it.

## Running `apply` again

You never have to say whether the installation is new. `./dial-install apply` looks at AWS and decides:

1. **Nothing exists yet:** a new installation, as usual (it asks before creating anything).
2. **An installation was stopped in the middle** (logout, an error you fixed, the closed-network hand-over): it says so and carries on
   from where it stopped, with no questions. A stack CloudFormation is still creating is waited for.
3. **The installation is complete:** it says so and lists what you can do next (`status`, `upgrade`, `upgrade --with-infra`,
   `add-ons list`, `sleep` / `wake`, `uninstall`). It changes nothing.

## If CloudShell logs you out in the middle

CloudShell sessions last a limited time, and the installation can take longer. Nothing is lost: CloudFormation keeps creating what it was
asked to create. Open CloudShell again, go to the installer folder and run:

```
./dial-install apply --continue
```

It shows what is done and what is still running, waits for it, and carries on until everything is finished, without asking questions.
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
