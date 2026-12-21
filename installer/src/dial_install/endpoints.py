"""Regional endpoint availability, stack ownership and reachability in customer VPCs."""

from __future__ import annotations

from ipaddress import ip_network

from . import infra
from .context import Context
from .errors import InstallerError
from .findings import fail, ok, warn
from .network import Vpc, private_egress

GATEWAYS = ("s3", "dynamodb")
INTERFACES = ("ec2", "ecr.api", "ecr.dkr", "rds", "autoscaling", "sts", "eks", "eks-auth",
              "elasticloadbalancing", "logs", "bedrock", "bedrock-runtime", "secretsmanager", "kms", "license-manager")


def cognito_egress(ctx):
    prefix = ctx.cfg["identity"].get("hosted_ui_domain_prefix") or f"dial-users-{ctx.account_id()}"
    return warn("network", "Cognito uses a user pool domain. Routes and AWS endpoints alone cannot verify login.",
                f"Verify DNS and controlled HTTPS from both subnets to cognito-idp.{ctx.region}.amazonaws.com "
                f"and {prefix}.auth.{ctx.region}.amazoncognito.com before installing.")


def _service(ctx, name):
    return name.removeprefix(f"com.amazonaws.{ctx.region}.")


def stack_outputs(ctx, slot):
    stack = infra.deployed_stack(ctx, slot) or {}
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def _managed_ids(ctx):
    """Only the physical resources of this installation can be updated on resume."""
    stack = infra.deployed_stack(ctx, "endpoints")
    if not stack:
        return {}
    name = ctx.stack_name("endpoints")
    tags = {t["Key"]: t["Value"] for t in stack.get("Tags", [])}
    if tags.get("dial-install:installation") != ctx.name:
        raise InstallerError(f"Cannot confirm that the existing endpoint stack {name} belongs to {ctx.name}.")
    if stack["StackStatus"].endswith("_IN_PROGRESS"):
        return None  # The set of physical resources can still change. Only deployment waits.
    data = ctx.cloud.aws_json("cloudformation", "describe-stack-resources", "--stack-name", name)
    if not data or "StackResources" not in data:
        raise InstallerError(f"Cannot read the endpoint resources of {name}.")
    return {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in data["StackResources"]
            if r["ResourceType"] == "AWS::EC2::VPCEndpoint" and r.get("PhysicalResourceId") and r["ResourceStatus"] != "DELETE_COMPLETE"}


def catalog(ctx: Context, zones: set[str] | None = None) -> dict:
    if "endpoint_services" not in ctx.cache:
        names = ",".join(f"com.amazonaws.{ctx.region}.{s}" for s in INTERFACES + GATEWAYS)
        data = ctx.cloud.aws_json("ec2", "describe-vpc-endpoint-services", "--filters", f"Name=service-name,Values={names}")
        services = {}
        for detail in (data or {}).get("ServiceDetails", []):
            name = _service(ctx, detail["ServiceName"])
            expected = "Interface" if name in INTERFACES else "Gateway"
            if any(t["ServiceType"] == expected for t in detail["ServiceType"]):
                services[name] = detail
        ctx.cache["endpoint_services"] = services
    services = ctx.cache["endpoint_services"]
    common = None
    for name in INTERFACES + GATEWAYS:
        detail = services.get(name)
        if not detail or (name in INTERFACES and not detail.get("PrivateDnsName")):
            raise InstallerError(f"Required VPC endpoint {name} is unavailable in {ctx.region} with the required type and DNS.")
        if name in INTERFACES:
            offered = set(detail.get("AvailabilityZones", []))
            if zones and zones - offered:
                raise InstallerError(f"VPC endpoint {name} is unavailable in {', '.join(sorted(zones - offered))}.",
                                     "Select private subnets in supported Availability Zones.")
            common = offered if common is None else common & offered
    if len(common) < 2:
        raise InstallerError(f"The required interface endpoints have fewer than two common Availability Zones in {ctx.region}.")
    return services


def _prefixes(vpc):
    if not any(r.get("DestinationPrefixListId") for t in vpc.private_tables.values() for r in t.get("Routes", [])):
        return {}
    data = vpc.ctx.cloud.aws_json("ec2", "describe-prefix-lists")
    prefixes = {_service(vpc.ctx, p["PrefixListName"]): p["PrefixListId"] for p in (data or {}).get("PrefixLists", [])}
    if not set(GATEWAYS) <= prefixes.keys():
        raise InstallerError(f"Cannot identify the regional S3 and DynamoDB prefix lists for {vpc.id}.")
    return prefixes


def _gateway_route(table, prefix):
    return next((r for r in table.get("Routes", []) if prefix and r.get("DestinationPrefixListId") == prefix), {})


