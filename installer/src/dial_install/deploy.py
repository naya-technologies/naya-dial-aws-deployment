"""The DIAL platform: Helm install, upgrade, verification and status.

Install and upgrade share one code path (`helm upgrade --install`), so the first
install and every later version upgrade render values the same way. Helm is never
run with --wait; readiness is verified separately so failures are readable.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from typing import Any, Callable

import yaml

from .cloud import Cloud
from .context import Context
from .errors import CommandError, InstallerError
from . import values as values_pkg

# Paths whose values are never printed: credentials, keys, and URIs that embed credentials.
_SENSITIVE = re.compile(r"(secret|password|token|api_?key|signing|salt|database_uri|credential|config\.json|(^|[._])key$)", re.I)


# ---- inputs ---------------------------------------------------------------
def prepare(ctx: Context, *, first_install: bool = False) -> None:
    """Resolve the values that only exist at runtime (Cognito client secrets) and the registrations of the installed add-ons."""
    from . import addons, users               # imported late: addons uses this module
    # Older installations may have active users outside the registry. An upgrade or add-on
    # must not enable admission enforcement for them solely because the fresh default changed.
    if not first_install and ctx.cache.get("preserve_user_management") and not ctx.cloud.runner.dry_run:
        live = live_values(ctx)
        dial, admin = live.get("dial", {}), live.get("admin", {})
        core = dial.get("core", {}).get("env", {})
        settings = [core.get("aidial.userManagement.enabled", False), core.get("aidial.userManagement.enforceRequests")]
        for component in (dial.get("chat", {}), admin.get("backend", {}), admin.get("frontend", {})):
            settings.append(component.get("env", {}).get("USER_MANAGEMENT_ENFORCE_ACCESS"))
        modes = {str(value).lower() for value in settings if value is not None}
        if modes not in ({"true"}, {"false"}):
            raise InstallerError("Installed user registry and admission settings differ.",
                                 "Check existing users and explicitly set features.user_management before continuing.")
        ctx.cfg["features"]["user_management"] = modes == {"true"}
    addons.remember_registrations(ctx)
    ctx.cache["bootstrap_admin_subject"] = users.bootstrap_subject(ctx)
    identity = ctx.outputs["identity"]
    pool = identity["UserPoolId"]

    def client_secret(client_id: str) -> str:
        try:
            data = ctx.cloud.aws_json("cognito-idp", "describe-user-pool-client",
                                      "--user-pool-id", pool, "--client-id", client_id)
        except CommandError as error:
            if ctx.cloud.runner.dry_run:
                return "<cognito-client-secret>"
            if "AccessDenied" in error.stderr or "NotAuthorized" in error.stderr:
                hint = "Grant the installer cognito-idp:DescribeUserPoolClient for this pool, then retry."
            elif "PrivateLink" in error.stderr:
                hint = (f"Cognito does not accept calls for a user pool with a sign-in domain through a VPC endpoint, and this shell "
                        f"reaches cognito-idp.{ctx.region}.amazonaws.com through one. Turn off private DNS on that endpoint so that "
                        f"the name resolves to the public address (it must have a NAT or another way out):\n"
                        f"  aws ec2 describe-vpc-endpoints --region {ctx.region} --filters Name=service-name,Values="
                        f"com.amazonaws.{ctx.region}.cognito-idp --query 'VpcEndpoints[].VpcEndpointId' --output text\n"
                        f"  aws ec2 modify-vpc-endpoint --vpc-endpoint-id <that id> --no-private-dns-enabled --region {ctx.region}\n"
                        "Then run the same command again.")
            else:
                hint = (f"Check HTTPS and DNS from this shell to cognito-idp.{ctx.region}.amazonaws.com "
                        "and confirm the pool and app client exist. The saved chart does not replace this API call.")
            detail = error.stderr.strip().splitlines()[-1][:300] if error.stderr.strip() else ""
            raise InstallerError("Cannot read Cognito client settings." + (f"\nAWS answered: {detail}" if detail else ""), hint) from error
        if ctx.cloud.runner.dry_run and not data:
            return "<cognito-client-secret>"
        secret = (data or {}).get("UserPoolClient", {}).get("ClientSecret")
        if not secret:
            raise InstallerError("Cannot read Cognito client secret.", "Check the app client configuration and permissions.")
        return secret

    issuer = f"https://cognito-idp.{ctx.region}.amazonaws.com/{pool}"
    shared = client_secret(identity["ClientId"])
    ctx.cache["cognito"] = {
        "issuer": issuer,
        "jwks_url": issuer + "/.well-known/jwks.json",
        "client_secret": shared,
        "admin_client_secret": shared if identity["AdminClientId"] == identity["ClientId"] else client_secret(identity["AdminClientId"]),
    }


def chart_defaults(ctx: Context) -> dict:
    """The default values of the chart release being installed (its placeholders are still in place)."""
    repository, version = chart_ref(ctx)
    result = ctx.cloud.runner.run(["helm", "show", "values", repository, *(["--version", version] if version else [])])
    return yaml.safe_load(result.stdout) or {}


def render(ctx: Context) -> dict:
    """The values for `helm upgrade`: what the installer sets, plus the settings someone changed in the cluster by hand (kept)."""
    if "rendered" in ctx.cache:
        return ctx.cache["rendered"]
    defaults = chart_defaults(ctx)
    document = values_pkg.build(ctx, defaults)
    ctx.cache["managed_paths"] = sorted(leaf_paths(document))
    kept = hand_made(ctx, document, defaults)
    if kept:
        values_pkg.layer_over(kept, document)            # the installer's own values win; the rest of the live values stay
        document = kept
    ctx.cache["rendered"] = document
    return document


def leaf_paths(node: Any, prefix: str = "") -> set[str]:
    """Dotted paths of every value in a values tree (a list is one value)."""
    if isinstance(node, dict) and node:
        return set().union(*(leaf_paths(value, f"{prefix}{key}.") for key, value in node.items()))
    return {prefix.rstrip(".")} if prefix else set()


def _get(node: Any, path: list[str]) -> Any:
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


_MISSING = object()


def hand_made(ctx: Context, document: dict, defaults: dict) -> dict:
    """Settings of the installed release that the installer did not set last time (someone set them by hand, for example with
    `helm upgrade --set`): they are kept, if the new chart still has them. Without a record of what the installer set (an
    installation from an older installer) nothing is kept, as before."""
    if ctx.cloud.runner.dry_run or installed(ctx) is None:
        return {}
    from . import handoff
    previous = handoff.load_managed_paths(ctx)
    if previous is None:
        return {}
    live = live_values(ctx)
    new = leaf_paths(document)
    kept: dict = {}
    names = []
    # The privileged bootstrap Job always uses the release image and the installation secret.
    # A retained override must not silently select a different runtime after registration.
    registering = (defaults.get("installer", {}).get("coreServiceKeyRegistration") is True
                   and ctx.cfg["features"]["user_management"])
    registration_paths = {"dial.core.image.registry", "dial.core.image.repository", "dial.core.image.tag",
                          "dial.core.image.digest", "dial.core.env.SPEC_STRING", "ef-backend.enabled", "eval-metrics.enabled"}
    for path in sorted(leaf_paths(live) - set(previous) - new):
        parts = path.split(".")
        if "webSearchToolsetId" in defaults.get("global", {}) and path in {
            "dial.chat.env.APP_WEB_SEARCH_TOOLSET_ID", "quickapps.env.MANAGED_CHAT_WEB_SEARCH_TOOLSET_ID",
            "flows-core.env.WEB_SEARCH_TOOLSET_ID",
        }:
            continue  # The chart binds all three to the add-on setting.
        if path == "dial.chat.env.APP_FLOWS_URL" and "flows" not in defaults:
            continue  # The embedded editor only uses APP_FLOWS_API_BASE.
        if any(p == path or p.startswith(path + ".") or path.startswith(p + ".") for p in new):
            continue                                     # the installer sets this value (or part of it) now
        if _get(defaults, parts[:-1]) is _MISSING:
            continue                                     # the new chart has no such setting any more
        if registering and path in registration_paths and _get(live, parts) != _get(defaults, parts):
            raise InstallerError(f"Retained Helm setting {path} conflicts with Core service key registration.",
                                 "Review this override against the target release before upgrading. No secret values are shown.")
        target = kept
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = _get(live, parts)
        names.append(path)
    ctx.cache["kept_values"] = names
    return kept


# ---- chart access ----------------------------------------------------------
def chart_ref(ctx: Context) -> tuple[str, str]:
    """(oci reference, version) of the chart to deploy."""
    """(chart reference, version). A local chart directory (vendor pre-publish check) has no version."""
    local = ctx.cache.get("local_chart")
    if local:
        return str(local), None
    return ctx.release["chart"]["repository"], ctx.release["chart"]["version"]


def registry_login(cloud: Cloud, repository: str) -> None:
    """Log Helm in to the registry that hosts `repository` (an oci:// reference)."""
    host = repository.removeprefix("oci://").split("/", 1)[0]
    match = re.search(r"\.ecr\.([a-z0-9-]+)\.amazonaws\.com$", host)
    region = match.group(1) if match else cloud.region        # ECR tokens are valid only in the registry's region
    argv = ["aws", "ecr", "get-login-password", "--region", region]
    if cloud.profile:
        argv += ["--profile", cloud.profile]
    token = cloud.runner.run(argv)
    cloud.runner.run(["helm", "registry", "login", "--username", "AWS", "--password-stdin", host],
                     input_text=token.stdout)


# ---- install / upgrade -----------------------------------------------------
def helm_upgrade(ctx: Context, say: Callable[[str], None]) -> None:
    repository, version = chart_ref(ctx)
    release = ctx.release["helm_release"]
    ctx.cache.pop("rendered", None)                      # always from the current state (Core's configuration may have changed)
    document = render(ctx)

    handle, path = tempfile.mkstemp(prefix="dial-values-", suffix=".yaml")
    try:
        os.fchmod(handle, 0o600)                       # the file contains secrets
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            yaml.safe_dump(document, stream, default_flow_style=False, allow_unicode=True)
        say(f"  helm upgrade --install {release['name']} (chart {version or 'local ' + repository})")
        ctx.cloud.helm(
            "upgrade", "--install", release["name"], repository,
            *(["--version", version] if version else []),             # a local chart directory has no version to pin
            "--namespace", release["namespace"], "--create-namespace",
            "--values", path,
            "--timeout", "15m",
            write=True, stream=True,
        )
    finally:
        os.unlink(path)
    from . import handoff
    handoff.save_managed_paths(ctx, ctx.cache.get("managed_paths", []))   # what the installer set: the rest is someone's own


def installed(ctx: Context) -> dict | None:
    """Helm's view of the release: {'chart': ..., 'revision': ..., 'status': ...} or None."""
    release = ctx.release["helm_release"]
    result = ctx.cloud.helm("list", "--namespace", release["namespace"], "--filter", f"^{release['name']}$",
                            "--output", "json")
    try:
        rows = json.loads(result.stdout)
        if rows == []:
            return None
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError
        row = rows[0]
        chart = row["chart"]                                # e.g. naya-helm-deployment-2026.10.1
        if not isinstance(chart, str) or not isinstance(row["status"], str):
            raise ValueError
        return {"chart": chart, "revision": int(row["revision"]), "status": row["status"],
                "chart_version": chart.split("-", 3)[-1] if chart.count("-") >= 3 else chart}
    except (KeyError, TypeError, ValueError) as error:
        raise InstallerError("Cannot determine the installed release from the Helm list response.") from error


def live_values(ctx: Context) -> dict:
    release = ctx.release["helm_release"]
    result = ctx.cloud.helm("get", "values", release["name"], "--namespace", release["namespace"], "--output", "json")
    return json.loads(result.stdout or "{}") or {}


# ---- diff between live and new values (secrets are never printed) ------------
def diff(old: Any, new: Any, path: str = "") -> list[str]:
    changes: list[str] = []
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            here = f"{path}.{key}" if path else str(key)
            if key not in old:
                changes.append(f"+ {here}")
            elif key not in new:
                changes.append(f"- {here}")
            else:
                changes.extend(diff(old[key], new[key], here))
    elif old != new:
        label = "(value hidden)" if _SENSITIVE.search(path) else f"{_short(old)} -> {_short(new)}"
        changes.append(f"~ {path}: {label}")
    return changes


def _short(value: Any) -> str:
    text = json.dumps(value) if not isinstance(value, str) else value
    return text if len(text) <= 60 else text[:57] + "..."


# ---- verification -----------------------------------------------------------
def wait_until_ready(ctx: Context, say: Callable[[str], None], timeout_minutes: int = 20) -> list[str]:
    """Wait for every Deployment/StatefulSet of the release. Returns names that did not become ready."""
    if ctx.cloud.runner.dry_run:
        return []
    namespace = ctx.release["helm_release"]["namespace"]
    pending: list[str] = []
    deadline = time.monotonic() + timeout_minutes * 60
    try:
        listings = {kind: ctx.cloud.kubectl_json("-n", namespace, "get", kind) for kind in ("deployment", "statefulset")}
    except ValueError as error:
        raise InstallerError(f"Cannot read the workload list in namespace {namespace}.") from error
    if (any(not isinstance(data, dict) or not isinstance(data.get("items"), list) for data in listings.values())
            or not listings["deployment"]["items"]):
        raise InstallerError(f"Cannot verify DIAL workloads in namespace {namespace}.",
                             "Check the cluster connection, deployment and statefulset permissions, then retry.")
    total, ready = sum(len(found["items"]) for found in listings.values()), 0
    for kind, listing in listings.items():
        for item in listing["items"]:
            name = item["metadata"]["name"]
            remaining = max(int(deadline - time.monotonic()), 30)
            say(f"  waiting for {kind}/{name}")
            if getattr(say, "is_screen", False):
                say.note("services", f"{ready} of {total}, {name}")
            result = ctx.cloud.kubectl("-n", namespace, "rollout", "status", f"{kind}/{name}",
                                       f"--timeout={remaining}s", check=False)
            if result.returncode != 0:
                pending.append(f"{kind}/{name}")
            else:
                ready += 1
    return pending


def ingress_hostnames(ctx: Context) -> dict[str, str]:
    """host name -> load balancer DNS name, for the DNS records the customer must create."""
    namespace = ctx.release["helm_release"]["namespace"]
    listing = ctx.cloud.kubectl_json("-n", namespace, "get", "ingress", check=False) or {"items": []}
    records: dict[str, str] = {}
    for item in listing["items"]:
        balancer = item.get("status", {}).get("loadBalancer", {}).get("ingress", [])
        target = balancer[0].get("hostname", "") if balancer else ""
        for rule in item["spec"].get("rules", []):
            records[rule["host"]] = target or "(still provisioning)"
    return dict(sorted(records.items()))


def rollback_command(ctx: Context, revision: int) -> str:
    release = ctx.release["helm_release"]
    return (f"helm rollback {release['name']} {revision} --namespace {release['namespace']} "
            f"--kube-context {ctx.cloud.kube_context}")
