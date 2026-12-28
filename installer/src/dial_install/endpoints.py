"""Regional endpoint availability, stack ownership and reachability in customer VPCs."""

from __future__ import annotations

import http.client
import json
import re
from dataclasses import dataclass
from ipaddress import ip_network

from . import infra
from .context import Context
from .errors import InstallerError
from .findings import Finding, fail, ok, warn
from .network import Vpc, inspect_vpc, private_egress

# The resource names in endpoints/create/stack.yaml must stay stable across upgrades.
INTERFACE_NAMES = {
    "ec2": "EC2", "ecr.api": "ECRApi", "ecr.dkr": "ECRDkr", "rds": "RDS", "autoscaling": "AutoScaling",
    "sts": "STS", "eks": "EKS", "eks-auth": "EKSAuth", "elasticloadbalancing": "ELB", "logs": "Logs",
    "bedrock": "Bedrock", "bedrock-runtime": "BedrockRuntime", "secretsmanager": "SecretsManager",
    "kms": "KMS", "license-manager": "LicenseManager",
}
GATEWAY_NAMES = {"s3": "S3", "dynamodb": "DynamoDB"}
INTERFACES, GATEWAYS = tuple(INTERFACE_NAMES), tuple(GATEWAY_NAMES)
# EKS needs at least six free addresses in each cluster subnet at creation.
# https://docs.aws.amazon.com/eks/latest/userguide/network-reqs.html
EKS_MIN_FREE_IPS = 6


def required_private_ips(cfg: dict, new_interfaces: int) -> int:
    """Budget the initial workers across the two selected zones, without guessing pod demand."""
    workers = sum(group["desired"] for group in cfg["sizing"]["node_groups"].values())
    return new_interfaces + EKS_MIN_FREE_IPS + (workers + 1) // 2


def _check_capacity(vpc, subnet, needed):
    free = subnet["AvailableIpAddressCount"]
    if free < needed:
        raise InstallerError(f"{subnet['SubnetId']} has too few free IP addresses for {needed} new interface endpoints.")
    required = required_private_ips(vpc.ctx.cfg, needed)
    if free < required and not vpc.ctx.existing_cluster():
        raise InstallerError(f"{subnet['SubnetId']} has too few free IP addresses for a new EKS cluster, its initial workers "
                             f"and {needed} new interface endpoints ({free} available, {required} required).")


def require_no_managed_stack(ctx: Context) -> None:
    """A disabled module must not hide a stack this installation still owns."""
    if ctx.cfg.get("adopt") or ctx.cfg["network"]["create_vpc_endpoints"]:
        return
    if infra.deployed_stack(ctx, "endpoints"):
        raise InstallerError(f"Disabling network.create_vpc_endpoints would leave stack {ctx.stack_name('endpoints')} unmanaged.",
                             "Restore network.create_vpc_endpoints: true in dial.yaml before continuing or uninstalling.")


@dataclass
class EndpointPlan:
    owned: dict[str, str]                 # service -> physical ID in this installation's stack
    reused: dict[str, str]                # interface service -> external endpoint ID
    routes: dict[str, dict[str, str | None]]  # gateway service -> route table -> current endpoint ID, or missing

    @property
    def managed_interfaces(self):
        return INTERFACE_NAMES.keys() - self.reused.keys()

    def managed_tables(self, service):
        return [table for table, eid in self.routes[service].items() if not eid or eid == self.owned.get(service)]

    @property
    def fully_external(self):
        return not self.owned and not self.managed_interfaces and not any(self.managed_tables(s) for s in GATEWAYS)


def fully_external(ctx: Context) -> bool:
    """A complete customer network has no endpoint stack, including on a later load without preflight."""
    if ctx.cfg["network"]["provider"] != "existing-vpc" or not ctx.cfg["network"]["create_vpc_endpoints"]:
        return False
    if "endpoint_plan" not in ctx.cache and not ctx.cache.get("endpoints_changing"):
        managed(inspect_vpc(ctx))
    plan = ctx.cache.get("endpoint_plan")
    return plan is not None and plan.fully_external


def _https_check(host: str) -> Finding:
    """Check this host only. Even a 4xx at / proves HTTPS transport, not application access."""
    connection = http.client.HTTPSConnection(host, timeout=5)
    try:
        connection.request("HEAD", "/")
        status = connection.getresponse().status
    except (OSError, http.client.HTTPException) as error:
        return warn("endpoints", f"Cannot verify HTTPS to {host} from this shell ({type(error).__name__}).",
                    "Check DNS, the TLS trust chain and outbound TCP 443.")
    finally:
        connection.close()
    return ok("endpoints", f"HTTPS to {host} from this shell returned HTTP {status}. This does not verify sign-in.")


