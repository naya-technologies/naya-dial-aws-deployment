"""Exercise the exact pre-token handler shipped in the Cognito stack, with installer-generated settings."""

import json
import os
from unittest import mock

from helpers import Base, example, make_ctx, ok_json, owned_stack, resolved
from dial_install import config, schema
from dial_install.findings import blocking
from dial_install.runner import Result
from test_modules import template


SAML = {
    "provider_name": "OurIdP",
    "metadata_url": "https://idp.example.org/metadata.xml",
    "group_mapping": {"user": "Staff", "developer": "R&D Team", "admin": "Approvers"},
}
IDENTITY = {
    "provider": "cognito-saml",
    "saml": SAML,
    "groups": {"user": "employees", "developer": "builders", "admin": "old-admin"},
}
PROVIDER = {"providerName": "OurIdP", "providerType": "SAML", "primary": True, "userId": "alice"}
SIGN_IN = "TokenGeneration_HostedAuth"
REFRESH = "TokenGeneration_RefreshTokens"


def identity_module(ctx):
    return next(module for module in ctx.modules if module.slot == "identity")


METADATA = (b'<EntityDescriptor xmlns="urn:oasis:names:tc:SAML:2.0:metadata"><IDPSSODescriptor><KeyDescriptor>'
            b'<X509Data xmlns="http://www.w3.org/2000/09/xmldsig#"><X509Certificate>MIIC</X509Certificate></X509Data>'
            b'</KeyDescriptor></IDPSSODescriptor></EntityDescriptor>')


