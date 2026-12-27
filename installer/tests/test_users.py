"""DIAL groups (permission levels), the first administrator, and the summary at the end of an installation."""

import json
import subprocess
import tempfile
import unittest

import yaml

from helpers import Base, CHART_VALUES_TEXT, PLATFORM_CHART, make_ctx, ok_json, resolved
from dial_install import config, users, values
from dial_install.errors import InstallerError
from dial_install.runner import Result

HAVE_HELM = subprocess.run(["which", "helm"], capture_output=True).returncode == 0
ADMIN = "admin@dial.ai"
SUBJECT = "bootstrap-test-subject"


class Pool:
    """A scripted Cognito user pool."""

    def __init__(self, groups=(), members=(), users_=None):
        self.groups = set(groups)
        self.members = {name: list(m) for name, m in dict(members).items()}
        self.users = dict(users_ or {})                # username -> status
        self.events = []

    def responses(self, fail_create=False):
        return {
            ("aws", "cognito-idp", "list-groups"): lambda argv: ok_json({"Groups": [{"GroupName": g} for g in sorted(self.groups)]}),
            ("aws", "cognito-idp", "create-group"): self.create_group,
            ("aws", "cognito-idp", "list-users-in-group"): self.list_members,
            ("aws", "cognito-idp", "admin-create-user"): Result(1, "", "InvalidPasswordException") if fail_create else self.create_user,
            ("aws", "cognito-idp", "admin-add-user-to-group"): self.add,
        }

    def arg(self, argv, name):
        return argv[argv.index(name) + 1]

    def create_group(self, argv):
        self.groups.add(self.arg(argv, "--group-name"))
        self.events.append(("create-group", self.arg(argv, "--group-name"), self.arg(argv, "--precedence")))
        return Result(0)

    def list_members(self, argv):
        group = self.arg(argv, "--group-name")
        return ok_json({"Users": [{"Username": u, "UserStatus": self.users.get(u, "CONFIRMED"),
                                   "Attributes": self.attributes(u)} for u in self.members.get(group, [])]})

    def attributes(self, name):
        return [{"Name": "email", "Value": name}, {"Name": "email_verified", "Value": "true"},
                {"Name": "sub", "Value": SUBJECT}]

    def create_user(self, argv):
        name = self.arg(argv, "--username")
        if name in self.users:
            return Result(254, "", "UsernameExistsException")
        self.users[name] = "FORCE_CHANGE_PASSWORD"
        self.events.append(("create-user", name))
        self.created = argv
        return ok_json({"User": {"Username": name, "Attributes": self.attributes(name)}})

    def add(self, argv):
        self.members.setdefault(self.arg(argv, "--group-name"), []).append(self.arg(argv, "--username"))
        self.events.append(("add", self.arg(argv, "--username"), self.arg(argv, "--group-name")))
        return Result(0)


def run(pool, cfg=None, **kw):
    ctx = make_ctx(cfg=cfg, responses=pool.responses(**kw))
    return ctx, users.prepare(ctx, lambda _m: None)


class GroupTests(Base):
    def test_the_three_groups_are_created_with_their_precedence(self):
        pool = Pool()
        run(pool)
        self.assertEqual(sorted(e for e in pool.events if e[0] == "create-group"),
                         [("create-group", "FULL_ADMIN", "1"), ("create-group", "developer", "2"), ("create-group", "user", "3")])

    def test_names_come_from_the_configuration_and_existing_groups_are_kept(self):
        pool = Pool(groups={"FULL_ADMIN"})
        run(pool, cfg=resolved(identity={"groups": {"user": "dial-users", "developer": "dial-devs", "admin": "dial-admins"}}))
        self.assertEqual({e[1] for e in pool.events if e[0] == "create-group"}, {"dial-users", "dial-devs"})

    def test_three_different_names_are_required(self):
        problems = config.semantic_errors(resolved(identity={"groups": {"user": "x", "developer": "x", "admin": "a"}}))
        self.assertTrue(any("three different names" in p for p in problems))

    def test_non_admin_group_names_cannot_match_administrator_roles(self):
        cfg = resolved(identity={"groups": {"user": "full_admin", "developer": "ADMIN", "admin": "legacy"}})
        problems = config.semantic_errors(cfg)
        self.assertTrue(any("identity.groups.user" in error for error in problems))
        self.assertTrue(any("identity.groups.developer" in error for error in problems))


