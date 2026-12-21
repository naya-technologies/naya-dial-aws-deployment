"""endpoints/create - interface and gateway VPC endpoints."""

from dial_install import endpoints, infra
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail, ok
from dial_install.network import inspect_vpc


def check(ctx):
    if ctx.cfg.get("adopt"):
        return [fail("endpoints", "The adopted network owns its VPC endpoints. Set network.create_vpc_endpoints: false.")]
    if ctx.cfg["network"]["provider"] != "create":
        return []   # existing-vpc checks the actual VPC and route tables together
    try:
        outputs = endpoints.stack_outputs(ctx, "network")
        if outputs.get("VPCId"):
            return endpoints.managed(inspect_vpc(ctx, outputs))
        endpoints.catalog(ctx)
        return [ok("endpoints", "required VPC endpoints are offered in two or more common Availability Zones")]
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("endpoints", error.message, error.hint)]


def deploy_phases(ctx):
    # !GetAZs selects the subnets of a new VPC. Check their actual zones before the endpoint stack.
    changing = ctx.cache.pop("endpoints_changing", False)
    if changing:
        infra.settled_stack(ctx, "endpoints")
    if changing or (not ctx.cloud.runner.dry_run and "managed_endpoints" not in ctx.cache):
        endpoints.managed(inspect_vpc(ctx, ctx.outputs["network"], refresh=changing))
        if ctx.cache.get("endpoints_changing"):
            raise InstallerError("Endpoint stack changed during validation. Run the command again.")
    return [{}]


def parameters(ctx):
    net = ctx.outputs["network"]
    return {
        "VPCId": net["VPCId"],
        "PrivateSubnet1Id": net["PrivateSubnet1Id"],
        "PrivateSubnet2Id": net["PrivateSubnet2Id"],
        "PrivateRouteTableIds": net["PrivateRouteTableIds"],
        "EndpointSecurityGroupId": net["VPCESecurityGroupId"],
        "KeepCognitoEndpoint": str("CognitoIdpEndpoint" in ctx.cache.get("managed_endpoints", {})).lower(),
    }
