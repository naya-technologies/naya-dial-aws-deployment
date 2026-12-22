"""endpoints/create - interface and gateway VPC endpoints."""

from dial_install import endpoints, infra
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail, ok, warn
from dial_install.network import inspect_vpc


def check(ctx):
    if ctx.cfg.get("adopt"):
        return [fail("endpoints", "The adopted network owns its VPC endpoints. Set network.create_vpc_endpoints: false.")]
    if ctx.cfg["network"]["provider"] != "create":
        return []   # existing-vpc checks the actual VPC and route tables together
    try:
        ctx.cache.pop("new_subnet_zones", None)
        stack = infra.deployed_stack(ctx, "network")
        if stack:
            outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
            if outputs.get("VPCId"):
                return endpoints.managed(inspect_vpc(ctx, outputs))
            if stack["StackStatus"].endswith("_IN_PROGRESS"):
                return [warn("endpoints", "The network stack is changing. Deployment will check its actual zones after it settles.")]
            return [fail("endpoints", f"Cannot determine the VPC of network stack {ctx.stack_name('network')}.")]
        _, eligible = endpoints.catalog(ctx)
        ctx.cache["new_subnet_zones"] = eligible[:2]
        return [ok("endpoints", f"Use {eligible[0]} and {eligible[1]} for the new VPC. Both offer all required interfaces.")]
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("endpoints", error.message, error.hint)]


def deploy_phases(ctx):
    if ctx.cache.pop("endpoints_changing", False):
        infra.settled_stack(ctx, "endpoints")
    if not ctx.cloud.runner.dry_run:
        # Verify actual placement and ownership again after network creation or an earlier update.
        vpc = endpoints.refresh_placement(ctx)
        previous = ctx.cache.get("endpoint_plan")
        endpoints.managed(vpc)
        if ctx.cache.get("endpoints_changing") or (previous and previous != ctx.cache["endpoint_plan"]):
            raise InstallerError("VPC endpoint ownership or coverage changed during validation. Run the command again.")
    if endpoints.fully_external(ctx):
        ctx.outputs["endpoints"] = {}
        return []
    return [{}]


def parameters(ctx):
    net = ctx.outputs["network"]
    plan = ctx.cache.get("endpoint_plan")
    if not plan and ctx.cfg["network"]["provider"] == "existing-vpc":
        raise InstallerError("Cannot determine which endpoints to manage in this VPC. Run the command again.")
    return {
        "VPCId": net["VPCId"],
        "PrivateSubnet1Id": net["PrivateSubnet1Id"],
        "PrivateSubnet2Id": net["PrivateSubnet2Id"],
        "EndpointSecurityGroupId": net["VPCESecurityGroupId"],
        "KeepCognitoEndpoint": str(bool(plan and "cognito-idp" in plan.owned)).lower(),
        **{f"Manage{name}": str(not plan or service in plan.managed_interfaces).lower()
           for service, name in endpoints.INTERFACE_NAMES.items()},
        **{f"{name}RouteTableIds": ",".join(plan.managed_tables(service)) if plan else net["PrivateRouteTableIds"]
           for service, name in endpoints.GATEWAY_NAMES.items()},
    }
