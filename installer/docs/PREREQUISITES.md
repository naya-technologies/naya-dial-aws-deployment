# Prerequisites

Collect these before you start. `./dial-install check` verifies every item it can.

## AWS account

- An AWS account and region where you may create: VPC, EKS, IAM roles, RDS/Aurora, ElastiCache,
  S3, ECR, Cognito, CloudFormation stacks and a Route 53 private hosted zone.
  The simplest way is an administrator-level IAM user or role for the duration of the installation.
- An **active AWS Marketplace subscription** to the DIAL product in this account. The platform chart is
  pulled from the Marketplace container registry.
- The installer role must be able to call `license-manager:ListReceivedLicenses` and
  `license-manager:GetLicenseUsage` in the installation Region. The installer looks for the first active
  DIAL X grant there, as Core does. A zero consumed count is valid. If the license is missing, check
  visibility in License Manager and confirm that the license is available in that Region before installing.
  The installer never checks out seats. Check the workload role separately after installation.
- Service quotas: at least one free VPC and one free Elastic IP in the region (when the installer creates the network).
- **Amazon Bedrock model access** for the models you want to offer (enable them in the Bedrock console).

## Network access of the machine that runs the installer

The package includes the Istio and Knative manifests and the Cilium and Cluster Autoscaler charts.
The installer needs AWS service endpoints and access to the selected image registries below. A private ECR
endpoint alone cannot serve ECR Public images. Run the copy step on a machine with access to the source registry.

- **Package `dial-install-<version>-offline-<arch>.tar.gz`** also contains `kubectl`, `helm` and `crane`: use it when the machine
  has no internet access. `./dial-install install-tools` is not needed.
- **Package `dial-install-<version>.tar.gz`** (small) expects those three tools on the machine; `install-tools` downloads them
  from their official sites. AWS CloudShell is a good place for it.

## Container images

For 2026.12.5 the default installation copies 37 image variants from AWS Marketplace into your ECR.
Chat, QuickApps and the Flow Builder backend use the new tag. Keep the other 34 references as listed.
These include both Istio images and all seven Knative images. The Knative autoscaler is part of Knative in every profile.

New clusters also need access from the installer to `public.ecr.aws/e8r1u6x9` for Cluster Autoscaler.
All images below use the tag `2026.12.1`. Pulls are anonymous.

| Selection | Additional repositories |
|---|---|
| New EKS cluster, including fixed node counts | `naya-dial-cluster-autoscaler` |
| `kubernetes.cni: cilium` | `naya-dial-cilium`, `naya-dial-cilium-operator` |
| Separate `ai-rag` add-on | `naya-dial-ai-rag` |

- Your installation identity needs `ecr:GetAuthorizationToken`, read access to the source repositories
  and permission to read back the destination. Read operations include `ecr:BatchGetImage`,
  `ecr:GetDownloadUrlForLayer` and `ecr:BatchCheckLayerAvailability`.
- The installer checks image digests against the release catalog. The RAG add-on has its own digest.
- Your own ECR requires `ecr:DescribeRepositories`, `ecr:CreateRepository`, `ecr:TagResource`,
  `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload` and `ecr:PutImage`.
- With `registry.provider: public`, pods pull Marketplace images directly, including Istio and Knative.
  The installer still copies the selected Cilium and Cluster Autoscaler images to your ECR, along with
  the two MCP proxy bases when Deployment Manager is enabled. RAG pods pull directly from ECR Public
  in this mode. Use `ecr-mirror` for nodes without internet access.

## Add-ons (optional)

Add-ons (`./dial-install add-ons`, see [ADDONS.md](ADDONS.md)) come from Naya's registry, not from the Marketplace. For them:

- the machine that runs the installer must reach that registry. A public one (Amazon ECR Public, `public.ecr.aws`) needs no account or login; for a private one your AWS account must be allowed to pull (`ecr:GetAuthorizationToken` for you; Naya allows your account on its side);
- with `registry.provider: ecr-mirror`, grant the ECR permissions listed above for copying images to your registry.
  For direct public pulls the nodes must reach ECR Public.
- an add-on that has its own nodes (AI RAG) creates a CloudFormation stack with a node group: `cloudformation:*` on that stack, `eks:*Nodegroup*`, and EC2 quota
  for its instance type (for the default, 4 vCPU of On-Demand standard instances).

For the Bedrock Guardrail interceptor (`bedrock-guardrail`): a published Amazon Bedrock guardrail in your account, `bedrock:GetGuardrail` for you
(the installer checks it), and permission to create an IAM role through CloudFormation (`iam:CreateRole`, `iam:PutRolePolicy`, `iam:DeleteRole`,
`iam:DeleteRolePolicy`, `iam:GetRole`).

## Users and groups

The installer creates the Cognito groups and the first administrator: `cognito-idp:CreateGroup`, `ListGroups`, `ListUsersInGroup`,
`AdminGetUser`, `AdminCreateUser`, `AdminAddUserToGroup` (covered by `AdministratorAccess`).

