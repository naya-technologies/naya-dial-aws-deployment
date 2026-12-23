# Removing an installation

```
./dial-install uninstall              # shows what will be removed, asks you to type the installation name
./dial-install uninstall --dry-run    # prints the commands, changes nothing
./dial-install uninstall -y           # no question (scripts)
```

Options: `--keep-images` keeps the mirrored product images in your ECR (the next installation is faster),
`--keep-secret` keeps the Secrets Manager secret, `--keep-snapshot` keeps the final database snapshot.
**The database and everything stored in it is deleted.** The command is safe to run again; it continues.

What it does, in this order:

1. Reports DIAL X license usage and checks the ownership of the private Knative zone. A missing
   license or unreadable usage is reported separately from zero usage.
   If ownership is verified, the installer removes the zone while the gateway target is still identifiable.
2. Removes the ingresses and the Istio gateway while the load balancer controller still runs, waits until the
   load balancers are gone, then uninstalls the Helm releases and deletes the volumes and namespaces.
   A database stopped by the sleep state machine is started first (AWS cannot delete a stopped database). The sleep / wake control
   (`<name>-sleep-wake` and `<name>-sleep-wake-artifacts`) is removed after the workloads.
   Installed add-ons are uninstalled first, and the node groups of add-ons that have one (CloudFormation stacks `<name>-addon-<id>`) are deleted right after the workloads.
3. Turns off the database deletion protection.
4. Deletes the independent stacks together, then removes load balancers, target groups and security groups left
   behind, then `endpoints`, `network` and `storage` (emptying the bucket and the repositories first).
5. Deletes the disks (EBS volumes) the cluster left behind, the mirrored images, the log groups, the final database snapshot and the secret (unless kept).
6. Checks that nothing of the installation is left and lists what is, exiting with an error if something is.

An infrastructure stack must have a revision tag and the matching `dial-install:installation=<name>` tag.
Mirrored repositories are selected by installation tag. A failed cleanup of controller-owned load balancers,
target groups or security groups stops the command before it deletes the network stack. Resolve the
reported error, then resume with the same installation name and configuration.

## Secret deletion

The installer requests immediate deletion of the secret identified by `secrets.arn` once.
During the final check it polls Secrets Manager every five seconds for up to two minutes.
If the secret is still present, the command exits with a nonzero status and lists it.
Use `./dial-install uninstall --dry-run` to recheck without deleting anything or waiting.

The operator needs `secretsmanager:DeleteSecret` and `secretsmanager:DescribeSecret` on that ARN.
The dry run uses only `DescribeSecret` for this check. With `--keep-secret` the installer
skips both operations.

## License tiers

Return this environment's provisional tiers in DIAL Admin under **License
Management** before uninstalling. The installer reports usage for the first active DIAL X license in this Region.
DIAL's license checkouts are provisional: removing DIAL stops their renewal and AWS returns the units by itself (it can take days until the numbers show it).
Units that stay counted are perpetual checkouts, which cannot be returned through the API (ask the AWS Marketplace seller).

## Removing just one add-on

`./dial-install add-ons remove <id>` removes an add-on and everything it created (registration in DIAL Core, Helm release, node group, image repositories), and leaves the rest running. See [ADDONS.md](ADDONS.md).

## Doing it by hand

The same procedure, if you cannot run the command. Replace `<name>` with the `name:` from `dial.yaml`. If you installed add-ons, first run `helm uninstall dial-addon-<id> -n dial` for each, and delete the CloudFormation stacks `<name>-addon-<id>` (node groups) before any other stack.

### 1. Verify ownership and remove the private Knative zone

Confirm the installation, VPC, Region and cluster tags before deleting anything. For
`dial.knative.<name>.internal`, check the zone's creator, all VPC associations and the wildcard CNAME
against the installation's Istio load balancer. Check Route 53 Profiles separately if you use them.
Leave externally managed zones and records for their owner. Stop if the evidence is ambiguous.
For an installer-owned zone with no other consumers, remove its application record and then the zone.

### 2. Remove the load balancers and the application

Do this while the cluster still runs. The AWS Load Balancer Controller removes the load balancers it created only while it
exists; if you delete the application first, load balancers stay behind and block the network.

```
kubectl --context dial-<name> -n dial delete ingress --all
kubectl --context dial-<name> -n istio-system delete svc istio-ingressgateway
# Wait for this installation's verified load balancer ARNs to disappear.
aws elbv2 describe-load-balancers --query 'LoadBalancers[].LoadBalancerArn' --region <region>

helm --kube-context dial-<name> uninstall dial -n dial
helm --kube-context dial-<name> uninstall cluster-autoscaler -n kube-system
helm --kube-context dial-<name> uninstall dial-cluster-base -n kube-system
kubectl --context dial-<name> -n dial delete pvc --all
```

### 3. Turn off database deletion protection

```
aws rds modify-db-cluster --db-cluster-identifier <name>-db --no-deletion-protection --apply-immediately --region <region>
```

### 4. Delete the stacks

The stacks do not depend on each other in CloudFormation, so these can be deleted at the same time:
`<name>-identity`, `<name>-iam`, `<name>-database`, `<name>-cache`, `<name>-links`, `<name>-compute`.
When `compute` is gone, delete `<name>-endpoints`, then `<name>-network`, then `<name>-storage`.

```
aws cloudformation delete-stack --stack-name <name>-compute --region <region>
aws cloudformation wait stack-delete-complete --stack-name <name>-compute --region <region>
```

If network deletion fails, inspect the failing resource and the controller tags. Confirm the cluster
and ingress group, gateway service or backend security group before removing an orphan. A VPC ID
or a `k8s-*` name alone cannot establish ownership.

### 5. Things the stacks leave behind

| What | Why | Remove with |
|---|---|---|
| Product images in ECR (`naya-technologies-by-epam/*`) | Created by `apply`, not by a stack. They cost storage. Keep them to make the next installation faster. | `aws ecr delete-repository --repository-name <repo> --force` |
| The storage bucket | `DeletionPolicy: Retain` (customer data). | Empty it, then `aws s3api delete-bucket` |
| The installation secret | Use the original ARN from `secrets.arn` only if the secret is dedicated to this installation. | `aws secretsmanager delete-secret --secret-id <secret-arn> --force-delete-without-recovery` |
| Final database snapshot | Kept by the database stack. | `aws rds delete-db-cluster-snapshot` |
| CloudWatch log groups | EKS and RDS create them. | `aws logs delete-log-group` |
| AWS License Manager service-linked role | Shared by every product in the account; costs nothing. | Leave it. |

### 6. Check that nothing that costs money is left

EKS clusters, NAT gateways, Elastic IPs, VPC endpoints, load balancers, RDS clusters and snapshots, ElastiCache,
EBS volumes and snapshots, S3 buckets, ECR repositories, secrets, log groups.
