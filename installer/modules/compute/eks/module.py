"""compute/eks - the Kubernetes cluster."""

from dial_install import config, infra
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail, ok, warn


def check(ctx):
    findings = []
    try:
        stack = infra.deployed_stack(ctx, "compute")
        cluster = ctx.existing_cluster()
        if not stack and not cluster:
            roles = ["cluster-role", "node-role", "ebs-csi-driver-role", "cluster-autoscaler-role"]
            if ctx.cfg["features"]["container_logs"]:
                roles.append("cloudwatch-logs-role")
            ctx.require_free_roles([f"{ctx.cluster_name}-{suffix}" for suffix in roles])
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("compute", error.message, error.hint)]
    if cluster and not stack:
        findings.append(fail("compute", f"an EKS cluster named {ctx.cluster_name} already exists outside this installer",
                             "Choose another `name` in dial.yaml."))
    else:
        findings.append(ok("compute", f"EKS cluster name {ctx.cluster_name} is available or owned by this installation"))

    if not ctx.cfg["kubernetes"]["public_endpoint"]:
        hint = "Run kubectl from the VPC or a connected network. Follow the installer instructions to continue there."
        if ctx.cfg["kubernetes"]["cni"] == "cilium":
            hint = ("Cilium needs the private API before workers start. After the control plane is ready, follow "
                    "the instructions to install Cilium from the VPC, then resume outside to create workers.")
        findings.append(warn("compute", "the cluster API will be private", hint))

    kube = ctx.cfg["kubernetes"]
    groups = ctx.cfg["sizing"]["node_groups"]
    current_cni = next((p.get("ParameterValue") for p in (stack or {}).get("Parameters", [])
                        if p["ParameterKey"] == "Cni"), None)
    if current_cni and current_cni != kube["cni"]:
        findings.append(fail("compute", f"the existing compute stack uses {current_cni}. Changing its CNI is unsupported.",
                             f"Keep kubernetes.cni set to {current_cni}."))
    version = ctx.release["addons"]["cluster_autoscaler"]["kubernetes"]
    if kube["version"] != version:
        findings.append(fail("compute", f"Cluster Autoscaler requires Kubernetes {version} for this release. "
                             f"kubernetes.version is {kube['version']}.",
                             f"Set kubernetes.version to {version} or choose a matching release."))
    if kube["cni"] == "cilium":
        if ctx.cfg["features"]["container_logs"]:
            findings.append(warn("compute", "features.container_logs enables a Container Insights webhook with Cilium.",
                                 "Verify that the control plane can reach the webhook or disable container_logs."))
        if groups["system"]["desired"] < 2:
            findings.append(warn("compute", "Cilium uses two Knative webhooks that need separate hosts.",
                                 "Keep two system nodes or verify the webhooks can run on different eligible nodes."))
        capacity = config.cilium_node_capacity(kube)
        maximum = sum(g["max"] for g in groups.values())
        if maximum > capacity:
            findings.append(warn("compute", f"kubernetes.pod_cidr can serve {capacity} nodes. "
                                 f"Combined node group limits permit {maximum}.",
                                 "Allow a larger pod range before installation if you expect to reach those limits."))

    types = sorted({g["instance_type"] for g in groups.values()})
    offered = ctx.cloud.aws_json("ec2", "describe-instance-type-offerings", "--location-type", "region",
                                 "--filters", f"Name=instance-type,Values={','.join(types)}", check=False)
    if offered is None:
        findings.append(warn("compute", "could not verify instance type availability"))
    else:
        found = {o["InstanceType"] for o in offered["InstanceTypeOfferings"]}
        missing = [t for t in types if t not in found]
        if missing:
            findings.append(fail("compute", f"instance type(s) not offered in {ctx.region}: {', '.join(missing)}",
                                 "Choose other types under sizing.node_groups.<group>.instance_type."))
        else:
            findings.append(ok("compute", f"instance types available: {', '.join(types)}"))
    return findings


def parameters(ctx):
    net = ctx.outputs["network"]
    groups = ctx.cfg["sizing"]["node_groups"]
    params = {
        "ClusterName": ctx.cluster_name,
        "KubernetesVersion": ctx.cfg["kubernetes"]["version"],
        "PrivateSubnet1Id": net["PrivateSubnet1Id"],
        "PrivateSubnet2Id": net["PrivateSubnet2Id"],
        "CoreNodeDiskSize": groups["core"]["disk_gb"],
        "EnableContainerLogs": str(ctx.cfg["features"]["container_logs"]).lower(),
        "Cni": ctx.cfg["kubernetes"]["cni"],
    }
    # With no override, cloudformation deploy uses the template default on create
    # and keeps the previous parameter on update, including pre-existing public APIs.
    if not ctx.cache.get("preserve_public_endpoint"):
        params["PublicEndpoint"] = str(ctx.cfg["kubernetes"]["public_endpoint"]).lower()
    for group, prefix in (("core", "Core"), ("dynamic", "Dynamic"), ("system", "System")):
        params[f"{prefix}NodeInstanceType"] = groups[group]["instance_type"]
        params[f"{prefix}NodeMinSize"] = groups[group]["min"]
        params[f"{prefix}NodeMaxSize"] = groups[group]["max"]
        params[f"{prefix}NodeDesiredSize"] = groups[group]["desired"]
    return params


def deploy_phases(ctx):
    """Finish the control plane, endpoint ingress and any Cilium install before starting workers."""
    use_cilium = ctx.cfg["kubernetes"]["cni"] == "cilium"
    managed = ctx.cfg["network"]["create_vpc_endpoints"]
    plan = ctx.cache.get("endpoint_plan")
    if plan and not plan.managed_interfaces and "cognito-idp" not in plan.owned:
        managed = False  # No interface uses the installation's endpoint security group.
    final = {"parameters": {"Phase": "final"}}
    if not (use_cilium or managed):
        return [final]

    compute = infra.settled_stack(ctx, "compute")
    if managed:
        links = infra.settled_stack(ctx, "links")
        previous = {p["ParameterKey"]: p["ParameterValue"] for p in (links or {}).get("Parameters", [])}
        group = ctx.outputs["network"]["VPCESecurityGroupId"]
        if previous.get("VPCESecurityGroupId"):
            # Existing installations keep the same rule in links, with no revoke/recreate window.
            outputs = {o["OutputKey"]: o["OutputValue"] for o in (compute or {}).get("Outputs", [])}
            if (previous["VPCESecurityGroupId"] != group or not outputs.get("ClusterSecurityGroupId")
                    or previous.get("ClusterSecurityGroupId") != outputs["ClusterSecurityGroupId"]):
                raise InstallerError(f"Endpoint ingress in {ctx.stack_name('links')} does not match the network and cluster.")
        else:
            final["parameters"]["VPCESecurityGroupId"] = group

    # Reverting a final stack to bootstrap would delete its node groups. Older stacks without Phase are final.
    if compute:
        phase = next((p.get("ParameterValue") for p in compute.get("Parameters", []) if p["ParameterKey"] == "Phase"), "final")
        if phase == "final":
            return [final]
        if phase != "bootstrap":
            raise InstallerError(f"Unknown deployment phase for stack {ctx.stack_name('compute')}.")
    bootstrap = {"parameters": {**final["parameters"], "Phase": "bootstrap"}}
    return [bootstrap, final]

