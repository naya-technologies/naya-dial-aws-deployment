"""The storage stack creates one bucket and two build repositories per account and region."""

from dial_install import handoff, infra
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail, ok


def account_blocks_public_access(ctx) -> bool:
    """True when the whole account has all four S3 Block Public Access settings on (needs s3:GetAccountPublicAccessBlock)."""
    found = ctx.cloud.aws_json("s3control", "get-public-access-block", "--account-id", ctx.account_id(), check=False) or {}
    settings = found.get("PublicAccessBlockConfiguration", {})
    keys = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
    return all(settings.get(key) is True for key in keys)


def _relies_on_account(ctx) -> bool:
    """Only a new stack may skip the bucket's own settings; an installed one keeps whatever it was built with."""
    return not infra.deployed_stack(ctx, "storage") and account_blocks_public_access(ctx)


def parameters(ctx):
    # An organisation policy (SCP) can deny s3:PutBucketPublicAccessBlock even to administrators. Where the account
    # already blocks public access as a whole, the bucket does not need to set it again.
    return {"BucketPublicAccessBlock": "false"} if _relies_on_account(ctx) else {}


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
    if not findings and _relies_on_account(ctx):
        findings.append(ok("storage", "the account blocks public S3 access as a whole; the bucket relies on that"))
    return findings
