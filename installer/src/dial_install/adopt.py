"""`dial-install adopt`: take over an installation made by the earlier installer, without rebuilding it.

The earlier installer made one CloudFormation stack with nested stacks (VPCStack, EKSStack, DatabaseStack, CacheStack,
CognitoStack, StorageStack, IAMStack). Their outputs are almost exactly what this installer's modules return, so an adopted
installation uses them through the `adopted` providers instead of creating anything. Only what the earlier installer did not
have is added later by `upgrade --with-infra` (this installer's own IAM roles, the Deployment Manager repository, the Flow
Builder sign-in addresses).

Three steps, which may run in two places (see handoff.py):

    discover  (outside)  find the installation, read its stacks, keep the outputs in S3 (`adopted.json`, no secret)
    read      (cluster)  read the live Helm values of DIAL: the secrets (encryption keys...) go into a new Secrets Manager
                         secret `dial/<name>`, the settings (host names, certificate...) into the progress
    write     (outside)  write dial.yaml (and keep it in S3)

The live values are read with this installer's own chart: wherever the chart has a PLACEHOLDER_<NAME>, the live value at the
same place is the value of <NAME>. The encryption keys must be found; DIAL's stored data cannot be read without them.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable

import yaml

from . import handoff
from .cloud import Cloud
from .context import Context
from .errors import InstallerError
from .values import placeholders, substitute

Say = Callable[[str], None]
SLOTS = {"VPCStack": "network", "EKSStack": "compute", "StorageStack": "storage", "CacheStack": "cache",
         "DatabaseStack": "database", "CognitoStack": "identity", "IAMStack": "iam"}
CONTRACT = {
    "network": ["VPCId", "PublicSubnet1Id", "PublicSubnet2Id", "PrivateSubnet1Id", "PrivateSubnet2Id", "PrivateRouteTableId",
                "ALBSecurityGroupId", "EKSSecurityGroupId", "RDSSecurityGroupId", "RedisSecurityGroupId", "VPCESecurityGroupId"],
    "compute": ["ClusterName", "ClusterArn", "ClusterEndpoint", "OIDCProviderArn", "OIDCProviderUrl", "ClusterSecurityGroupId", "NodeRoleArn"],
    "storage": ["S3BucketName", "S3BucketArn", "CodeAppRepositoryUri"],
    "cache": ["RedisEndpoint", "RedisClusterName", "RedisUserId", "RedisCacheArn", "RedisUserArn"],
    "database": ["DBEndpoint", "DBPort", "DBName", "ClusterResourceId"],
    "identity": ["UserPoolId", "ClientId", "CognitoIssuerUrl", "CognitoJWKSUrl", "CognitoHostedUIUrl", "AdminClientId"],
}
MUST_FIND = ("core_encryption_secret", "core_encryption_key")          # without them DIAL's stored data is lost
SETTINGS = ("CHAT_PUBLIC_HOST", "ADMIN_PUBLIC_HOST", "DIAL_PUBLIC_HOST", "THEMES_PUBLIC_HOST", "GRAFANA_PUBLIC_HOST",
            "SUPERSET_PUBLIC_HOST", "FLOWS_PUBLIC_HOST", "FLOWS_CORE_PUBLIC_HOST", "ACM_CERTIFICATE_ARN", "ALB_SCHEME",
            "ANALYTICS_ENABLED", "DEPLOYMENT_MANAGER_ENABLED")
SERVICE_OF = {"CHAT_PUBLIC_HOST": "chat", "ADMIN_PUBLIC_HOST": "admin", "DIAL_PUBLIC_HOST": "core", "THEMES_PUBLIC_HOST": "themes",
              "GRAFANA_PUBLIC_HOST": "grafana", "SUPERSET_PUBLIC_HOST": "superset", "FLOWS_PUBLIC_HOST": "flows",
              "FLOWS_CORE_PUBLIC_HOST": "flows-core"}


# ---- find it -----------------------------------------------------------------------------------------------------------------
def installations(cloud: Cloud) -> list[str]:
    """Stacks of the earlier installer in this account and region: a top stack with nested EKSStack and CognitoStack."""
    data = cloud.aws_json("cloudformation", "list-stacks", "--stack-status-filter", "CREATE_COMPLETE", "UPDATE_COMPLETE",
                          "UPDATE_ROLLBACK_COMPLETE", check=False) or {}
    names = {s["StackName"] for s in data.get("StackSummaries", [])}
    return sorted(name for name in names
                  if any(other.startswith(f"{name}-EKSStack-") for other in names)
                  and any(other.startswith(f"{name}-CognitoStack-") for other in names))


def discover(cloud: Cloud, stack: str) -> dict:
    """Everything this installer needs from the earlier one's stacks (no secret)."""
    resources = (cloud.aws_json("cloudformation", "describe-stack-resources", "--stack-name", stack, check=False) or {}).get("StackResources", [])
    nested = {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in resources if r["ResourceType"] == "AWS::CloudFormation::Stack"}
    missing = [logical for logical in SLOTS if logical not in nested]
    if missing:
        raise InstallerError(f"{stack} is not an installation of the earlier installer (no {', '.join(missing)}).",
                             "Name the top stack of the installation: ./dial-install adopt --stack <name>")
    slots: dict[str, dict] = {}
    for logical, slot in SLOTS.items():
        found = (cloud.aws_json("cloudformation", "describe-stacks", "--stack-name", nested[logical]) or {})["Stacks"][0]
        outputs = {o["OutputKey"]: o["OutputValue"] for o in found.get("Outputs", []) if not _secret(o["OutputKey"])}
        if slot in CONTRACT:
            absent = [key for key in CONTRACT[slot] if key not in outputs]
            if absent:
                raise InstallerError(f"The {logical} of {stack} does not have: {', '.join(absent)}.",
                                     "This installation was made by an installer version that cannot be adopted automatically.")
        slots[slot] = outputs
    top = (cloud.aws_json("cloudformation", "describe-stacks", "--stack-name", stack) or {})["Stacks"][0]
    params = {p["ParameterKey"]: p.get("ParameterValue", "") for p in top.get("Parameters", []) if not _secret(p["ParameterKey"])}
    cluster = slots["compute"]["ClusterName"]
    described = (cloud.aws_json("eks", "describe-cluster", "--name", cluster) or {}).get("cluster", {})
    return {
        "stack": stack, "cluster_name": cluster, "slots": slots,
        "public_endpoint": bool(described.get("resourcesVpcConfig", {}).get("endpointPublicAccess", True)),
        "kubernetes_version": described.get("version"),
        "cilium": "CiliumBootstrapPhase" in params, "domain": params.get("DomainName", ""),
    }


