"""`dial-install adopt`: taking over an installation made by the earlier installer (nested stacks), without rebuilding it."""

import json
import tempfile
from pathlib import Path
from unittest import mock

import yaml

from helpers import Base, CHART_VALUES_TEXT, make_ctx, ok_json, resolved
from test_handoff import S3
from dial_install import adopt, config, modules, power, values, workflow
from dial_install.errors import InstallerError
from dial_install.runner import FakeRunner, Result

STACK = "dial-moh"
NESTED = {"VPCStack": "dial-moh-VPCStack-1", "EKSStack": "dial-moh-EKSStack-1", "StorageStack": "dial-moh-StorageStack-1",
          "CacheStack": "dial-moh-CacheStack-1", "DatabaseStack": "dial-moh-DatabaseStack-1", "CognitoStack": "dial-moh-CognitoStack-1",
          "IAMStack": "dial-moh-IAMStack-1"}
OUTPUTS = {
    "VPCStack": {"VPCId": "vpc-0c31", "PublicSubnet1Id": "subnet-0a11", "PublicSubnet2Id": "subnet-0a12", "PrivateSubnet1Id": "subnet-0b21",
                 "PrivateSubnet2Id": "subnet-0b22", "PrivateRouteTableId": "rtb-1", "ALBSecurityGroupId": "sg-alb", "EKSSecurityGroupId": "sg-eks",
                 "RDSSecurityGroupId": "sg-rds", "RedisSecurityGroupId": "sg-redis", "VPCESecurityGroupId": "sg-vpce"},
    "EKSStack": {"ClusterName": "dial-moh", "ClusterArn": "arn:aws:eks:il-central-1:1:cluster/dial-moh", "ClusterEndpoint": "https://eks",
                 "OIDCProviderArn": "arn:oidc", "OIDCProviderUrl": "https://oidc.eks/id/X", "ClusterSecurityGroupId": "sg-cluster",
                 "NodeRoleArn": "arn:node"},
    "StorageStack": {"S3BucketName": "dial-storage-123456789012-us-east-1", "S3BucketArn": "arn:s3", "CodeAppRepositoryUri": "1.dkr/code"},
    "CacheStack": {"RedisEndpoint": "rediss://cache:6379", "RedisClusterName": "c", "RedisUserId": "u", "RedisCacheArn": "arn:c", "RedisUserArn": "arn:u"},
    "DatabaseStack": {"DBEndpoint": "db.cluster", "DBPort": "5432", "DBName": "dialadmin", "ClusterResourceId": "cluster-X",
                      "DBCredentialsSecretArn": "arn:secret"},
    "CognitoStack": {"UserPoolId": "pool", "ClientId": "client", "CognitoIssuerUrl": "https://issuer", "CognitoJWKSUrl": "https://jwks",
                     "CognitoHostedUIUrl": "https://hosted", "AdminClientId": "client", "ClientSecret": "SHOULD-NOT-BE-KEPT"},
    "IAMStack": {"CoreRoleArn": "arn:core"},
}


