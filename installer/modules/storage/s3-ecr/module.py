"""The storage stack creates one bucket and two build repositories per account and region."""

from dial_install import handoff, infra
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail


def check(ctx):
    try:
        if infra.deployed_stack(ctx, "storage"):
            return []
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("storage", error.message, error.hint)]

    findings = []
    hint = ("Check the existing installation and its storage stack. Changing the installation name does not "
            "change the bucket or build repository names.")
    bucket = handoff.bucket_name(ctx.account_id(), ctx.region)
    result = ctx.cloud.aws("s3api", "head-bucket", "--bucket", bucket, check=False)
    if result.returncode == 0:
        findings.append(fail("storage", f"S3 bucket {bucket} already exists outside this installation.", hint))
    elif not any(code in result.stderr for code in ("NoSuchBucket", "(404)", "404 Not Found")):
        findings.append(fail("storage", f"Cannot check S3 bucket {bucket} with HeadBucket.", result.stderr.strip()))

    for name in ("aidial/code-app", "aidial/deployment-manager"):
        result = ctx.cloud.aws("ecr", "describe-repositories", "--repository-names", name, check=False)
        if result.returncode == 0:
            findings.append(fail("storage", f"ECR build repository {name} already exists outside this installation.", hint))
        elif "RepositoryNotFoundException" not in result.stderr:
            findings.append(fail("storage", f"Cannot check build repository {name} with ecr:DescribeRepositories.",
                                 result.stderr.strip()))
    return findings