def managed(vpc: Vpc):
    ctx = vpc.ctx
    if ctx.cfg["network"]["provider"] == "shared-vpc" or vpc.owner != ctx.account_id():
        raise InstallerError(f"Only the VPC owner can manage endpoints in {vpc.id}.",
                             "Have the network owner provide them and set network.create_vpc_endpoints: false.")
    services = catalog(ctx, {s["AvailabilityZone"] for s in vpc.private})
    owned = _managed_ids(ctx)
    if owned is None:
        ctx.cache["endpoints_changing"] = True
        return [warn("endpoints", f"{ctx.stack_name('endpoints')} is changing. Deployment will recheck its resources after it settles.")]
    existing = {}
    tables = set(vpc.route_table_ids)
    for endpoint in vpc.endpoints:
        service, eid = _service(ctx, endpoint["ServiceName"]), endpoint["VpcEndpointId"]
        if eid in owned.values():
            if endpoint.get("OwnerId") != vpc.owner or endpoint["State"] != "available":
                raise InstallerError(f"Managed endpoint {service} ({eid}) is {endpoint['State']} or has an unexpected owner.")
            if service in INTERFACES and not endpoint.get("PrivateDnsEnabled"):
                raise InstallerError(f"Managed endpoint {service} ({eid}) has private DNS disabled.")
            existing[service] = endpoint
        elif ((service in INTERFACES + ("cognito-idp",) and endpoint.get("PrivateDnsEnabled"))
              or (service in GATEWAYS and tables.intersection(endpoint.get("RouteTableIds", [])))):
            raise InstallerError(f"Endpoint {eid} for {service} conflicts with private DNS or the selected route tables.",
                                 "Resolve the conflict with the VPC owner. This installer cannot take over an external endpoint.")
    if set(owned.values()) - {e["VpcEndpointId"] for e in existing.values()}:
        raise InstallerError(f"Cannot verify the existing endpoint stack's resources in {vpc.id}.")
    for subnet in vpc.private:
        needed = sum(subnet["SubnetId"] not in existing.get(s, {}).get("SubnetIds", []) for s in INTERFACES)
        if subnet["AvailableIpAddressCount"] < needed:
            raise InstallerError(f"{subnet['SubnetId']} has too few free IP addresses for {needed} new interface endpoints.")

    prefixes = _prefixes(vpc)
    for service in GATEWAYS:
        for table in vpc.private_tables.values():
            route = _gateway_route(table, prefixes.get(service))
            gateway = existing.get(service, {})
            attached = table["RouteTableId"] in gateway.get("RouteTableIds", [])
            if route and (not attached or route.get("State") != "active" or route.get("GatewayId") != gateway["VpcEndpointId"]):
                raise InstallerError(f"{table['RouteTableId']} has a conflicting or inactive {service} route.")
            if not route and attached:
                raise InstallerError(f"{table['RouteTableId']} is missing its managed {service} gateway route.")

    zones = ctx.cloud.aws_json("route53", "list-hosted-zones-by-vpc", "--vpc-id", vpc.id, "--vpc-region", ctx.region)
    if not zones or "HostedZoneSummaries" not in zones:
        raise InstallerError(f"Cannot check private DNS zones in {vpc.id}.", "Check route53:ListHostedZonesByVPC access.")
    dns = {}
    for name in INTERFACES:
        service = services[name]
        for entry in [service, *service.get("PrivateDnsNames", [])]:
            dns[entry["PrivateDnsName"].lower().lstrip("*.").rstrip(".")] = name
    dns[f"cognito-idp.{ctx.region}.amazonaws.com"] = "cognito-idp"
    for zone in zones["HostedZoneSummaries"]:
        domain = zone["Name"].lower().rstrip(".")
        if domain in dns and not (zone.get("Owner", {}).get("OwningService") and existing.get(dns[domain], {}).get("PrivateDnsEnabled")):
            raise InstallerError(f"Private hosted zone {domain} conflicts with {dns[domain]} DNS in {vpc.id}.")

    ctx.cache["managed_endpoints"] = owned
    findings = [ok("endpoints", f"VPC endpoint services and placement checked in {vpc.id}")]
    if existing.get("cognito-idp", {}).get("PrivateDnsEnabled"):
        findings.append(warn("endpoints", "the existing installer-owned Cognito endpoint will be retained with private DNS disabled",
                             "Check other users of the regional DNS name before applying this VPC-wide change."))
    return findings


def _allows_https(rule, subnet, cluster_sg):
    if rule["IpProtocol"] != "-1" and not (rule["IpProtocol"] in ("tcp", "6") and rule["FromPort"] <= 443 <= rule["ToPort"]):
        return False
    return (any(ip_network(subnet["CidrBlock"]).subnet_of(ip_network(r["CidrIp"])) for r in rule.get("IpRanges", []))
            or bool(cluster_sg and any(p["GroupId"] == cluster_sg for p in rule.get("UserIdGroupPairs", []))))


