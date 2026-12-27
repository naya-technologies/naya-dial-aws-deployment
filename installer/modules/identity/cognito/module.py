"""identity/cognito and identity/cognito-saml."""

import json
import urllib.error
import urllib.request

from dial_install import infra, users
from dial_install.findings import blocking, fail, ok, warn


def _pool_findings(ctx):
    """V2 can suppress profile writes on SDK tokens. Never change a customer's Cognito tier."""
    stack = infra.deployed_stack(ctx, "identity")
    if not stack:
        return []
    if ctx.cfg["identity"]["provider"] == "cognito":
        # The deploy command reuses omitted parameters on updates. Removing SAML
        # from dial.yaml alone would leave the previous IdP and trigger active.
        if any(p["ParameterKey"] in ("SAMLProviderName", "SAMLMetadataURL") and p.get("ParameterValue")
               for p in stack.get("Parameters", [])):
            return [fail("identity", "the installed Cognito stack still has a SAML provider",
                         "Restore identity.provider: cognito-saml and its settings. "
                         "Switching an existing SAML pool to native-only login requires a separate migration.")]
        return []
    pool_id = next((o["OutputValue"] for o in stack.get("Outputs", []) if o["OutputKey"] == "UserPoolId"), None)
    if not pool_id:
        return [fail("identity", "the existing identity stack has no UserPoolId output",
                     "Check the identity stack in CloudFormation and wait for it to finish before retrying.")]
    details = ctx.cloud.aws_json("cognito-idp", "describe-user-pool", "--user-pool-id", pool_id, check=False)
    tier = (details or {}).get("UserPool", {}).get("UserPoolTier")
    if not tier:
        return [fail("identity", "could not verify the Cognito user pool tier",
                     "Check cognito-idp:DescribeUserPool access and use an up-to-date AWS CLI.")]
    if tier not in ("ESSENTIALS", "PLUS"):
        return [fail("identity", f"Cognito tier {tier} does not support the required SAML token customization",
                     "Review the user pool tier with its owner. The installer requires Essentials or Plus for SAML and does not change tiers.")]
    if not any(p["ParameterKey"] == "SAMLGroupMappingJson" for p in stack.get("Parameters", [])):
        return [warn("identity", "enabling SAML role mapping on an existing Cognito pool",
                     "Revoke old sessions and verify existing custom:groups values before the upgrade. "
                     "A token refresh reads stored attributes without contacting the IdP.")]
    return []


def check(ctx):
    identity = ctx.cfg["identity"]
    saml = identity["provider"] == "cognito-saml"
    if saml and not identity["saml"].get("group_mapping"):
        return [fail("identity", "identity.saml.group_mapping is required before deploying SAML infrastructure",
                     "Map one or more of user, developer and admin to exact GroupName values from the trusted IdP. "
                     "Review existing custom:groups values and revoke old sessions before enabling the mapping.")]
    findings = _pool_findings(ctx)
    if not blocking(findings):
        if not saml:
            return [ok("identity", "Cognito-managed users (no external identity provider)")]
        findings += _check_metadata(identity["saml"]["metadata_url"])
    return findings


def _check_metadata(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 (https enforced by schema)
            status = response.status
    except urllib.error.HTTPError as error:
        return [fail("identity", f"SAML metadata URL answered HTTP {error.code}: {url}",
                     "Cognito downloads this URL itself, so it must be reachable from the internet.")]
    except (urllib.error.URLError, TimeoutError) as error:
        return [warn("identity", f"could not reach the SAML metadata URL from this machine ({error})",
                     "Cognito downloads it from AWS, so it must be reachable from the internet; "
                     "this machine may simply be on a different network.")]
    return [ok("identity", f"SAML metadata reachable (HTTP {status})")]


def parameters(ctx):
    identity = ctx.cfg["identity"]
    hosts = ctx.cfg["domain"]["hosts"]
    params = {
        "UserPoolName": identity["user_pool_name"],
        "ChatHost": hosts["chat"],
        "AdminHost": hosts["admin"],
        # An omitted override would keep the standalone editor's previous host on stack updates.
        "FlowsHost": hosts.get("flows", ""),
        "FlowsCoreHost": hosts["flows-core"],
        "DisableSelfRegistration": str(not identity["self_registration"]).lower(),
        "HostedUIDomainPrefix": identity.get("hosted_ui_domain_prefix", ""),
        "InvitationSenderArn": identity.get("invitation_sender_arn", ""),
        "InvitationSenderEmail": identity.get("invitation_sender_email", ""),
        "EnableDesktopApp": str(ctx.cfg["features"]["desktop_app"]).lower(),
    }
    if identity["provider"] == "cognito-saml":
        saml = identity["saml"]
        roles = users.groups(ctx.cfg)
        mapping = {group: roles[level] for level, group in saml["group_mapping"].items()}
        params.update({
            "SAMLProviderName": saml["provider_name"],
            "SAMLMetadataURL": saml["metadata_url"],
            "SAMLIdpSignout": str(saml["idp_signout"]).lower(),
            "SAMLGroupMappingJson": json.dumps(mapping, ensure_ascii=False, sort_keys=True),
        })
    return params


def finalize_outputs(ctx, raw):
    """The Desktop client exists only when features.desktop_app is on; its id is empty otherwise."""
    return {**raw, "DesktopClientId": raw.get("DesktopClientId", "")}