For SAML, use a pool with the Essentials or Plus tier and a trusted HTTPS metadata URL that Cognito can fetch.
The installer needs `cognito-idp:DescribeUserPool` for an existing pool and permission to deploy the pre-token
Lambda, its execution role, invoke permission and log group. See [SAML groups](CONFIGURATION.md#saml-groups).

## Sleep / wake

Created with every installation: your user needs to create Lambda functions, Step Functions state machines, a DynamoDB table, S3 buckets,
EventBridge Scheduler schedules, SQS queues, IAM roles and an EKS access entry through CloudFormation (`AdministratorAccess` while you install covers it).

## Database sign-in with the IAM role (optional)

With `database.auth: iam`, the installer creates the PostgreSQL role for DIAL
Admin in a short Job inside the cluster. The Job uses the master password from
your secret. DIAL Admin then signs in with IAM.

With JDBC bootstrap, publish the Flyway-enabled Core image selected by the chart.
Older releases and explicit legacy mode use the PostgreSQL client image pinned
in the release manifest. Set `database.bootstrap_image` to override that legacy
image if needed.

## Domain and certificate

- A domain you control, for example `dial.example.com`. DIAL uses these host names (you can rename any of them):
  `chat`, `admin`, `core`, `themes`, `grafana`, `superset`, `flows-core` under that domain (a wildcard certificate `*.<domain>` covers all of them).
  Flow Builder opens at `https://chat.<domain>/flows`.
- An **ACM certificate in the same account and region**, status **ISSUED**, that covers every host name.
  A wildcard such as `*.dial.example.com` covers all default names.

## The secret

Create one Secrets Manager secret. `./dial-install init` prepares the file and prints the exact command:

```
aws secretsmanager create-secret --name dial/<name> --secret-string file://dial-secrets.json --region <region>
```

Delete `dial-secrets.json` afterwards and keep the secret's ARN. **Never change its values once DIAL is
installed**; stored data would become unreadable.

## Your own VPC (optional)

Only if you choose `existing-vpc` or `shared-vpc`:

- DNS support and DNS hostnames enabled on the VPC.
- Two private subnets in two different Availability Zones. Aim for at least 64 free IP addresses per subnet.
  After allocating addresses for new interface endpoints, each cluster subnet still needs at least
  [six free addresses for a new EKS cluster](https://docs.aws.amazon.com/eks/latest/userguide/network-reqs.html).
  Reserve additional space for workers and pods.
- Identify both route tables, including an implicit association with the main table. With
  `network.create_vpc_endpoints: true`, the installer checks the S3 and DynamoDB routes independently
  for each distinct table. A customer gateway covering only the first table stays unchanged. The
  installer manages a gateway for the uncovered table only.
- For an existing VPC in your account, a customer interface with private DNS must be available in
  both selected zones and allow HTTPS from both private subnets or the cluster security group.
  The installer leaves interfaces without private DNS alone and provisions the missing private DNS path.
  A conflicting private zone, an inaccessible endpoint or an inconsistent route blocks installation.
  When all required endpoints are supplied, no endpoint stack is created. Uninstall removes only
  installer-managed endpoints. The VPC checks require read access to VPC attributes, subnets, route
  tables, prefix lists, endpoint services, endpoints, security groups, CloudFormation resources
  and Route 53 private zone associations. Verify actual TLS connectivity and endpoint policies separately.
- When the network team supplies connectivity, leave endpoint creation off. Each subnet needs a working egress
  path or working service endpoints. Check the actual endpoint policies, DNS, security groups and routes, including
  EKS Auth for Pod Identity, regional STS for workload roles, License Manager and the paths for ECR and S3.
  If a participant cannot inspect shared endpoints, resolve visibility and connectivity with the owner first.
- For an internet-facing load balancer: two public subnets with an internet gateway route.
- For a shared VPC: the AWS RAM share must be accepted in this account.

With private DNS on a customer-owned `cognito-idp` endpoint, the installer leaves the endpoint unchanged.
It warns and checks the regional API and Hosted UI separately from the shell running the preflight.
The pool domain may not exist until infrastructure creation. For existing and shared VPCs, the platform
stage of `apply` and `upgrade` probes both addresses from the cluster-connected shell using the deployed
domain. Each probe sends an unauthenticated HTTPS HEAD to `/` without following redirects. An HTTP
response, including a 4xx, confirms that the host answered over TLS. Probe failures are warnings.
Required Cognito API calls, including `DescribeUserPoolClient`, must still succeed.

For both VPC modes, allow controlled HTTPS to `cognito-idp.<region>.amazonaws.com` and
`<prefix>.auth.<region>.amazoncognito.com` from the components that use them. Browsers also need access to
the sign-in domain and, for SAML, the IdP. Test the regional API, JWKS discovery, sign-in and the server-side
OAuth exchange separately. A route entry alone cannot confirm an end-to-end connection. See
[Cognito interface endpoint limitations](https://docs.aws.amazon.com/cognito/latest/developerguide/vpc-interface-endpoints.html).

## Tools

`aws` (CLI v2), `kubectl`, `helm` 3.8+ and `crane` (image copy). In CloudShell the AWS CLI is preinstalled. For the
rest run `./dial-install install-tools`, which downloads SHA-256 verified copies into `~/.dial-install/bin`
(`crane` is also downloaded automatically when needed).