def stacks_responses(missing=()):
    def describe(argv):
        name = argv[argv.index("--stack-name") + 1]
        if name == STACK:
            return ok_json({"Stacks": [{"Parameters": [{"ParameterKey": "DomainName", "ParameterValue": "dev.example.org"},
                                                       {"ParameterKey": "DBMasterPassword", "ParameterValue": "secret!"}], "Outputs": []}]})
        logical = next(k for k, v in NESTED.items() if v == name)
        return ok_json({"Stacks": [{"Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in OUTPUTS[logical].items()]}]})
    return {
        ("aws", "cloudformation", "list-stacks"): ok_json({"StackSummaries": [{"StackName": n} for n in [STACK, *NESTED.values(), "other"]]}),
        ("aws", "cloudformation", "describe-stack-resources"): ok_json({"StackResources": [
            {"LogicalResourceId": k, "PhysicalResourceId": v, "ResourceType": "AWS::CloudFormation::Stack"}
            for k, v in NESTED.items() if k not in missing]}),
        ("aws", "cloudformation", "describe-stacks"): describe,
        ("aws", "eks", "describe-cluster"): ok_json({"cluster": {"version": "1.35", "resourcesVpcConfig": {"endpointPublicAccess": False}}}),
    }


def live_values():
    """What a real installation has in the cluster: the chart filled with an installation's values."""
    ctx = make_ctx(cfg=resolved(domain={"base": "dev.example.org", "hosts": {"admin": "dialadmin.dev.example.org"}}))
    return ctx, values.build(ctx, yaml.safe_load(CHART_VALUES_TEXT))


class DiscoverTests(Base):
    def cloud(self, missing=()):
        return make_ctx(responses=stacks_responses(missing)).cloud

    def test_it_finds_the_installation(self):
        self.assertEqual(adopt.installations(self.cloud()), [STACK])

    def test_it_reads_every_stack_and_keeps_no_secret(self):
        found = adopt.discover(self.cloud(), STACK)
        self.assertEqual(found["cluster_name"], "dial-moh")
        self.assertEqual(found["slots"]["network"]["VPCId"], "vpc-0c31")
        self.assertNotIn("ClientSecret", found["slots"]["identity"])
        self.assertNotIn("DBCredentialsSecretArn", json.dumps(found))
        self.assertFalse(found["public_endpoint"])
        self.assertEqual(found["domain"], "dev.example.org")
        self.assertNotIn("secret!", json.dumps(found))

    def test_not_the_earlier_installer_is_refused(self):
        with self.assertRaises(InstallerError):
            adopt.discover(self.cloud(missing=("EKSStack",)), STACK)


class ReadLiveValuesTests(Base):
    def test_every_secret_and_setting_is_recovered_from_the_live_values(self):
        source, live = live_values()
        found = adopt.invert(yaml.safe_load(CHART_VALUES_TEXT), values.layer_over(yaml.safe_load(CHART_VALUES_TEXT), live))
        document, generated = adopt.secret_document(found)
        for key in ("core_encryption_secret", "core_encryption_key", "core_admin_api_key", "dial_api_key", "db_master_password",
                    "admin_nextauth_secret", "grafana_admin_password"):
            self.assertEqual(document[key], source.secret[key], key)
        self.assertEqual(found["ADMIN_PUBLIC_HOST"], "dialadmin.dev.example.org")
        self.assertEqual(found["CHAT_PUBLIC_HOST"], "chat.dev.example.org")
        self.assertEqual(found["ALB_SCHEME"], "internal")

    def test_parts_of_a_string(self):
        found = adopt.invert({"url": "https://PLACEHOLDER_A/x/PLACEHOLDER_B"}, {"url": "https://host.example/x/42"})
        self.assertEqual(found, {"A": "host.example", "B": "42"})

    def test_without_the_encryption_keys_it_stops(self):
        with self.assertRaises(InstallerError) as raised:
            adopt.secret_document({})
        self.assertIn("core_encryption", raised.exception.message)

    def test_what_did_not_exist_before_is_made_new(self):
        document, generated = adopt.secret_document({"CORE_ENCRYPTION_SECRET": "a" * 32, "CORE_ENCRYPTION_KEY": "b" * 32})
        self.assertIn("flows_session_secret", generated)
        self.assertTrue(document["flows_session_secret"])


class ConfigTests(Base):
    def config(self, settings=None):
        ctx = make_ctx()
        ctx.cfg["name"] = STACK
        found = adopt.discover(make_ctx(responses=stacks_responses()).cloud, STACK)
        facts = {"secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:dial/dial-moh-AbCdEf",
                 "settings": settings or {"CHAT_PUBLIC_HOST": "chat.dev.example.org", "ADMIN_PUBLIC_HOST": "dialadmin.dev.example.org",
                                          "ACM_CERTIFICATE_ARN": "arn:aws:acm:us-east-1:123456789012:certificate/abc", "ALB_SCHEME": "internal"}}
        return yaml.safe_load(adopt.config_text(ctx, found, facts))

    def test_the_written_configuration_is_valid_and_uses_the_existing_resources(self):
        raw = self.config()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dial.yaml"
            path.write_text(yaml.safe_dump(raw))
            from helpers import RELEASE
            cfg = config.resolve(config.load(path), RELEASE)
        self.assertEqual(config.semantic_errors(cfg), [])
        chosen = {m.slot: m.label for m in modules.select(cfg)}
        for slot in ("network", "compute", "storage", "cache", "database", "identity", "links"):
            self.assertEqual(chosen[slot], f"{slot}/adopted")
        self.assertEqual(chosen["iam"], "iam/irsa-roles")           # this installer's own roles, next to the old ones
        self.assertEqual(cfg["domain"]["hosts"]["admin"], "dialadmin.dev.example.org")
        self.assertEqual(cfg["domain"]["hosts"]["flows-core"], "flows-core.dev.example.org")
        self.assertFalse(cfg["kubernetes"]["public_endpoint"])

    def test_adoption_writes_only_the_backend_host_for_the_current_release(self):
        raw = self.config({"FLOWS_PUBLIC_HOST": "editor.example.org", "FLOWS_CORE_PUBLIC_HOST": "api.example.org"})
        self.assertEqual(raw["domain"]["hosts"], {"flows-core": "api.example.org"})

    def test_the_cluster_keeps_its_name(self):
        from helpers import RELEASE
        raw = self.config()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dial.yaml"
            path.write_text(yaml.safe_dump(raw))
            cfg = config.resolve(config.load(path), RELEASE)
        self.assertEqual(make_ctx(cfg=cfg).cluster_name, "dial-moh")


class AdoptedModuleTests(Base):
    def ctx(self, exposure="internal", responses=None):
        from helpers import RELEASE
        raw = ConfigTests().config()
        raw["network"]["exposure"] = exposure
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dial.yaml"
            path.write_text(yaml.safe_dump(raw))
            cfg = config.resolve(config.load(path), RELEASE)
        ctx = make_ctx(cfg=cfg, responses=responses or {})
        ctx.cache["adopted"] = adopt.discover(make_ctx(responses=stacks_responses()).cloud, STACK)
        return ctx

    def module(self, ctx, slot):
        return next(m for m in ctx.modules if m.slot == slot)

    def test_outputs_come_from_the_earlier_stacks(self):
        ctx = self.ctx()
        self.assertEqual(self.module(ctx, "network").finalize_outputs(ctx, {})["AlbSubnetIds"], "subnet-0b21,subnet-0b22")
        self.assertEqual(self.module(ctx, "compute").finalize_outputs(ctx, {})["ClusterAutoscalerRoleArn"], "")
        storage = self.module(ctx, "storage").finalize_outputs(ctx, {})
        self.assertTrue(storage["DeploymentManagerRepositoryUri"].endswith("/aidial/deployment-manager"))
        self.assertEqual(self.module(ctx, "database").finalize_outputs(ctx, {})["DBEndpoint"], "db.cluster")
        self.assertEqual(self.module(ctx, "identity").finalize_outputs(ctx, {})["DesktopClientId"], "")
        public = self.ctx(exposure="public")
        self.assertEqual(self.module(public, "network").finalize_outputs(public, {})["AlbSubnetIds"], "subnet-0a11,subnet-0a12")

    def test_nothing_of_the_earlier_installer_is_deployed(self):
        ctx = self.ctx()
        with_stacks = [m.slot for m in ctx.modules if m.stack_file]
        self.assertEqual(with_stacks, ["iam"])

    def test_flow_builder_addresses_are_added_and_nothing_else_changes(self):
        client = {"ClientName": "old", "CallbackURLs": ["https://chat.dev.example.org"], "LogoutURLs": ["https://portal.example.org"],
                  "RefreshTokenValidity": 5,
                  "AllowedOAuthFlows": ["code"], "SupportedIdentityProviders": ["COGNITO", "ADFS"], "ClientSecret": "x"}
        ctx = self.ctx(responses={("aws", "cognito-idp", "describe-user-pool-client"): ok_json({"UserPoolClient": client})})
        ctx.cfg["domain"]["hosts"].pop("flows", None)
        ctx.outputs["identity"] = self.module(ctx, "identity").finalize_outputs(ctx, {})
        self.module(ctx, "identity").before_platform(ctx, lambda _m: None)
        call = ctx.cloud.runner.called("aws", "cognito-idp", "update-user-pool-client")[0]
        sent = json.loads(call[call.index("--cli-input-json") + 1])
        self.assertEqual(sent["CallbackURLs"], ["https://chat.dev.example.org", "https://flows-core.dev.example.org/auth/callback"])
        self.assertEqual(sent["LogoutURLs"], ["https://portal.example.org", "https://chat.dev.example.org/flows",
                                              "https://flows-core.dev.example.org"])
        self.assertEqual(sent["SupportedIdentityProviders"], ["COGNITO", "ADFS"])
        self.assertNotIn("ClientSecret", sent)

    def test_adopted_clients_keep_their_existing_urls_and_need_no_standalone_host(self):
        backend = "https://flows-core.dev.example.org"
        for existing in ([], ["https://flows.dev.example.org", "https://portal.example.org"]):
            client = {"CallbackURLs": [*existing, f"{backend}/auth/callback"],
                      "LogoutURLs": [*existing, "https://chat.dev.example.org/flows", backend]}
            ctx = self.ctx(responses={("aws", "cognito-idp", "describe-user-pool-client"): ok_json({"UserPoolClient": client})})
            ctx.cfg["domain"]["hosts"].pop("flows", None)
            self.module(ctx, "identity").before_platform(ctx, lambda _m: None)
            self.assertFalse(ctx.cloud.runner.called("aws", "cognito-idp", "update-user-pool-client"))

    def test_adopted_standalone_release_still_adds_the_editor_urls(self):
        ctx = self.ctx(responses={("aws", "cognito-idp", "describe-user-pool-client"): ok_json({"UserPoolClient": {}})})
        ctx.cfg["domain"]["hosts"]["flows"] = "editor.example.org"
        self.module(ctx, "identity").before_platform(ctx, lambda _m: None)
        call = ctx.cloud.runner.called("aws", "cognito-idp", "update-user-pool-client")[0]
        sent = json.loads(call[call.index("--cli-input-json") + 1])
        self.assertEqual(sent["CallbackURLs"], ["https://flows-core.dev.example.org/auth/callback", "https://editor.example.org"])
        self.assertEqual(sent["LogoutURLs"], ["https://editor.example.org", "https://flows-core.dev.example.org"])

    def test_the_deployment_manager_repository_is_created_only_when_missing(self):
        ctx = self.ctx(responses={("aws", "ecr", "describe-repositories"): Result(254, "", "RepositoryNotFoundException")})
        self.module(ctx, "storage").before_platform(ctx, lambda _m: None)
        self.assertTrue(ctx.cloud.runner.called("aws", "ecr", "create-repository"))
        ctx = self.ctx(responses={("aws", "ecr", "describe-repositories"): ok_json({})})
        self.module(ctx, "storage").before_platform(ctx, lambda _m: None)
        self.assertFalse(ctx.cloud.runner.called("aws", "ecr", "create-repository"))

    def test_uninstall_refuses(self):
        ctx = self.ctx()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dial.yaml"
            path.write_text(yaml.safe_dump({k: v for k, v in ConfigTests().config().items()}))
            with self.assertRaises(InstallerError) as raised:
                workflow.cmd_uninstall(workflow.Options(config_path=path), FakeRunner(), lambda _m: None, ask=lambda _q: "")
        self.assertIn("earlier installer", raised.exception.message)

    def test_sleep_wake_knows_the_roles_of_the_earlier_node_groups(self):
        self.assertEqual(power.node_group_role("dial-moh", "dial-moh-system-private"), "system")
        self.assertEqual(power.node_group_role("dial-moh", "dial-moh-core-private"), "core")
        self.assertEqual(power.node_group_role("dial-moh", "dial-moh-rag-private"), "addon")


class AdoptCommandTests(Base):
    def test_a_whole_adoption_in_one_place(self):
        _, live = live_values()
        s3 = S3()
        created = {}

        def create_secret(argv):
            created["doc"] = json.loads(Path(argv[argv.index("--secret-string") + 1].removeprefix("file://")).read_text())
            return ok_json({"ARN": "arn:aws:secretsmanager:il-central-1:123456789012:secret:dial/dial-moh-AbC"})
        runner = FakeRunner({**stacks_responses(), **s3.responses(),
                             ("aws", "sts", "get-caller-identity"): ok_json({"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/me"}),
                             ("helm", "list"): ok_json([{"name": "dial", "namespace": "dial", "chart": "naya-helm-deployment-2026.7.1"}]),
                             ("helm", "get", "values"): ok_json(live),
                             ("helm", "show", "values"): Result(0, CHART_VALUES_TEXT),
                             ("aws", "secretsmanager", "describe-secret"): Result(254, "", "ResourceNotFoundException"),
                             ("aws", "secretsmanager", "create-secret"): create_secret})
        said = []
        with tempfile.TemporaryDirectory() as directory, mock.patch("dial_install.tools.which", return_value="/usr/bin/x"):
            path = Path(directory) / "dial.yaml"
            code = workflow.cmd_adopt(workflow.Options(config_path=path), runner, said.append, stack=STACK, region="il-central-1")
            text = path.read_text()
        self.assertEqual(code, 0, "\n".join(said))
        raw = yaml.safe_load(text)
        self.assertEqual(raw["adopt"], {"stack": STACK, "cluster_name": "dial-moh"})
        self.assertTrue(raw["secrets"]["arn"].startswith("arn:aws:secretsmanager"))
        self.assertEqual(len(created["doc"]["core_encryption_key"]), 32)
        self.assertNotIn(created["doc"]["core_encryption_key"], text)                 # secrets go to Secrets Manager only
        self.assertTrue(any(k.endswith("/dial-install/dial-moh/adopted.json") for k in s3.objects))
        self.assertTrue(any("is adopted" in line for line in said))
        self.assertTrue(runner.called("aws", "eks", "create-access-entry"))          # whoever runs it may read the cluster

    def test_an_existing_config_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dial.yaml"
            path.write_text("name: x\n")
            with self.assertRaises(InstallerError):
                workflow.cmd_adopt(workflow.Options(config_path=path), FakeRunner(), lambda _m: None, stack=STACK, region="il-central-1")
