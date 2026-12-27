"""The DIAL groups (permission levels) and the first administrator, in the Cognito user pool of the installation.

Three groups, one per permission level: `user`, `developer`, and the reserved `FULL_ADMIN` group. Members inherit the permissions of their group; the licensing and user management engine only manages who is allowed in.

The first administrator: when the admin group has no member yet, the installer creates the user `admin@dial.ai` with a
unique temporary password and adds it to the admin group, so someone can sign in to DIAL Admin right after the installation and add
users (or set up federated sign-in). Cognito makes the user choose a new password at the first sign-in. The user name is an
e-mail address because the user pool signs users in by e-mail. Once an administrator exists the installer never creates or changes
one again, so deleting this user after real administrators exist is safe.
"""

from __future__ import annotations

import json
import secrets
from typing import Callable

from .config import FULL_ADMIN_GROUP
from .context import Context
from .errors import InstallerError

BOOTSTRAP_ADMIN_EMAIL = "admin@dial.ai"
LEVELS = ("user", "developer", "admin")
PRECEDENCE = {"admin": 1, "developer": 2, "user": 3}
DESCRIPTIONS = {"user": "DIAL users", "developer": "DIAL developers", "admin": "DIAL administrators (DIAL Admin, Flow Builder, Deployment Manager)"}
Say = Callable[[str], None]


def groups(cfg: dict) -> dict[str, str]:
    """permission level -> group name."""
    return {**{level: cfg["identity"]["groups"][level] for level in ("user", "developer")}, "admin": FULL_ADMIN_GROUP}


def admin_roles(cfg: dict) -> list[str]:
    """Preserve explicitly configured legacy roles while using FULL_ADMIN for bootstrap."""
    return list(dict.fromkeys([FULL_ADMIN_GROUP, "admin", cfg["identity"]["groups"]["admin"]]))


def _pool(ctx: Context) -> str:
    return ctx.outputs["identity"]["UserPoolId"]


def ensure_groups(ctx: Context, say: Say) -> None:
    """Create the groups that do not exist yet (a group created by hand with the same name is kept as it is)."""
    pool = _pool(ctx)
    existing = {g["GroupName"] for g in (ctx.cloud.aws_json("cognito-idp", "list-groups", "--user-pool-id", pool,
                                                             check=False) or {}).get("Groups", [])}
    for level, name in groups(ctx.cfg).items():
        if name in existing:
            continue
        say(f"  creating the Cognito group {name} ({level})")
        ctx.cloud.aws("cognito-idp", "create-group", "--user-pool-id", pool, "--group-name", name,
                      "--description", DESCRIPTIONS[level], "--precedence", str(PRECEDENCE[level]), write=True)


def _admin_members(ctx: Context) -> list[dict]:
    data = ctx.cloud.aws_json("cognito-idp", "list-users-in-group", "--user-pool-id", _pool(ctx),
                              "--group-name", groups(ctx.cfg)["admin"])
    return (data or {}).get("Users", [])


def _attributes(user: dict) -> dict:
    return {attr["Name"]: attr["Value"] for attr in user.get("Attributes", [])}


def _bootstrap_member(members: list[dict]) -> dict | None:
    return next((user for user in members if _attributes(user).get("email") == BOOTSTRAP_ADMIN_EMAIL
                 and _attributes(user).get("email_verified") == "true"), None)


def bootstrap_subject(ctx: Context) -> str:
    """Find the verified reserved account in the configured admin group for a read-only upgrade preview."""
    if ctx.cloud.runner.dry_run:
        return ""
    data = ctx.cloud.aws_json("cognito-idp", "list-users-in-group", "--user-pool-id", _pool(ctx),
                              "--group-name", groups(ctx.cfg)["admin"], check=False)
    return _attributes(_bootstrap_member((data or {}).get("Users", [])) or {}).get("sub", "")


