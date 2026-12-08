"""Cognito formats and delivers the invitation; this function only supplies placeholders."""
import html
import os


def handler(event, context):
    if event.get("triggerSource") != "CustomMessage_AdminCreateUser":
        return event
    request = event["request"]
    attributes = request.get("userAttributes", {})
    personalized = request.get("clientMetadata", {}).get("invitationTemplate") == "personalized"
    name = attributes.get("given_name") or ""
    greeting = f"Hello {html.escape(name)}," if personalized and name else "Hello,"
    # The URL is deployment configuration, never user-supplied ClientMetadata.
    login_url = os.environ["CHAT_LOGIN_URL"]
    if not login_url.startswith("https://"):
        raise ValueError("CHAT_LOGIN_URL must use HTTPS")
    event.setdefault("response", {}).update({
        "emailSubject": "Your DIAL invitation",
        "emailMessage": (
            f"<p>{greeting}</p><p>You have been invited to DIAL.</p>"
            f"<p>Username: {request['usernameParameter']}<br>"
            f"Temporary password: {request['codeParameter']}</p>"
            f'<p><a href="{html.escape(login_url, quote=True)}">Sign in to DIAL</a></p>'
            "<p>You will be asked to choose a new password when you first sign in. "
            "If the temporary password has expired, contact your administrator.</p>"
        ),
    })
    return event
