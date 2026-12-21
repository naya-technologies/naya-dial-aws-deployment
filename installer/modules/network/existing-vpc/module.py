"""network/existing-vpc - bring your own VPC (including RAM-shared VPCs)."""

from dial_install import endpoints
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail, ok, warn
from dial_install.network import default_route, inspect_vpc, private_egress

MIN_FREE_IPS = 64


def check(ctx):
    try:
        return _check(ctx, inspect_vpc(ctx))
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("network", error.message, error.hint)]


def _check(ctx, vpc):
    network = ctx.cfg["network"]
    if network["provider"] == "existing-vpc" and vpc.owner != ctx.account_id():
        return [fail("network", f"VPC {vpc.id} belongs to another account.",
                     "Check your account or select shared-vpc for subnets shared through AWS RAM.")]
    findings = [ok("network", f"VPC {vpc.id} and subnet ownership verified across two Availability Zones")]
    for attribute in ("enableDnsSupport", "enableDnsHostnames"):
        data = ctx.cloud.aws_json("ec2", "describe-vpc-attribute", "--vpc-id", vpc.id, "--attribute", attribute)
        key = attribute[0].upper() + attribute[1:]
        if not data or not data.get(key, {}).get("Value"):
            findings.append(fail("network", f"VPC attribute {attribute} is off or unavailable",
                                 "EKS needs DNS support and DNS hostnames. Enable both on the VPC."))
    for subnet in vpc.private:
        sid = subnet["SubnetId"]
        free = subnet["AvailableIpAddressCount"]
        if not free:
            findings.append(fail("network", f"Private subnet {sid} has no free IP addresses."))
        elif free < MIN_FREE_IPS:
            findings.append(warn("network", f"private subnet {sid} has only {free} free IP addresses",
                                 f"Pods use VPC IPs. Aim for at least {MIN_FREE_IPS} free per subnet."))
        if default_route(vpc.tables[sid]) and not private_egress(vpc.tables[sid]):
            findings.append(fail("network", f"Private subnet {sid} has an inactive or unusable default route."))
    if network["exposure"] == "public":
        for subnet in vpc.public:
            sid = subnet["SubnetId"]
            route = default_route(vpc.tables[sid])
            if route.get("State") != "active" or not route.get("GatewayId", "").startswith("igw-"):
                findings.append(fail("network", f"Public subnet {sid} has no active internet gateway default route."))
    if any(f.level == "fail" for f in findings):
        return findings
    findings += endpoints.managed(vpc) if network["create_vpc_endpoints"] else endpoints.external(vpc)
    findings.append(endpoints.cognito_egress(ctx))
    return findings


def parameters(ctx):
    network = ctx.cfg["network"]
    cidrs = list(network["allowed_cidrs"]) + [""] * 5
    allowed = {"AllowedCidr": cidrs[0], **{f"AllowedCidr{n}": cidrs[n - 1] for n in range(2, 6)}}
    return {"VPCId": network["vpc_id"], **allowed}


def finalize_outputs(ctx, raw):
    vpc = inspect_vpc(ctx)
    private = [s["SubnetId"] for s in vpc.private]
    public = [s["SubnetId"] for s in vpc.public]
    return {
        **raw,
        "VPCId": vpc.id,
        "PrivateSubnet1Id": private[0],
        "PrivateSubnet2Id": private[1],
        "PublicSubnet1Id": public[0] if public else "",
        "PublicSubnet2Id": public[1] if public else "",
        "PrivateRouteTableIds": ",".join(vpc.route_table_ids),
        "AlbSubnetIds": ",".join(public if ctx.cfg["network"]["exposure"] == "public" else private),
    }