def ensure_admin(ctx: Context, say: Say, previous: dict | None = None, *, create: bool = True) -> dict:
    pool = _pool(ctx)
    admin_group = groups(ctx.cfg)["admin"]
    username = BOOTSTRAP_ADMIN_EMAIL
    members = _admin_members(ctx)
    ours = _bootstrap_member(members)
    if not ours and (members or not create):
        return {"username": None, "password": None, "created": False, "subject": ""}
    if ours:
        subject = _attributes(ours).get("sub", "")
        previous = previous or {}
        waiting = ours.get("UserStatus") == "FORCE_CHANGE_PASSWORD"
        password = previous.get("password") if waiting and previous.get("subject") == subject else None
        return {"username": username, "password": password, "created": False, "subject": subject, "waiting": waiting}

    password = "Aa1!" + secrets.token_urlsafe(24)
    say(f"  creating the first administrator {username}")
    result = ctx.cloud.aws("cognito-idp", "admin-create-user", "--user-pool-id", pool, "--username", username,
                           "--temporary-password", password, "--message-action", "SUPPRESS",
                           "--user-attributes", f"Name=email,Value={username}", "Name=email_verified,Value=true",
                           "Name=name,Value=Administrator", "--output", "json", write=True, check=False)
    if result.returncode != 0:
        if "UsernameExistsException" in (result.stderr or ""):
            raise InstallerError(f"{username} already exists outside the {admin_group} group.",
                                 "Verify the Cognito account ownership before assigning it administrator access.")
        raise InstallerError(f"Could not create the first administrator {username} in Cognito.",
                             "Check Cognito AdminCreateUser permission and the pool password policy, then run apply again.")
    user = json.loads(result.stdout or "{}").get("User", {})
    subject = _attributes(user).get("sub")
    if not subject:
        raise InstallerError("Cognito did not return the first administrator's subject.",
                             "Inspect the new Cognito account before proceeding.")
    ctx.cloud.aws("cognito-idp", "admin-add-user-to-group", "--user-pool-id", pool, "--username", user.get("Username") or username,
                  "--group-name", admin_group, write=True)
    return {"username": username, "password": password, "created": True, "subject": subject, "waiting": True}


def prepare(ctx: Context, say: Say, previous: dict | None = None, *, create: bool = True) -> dict | None:
    """Groups and the first administrator. None in a dry run."""
    if ctx.cloud.runner.dry_run:
        return None
    say("\nUsers and groups")
    ensure_groups(ctx, say)
    return ensure_admin(ctx, say, previous, create=create)


def flow_editor_address(hosts: dict[str, str]) -> str:
    """Host and path of the editor, either standalone or served by Chat."""
    return hosts["flows"] if "flows" in hosts else f"{hosts['chat']}/flows"


def interfaces(ctx: Context) -> list[tuple[str, str]]:
    """(name, address) of every interface of the installation, in the order a person needs them."""
    hosts = ctx.cfg["domain"]["hosts"]
    rows = [("Chat", hosts["chat"]), ("Admin", hosts["admin"]), ("Flow Builder", flow_editor_address(hosts)),
            ("DIAL API (Core)", hosts["core"]), ("Themes", hosts["themes"])]
    if ctx.cfg["features"]["analytics"]:
        rows += [("Grafana", hosts["grafana"]), ("Superset", hosts["superset"])]
    return [(name, f"https://{host}") for name, host in rows]


def summary(ctx: Context, records: dict[str, str], account: dict | None, first_install: bool = False) -> str:
    """The message at the end of an installation: where everything is, the DNS records to create, and how to sign in."""
    width = max(len(name) for name, _ in interfaces(ctx))
    lines = ["", "=" * 78, f"  DIAL is installed: {ctx.name} ({ctx.region})", "=" * 78, "", "  Interfaces"]
    lines += [f"    {name:<{width}}  {url}" for name, url in interfaces(ctx)]
    lines += ["", "  DNS records to create (CNAME, or ALIAS to the load balancer in Route 53)"]
    if records:
        host_width = max(len(host) for host in records)
        lines += [f"    {host:<{host_width}}  ->  {target}" for host, target in records.items()]
    else:
        lines.append("    (the load balancer is not ready yet: run ./dial-install status in a few minutes)")
    groups_line = ", ".join(f"{name} ({level})" for level, name in groups(ctx.cfg).items())
    lines += ["", "  First sign-in"]
    if account and account.get("username"):
        lines += [f"    Open        https://{ctx.cfg['domain']['hosts']['admin']}",
                  f"    User name   {account['username']}"]
        if account.get("password"):
            lines += [f"    Password    {account['password']}",
                      "    You choose a new password at the first sign-in (this one is valid for 7 days)."]
        elif account.get("waiting"):
            lines.append("    Password    use the temporary password from the first run, or reset it in Cognito")
        else:
            lines.append("    Password    the one its owner set")
        lines += ["    Then add users in Cognito (or set up federated sign-in) and put each one in a group:"]
    else:
        lines += ["    Sign in with an existing administrator.",
                  "    Users get their permissions from their group:"]
    lines += [f"    {groups_line}", f"    User pool: {_pool(ctx)}"]
    if first_install:
        lines += ["", "  License", "    Activate the tiers you need in DIAL Admin -> License Management before onboarding users or API keys."]
        lines += ["", "  Optional adapter label",
                  "    As FULL_ADMIN, open DIAL Admin -> Adapters and select the Bedrock endpoint.",
                  "    Set Display name to AWS Private Bedrock and save. Model calls also work with the generated name."]
    lines.append("=" * 78)
    return "\n".join(lines)
