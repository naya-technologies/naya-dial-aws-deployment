"""iam/irsa-roles."""

from dial_install import infra, mirror
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail, warn

LICENSE_ROLE = "AWSServiceRoleForAWSLicenseManagerRole"


def check(ctx):
    try:
        if not ctx.cloud.runner.dry_run:
            ctx.caller_principal()
        if not infra.deployed_stack(ctx, "iam"):
            stack = ctx.stack_name("iam")
            ctx.require_free_roles([
                f"{stack}-core-service-role", f"{stack}-bedrock-service-role", f"{stack}-alb-controller-role",
                f"{ctx.name}-app-controller-role", f"{ctx.name}-deployment-manager-role", f"{ctx.name}-admin-backend-rds-role",
            ])
        if not ctx.role_arn(LICENSE_ROLE):
            return [warn("iam", f"License Manager role {LICENSE_ROLE} is missing.",
                         "The installer will create it. This requires iam:CreateServiceLinkedRole.")]
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("iam", error.message, error.hint)]
    return []


def parameters(ctx):
    compute, storage = ctx.outputs["compute"], ctx.outputs["storage"]
    cache, database = ctx.outputs["cache"], ctx.outputs["database"]
    oidc_url = compute["OIDCProviderUrl"]
    return {
        "DeploymentName": ctx.name,
        "CognitoUserPoolId": ctx.outputs["identity"]["UserPoolId"],
        "OIDCProviderArn": compute["OIDCProviderArn"],
        "OIDCProviderUrl": oidc_url,
        "OIDCProviderIssuer": oidc_url.split("https://", 1)[-1],
        "DeploymentManagerRepositoryArn": storage["DeploymentManagerRepositoryArn"],
        "McpProxyRepository": f"{mirror.source_prefix(ctx)}/naya-dial-mcp-proxy",
        "S3BucketName": storage["S3BucketName"],
        "RedisCacheArn": cache["RedisCacheArn"],
        "RedisUserArn": cache["RedisUserArn"],
        "AdminDatabaseClusterResourceId": database["ClusterResourceId"],
        "AdminDatabaseUser": ctx.cfg["database"]["iam_user"],
        "KubernetesNamespace": ctx.release["helm_release"]["namespace"],
        "AdminBackendServiceAccountName": "dial-admin-backend",
    }


def before_platform(ctx, say):
    """AWS License Manager refuses every call until its service-linked role exists, and DIAL Core then cannot
    find the Marketplace license. Accounts that never used License Manager do not have the role yet."""
    if ctx.role_arn(LICENSE_ROLE):
        return
    say("  Creating the AWS License Manager service-linked role")
    created = ctx.cloud.aws("iam", "create-service-linked-role", "--aws-service-name", "license-manager.amazonaws.com",
                            write=True, check=False)
    if created.returncode != 0 and "has been taken" not in created.stderr:
        raise InstallerError("Could not create the AWS License Manager service-linked role.\n" + created.stderr.strip(),
                             "Your AWS user needs iam:CreateServiceLinkedRole, or an administrator can run: "
                             "aws iam create-service-linked-role --aws-service-name license-manager.amazonaws.com")