class SamlConfigurationTests(Base):
    def test_provider_and_group_names(self):
        raw = example()
        for key, invalid in (
            ("provider_name", ("", " ", " OurIdP", "a" * 33, "idp\n", "COGNITO")),
            ("group_mapping", ({}, {"operator": "Owners"}, {"user": []}, {"admin": ""}, {"developer": " Team"},
                               {"user": "[]"}, {"admin": "X\nY"}, {"user": "Staff", "admin": "STAFF"})),
        ):
            for value in invalid:
                with self.subTest(key=key, value=value):
                    raw["identity"] = {**IDENTITY, "saml": {**SAML, key: value}}
                    errors = schema.validate(raw, config.load_schema()) or config.semantic_errors(resolved(raw))
                    self.assertTrue(any(f"identity.saml.{key}" in error for error in errors), errors)

    def test_config_admin_and_existing_admin_alias_cannot_become_lower_permission_levels(self):
        for level in ("user", "developer"):
            for alias in ("ConfigAdmin", "configadmin", "OLD-ADMIN", "admin", "FULL_ADMIN"):
                with self.subTest(level=level, alias=alias):
                    groups = {**IDENTITY["groups"], level: alias}
                    errors = config.semantic_errors(resolved(identity={**IDENTITY, "groups": groups}))
                    self.assertTrue(any("identity.groups" in error for error in errors))

    def test_legacy_configuration_stays_readable_but_cannot_silently_enable_saml_roles(self):
        raw = example()
        raw["identity"] = {**IDENTITY, "saml": {k: v for k, v in SAML.items() if k != "group_mapping"}}
        self.assertEqual(schema.validate(raw, config.load_schema()), [])
        ctx = make_ctx(cfg=resolved(raw))
        self.assertEqual(config.semantic_errors(ctx.cfg), [])
        problems = blocking(identity_module(ctx).check(ctx))
        self.assertIn("identity.saml.group_mapping", problems[0].message)
        self.assertFalse(ctx.cloud.runner.calls)

    @mock.patch("urllib.request.urlopen")
    def test_saml_preflight_requires_a_compatible_pool_without_upgrading_it(self, fetch):
        fetch.return_value.__enter__.return_value.status = 200
        fetch.return_value.__enter__.return_value.read.return_value = METADATA
        stack = ok_json({"Stacks": [owned_stack("identity", Outputs=[{"OutputKey": "UserPoolId", "OutputValue": "us-east-1_pool"}])]})
        absent = Result(254, "", "ValidationError: Stack with id acme-identity does not exist")
        denied = Result(254, "", "AccessDenied")
        for existing, pool, should_block in (
            (absent, None, False), (ok_json({"Stacks": [owned_stack("identity", "CREATE_IN_PROGRESS")]}), None, True), (stack, denied, True),
            (stack, ok_json({"UserPool": {"UserPoolTier": "LITE"}}), True),
            (stack, ok_json({"UserPool": {"UserPoolTier": "ESSENTIALS"}}), False),
            (stack, ok_json({"UserPool": {"UserPoolTier": "PLUS"}}), False),
        ):
            with self.subTest(existing=existing, pool=pool):
                ctx = make_ctx(cfg=resolved(identity=IDENTITY), responses={
                    ("aws", "cloudformation", "describe-stacks"): existing,
                    ("aws", "cognito-idp", "describe-user-pool"): pool,
                })
                findings = identity_module(ctx).check(ctx)
                self.assertEqual(bool(blocking(findings)), should_block)
                if existing == stack and not should_block:
                    self.assertTrue(any("Revoke old sessions" in finding.fix for finding in findings))
                self.assertFalse(ctx.cloud.runner.writes)

    def test_switching_a_saml_stack_to_native_does_not_silently_keep_the_idp(self):
        for key in ("SAMLProviderName", "SAMLMetadataURL"):
            stack = owned_stack("identity", "UPDATE_COMPLETE", Parameters=[{"ParameterKey": key, "ParameterValue": "old"}])
            ctx = make_ctx(responses={("aws", "cloudformation", "describe-stacks"): ok_json({"Stacks": [stack]})})
            findings = blocking(identity_module(ctx).check(ctx))
            self.assertIn("still has a SAML provider", findings[0].message)
            self.assertEqual(ctx.cloud.runner.writes, [])

    def test_both_triggers_are_conditional_and_invocation_is_bound_to_this_pool(self):
        ctx = make_ctx(responses={("aws", "cloudformation", "describe-stacks"):
                                  Result(254, "", "ValidationError: Stack does not exist")})
        module = identity_module(ctx)
        self.assertNotIn("SAMLGroupMappingJson", module.parameters(ctx))
        self.assertFalse(blocking(module.check(ctx)))
        self.assertEqual(len(ctx.cloud.runner.calls), 1)
        self.assertFalse(ctx.cloud.runner.writes)
        stack = template(module)
        resources = stack["Resources"]
        for name in ("Function", "Role", "InvokePermission", "LogGroup"):
            self.assertEqual(resources[f"PreTokenGeneration{name}"]["Condition"], "SAMLProviderEnabled")
        permission = resources["PreTokenGenerationInvokePermission"]["Properties"]
        self.assertEqual(permission["SourceArn"], {"GetAtt": "UserPool.Arn"})
        self.assertEqual(permission["SourceAccount"], {"Ref": "AWS::AccountId"})
        self.assertEqual(permission["Principal"], "cognito-idp.amazonaws.com")
        self.assertEqual(permission["FunctionName"], {"GetAtt": "PreTokenGenerationFunction.Arn"})
        condition, triggers, disabled = resources["UserPool"]["Properties"]["LambdaConfig"]["If"]
        self.assertEqual(stack["Conditions"][condition],
                         {"Or": [{"Condition": "InvitationEmailEnabled"}, {"Condition": "SAMLProviderEnabled"}]})
        self.assertEqual(disabled, {"Ref": "AWS::NoValue"})
        self.assertEqual(triggers["CustomMessage"]["If"], ["InvitationEmailEnabled", {"GetAtt": "UserInvitationMessage.Arn"}, disabled])
        self.assertEqual(triggers["PreTokenGenerationConfig"]["If"], [
            "SAMLProviderEnabled", {"LambdaArn": {"GetAtt": "PreTokenGenerationFunction.Arn"}, "LambdaVersion": "V2_0"}, disabled,
        ])
        for name in ("ChatAppClient", "DesktopAppClient"):
            client = resources[name]["Properties"]
            self.assertEqual(client["WriteAttributes"]["If"], ["SAMLProviderEnabled", ["email", "name", "custom:groups"], disabled])
            self.assertIn("ALLOW_USER_PASSWORD_AUTH", client["ExplicitAuthFlows"])
            self.assertIn("ALLOW_REFRESH_TOKEN_AUTH", client["ExplicitAuthFlows"])
            self.assertEqual(client["AllowedOAuthScopes"], ["email", "openid", "profile"])