def cognito_reachability(ctx: Context, hosted_url: str) -> list[Finding]:
    """Probe the regional API and Hosted UI independently, without credentials or redirects."""
    if ctx.cloud.runner.dry_run:
        return []
    findings = [_https_check(f"cognito-idp.{ctx.region}.amazonaws.com")]
    suffix = f".auth.{ctx.region}.amazoncognito.com"
    if not re.fullmatch(r"https://[a-z0-9-]{1,63}" + re.escape(suffix), hosted_url):
        findings.append(warn("endpoints", "Cannot verify the Cognito sign-in domain. Check the hosted UI prefix."))
    else:
        findings.append(_https_check(hosted_url.removeprefix("https://")))
    return findings


def cognito_egress(ctx: Context, vpc: Vpc | None = None) -> list[Finding]:
    prefix = ctx.cfg["identity"].get("hosted_ui_domain_prefix") or f"dial-users-{ctx.account_id()}"
    domain = f"{prefix}.auth.{ctx.region}.amazoncognito.com"
    if vpc is not None:
        if ctx.cfg["network"]["create_vpc_endpoints"]:
            # Ownership is still unknown while the endpoint stack is changing.
            plan = ctx.cache.get("endpoint_plan")
            endpoint_id = plan.reused.get("cognito-idp") if plan else None
        else:
            interfaces, _ = _private_interfaces(vpc)
            endpoint_id = interfaces.get("cognito-idp", {}).get("VpcEndpointId")
        if endpoint_id:
            return [
                warn("endpoints", f"Keeping private DNS on customer cognito-idp endpoint {endpoint_id}.",
                     "The sign-in domain needs separate HTTPS access and may not exist yet. "
                     "Verify both paths from both workload subnets."),
                *cognito_reachability(ctx, f"https://{domain}"),
            ]
    return [warn("network", "Cognito uses a user pool domain. Routes and AWS endpoints alone cannot verify login.",
                 f"Verify DNS and controlled HTTPS from both subnets to cognito-idp.{ctx.region}.amazonaws.com "
                 f"and {domain} before installing.")]


def _service(ctx, name):
    prefix = f"com.amazonaws.{ctx.region}."
    return name.removeprefix(prefix) if name.startswith(prefix) else ""


def stack_outputs(ctx, slot):
    stack = infra.deployed_stack(ctx, slot) or {}
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def _managed_ids(vpc, stack):
    """Only update a physical endpoint if its service also matches the stack's logical ID."""
    if not stack:
        return {}
    ctx = vpc.ctx
    name = ctx.stack_name("endpoints")
    if not stack.get("StackId"):
        raise InstallerError(f"Cannot identify the existing endpoint stack {name}.")
    data = ctx.cloud.aws_json("cloudformation", "describe-stack-resources", "--stack-name", stack["StackId"])
    if not data or not isinstance(data.get("StackResources"), list):
        raise InstallerError(f"Cannot read the endpoint resources of {name}.")
    names = {**INTERFACE_NAMES, **GATEWAY_NAMES, "cognito-idp": "CognitoIdp"}
    inventory = {e["VpcEndpointId"]: e for e in vpc.endpoints}
    owned = {}
    for resource in data["StackResources"]:
        if resource.get("ResourceStatus") == "DELETE_COMPLETE":
            continue
        eid = resource.get("PhysicalResourceId")
        endpoint = inventory.get(eid, {})
        service = _service(ctx, endpoint.get("ServiceName", ""))
        if (resource.get("ResourceType") != "AWS::EC2::VPCEndpoint" or service not in names or service in owned
                or resource.get("LogicalResourceId") != names[service] + "Endpoint"
                or endpoint.get("VpcEndpointType") != ("Gateway" if service in GATEWAYS else "Interface")):
            raise InstallerError(f"Cannot verify the existing endpoint stack's resources in {vpc.id} ({eid}).")
        if endpoint.get("OwnerId") != vpc.owner or endpoint["State"] != "available":
            raise InstallerError(f"Managed endpoint {service} ({eid}) is {endpoint['State']} or has an unexpected owner.")
        if service in INTERFACES and not endpoint.get("PrivateDnsEnabled"):
            raise InstallerError(f"Managed endpoint {service} ({eid}) has private DNS disabled.")
        owned[service] = eid
    return owned


