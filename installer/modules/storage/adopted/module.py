"""storage/adopted - the StorageStack of the earlier installer (see dial_install.adopt).

The earlier installer had no Deployment Manager repository; the chart expects `aidial/deployment-manager`. It is created
before the platform is installed when it is missing (tagged with the installation, so `uninstall` knows it is ours)."""

from dial_install import adopt

REPOSITORY = "aidial/deployment-manager"


def finalize_outputs(ctx, raw):
    account, region = ctx.account_id(), ctx.region
    return {**adopt.slot_outputs(ctx, "storage"),
            "DeploymentManagerRepositoryArn": f"arn:aws:ecr:{region}:{account}:repository/{REPOSITORY}",
            "DeploymentManagerRepositoryUri": f"{account}.dkr.ecr.{region}.amazonaws.com/{REPOSITORY}"}


def before_platform(ctx, say):
    if ctx.cloud.aws("ecr", "describe-repositories", "--repository-names", REPOSITORY, check=False).returncode == 0:
        return
    say(f"  creating the Deployment Manager repository {REPOSITORY}")
    ctx.cloud.aws("ecr", "create-repository", "--repository-name", REPOSITORY, "--image-scanning-configuration", "scanOnPush=true",
                  "--tags", f"Key=dial-install:installation,Value={ctx.name}", write=True)