def external_problems(vpc: Vpc, required: tuple[str, ...]) -> dict[str, str]:
    """The sleep/wake worker uses a subset of the services checked during installation."""
    if "endpoint_checks" not in vpc.ctx.cache:
        vpc.ctx.cache["endpoint_checks"] = _external_checks(vpc)
    return {s: message for s, message in vpc.ctx.cache["endpoint_checks"].items() if s in required}


def _external_checks(vpc):
    """Validate routes used by gateway services and private DNS used by interface services.

    Without interception, an active egress route is a possible public path. End-to-end
    TLS, endpoint policies and firewalls still need testing from the workloads.
    """
    ctx = vpc.ctx
    prefixes = _prefixes(vpc)
    problems = {}
    for name in GATEWAYS:
        gateways = [e for e in vpc.endpoints if _service(ctx, e["ServiceName"]) == name and e["VpcEndpointType"] == "Gateway"]
        for subnet, table in vpc.private_tables.items():
            route = _gateway_route(table, prefixes.get(name))
            attached = [e for e in gateways if table["RouteTableId"] in e.get("RouteTableIds", [])]
            if not route and not attached and private_egress(table):
                continue
            if route.get("State") != "active" or not any(
                    e["State"] == "available" and e.get("OwnerId") == vpc.owner and e["VpcEndpointId"] == route.get("GatewayId")
                    for e in attached):
                problems[name] = f"no active {name} gateway route for {subnet} ({table['RouteTableId']})"

    interfaces = {_service(ctx, e["ServiceName"]): e for e in vpc.endpoints
                  if e.get("PrivateDnsEnabled") and _service(ctx, e["ServiceName"]) in INTERFACES}
    isolated = [subnet for subnet, table in vpc.private_tables.items() if not private_egress(table)]
    groups = {g["GroupId"] for e in interfaces.values() for g in e.get("Groups", [])}
    rules, cluster_sg = {}, None
    if groups:
        data = ctx.cloud.aws_json("ec2", "describe-security-groups", "--group-ids", *sorted(groups))
        rules = {g["GroupId"]: g["IpPermissions"] for g in (data or {}).get("SecurityGroups", []) if g["VpcId"] == vpc.id}
        if any(rule.get("UserIdGroupPairs") for group in rules.values() for rule in group):
            # During the private phase these outputs came from the S3 handoff.
            # CloudFormation may only be reachable from the outside runner.
            compute = ctx.outputs.get("compute")
            if compute is None:
                compute = stack_outputs(ctx, "compute")
            cluster_sg = compute.get("ClusterSecurityGroupId")
    subnets = {s["SubnetId"]: s for s in vpc.private}
    extra = {sid for e in interfaces.values() for sid in e.get("SubnetIds", [])} - subnets.keys()
    if extra:
        subnets.update(vpc.describe_subnets(sorted(extra)))
    for name in INTERFACES:
        endpoint = interfaces.get(name)
        if not endpoint:
            if isolated:
                problems[name] = f"no {name} endpoint with private DNS or egress for {', '.join(isolated)}"
            continue
        if endpoint["State"] != "available" or endpoint.get("OwnerId") != vpc.owner or endpoint["VpcEndpointType"] != "Interface":
            problems[name] = f"{name} endpoint {endpoint['VpcEndpointId']} is {endpoint['State']} or has an unexpected owner"
            continue
        zones = {subnets[sid]["AvailabilityZone"] for sid in endpoint.get("SubnetIds", [])}
        for subnet in vpc.private:
            if subnet["AvailabilityZone"] not in zones:
                problems[name] = f"{name} endpoint does not cover {subnet['AvailabilityZone']}"
            elif not any(_allows_https(rule, subnet, cluster_sg) for g in endpoint.get("Groups", []) for rule in rules.get(g["GroupId"], [])):
                problems[name] = f"{name} endpoint does not allow HTTPS from {subnet['SubnetId']}"
    return problems


def external(vpc: Vpc):
    if any(e["ServiceName"] == f"com.amazonaws.{vpc.ctx.region}.cognito-idp" and e.get("PrivateDnsEnabled") for e in vpc.endpoints):
        return [fail("endpoints", "Private DNS for cognito-idp intercepts access to a user pool with a Hosted UI domain.",
                     "Ask the VPC owner to provide controlled HTTPS access to the regional API and the pool domain.")]
    problems = external_problems(vpc, INTERFACES + GATEWAYS)
    if problems:
        return [fail("endpoints", "; ".join(problems.values()), "Check both private subnets and owner-managed endpoints.")]
    return [ok("endpoints", "checked AWS paths in both private subnets; verify actual DNS and HTTPS access from workloads")]