class FirstAdministratorTests(Base):
    def test_created_with_the_initial_password_and_put_in_the_admin_group(self):
        pool = Pool()
        _, account = run(pool)
        self.assertEqual(account["username"], ADMIN)
        self.assertEqual(account["subject"], SUBJECT)
        self.assertTrue(account["created"])
        argv = pool.created
        self.assertEqual(argv[argv.index("--temporary-password") + 1], account["password"])
        self.assertNotEqual(account["password"], run(Pool())[1]["password"])
        self.assertEqual(argv[argv.index("--message-action") + 1], "SUPPRESS")                # no e-mail to an address that may not exist
        self.assertIn("Name=email_verified,Value=true", argv)
        self.assertIn(("add", ADMIN, "FULL_ADMIN"), pool.events)

    def test_a_legacy_admin_alias_does_not_change_the_bootstrap_group(self):
        pool = Pool()
        run(pool, cfg=resolved(identity={"groups": {"user": "u", "developer": "d", "admin": "dial-admins"}}))
        self.assertIn(("add", ADMIN, "FULL_ADMIN"), pool.events)
        self.assertNotIn(("create-group", "dial-admins", "1"), pool.events)

    def test_resume_preserves_only_the_matching_pending_accounts_password(self):
        pool = Pool()
        ctx, first = run(pool)
        pool.events.clear()
        resumed = users.prepare(ctx, lambda _m: None, first)
        self.assertEqual(pool.events, [])
        self.assertEqual(resumed["password"], first["password"])
        self.assertIsNone(users.prepare(ctx, lambda _m: None, {**first, "subject": "other"})["password"])
        pool.users[ADMIN] = "CONFIRMED"
        self.assertIsNone(users.prepare(ctx, lambda _m: None, first)["password"])

    def test_when_the_customer_has_administrators_nothing_is_created(self):
        pool = Pool(groups={"user", "developer", "FULL_ADMIN"}, members={"FULL_ADMIN": ["boss@corp.example"]})
        _, account = run(pool)
        self.assertEqual(pool.events, [])
        self.assertIsNone(account["username"])

    def test_upgrade_creates_the_group_without_adding_an_account(self):
        pool = Pool(groups={"user", "developer", "admin"}, members={"admin": ["boss@corp.example"]})
        ctx = make_ctx(responses=pool.responses())
        account = users.prepare(ctx, lambda _m: None, create=False)
        self.assertIsNone(account["username"])
        self.assertEqual(pool.events, [("create-group", "FULL_ADMIN", "1")])

    def test_an_existing_non_admin_is_not_promoted(self):
        pool = Pool(groups={"user", "developer", "FULL_ADMIN"}, users_={ADMIN: "CONFIRMED"})
        with self.assertRaisesRegex(InstallerError, "already exists outside"):
            run(pool)
        self.assertEqual(pool.events, [])

    def test_a_failure_is_explained(self):
        with self.assertRaises(InstallerError) as raised:
            run(Pool(), fail_create=True)
        self.assertIn("AdminCreateUser", raised.exception.hint)

    def test_a_dry_run_changes_nothing(self):
        pool = Pool()
        ctx = make_ctx(responses=pool.responses(), dry_run=True)
        self.assertIsNone(users.prepare(ctx, lambda _m: None))
        self.assertEqual(pool.events, [])