def catalog(ctx: Context, zones: set[str] | None = None) -> tuple[dict, list[str]]:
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
    # Only standard regional zones are candidates for a new EKS control plane.
    if not zones:
        common = {z for z in common if z.startswith(ctx.region) and len(z) == len(ctx.region) + 1}
    if len(common) < 2:
        raise InstallerError(f"The required interface endpoints have fewer than two common Availability Zones in {ctx.region}.")
    return services, sorted(common)


def _prefixes(vpc):
    if not any(r.get("DestinationPrefixListId") for t in vpc.private_tables.values() for r in t.get("Routes", [])):
        return {}
    data = vpc.ctx.cloud.aws_json("ec2", "describe-prefix-lists")
    prefixes = {_service(vpc.ctx, p["PrefixListName"]): p["PrefixListId"] for p in (data or {}).get("PrefixLists", [])}
    if not set(GATEWAYS) <= prefixes.keys():
        raise InstallerError(f"Cannot identify the regional S3 and DynamoDB prefix lists for {vpc.id}.")
    return prefixes


def _denies_all(endpoint: dict) -> bool:
    """Reject an unconditional blanket denial. Role-specific policies still need a caller test."""
    policy = endpoint.get("PolicyDocument")
    if not policy:
        return False
    if isinstance(policy, str):
        try:
            policy = json.loads(policy)
        except ValueError as error:
            raise InstallerError(f"Cannot read the policy of endpoint {endpoint['VpcEndpointId']}.") from error
    statements = policy.get("Statement", []) if isinstance(policy, dict) else []
    if isinstance(statements, dict):
        statements = [statements]
    return any(isinstance(s, dict) and s.get("Effect") == "Deny" and "Condition" not in s
               and s.get("Principal") in ("*", {"AWS": "*"}, {"AWS": ["*"]})
               and all(s.get(field) in ("*", ["*"]) for field in ("Action", "Resource"))
               for s in statements)


def _gateway_routes(vpc, *, fill_missing):
    """A route belongs to an endpoint only when both the endpoint and the table confirm the binding."""
    prefixes = _prefixes(vpc)
    routes, problems = {}, {}
    for name in GATEWAYS:
        gateways = [e for e in vpc.endpoints if _service(vpc.ctx, e["ServiceName"]) == name and e["VpcEndpointType"] == "Gateway"]
        routes[name] = {}
        for subnet, table in vpc.private_tables.items():
            tid = table["RouteTableId"]
            attached = [e for e in gateways if tid in e.get("RouteTableIds", [])]
            matching = [r for r in table.get("Routes", []) if name in prefixes and r.get("DestinationPrefixListId") == prefixes[name]]
            if not matching and not attached and (fill_missing or private_egress(table)):
                routes[name][tid] = None
                continue
            if (len(matching) != 1 or len(attached) != 1 or matching[0].get("State") != "active"
                    or matching[0].get("GatewayId") != attached[0]["VpcEndpointId"]
                    or attached[0]["State"] != "available" or attached[0].get("OwnerId") != vpc.owner):
                problems[name] = f"no active {name} gateway route for {subnet} ({tid})"
                if matching or attached:
                    problems[name] += " (missing, conflicting or inactive binding)"
                continue
            if _denies_all(attached[0]):
                problems[name] = f"{name} endpoint {attached[0]['VpcEndpointId']} denies all requests"
                continue
            routes[name][tid] = attached[0]["VpcEndpointId"]
    return routes, problems


def _check_dns(vpc, services, interfaces):
    ctx = vpc.ctx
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
        if domain in dns and not (zone.get("Owner", {}).get("OwningService") == "vpce.amazonaws.com" and dns[domain] in interfaces):
            raise InstallerError(f"Private hosted zone {domain} conflicts with {dns[domain]} DNS in {vpc.id}.")


def _decisions(plan):
    findings = []
    create = sorted(plan.managed_interfaces - plan.owned.keys())
    if create:
        findings.append(ok("endpoints", "Create interfaces with private DNS for " + ", ".join(create)))
    if plan.reused:
        reused = ", ".join(f"{s} ({eid})" for s, eid in sorted(plan.reused.items()))
        findings.append(ok("endpoints", "Reuse customer interfaces without changes: " + reused))
    if plan.owned:
        existing = ", ".join(f"{s} ({eid})" for s, eid in sorted(plan.owned.items()))
        findings.append(ok("endpoints", "Keep installer-managed endpoints: " + existing))
    for service, routes in plan.routes.items():
        decisions = []
        for table, eid in routes.items():
            if not eid:
                action = "attach managed gateway" if service in plan.owned else "create managed gateway"
            else:
                action = ("keep managed " if eid == plan.owned.get(service) else "reuse customer ") + eid
            decisions.append(f"{table} {action}")
        findings.append(ok("endpoints", f"{service} gateway: " + ", ".join(decisions)))
    return findings


