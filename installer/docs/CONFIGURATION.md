# Configuration reference (`dial.yaml`, apiVersion `dial/v1`)

`./dial-install init` writes this file. Only the settings below ever need to be edited. Anything not listed
has a safe default. The full machine-readable definition is [schema/dial.schema.json](../schema/dial.schema.json);
working examples are in [examples/](../examples/).

| Setting | Default | Meaning |
|---|---|---|
| `release` | `latest` | The DIAL release to install. Every component version comes from it (see [releases/README.md](../releases/README.md)). `./dial-install releases` lists the ones in this package; any release published in Marketplace also works. |
| `name` | required | Short name (2-21 lowercase letters, digits, dashes). Prefix of every stack and the cluster. |
| `aws.region` | required | Region to install into. |
| `aws.account_id` | none | Safety net: `check` fails if your credentials belong to another account. |
| `domain.base` | none | Base domain. Hosts become `<service>.<base>`. Required unless every host is listed. |
| `domain.hosts.<service>` | `<service>.<base>` | Full host name override for `chat`, `admin`, `core`, `themes`, `grafana`, `superset` and `flows-core` (only `/api` and `/auth` are public). Since 2026.12.4 the editor opens under Chat at `/flows`. Older releases still use `domain.hosts.flows`. |
| `domain.certificate_arn` | required | ISSUED ACM certificate covering every final host name. |
| `secrets.arn` | required | ARN of the Secrets Manager secret you created. |
| `network.provider` | `create` | `create`, `existing-vpc` or `shared-vpc` (RAM). |
| `network.cidr`, `network.subnet_cidrs` | `10.0.0.0/16` | For `create`. `init` asks for the range: /22 or larger, /24 with Cilium. Subnets are derived automatically unless you give `subnet_cidrs`. |
| `network.public_subnets` | `true` | For `create`. `false`: no public subnets, internet gateway or NAT. The load balancer is internal, AWS services are reached through VPC endpoints, and your own network must provide any other way out (including the Cognito sign-in domain). |
| `network.vpc_id`, `network.subnets.private/public` | none | For existing/shared VPCs. Two subnets in two zones each. |
| `network.exposure` | `internal` | Load balancer scheme: `internal` or `public`. |
| `network.allowed_cidrs` | `[0.0.0.0/0]` | Up to 5 source networks allowed to reach the load balancer (HTTPS, and HTTP for the redirect). |
| `network.create_vpc_endpoints` | `true` for `create`, otherwise `false` | In your existing VPC, `true` reuses compatible customer endpoints and creates only the missing ones. Choose `false` when the network owner provides all connectivity. A new VPC without public subnets requires endpoints. A shared VPC leaves them to its owner. See [network prerequisites](PREREQUISITES.md#your-own-vpc-optional). |
| `identity.provider` | `cognito` | `cognito` or `cognito-saml`. |
| `identity.saml.*` | none | SAML uses `provider_name`, `metadata_url` (HTTPS) and `group_mapping`. Set `idp_signout` only if your IdP supports single logout. |
| `identity.saml.group_mapping` | none | Map one or more DIAL levels to distinct external group names. See [SAML groups](#saml-groups). |
| `identity.groups.user`, `.developer` | `user`, `developer` | Cognito groups for regular users and developers. The installer always uses `FULL_ADMIN` for the first administrator, `admin@dial.ai`. An explicit `identity.groups.admin` in an older config is accepted as a legacy DIAL Admin role. |
| `identity.self_registration` | `false` | Let users sign themselves up. |
| `database.min_capacity`, `max_capacity` | `1`, `128` | Lower and upper bounds for Aurora Serverless v2 in ACU. |
| `database.auth` | `password` | How DIAL Admin signs in to the database: `password` or `iam` (its IAM role: no password, short-lived tokens). The Deployment Manager and Superset still use the password. |
| `database.iam_user` | `dial_admin_iam` | PostgreSQL role used with `auth: iam`. |
| `database.core_bootstrap` | from the chart | Override the chart bootstrap method. `jdbc` uses a Core image that includes `LicensingDatabaseBootstrap` and runs Flyway before Helm. |
| `database.bootstrap_image` | from the chart | Image with `psql` when the installer uses the legacy bootstrap. |
| `database.backup_retention_days` | `7` | Days automated backups are kept (1-35). |
| `database.deletion_protection` | `true` | The database cannot be deleted while enabled. |
| `database.engine_version` | from the release | Aurora PostgreSQL version, e.g. `"17.9"` in 2026.12.5. Keep quotes around the version. `check` verifies regional availability. |
| `kubernetes.version` | from the release | EKS version. |
| `kubernetes.cni` | `vpc-cni` | Network plugin. `cilium` uses an overlay network (see below). Choose it before the first installation; it cannot be changed later. |
| `kubernetes.pod_cidr` | `100.96.0.0/18` | Only with `cilium`: the pod range (one /24 per node). It must not overlap the VPC or any network you connect to. |
| `kubernetes.public_endpoint` | `false` for new clusters | Finish installation from the VPC or a connected network. Set `true` to enable public API access. Omitting the field on an existing stack keeps its current setting. The application load balancer has a separate setting. |
| `kubernetes.admin_arns` | `[]` | IAM users/roles that get cluster-admin in addition to whoever installs. Later: `./dial-install grant-access <arn>`. |
| `tags` | `{}` | Tags added to every AWS resource the installer creates (cost center, owner, ...). |
| `sizing.node_groups.<group>` | 2 workers per group | Override `instance_type`, `min`, `desired`, `max` and, for `core` only, `disk_gb`. See [capacity settings](#network-and-capacity-validation). |
| `registry.source` | from `installer.yaml` | OCI host and path for the product chart and images. Separate infrastructure sources come from the release image list. |
| `registry.provider` | `ecr-mirror` | `ecr-mirror` copies selected images into your ECR. With `public`, pods pull directly from Marketplace (including Istio and Knative) or ECR Public (RAG). Cilium, Cluster Autoscaler and the MCP proxy bases used by BuildKit still use your ECR when selected. |
| `features.analytics` | `true` | Superset, Grafana, InfluxDB. |
| `features.deployment_manager` | `true` | The application deployment manager. |
| `features.user_management` | `true` for new installations since 2026.12.1 | Enables the user registry and admission checks. Upgrades keep the installed setting when omitted. Register approved users before enabling this on a running installation. |
| `features.desktop_app` | `false` | Support the DIAL Desktop application: `apply` creates its Cognito app client (public, no secret, authorization code flow, callbacks `nayadial://auth/callback` and `nayadial://auth/logout`, refresh token 30 days) and the chat is told its id (`/config.js` then contains `desktop.cognitoClientId`). Turning it on for an installed environment needs `./dial-install upgrade --with-infra`. See below. |
| `power.schedule` | none | Sleep and wake automatically: `sleep`, `wake` (HH:MM), `days` (default `SUN-THU`), `timezone` (default `Asia/Jerusalem`). Without it the state machines `<name>-sleep` and `<name>-wake` exist and are started by hand. `power.enabled: false`: no sleep / wake control. `power.lambda_network`: `auto` (default), `vpc` or `public`, where its worker runs. See [SLEEP_WAKE.md](SLEEP_WAKE.md). |
| `features.container_logs` | `true` | Send container logs and metrics to CloudWatch (Container Insights). |

Every new EKS cluster gets the `cluster-autoscaler` Helm release in `kube-system`. It runs on a core
node and manages only `dynamic`. The default `min: 3, desired: 3, max: 3` keeps the group at three nodes.
You can raise the group's maximum later without installing the controller again. Adopted legacy clusters
lack the required role and discovery tags and skip this installation.

Edits to this file take effect on the next `apply` (infrastructure) or `upgrade` (platform settings).
Changing `name`, the VPC or the region of an installed environment is not supported; install a new one.

Optional products are not configured in this file: see [ADDONS.md](ADDONS.md) (`./dial-install add-ons`).

## Outbound access

Core uses the S3 endpoint in the installation region for the deployment bucket. Realtime Analytics
starts without downloading a topic classifier from Hugging Face. Event collection and InfluxDB
reporting remain enabled. Automatic topic labels are unavailable in this configuration.

## SAML groups

Choose SAML in `dial-install init` and enter each trusted group name exactly as the identity provider sends it.
Leave unused levels blank. A SAML installation needs at least one explicit mapping.

```yaml
identity:
  provider: cognito-saml
  self_registration: false
  saml:
    provider_name: CorporateIdP
    metadata_url: https://idp.example.org/metadata.xml
    group_mapping:
      user: DIAL-Users
      developer: DIAL-Studio
      admin: DIAL-Admins
```

Use a stable NameID and the `Email`, `FullName` and `GroupName` attributes. Send multiple groups as
separate SAML values. Include the attribute in every assertion and send the literal string `[]` when
the last membership is removed. A missing or blank value can leave an earlier Cognito attribute intact.
An OAuth refresh reads the stored attributes. Verify revocation with a fresh IdP sign-in.
Check the encoded group list for the largest user profile. Cognito limits each
[mapped attribute](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html)
to 2,048 characters, including delimiters and encoded characters.

For the configured SAML provider, the pre-token trigger includes each distinct original group name
in `cognito:groups` in both ID and access tokens. Each exact match in `group_mapping` adds the
corresponding DIAL role once. For example, mapping `Engineering` to the developer level gives the
user both `Engineering` and `developer` with the default DIAL group names.

**Review the groups released by the IdP.** A group named `admin`, `FULL_ADMIN` or `ConfigAdmin` can
grant permissions directly even without an explicit mapping. Only trusted administrators should
control group membership. The admin level maps to `FULL_ADMIN`. Native users keep their
existing memberships. Linked or ambiguous identities are rejected. Registration in DIAL User Management
and the assignment of a license tier remain separate steps.

The SAML trigger uses Cognito event version 2 and requires Essentials or Plus. It removes the
`aws.cognito.signin.user.admin` scope so an access token cannot be used to edit mapped attributes.
Review any integration that uses Cognito self-service profile APIs before upgrading. A Cognito-only
installation has no SAML trigger. See the [upgrade procedure](UPGRADE.md#release-2026121).

## Models

DIAL registers one model with the stable id **`default.model`** and the display name **System Default Model**. Every
component refers to that id; which Bedrock model answers is decided only by its endpoint, so you can change the model
in one place without touching anything else.

The model is defined in `installer.yaml` under `models:`

| Key | Meaning |
|---|---|
| `key` | The model id inside DIAL. Keep `default.model`. |
| `display_name` | Name shown to users. |
| `bedrock_model_id` | The Bedrock model, without the inference-profile prefix (for example `anthropic.claude-sonnet-5-5`). |
| `topics` | Optional topics (DIAL Core calls them `descriptionKeywords`). `hidden` keeps the model out of the model list and the catalog of the chat UI; it still works when named directly. The default model is hidden. |
| `features` | Optional DIAL Core model features, for example `temperatureSupported: false` (the default model needs it: Claude Sonnet 5 rejects the `temperature` parameter, and the chat UI then does not send it). |
| `inference_profile` | `global`, `us`, `eu`, `apac`, `auto` (from the region) or `none` (use `bedrock_model_id` exactly as written). Default `auto`. |

The endpoint DIAL calls is `.../openai/deployments/<inference_profile>.<bedrock_model_id>/chat/completions`.
With the shipped defaults that is `global.anthropic.claude-sonnet-5-5`. Enable access to that model in the Amazon Bedrock
console of your account and region; the adapter's IAM role already allows Bedrock.

On first import DIAL Admin generates an adapter ID and uses it as the display name. To give it a friendly label,
sign in as **FULL_ADMIN**, open **Adapters** and select the entry for the internal Bedrock endpoint
(`http://dial-bedrock.dial.svc.cluster.local/openai/deployments/` with the default release and namespace).
Set **Display name** to **AWS Private Bedrock** and save. This is optional. Keep the ID and endpoint unchanged.
The installer leaves adapter names alone on both installation and upgrade.

To use another model, change `bedrock_model_id` (and `inference_profile` if needed) and run `./dial-install upgrade`.

## Application types (Agent Builder)

DIAL Core offers application types (application runners) that people use to create applications. The installer registers them in
`installer.yaml` under `application_types:`. Today there is one, **Agent Builder** (QuickApps, id
`https://mydial.epam.com/custom_application_schemas/quickapps2`); its display name, endpoints and options are generated from the
entry (`display_name`, `component`, `deployment`, `configuration_endpoint`, `append_properties_header`, `assistant_attachments`).
Change `display_name` and run `./dial-install upgrade` to rename it. Keep the `id`: existing applications refer to it.

## Cilium (overlay network)

```
kubernetes:
  cni: cilium
```

What changes: pods get addresses from `kubernetes.pod_cidr` instead of the VPC, so the VPC cannot route to them.
The installer therefore creates the cluster in two steps (control plane, then Cilium, then the nodes), points the load
balancers at the nodes (NodePort services, `target-type: instance`), runs the webhooks that the control plane calls with
host networking, keeps two system nodes, and leaves Container Insights off.

With Cilium selected, the installer copies the agent and operator from ECR Public to your ECR before starting workers.
Overriding the system instance type alone preserves the Cilium defaults. Keep two system nodes for
the Knative webhooks. The pod pool must cover the total desired node count at one block per node.
Allow extra blocks for scaling and replacements. Check the printed instructions for the
[private cluster handoff](INSTALL.md#continuing-with-a-private-cluster-api).
The installer package includes the Cilium chart. See [image prerequisites](PREREQUISITES.md).

## Network and capacity validation

Installer 2.2.6 proposes the following EKS workers for both network plugins.
The optional AI RAG add-on has [separate worker settings](ADDONS.md).

| Group | EC2 instance type | Minimum | Desired | Maximum |
|---|---|---:|---:|---:|
| Core | `m6i.2xlarge` | 2 | 2 | 2 |
| Dynamic | `m6i.2xlarge` | 2 | 2 | 2 |
| System | `m6i.xlarge` | 2 | 2 | 2 |

The core disk defaults to 200 GiB per worker. Set `min <= desired <= max` for each group.
Equal bounds fix the group size. To let the autoscaler grow the dynamic group, increase its
`max` and check subnet capacity. Review the resolved settings with `./dial-install plan`.

- For a new VPC, use IPv4 and a prefix between /16 and /22 with VPC CNI or between /16 and /24 with Cilium.
  Keep the VPC, the EKS service range `172.20.0.0/16` and the Cilium pod pool separate.
  Check connectivity with any peered networks separately. Endpoint interfaces and initial workers
  need spare IPs in addition to the EKS control plane. Keep headroom for replacements and scaling.
- Use a Kubernetes version compatible with the release's Cluster Autoscaler. Keep the core and system
  groups running. With sleep/wake enabled, all groups must start with a nonzero desired size.
- Set Aurora minimum capacity no higher than maximum capacity, in half-unit increments. Check that
  the selected engine version supports the requested range in the installation region.

## Existing resources

`check` and `plan` verify the installation's stack tags, fixed resource names and the tags of images
that will be mirrored. A name collision outside an owned stack requires review. An existing matching
image can be reused. A different digest under the same destination tag blocks copying.
If the installer still owns the endpoints stack, keep `network.create_vpc_endpoints: true`.
Changing this flag does not transfer those resources to another owner.

## DIAL Desktop application

```
features:
  desktop_app: true
```

The desktop application signs in through Cognito with its own app client, `dial-x-desktop`: a public client (no secret), authorization
code only, scopes `openid email profile`, the same identity providers as the chat client (so SAML works too), and the custom-scheme
callbacks above. The installer creates it with the rest of the sign-in stack and gives its id to the chat (`APP_COGNITO_DESKTOP_CLIENT_ID`).
Nothing else changes: no secret, no host name, no DNS record.

DIAL Core does not restrict the audience of the tokens it accepts in this installation (its Cognito provider has no `audiences` setting), so the
new client needs no change there. The Cognito Hosted UI created by the installer is the classic one, so no managed-login style is needed.

### The connection file

At the end of `apply` and `upgrade`, and again whenever you run `./dial-install status`, the installer writes **`<name>.dialx.json`** next to `dial.yaml`, replacing
the old one, and prints its path and content. Your users import this one file in DIAL X Desktop (New connection, Import file, Save, then click the
connection to sign in); they type no address or id. It holds the addresses of core, chat, admin and flows, the Cognito region, user pool, domain and
Desktop client id, and the id of the managed chat application. It contains no secret, but it lists where your environment is: share it with your users, do not publish it.

Before it is handed over the installer checks it, and stops with the name of the check that failed (and deletes the file): `file-format` (valid JSON,
under 64 KB, all values text), `urls-https`, `no-secrets`, `servers-answer`, `chat-config-has-client` (the chat's `/config.js` contains the Desktop
client id, which proves the chat picked up the setting) and `cognito-authorize` (Cognito's sign-in page accepts the client). Checks that need
your DNS records show `[WAIT]` while the records do not exist yet; create them and run `./dial-install status` to check again.