class SummaryTests(Base):
    RECORDS = {"chat.dial.acme.example": "k8s-alb-1.elb.amazonaws.com", "admin.dial.acme.example": "k8s-alb-1.elb.amazonaws.com"}

    def test_interfaces_dns_and_the_sign_in_in_plain_text(self):
        ctx = make_ctx()
        ctx.cfg["domain"]["hosts"].pop("flows", None)
        text = users.summary(ctx, self.RECORDS, {"username": ADMIN, "password": "ExampleTemporaryPassword!", "created": True})
        for url in ("https://chat.dial.acme.example", "https://admin.dial.acme.example", "https://chat.dial.acme.example/flows",
                    "https://core.dial.acme.example", "https://grafana.dial.acme.example", "https://superset.dial.acme.example"):
            self.assertIn(url, text)
        self.assertRegex(text, r"chat\.dial\.acme\.example +->  k8s-alb-1\.elb\.amazonaws\.com")
        self.assertIn(f"User name   {ADMIN}", text)
        self.assertIn("Password    ExampleTemporaryPassword!", text)
        self.assertIn("new password at the first sign-in", text)
        self.assertIn("user (user), developer (developer), FULL_ADMIN (admin)", text)

    def test_standalone_release_keeps_its_editor_link(self):
        ctx = make_ctx()
        ctx.cfg["domain"]["hosts"]["flows"] = "editor.example.org"
        self.assertEqual(dict(users.interfaces(ctx))["Flow Builder"], "https://editor.example.org")

    def test_a_first_installation_reminds_to_activate_the_license_tiers(self):
        ctx = make_ctx()
        self.assertIn("License Management", users.summary(ctx, {}, None, first_install=True))
        self.assertNotIn("License Management", users.summary(ctx, {}, None))

    def test_without_analytics_and_after_the_password_changed(self):
        ctx = make_ctx(cfg=resolved(features={"analytics": False}))
        text = users.summary(ctx, {}, {"username": ADMIN, "password": None, "created": False})
        self.assertNotIn("grafana", text)
        self.assertNotIn("ExampleTemporaryPassword!", text)
        self.assertIn("status in a few minutes", text)