class PreTokenTests(Base):
    @classmethod
    def setUpClass(cls):
        ctx = make_ctx(cfg=resolved(identity=IDENTITY))
        module = identity_module(ctx)
        params = module.parameters(ctx)
        function = template(module)["Resources"]["PreTokenGenerationFunction"]["Properties"]
        env = {k: params[v["Ref"]] for k, v in function["Environment"]["Variables"].items()}
        namespace = {}
        with mock.patch.dict(os.environ, env):
            exec(function["Code"]["ZipFile"], namespace)
        cls.handler = staticmethod(namespace["handler"])

    def issue(self, attributes, trigger=SIGN_IN, version="2", native=None):
        groups = {"groupsToOverride": ["FULL_ADMIN", "other"], "iamRolesToOverride": ["arn:role"], "preferredRole": "arn:role"}
        event = {
            "version": version, "triggerSource": trigger,
            "request": {"userAttributes": attributes, "groupConfiguration": groups if native is None else native,
                        "scopes": ["openid", "email", "profile", "aws.cognito.signin.user.admin"]},
            "response": {},
        }
        details = self.handler(event, None)["response"]["claimsAndScopeOverrideDetails"]
        self.assertEqual(details["accessTokenGeneration"], {"scopesToSuppress": ["aws.cognito.signin.user.admin"]})
        self.assertEqual(details["idTokenGeneration"], {"claimsToSuppress": ["custom:groups"]})
        return details["groupOverrideDetails"]

    def saml(self, raw):
        return {"cognito:user_status": "EXTERNAL_PROVIDER", "identities": json.dumps([PROVIDER]), "custom:groups": raw}

    def test_native_login_password_change_and_refresh_preserve_every_native_group(self):
        for trigger in (SIGN_IN, "TokenGeneration_Authentication", "TokenGeneration_NewPasswordChallenge", REFRESH):
            for raw in ("[]", "Approvers", "[invalid"):
                with self.subTest(trigger=trigger, raw=raw):
                    attrs = {"cognito:user_status": "CONFIRMED", "custom:groups": raw}
                    self.assertEqual(self.issue(attrs, trigger), {
                        "groupsToOverride": ["FULL_ADMIN", "other"], "iamRolesToOverride": ["arn:role"], "preferredRole": "arn:role",
                    })

    def test_native_profile_cannot_promote_itself_with_the_federated_attribute(self):
        for trigger in (SIGN_IN, "TokenGeneration_Authentication", REFRESH):
            attrs = {"cognito:user_status": "CONFIRMED", "custom:groups": "Approvers"}
            native = {"groupsToOverride": ["employees"], "iamRolesToOverride": []}
            self.assertEqual(self.issue(attrs, trigger, native=native), native)

    def test_trusted_saml_keeps_source_names_and_adds_each_mapped_role_once(self):
        for trigger in (SIGN_IN, REFRESH):
            for raw, expected in (
                ("R&D Team", ["R&D Team", "builders"]),
                ("[Staff, R%26D+Team,Staff,Other,Approvers]",
                 ["Staff", "employees", "R&D Team", "builders", "Other", "Approvers", "FULL_ADMIN"]),
                ("[ConfigAdmin,admin,FULL_ADMIN,Approvers,staff]", ["ConfigAdmin", "admin", "FULL_ADMIN", "Approvers", "staff"]),
                ("[R%2526D+Team]", ["R%26D Team"]), ("R%26D+Team", ["R%26D+Team"]),
                ("Staff,Approvers", ["Staff,Approvers"]), ("[Staff,employees]", ["Staff", "employees"]),
                ("Approvers", ["Approvers", "FULL_ADMIN"]), ("[]", []), ("", []), (None, []),
            ):
                with self.subTest(trigger=trigger, raw=raw):
                    self.assertEqual(self.issue(self.saml(raw), trigger), {"groupsToOverride": expected, "iamRolesToOverride": []})

    def test_forty_saml_groups_survive_sign_in_and_refresh(self):
        from urllib.parse import quote_plus
        groups = ["Staff", "R&D Team", "Data+IT", "Finance, EU", "ישראל"] + [f"Department-{n}" for n in range(35)]
        raw = "[" + ", ".join(quote_plus(g) for g in groups) + "]"
        for trigger in (SIGN_IN, REFRESH):
            result = self.issue(self.saml(raw), trigger)
            self.assertCountEqual(result["groupsToOverride"], [*groups, "employees", "builders"])
            self.assertEqual(result["iamRolesToOverride"], [])

    def test_saml_primary_can_be_a_boolean_or_the_cognito_string(self):
        for trigger in (SIGN_IN, REFRESH):
            for primary in ("true", True):
                with self.subTest(trigger=trigger, primary=primary):
                    attrs = self.saml("Staff")
                    attrs["identities"] = json.dumps([{**PROVIDER, "primary": primary}])
                    self.assertEqual(self.issue(attrs, trigger), {"groupsToOverride": ["Staff", "employees"], "iamRolesToOverride": []})

    def test_saml_primary_requires_exact_true(self):
        for primary in ("false", False, "True", "TRUE", " true ", "1", 1, None, {}):
            with self.subTest(primary=primary), self.assertRaisesRegex(ValueError, "Untrusted"):
                attrs = self.saml("Approvers")
                attrs["identities"] = json.dumps([{**PROVIDER, "primary": primary}])
                self.issue(attrs)

    def test_rejects_untrusted_linked_and_ambiguous_profiles(self):
        attrs = self.saml("Approvers")
        for trigger in (SIGN_IN, REFRESH):
            for identities in ([], [PROVIDER, PROVIDER], [{**PROVIDER, "primary": False}], [{**PROVIDER, "userId": ""}],
                               [{**PROVIDER, "providerName": "Other"}], [{**PROVIDER, "providerType": "OIDC"}], ["OurIdP"]):
                with self.subTest(trigger=trigger, identities=identities), self.assertRaises(ValueError):
                    self.issue({**attrs, "identities": json.dumps(identities)}, trigger)
            with self.assertRaises(ValueError):
                self.issue({**attrs, "cognito:user_status": "CONFIRMED"}, trigger)
            with self.assertRaises(ValueError):
                self.issue({**attrs, "identities": "malformed"}, trigger)
            with self.assertRaises(ValueError):
                self.issue({"cognito:user_status": "EXTERNAL_PROVIDER", "custom:groups": "Approvers"}, trigger)
        with self.assertRaises(ValueError):
            self.issue(attrs, "TokenGeneration_Authentication")
        with self.assertRaises(ValueError):
            self.issue(attrs, version="1")

    def test_malformed_groups_reject_the_whole_assertion(self):
        for raw in (" Approvers", "Staff ", "Approvers]", "[Staff", "[[Staff]]", "[Approvers,]", "[,Staff]",
                    "[Approvers,  Staff]", "[Staff,%20Approvers]", "[Staff,%FF]", "[Approvers,%ZZ]", "Staff\x00", ["Staff"]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.issue(self.saml(raw))
