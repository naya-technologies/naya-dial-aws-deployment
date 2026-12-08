import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml

INSTALLER = Path(__file__).parents[1]
HANDLER = INSTALLER / "assets/user_invitation_message.py"
spec = importlib.util.spec_from_file_location("invitation", HANDLER)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class UserInvitationMessageTest(unittest.TestCase):
    def test_cloudformation_uses_the_tested_handler(self):
        template = INSTALLER / "modules/identity/cognito/stack.yaml"
        stack = yaml.load(template.read_text(), Loader=yaml.BaseLoader)
        code = stack["Resources"]["UserInvitationMessage"]["Properties"]["Code"]["ZipFile"]
        self.assertEqual(HANDLER.read_text(), code)

    def event(self, template):
        return {"triggerSource": "CustomMessage_AdminCreateUser", "request": {
            "clientMetadata": {"invitationTemplate": template},
            "userAttributes": {"given_name": "<First>", "family_name": "Last"},
            "usernameParameter": "{username}", "codeParameter": "{####}"}}

    @patch.dict(os.environ, {"CHAT_LOGIN_URL": "https://chat.example.com"})
    def test_personalized_message_escapes_names_and_retains_cognito_placeholders(self):
        body = module.handler(self.event("personalized"), None)["response"]["emailMessage"]
        self.assertIn("Hello &lt;First&gt;,", body)
        self.assertNotIn("Last", body)
        self.assertIn("{username}", body)
        self.assertIn("{####}", body)
        self.assertIn("https://chat.example.com", body)

    @patch.dict(os.environ, {"CHAT_LOGIN_URL": "https://chat.example.com"})
    def test_bulk_invitation_is_generic(self):
        body = module.handler(self.event("generic"), None)["response"]["emailMessage"]
        self.assertIn("Hello,", body)
        self.assertNotIn("First", body)

    def test_other_events_are_unchanged(self):
        event = {"triggerSource": "CustomMessage_ForgotPassword"}
        self.assertIs(event, module.handler(event, None))