def _private_interfaces(vpc):
    """An S3 interface can intercept in-VPC traffic even with an active gateway or NAT route."""
    interfaces, ignored = {}, []
    for endpoint in vpc.endpoints:
        service, eid = _service(vpc.ctx, endpoint["ServiceName"]), endpoint["VpcEndpointId"]
        if service in GATEWAYS:
            if (endpoint["VpcEndpointType"] != "Interface"
                    or endpoint.get("DnsOptions", {}).get("PrivateDnsOnlyForInboundResolverEndpoint")):
                continue
        elif service not in INTERFACES + ("cognito-idp",):
            continue
        if not endpoint.get("PrivateDnsEnabled"):
            if service in INTERFACES:
                ignored.append(f"{service} ({eid})")
            continue
        if service in interfaces:
            raise InstallerError(f"Multiple endpoints claim private DNS for {service} in {vpc.id}.")
        interfaces[service] = endpoint
    return interfaces, ignored


def _inventory(vpc, stack, *, after_compute=False):
    ctx = vpc.ctx
    services, _ = catalog(ctx, {s["AvailabilityZone"] for s in vpc.private})
    owned = _managed_ids(vpc, stack)
    interfaces, ignored = _private_interfaces(vpc)
    external = {s: e for s, e in interfaces.items() if e["VpcEndpointId"] != owned.get(s)}
    if after_compute and "cognito-idp" in interfaces and "cognito-idp" not in external:
        raise InstallerError("The installer-owned Cognito endpoint still has private DNS enabled after deployment.")
    routes, problems = _gateway_routes(vpc, fill_missing=True)
    plan = EndpointPlan(owned, {s: e["VpcEndpointId"] for s, e in external.items()}, routes)
    if ctx.cfg["network"]["provider"] == "create" and (external or any(
            eid and eid != owned.get(s) for s, tables in routes.items() for eid in tables.values())):
        raise InstallerError(f"An external VPC endpoint conflicts with the installer-created network {vpc.id}.")
    # Only after EKS has supplied its cluster SG can installer-managed ingress be verified.
    problems.update(_interface_problems(vpc, interfaces if after_compute else external))
    if problems:
        raise InstallerError("; ".join(problems.values()), "Check endpoint ownership, both private subnets and gateway routes.")
    for service in GATEWAYS:
        if service in owned and not plan.managed_tables(service):
            raise InstallerError(f"Cannot safely remove the installer-owned {service} gateway. Check its route table associations.")
    if stack and plan.fully_external:
        raise InstallerError(f"Cannot reconcile the existing stack {ctx.stack_name('endpoints')} with an entirely external network.")
    _check_dns(vpc, services, interfaces)
    return plan, interfaces, ignored


def _network_limits():
    return warn("endpoints", "Route tables and security groups cannot prove end-to-end access.",
                "Verify DNS, endpoint policies, network ACLs and HTTPS from both workload subnets.")


def managed(vpc: Vpc):
    ctx = vpc.ctx
    ctx.cache.pop("endpoint_plan", None)
    if ctx.cfg["network"]["provider"] == "shared-vpc" or vpc.owner != ctx.account_id():
        raise InstallerError(f"Only the VPC owner can manage endpoints in {vpc.id}.",
                             "Have the network owner provide them and set network.create_vpc_endpoints: false.")
    stack = infra.deployed_stack(ctx, "endpoints")
    if stack and stack["StackStatus"].endswith("_IN_PROGRESS"):
        ctx.cache["endpoints_changing"] = True
        return [warn("endpoints", f"{ctx.stack_name('endpoints')} is changing. Deployment will recheck its resources after it settles.")]
    plan, interfaces, ignored = _inventory(vpc, stack)
    for subnet in vpc.private:
        needed = sum(subnet["SubnetId"] not in interfaces.get(s, {}).get("SubnetIds", []) for s in plan.managed_interfaces)
        _check_capacity(vpc, subnet, needed)

    ctx.cache["endpoint_plan"] = plan
    findings = _decisions(plan)
    if ctx.cfg["network"]["provider"] == "existing-vpc":
        findings.append(_network_limits())
    if ignored:
        findings.append(ok("endpoints", "Leave interfaces without private DNS unused: " + ", ".join(sorted(ignored))))
    if "cognito-idp" in interfaces and "cognito-idp" not in plan.reused:
        findings.append(warn("endpoints", "the existing installer-owned Cognito endpoint will be retained with private DNS disabled",
                             "Check other users of the regional DNS name before applying this VPC-wide change."))
    return findings