class ChartTests(Base):
    CUSTOM = {"user": "dial-users", "developer": "dial-devs", "admin": "dial-admins"}

    def built(self):
        ctx = make_ctx(cfg=resolved(identity={"groups": self.CUSTOM}))
        ctx.cache["bootstrap_admin_subject"] = SUBJECT
        return ctx, values.build(ctx, yaml.safe_load(CHART_VALUES_TEXT))

    def test_the_admin_group_is_the_administrator_everywhere(self):
        _, built = self.built()
        text = json.dumps(built)
        self.assertEqual(built["admin"]["frontend"]["env"]["ADMIN_ROLE_NAMES"], "FULL_ADMIN,admin,dial-admins")
        self.assertEqual(built["admin"]["frontend"]["env"]["AUTH_COGNITO_ADMIN_ROLE_NAMES"], "FULL_ADMIN,admin,dial-admins")
        self.assertEqual(built["dial"]["chat"]["env"]["AUTH_COGNITO_ADMIN_ROLE_NAMES"], "FULL_ADMIN,admin,dial-admins")
        self.assertEqual(built["flows-core"]["env"]["ADMIN_ROLE_NAMES"], "FULL_ADMIN")
        manager = json.loads(built["deployment-manager"]["env"]["SPRING_APPLICATION_JSON"])
        self.assertEqual(json.loads(manager["providers"]["cognito"]["rolesMapping"])["FULL_ADMIN"], ["FULL_ADMIN"])   # Deployment Manager
        admin_provider = json.loads(built["admin"]["backend"]["env"]["SPRING_APPLICATION_JSON"])["providers"]["cognito"]
        self.assertEqual(json.loads(admin_provider["rolesMapping"]), {
            "FULL_ADMIN": ["FULL_ADMIN"], "admin": ["FULL_ADMIN"], "dial-admins": ["FULL_ADMIN"], "dial-users": [], "dial-devs": [],
        })
        env = built["dial"]["core"]["env"]
        self.assertEqual(env["aidial.userManagement.bootstrapAdmin.subject"], SUBJECT)
        self.assertEqual(env["aidial.userManagement.bootstrapAdmin.group"], "FULL_ADMIN")
        self.assertEqual(env["aidial.userManagement.bootstrapAdmin.issuer"], admin_provider["issuer"])
        self.assertEqual(json.loads(env["aidial.access.studio.allowedRoles"]), ["dial-devs"])
        self.assertEqual(json.loads(env["aidial.access.admin.rules"]), [
            {"source": "roles", "function": "EQUAL", "targets": ["FULL_ADMIN", "admin", "dial-admins"]},
        ])
        self.assertNotIn("PLACEHOLDER_", text)

    def test_core_knows_every_group_without_requiring_one_for_managed_chat(self):
        _, built = self.built()
        roles = json.loads(built["dial"]["core"]["secrets"]["aidial.config.json"])["roles"]
        self.assertTrue({"admin", "default", "dial-users", "dial-devs", "dial-admins", "FULL_ADMIN"} <= set(roles))
        core = values.layer_over(yaml.safe_load(CHART_VALUES_TEXT), built)["dial"]["core"]
        chat = next(item["data"]["managed-model-chat.json"] for item in core["extraDeploy"]
                    if "managed-model-chat.json" in item.get("data", {}))
        self.assertNotIn("userRoles", json.loads(chat)["applications"]["managed-model-chat"])

    def test_default_registry_uses_the_cognito_subject_created_during_installation(self):
        from dial_install import handoff, workflow
        pool = Pool()
        ctx = make_ctx(responses=pool.responses())
        progress = handoff.Progress(ctx, "apply")
        workflow._prepare_admin(ctx, lambda _: None, progress)
        workflow._prepare_admin(ctx, lambda _: None, progress)
        self.assertEqual(pool.events.count(("create-user", ADMIN)), 1)
        self.assertEqual(pool.events.count(("add", ADMIN, "FULL_ADMIN")), 1)
        built = values.build(ctx, yaml.safe_load(CHART_VALUES_TEXT))
        core = built["dial"]["core"]["env"]
        self.assertEqual(core["aidial.userManagement.enabled"], "true")
        self.assertEqual(core["aidial.userManagement.enforceRequests"], "true")
        self.assertEqual(core["aidial.userManagement.bootstrapAdmin.subject"], SUBJECT)
        self.assertEqual(core["aidial.userManagement.bootstrapAdmin.group"], "FULL_ADMIN")
        self.assertEqual(core["aidial.userManagement.bootstrapAdmin.issuer"], ctx.cache["cognito"]["issuer"])
        for component in (built["dial"]["chat"], built["admin"]["backend"], built["admin"]["frontend"]):
            self.assertEqual(component["env"]["USER_MANAGEMENT_ENFORCE_ACCESS"], "true")

    def test_omitting_the_setting_keeps_the_installed_policy_while_explicit_values_win(self):
        from unittest import mock
        from dial_install import deploy, workflow
        from helpers import example
        from test_workflow import aws_fakes, cluster_fakes, options

        for previous, explicit, expected in ((None, None, False), ("false", None, False), ("true", None, True),
                                              ("true", False, False), ("false", True, True)):
            raw = example()
            if explicit is not None:
                raw["features"] = {"user_management": explicit}
            env = {"aidial.userManagement.enabled": previous} if previous is not None else {}
            data = {"dial": {"core": {"env": env}}}
            fake = make_ctx(responses={**aws_fakes(), **cluster_fakes(), ("helm", "get", "values"): ok_json(data)})
            with mock.patch.object(config, "load", return_value=raw):
                ctx, _ = workflow.build_context(options(), fake.cloud.runner)
            ctx.outputs, ctx.secret = fake.outputs, fake.secret
            deploy.prepare(ctx)
            built = values.build(ctx, yaml.safe_load(CHART_VALUES_TEXT))
            self.assertEqual(built["dial"]["core"]["env"]["aidial.userManagement.enforceRequests"], str(expected).lower())
            self.assertEqual(built["dial"]["chat"]["env"]["USER_MANAGEMENT_ENFORCE_ACCESS"], str(expected).lower())

    def test_partial_user_enforcement_needs_a_deliberate_choice(self):
        from dial_install import deploy
        installed = {"dial": {"core": {"env": {"aidial.userManagement.enabled": "true",
                                              "aidial.userManagement.enforceRequests": "false"}}}}
        ctx = make_ctx(responses={("helm", "get", "values"): ok_json(installed)})
        ctx.cache["preserve_user_management"] = True
        with self.assertRaisesRegex(InstallerError, "admission settings differ"):
            deploy.prepare(ctx)
        self.assertEqual(ctx.cloud.runner.writes, [])

    @unittest.skipUnless(HAVE_HELM, "helm is not installed")
    def test_the_chart_renders_with_the_group_names(self):
        _, built = self.built()
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as handle:
            yaml.safe_dump(built, handle)
            handle.flush()
            result = subprocess.run(["helm", "template", "dial", str(PLATFORM_CHART), "-n", "dial", "-f", handle.name], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("FULL_ADMIN", result.stdout)
