"""compute/eks - the Kubernetes cluster."""

from dial_install import cilium, infra
from dial_install.errors import InstallerError
from dial_install.findings import fail, ok, warn


def check(ctx):
    findings = []
    stack = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name",
                               ctx.stack_name("compute"), check=False)
    cluster = ctx.existing_cluster()
    if cluster and not stack:
        findings.append(fail("compute", f"an EKS cluster named {ctx.cluster_name} already exists outside this installer",
                             "Choose another `name` in dial.yaml."))
    else:
        findings.append(ok("compute", f"EKS cluster name {ctx.cluster_name} is available or owned by this installation"))

    if not ctx.cfg["kubernetes"]["public_endpoint"]:
        hint = "Run kubectl from the VPC or a connected network. Follow the installer instructions to continue there."
        if ctx.cfg["kubernetes"]["cni"] == "cilium":
            hint = ("Cilium needs the private API before workers start. Run apply from a connected network with "
                    "access to AWS and the image registries. The later CloudShell handoff is too late for Cilium.")
        findings.append(warn("compute", "the cluster API will be private", hint))

    types = sorted({g["instance_type"] for g in ctx.cfg["sizing"]["node_groups"].values()})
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
    if use_cilium:
        bootstrap["after"] = cilium.install
    return [bootstrap, final]