def refresh_placement(ctx: Context) -> Vpc:
    net = ctx.outputs["network"]
    created = net if ctx.cfg["network"]["provider"] == "create" else None
    vpc = inspect_vpc(ctx, created, refresh=True)
    if (vpc.id != net["VPCId"] or vpc.owner != ctx.account_id()
            or [s["SubnetId"] for s in vpc.private] != [net["PrivateSubnet1Id"], net["PrivateSubnet2Id"]]
            or vpc.route_table_ids != net["PrivateRouteTableIds"].split(",")):
        raise InstallerError("VPC ownership, private subnets or route tables changed during validation. Run the command again.")
    return vpc


def verify_deployed(ctx: Context) -> None:
    """Read back the finished endpoint and compute stacks before starting workers or continuing an update."""
    expected = ctx.cache.get("endpoint_plan")
    if ctx.cloud.runner.dry_run or not expected:
        return
    vpc = refresh_placement(ctx)
    stack = infra.deployed_stack(ctx, "endpoints")
    if (not stack and not expected.fully_external) or (stack and stack["StackStatus"].endswith("_IN_PROGRESS")):
        raise InstallerError(f"Cannot verify the completed endpoint stack {ctx.stack_name('endpoints')}.")
    actual, interfaces, _ = _inventory(vpc, stack, after_compute=True)
    managed_services = expected.managed_interfaces | {s for s in GATEWAYS if expected.managed_tables(s)} | expected.owned.keys()
    if (actual.owned.keys() != managed_services or not expected.owned.items() <= actual.owned.items()
            or expected.reused != actual.reused):
        raise InstallerError(f"VPC endpoint ownership after deployment does not match the plan for {vpc.id}.")
    for service, routes in expected.routes.items():
        targets = {table: eid or actual.owned[service] for table, eid in routes.items()}
        if actual.routes[service] != targets:
            raise InstallerError(f"The deployed {service} gateway routes do not match the plan for {vpc.id}.")
    subnets = {s["SubnetId"] for s in vpc.private}
    for service in expected.managed_interfaces:
        endpoint = interfaces[service]
        groups = {g["GroupId"] for g in endpoint.get("Groups", [])}
        if set(endpoint.get("SubnetIds", [])) != subnets or groups != {ctx.outputs["network"]["VPCESecurityGroupId"]}:
            raise InstallerError(f"The deployed {service} interface does not use the planned subnets and security group.")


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
    _, problems = _gateway_routes(vpc, fill_missing=False)
    interfaces, _ = _private_interfaces(vpc)
    problems.update(_interface_problems(vpc, interfaces))
    isolated = [subnet for subnet, table in vpc.private_tables.items() if not private_egress(table)]
    if isolated:
        for name in INTERFACES:
            if name not in interfaces:
                problems[name] = f"no {name} endpoint with private DNS or egress for {', '.join(isolated)}"
    return problems


def _interface_problems(vpc, interfaces):
    # Cognito is optional. Track its DNS owner in the plan, but check its two paths separately.
    interfaces = {s: e for s, e in interfaces.items() if s != "cognito-idp"}
    ctx, problems = vpc.ctx, {}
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
    for name, endpoint in interfaces.items():
        if endpoint["State"] != "available" or endpoint.get("OwnerId") != vpc.owner or endpoint["VpcEndpointType"] != "Interface":
            problems[name] = f"{name} endpoint {endpoint['VpcEndpointId']} is {endpoint['State']} or has an unexpected owner"
            continue
        if _denies_all(endpoint):
            problems[name] = f"{name} endpoint {endpoint['VpcEndpointId']} denies all requests"
            continue
        zones = {subnets[sid]["AvailabilityZone"] for sid in endpoint.get("SubnetIds", [])}
        for subnet in vpc.private:
            if subnet["AvailabilityZone"] not in zones:
                problems[name] = f"{name} endpoint does not cover {subnet['AvailabilityZone']}"
            elif not any(_allows_https(rule, subnet, cluster_sg) for g in endpoint.get("Groups", []) for rule in rules.get(g["GroupId"], [])):
                problems[name] = f"{name} endpoint does not allow HTTPS from {subnet['SubnetId']}"
    return problems


def external(vpc: Vpc):
    for subnet in vpc.private:
        _check_capacity(vpc, subnet, 0)
    problems = external_problems(vpc, INTERFACES + GATEWAYS)
    if problems:
        return [fail("endpoints", "; ".join(problems.values()), "Check both private subnets and owner-managed endpoints.")]
    return [ok("endpoints", "checked AWS paths in both private subnets"), _network_limits()]