def _secret(name: str) -> bool:
    return re.search(r"secret|password|token", name, re.I) is not None


# ---- the record, for the adopted providers -----------------------------------------------------------------------------------
def save_record(ctx: Context, record: dict) -> None:
    handoff._put(ctx, "adopted.json", json.dumps(record, indent=1).encode())


def record(ctx: Context) -> dict:
    """The outputs of the earlier installer's stacks, kept in S3 by `adopt` (read once per run)."""
    if "adopted" not in ctx.cache:
        found = handoff._json(handoff._get(ctx.cloud, handoff.bucket(ctx), handoff.key(ctx, "adopted.json")))
        if not found:
            raise InstallerError(f"Installation {ctx.name} is marked as adopted, but its record is missing in S3.",
                                 f"Run: ./dial-install adopt --stack {ctx.cfg.get('adopt', {}).get('stack', ctx.name)}")
        ctx.cache["adopted"] = found
    return ctx.cache["adopted"]


def slot_outputs(ctx: Context, slot: str) -> dict[str, str]:
    return dict(record(ctx)["slots"][slot])


# ---- read the live values ----------------------------------------------------------------------------------------------------
def invert(defaults: Any, live: Any, found: dict[str, str] | None = None) -> dict[str, str]:
    """{placeholder name: live value}: wherever the chart's default has PLACEHOLDER_<NAME>, the live value at the same place."""
    found = {} if found is None else found
    if isinstance(defaults, dict) and isinstance(live, dict):
        for key, value in defaults.items():
            if key in live:
                invert(value, live[key], found)
    elif isinstance(defaults, list) and isinstance(live, list):
        for value, actual in zip(defaults, live):
            invert(value, actual, found)
    elif isinstance(defaults, str) and isinstance(live, str) and substitute.TOKEN.search(defaults):
        names = substitute.TOKEN.findall(defaults)
        pattern = "^" + "".join(
            f"(?P<{part}>.+?)" if index % 2 else re.escape(part)
            for index, part in enumerate(substitute.TOKEN.split(defaults))) + "$"
        if len(set(names)) == len(names):
            match = re.match(pattern, live, re.S)
            if match:
                for name in names:
                    found.setdefault(name, match.group(name))
    return found


