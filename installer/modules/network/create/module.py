"""network/create - a brand-new VPC."""

from dial_install import config, infra
from dial_install.endpoints import cognito_egress
from dial_install.errors import InstallerError
from dial_install.findings import ok, warn
from dial_install.network import pod_ip_warnings

# AWS default quotas; used only when Service Quotas cannot be read.
_QUOTAS = (
    ("ec2", "L-F678F1CE", "VPCs per Region", "describe-vpcs", "Vpcs"),
    ("ec2", "L-0263D0A3", "Elastic IPs per Region", "describe-addresses", "Addresses"),
)


def check(ctx):
    findings = []
    network = ctx.cfg["network"]
    public = network.get("public_subnets", True)
    layout = "NAT gateway, 2 public + 2 private subnets" if public else "2 private subnets only: no internet gateway, no NAT"
    findings.append(ok("network", f"will create a VPC {network['cidr']} ({layout})"))
    findings.append(cognito_egress(ctx))
    for cidr in network["subnet_cidrs"]["private"]:
        findings.extend(pod_ip_warnings(ctx, cidr, config.ipv4_cidr(cidr).num_addresses - config.AWS_RESERVED_IPS))
    if not public:
        findings.append(warn("network", "the new VPC has no way out; your organization's network must provide it",
                             "AWS services are reached through VPC endpoints. Anything without one, such as the Cognito sign-in "
                             "domain, must be reachable through your network."))
    for service, code, label, describe, key in _QUOTAS:
        quota = ctx.cloud.aws_json("service-quotas", "get-service-quota",
                                   "--service-code", service, "--quota-code", code, check=False)
        used = ctx.cloud.aws_json(service, describe, check=False)
        if not quota or used is None:
            findings.append(warn("network", f"could not verify the quota for {label}",
                                 "Make sure you have at least one free before applying."))
            continue
        limit, count = quota["Quota"]["Value"], len(used[key])
        if count >= limit:
            findings.append(warn("network", f"{label}: {count} of {limit} already used",
                                 "Request a quota increase in AWS Service Quotas, or free one."))
    return findings


def deploy_phases(ctx):
    if ctx.cache.get("new_subnet_zones") and infra.deployed_stack(ctx, "network"):
        raise InstallerError("The network stack appeared after subnet placement was planned. Run the command again.")
    return [{}]


def parameters(ctx):
    network = ctx.cfg["network"]
    subnets = network["subnet_cidrs"]
    cidrs = list(network["allowed_cidrs"]) + [""] * 5
    allowed = {"AllowedCidr": cidrs[0], **{f"AllowedCidr{n}": cidrs[n - 1] for n in range(2, 6)}}
    public = subnets.get("public") if network.get("public_subnets", True) else None
    return {
        "VPCCidr": network["cidr"],
        **({} if network.get("public_subnets", True) else {"PublicSubnets": "false"}),
        "PublicSubnet1Cidr": public[0] if public else "",
        "PublicSubnet2Cidr": public[1] if public else "",
        "PrivateSubnet1Cidr": subnets["private"][0],
        "PrivateSubnet2Cidr": subnets["private"][1],
        # Omission on update keeps the deployed parameters and legacy placements.
        **{f"Subnet{i}Zone": zone for i, zone in enumerate(ctx.cache.get("new_subnet_zones", []), 1)},
        **allowed,
    }


def finalize_outputs(ctx, raw):
    placement = "PublicSubnet" if ctx.cfg["network"]["exposure"] == "public" else "PrivateSubnet"
    raw = {"PublicSubnet1Id": "", "PublicSubnet2Id": "", **raw}       # absent without public subnets
    raw["PrivateRouteTableIds"] = raw.pop("PrivateRouteTableId")  # a single table shared by both subnets
    return {**raw, "AlbSubnetIds": f"{raw[placement + '1Id']},{raw[placement + '2Id']}"}
