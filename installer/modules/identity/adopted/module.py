"""identity/adopted - the CognitoStack of the earlier installer (see dial_install.adopt).

The earlier installer had no Flow Builder, so its app client lacks Flow Builder's sign-in addresses; they are added (nothing
is removed) before the platform is installed. DIAL Desktop needs its own client and is not offered for adopted installations."""

import json

from dial_install import adopt, users

# Settings of an app client that `update-user-pool-client` resets when they are left out; all of them are sent back as they are.
_KEEP = ("ClientName", "RefreshTokenValidity", "AccessTokenValidity", "IdTokenValidity", "TokenValidityUnits", "ReadAttributes",
         "WriteAttributes", "ExplicitAuthFlows", "SupportedIdentityProviders", "CallbackURLs", "LogoutURLs", "DefaultRedirectURI",
         "AllowedOAuthFlows", "AllowedOAuthScopes", "AllowedOAuthFlowsUserPoolClient", "AnalyticsConfiguration",
         "PreventUserExistenceErrors", "EnableTokenRevocation", "EnablePropagateAdditionalUserContextData", "AuthSessionValidity")


def finalize_outputs(ctx, raw):
    return {**adopt.slot_outputs(ctx, "identity"), "DesktopClientId": ""}


def wanted_urls(ctx):
    hosts = ctx.cfg["domain"]["hosts"]
    backend = f"https://{hosts['flows-core']}"
    editor = f"https://{users.flow_editor_address(hosts)}"
    callbacks = [f"{backend}/auth/callback"]
    if "flows" in hosts:
        callbacks.append(editor)
    return callbacks, [editor, backend]


def before_platform(ctx, say):
    out = ctx.outputs["identity"]
    data = ctx.cloud.aws_json("cognito-idp", "describe-user-pool-client", "--user-pool-id", out["UserPoolId"],
                              "--client-id", out["ClientId"])["UserPoolClient"]
    callbacks, logouts = wanted_urls(ctx)
    missing_callbacks = [u for u in callbacks if u not in data.get("CallbackURLs", [])]
    missing_logouts = [u for u in logouts if u not in data.get("LogoutURLs", [])]
    if not missing_callbacks and not missing_logouts:
        return
    say("  adding the Flow Builder sign-in addresses to the Cognito app client")
    update = {key: data[key] for key in _KEEP if key in data}
    update["CallbackURLs"] = data.get("CallbackURLs", []) + missing_callbacks
    update["LogoutURLs"] = data.get("LogoutURLs", []) + missing_logouts
    ctx.cloud.aws("cognito-idp", "update-user-pool-client", "--user-pool-id", out["UserPoolId"], "--client-id", out["ClientId"],
                  "--cli-input-json", json.dumps(update), write=True)