def secret_document(values: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """The installer's secret, from the live values. Returns (document, keys that had to be generated)."""
    from . import secrets as secrets_mod
    aliases = {v: k for k, v in placeholders._SECRET_ALIASES.items()}
    fresh = secrets_mod.generate()
    document, generated = {}, []
    for key in secrets_mod.REQUIRED_KEYS:
        value = values.get(aliases.get(key.name, key.name.upper()))
        if value:
            document[key.name] = value
            continue
        if key.name in MUST_FIND:
            raise InstallerError(f"The live configuration of DIAL does not show {key.name}.",
                                 "Without it the data DIAL stored cannot be read, so the installation is not adopted. "
                                 "Contact Naya with the output of this command.")
        document[key.name] = fresh[key.name]
        generated.append(key.name)
    return document, generated


def create_secret(ctx: Context, document: dict[str, str], say: Say) -> str:
    """Secrets Manager secret `dial/<name>` (the installer's usual secret). An existing one is kept as it is."""
    name = f"dial/{ctx.name}"
    found = ctx.cloud.aws_json("secretsmanager", "describe-secret", "--secret-id", name, check=False)
    if found:
        say(f"  the secret {name} exists already; it is kept")
        return found["ARN"]
    handle, path = tempfile.mkstemp(prefix="dial-adopt-", suffix=".json")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w") as stream:
            json.dump(document, stream)
        result = ctx.cloud.aws("secretsmanager", "create-secret", "--name", name, "--description",
                               f"DIAL installation {ctx.name} (dial-install adopt)", "--secret-string", f"file://{path}",
                               "--output", "json", write=True)
    finally:
        os.unlink(path)
    say(f"  created the secret {name} from the live configuration")
    return json.loads(result.stdout or "{}").get("ARN", f"arn:aws:secretsmanager:{ctx.region}:{ctx.account_id()}:secret:{name}")


# ---- dial.yaml ---------------------------------------------------------------------------------------------------------------
def config_text(ctx: Context, found: dict, facts: dict) -> str:
    slots = found["slots"]
    settings = facts["settings"]
    hosts = {SERVICE_OF[key]: value for key, value in settings.items() if key in SERVICE_OF and value}
    base = found.get("domain") or (hosts.get("chat", "x.").split(".", 1)[1] if hosts.get("chat") else "")
    document = {
        "apiVersion": "dial/v1",
        "name": ctx.name,
        "release": "latest",
        "aws": {"region": ctx.region, "account_id": ctx.account_id()},
        "adopt": {"stack": found["stack"], "cluster_name": found["cluster_name"]},
        "domain": {"base": base, "hosts": hosts, "certificate_arn": settings.get("ACM_CERTIFICATE_ARN", "TODO")},
        "secrets": {"arn": facts["secret_arn"]},
        "network": {"provider": "existing-vpc", "vpc_id": slots["network"]["VPCId"],
                    "subnets": {"private": [slots["network"]["PrivateSubnet1Id"], slots["network"]["PrivateSubnet2Id"]],
                                "public": [slots["network"]["PublicSubnet1Id"], slots["network"]["PublicSubnet2Id"]]},
                    "exposure": "public" if settings.get("ALB_SCHEME") == "internet-facing" else "internal",
                    "create_vpc_endpoints": False},
        "kubernetes": {"public_endpoint": found["public_endpoint"], "cni": "cilium" if found.get("cilium") else "vpc-cni"},
        "features": {"analytics": settings.get("ANALYTICS_ENABLED", "true") != "false",
                     "deployment_manager": settings.get("DEPLOYMENT_MANAGER_ENABLED", "true") != "false"},
    }
    if found.get("kubernetes_version"):
        document["kubernetes"]["version"] = found["kubernetes_version"]
    return ("# Written by `./dial-install adopt` from the installation made by the earlier installer.\n"
            "# Its network, cluster, database, cache, sign-in and storage are used as they are (nothing is rebuilt).\n"
            + yaml.safe_dump(document, sort_keys=False))


def write_config(ctx: Context, path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    handoff.save_config(ctx, path)
