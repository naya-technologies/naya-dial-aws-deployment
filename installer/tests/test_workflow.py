"""End-to-end command tests with a scripted fake AWS / Kubernetes / Helm."""

import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import yaml

from helpers import (Base, CHART_VALUES_TEXT, FAKE_OUTPUTS, PLATFORM_CHART, RELEASE, ROOT, SECRET_ARN,
                     created_vpc_responses, empty_s3, example, make_ctx, ok_json, owned_stack, resolved)
from dial_install import checks, db_bootstrap, deploy, evaluation, licenses, secrets, tools, uninstall, workflow
from dial_install.errors import CommandError, SessionExpired
from dial_install.runner import FakeRunner, Result

CHART_VALUES = yaml.safe_load(CHART_VALUES_TEXT)

CERT_NAMES = ["*.dial.acme.example"]
INFRA_REVISION = {"value": RELEASE["infra_revision"]}      # what the fake stacks report; tests change it to simulate older stacks
ACTIVE_LICENSE = {"LicenseArn": "arn:lic:1", "ProductSKU": licenses.PRODUCT_SKU,
                  "ReceivedMetadata": {"ReceivedStatus": "ACTIVE"}}
NO_STACK = Result(254, "", "ValidationError: Stack does not exist")


def stack_outputs(argv):
    stack = argv[argv.index("--stack-name") + 1]
    slot = stack.removeprefix("acme-")
    raw = FAKE_OUTPUTS.get(slot)
    tags = [{"Key": "dial-install:infra-revision", "Value": str(INFRA_REVISION["value"])},
            {"Key": "dial-install:installation", "Value": "acme"}]
    if slot in ("sleep-wake", "sleep-wake-artifacts"):
        tags[0] = {"Key": "dial-install:component", "Value": "sleep-wake"}
    outputs = [{"OutputKey": k, "OutputValue": v} for k, v in (raw or {}).items()]
    return ok_json({"Stacks": [owned_stack(slot, Outputs=outputs, Tags=tags)]})


NODE_GROUPS = ("acme-cluster-core", "acme-cluster-dynamic", "acme-cluster-system")


def describe_nodegroup(argv):
    name = argv[argv.index("--nodegroup-name") + 1]
    return ok_json({"nodegroup": {"nodegroupName": name, "status": "ACTIVE",
                                  "nodegroupArn": f"arn:aws:eks:us-east-1:123456789012:nodegroup/acme-cluster/{name}/x",
                                  "scalingConfig": {"minSize": 1, "maxSize": 3, "desiredSize": 1}}})


def aws_fakes(secret_doc=None, deployed=True):
    def role(argv):
        name = argv[argv.index("--role-name") + 1]
        if name == "AWSServiceRoleForAWSLicenseManagerRole":
            return ok_json({"Role": {"Arn": f"arn:aws:iam::123456789012:role/aws-service-role/license-manager.amazonaws.com/{name}"}})
        return Result(254, "", "NoSuchEntity")

    answers = {
        **created_vpc_responses(),
        ("aws", "s3", "cp"): empty_s3,
        ("aws", "s3api", "head-bucket"): Result(254, "", "An error occurred (404) when calling the HeadBucket operation"),
        ("aws", "iam", "get-role"): role,
        ("aws", "eks", "describe-cluster"): Result(254, "", "ResourceNotFoundException"),
        ("aws", "license-manager", "list-received-licenses"): ok_json({"Licenses": [ACTIVE_LICENSE]}),
        ("aws", "license-manager", "get-license-usage"): ok_json({"LicenseUsage": {"EntitlementUsages": [
            {"Name": "small", "ConsumedValue": "0", "MaxCount": "100", "Unit": "Count"}]}}),
        ("aws", "eks", "list-nodegroups"): ok_json({"nodegroups": list(NODE_GROUPS)}),
        ("aws", "eks", "describe-nodegroup"): describe_nodegroup,
        ("aws", "sts", "get-caller-identity"): ok_json({"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/me"}),
        ("aws", "secretsmanager", "get-secret-value"): Result(0, json.dumps(secret_doc or secrets.generate())),
        ("aws", "secretsmanager", "describe-secret"): Result(254, "", "ResourceNotFoundException"),
        ("aws", "acm", "describe-certificate"): ok_json({"Certificate": {"Status": "ISSUED", "SubjectAlternativeNames": CERT_NAMES}}),
        ("aws", "ec2", "describe-instance-type-offerings"): ok_json({"InstanceTypeOfferings": [
            {"InstanceType": t} for t in ("m6i.2xlarge", "m6i.xlarge")]}),
        ("aws", "ecr", "get-login-password"): Result(0, "token"),
        ("aws", "cognito-idp", "admin-create-user"): ok_json({"User": {
            "Username": "admin@dial.ai", "Attributes": [{"Name": "sub", "Value": "bootstrap-test-subject"}],
        }}),
        ("aws", "cognito-idp", "describe-user-pool-client"): ok_json({"UserPoolClient": {"ClientSecret": "cognito-secret"}}),
        ("aws", "route53", "create-hosted-zone"): ok_json({"HostedZone": {"Id": "/hostedzone/Z1"}}),
    }
    answers[("aws", "cloudformation", "describe-stacks")] = stack_outputs if deployed else NO_STACK
    if deployed:
        from test_network import deployed_endpoint_responses
        answers.update(deployed_endpoint_responses())
        answers[("aws", "eks", "describe-cluster")] = deployed_cluster()
    return answers


def deployed_cluster(public=False):
    compute = FAKE_OUTPUTS["compute"]
    return ok_json({"cluster": {"name": compute["ClusterName"], "arn": compute["ClusterArn"],
                                "endpoint": compute["ClusterEndpoint"], "resourcesVpcConfig": {"endpointPublicAccess": public}}})


def real_helm_template(argv):
    """Render the local chart with the real helm (what the Marketplace chart would render to)."""
    import subprocess
    position = argv.index("template")
    rest = argv[position + 3:]
    if "--version" in rest:
        index = rest.index("--version")
        del rest[index:index + 2]
    proc = subprocess.run(["helm", "template", argv[position + 1], str(PLATFORM_CHART), *rest], capture_output=True, text=True)
    return Result(proc.returncode, proc.stdout, proc.stderr)


KNATIVE_SAMPLE = (ROOT / "tests" / "fixtures" / "knative-sample.yaml").read_text()
SOURCE_HOST = "709825985650.dkr.ecr.us-east-1.amazonaws.com"
MIRRORED = set()          # destination refs "copied" so far (reset by run_full_apply)


ARTIFACTS = RELEASE["images"]["artifacts"]
DIGESTS = {**RELEASE["images"]["marketplace"], **{i["image"]: i["digest"] for i in ARTIFACTS["images"].values()}}


def crane_digest(argv):
    ref = argv[2]
    if ref.startswith((SOURCE_HOST, ARTIFACTS["registry"], "999999999999.")) or ref in MIRRORED:
        return Result(0, DIGESTS.get(ref.rsplit("/", 1)[-1], "sha256:" + "a" * 64) + "\n")
    return Result(1, "", "MANIFEST_UNKNOWN")


def crane_copy(argv):
    MIRRORED.add(argv[3])
    return Result(0)


def registry_fakes():
    prefix = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
    for image in (CHART_VALUES["dial"]["core"]["image"], CHART_VALUES["dial"]["chat"]["image"],
                  CHART_VALUES["admin"]["backend"]["image"],
                  CHART_VALUES["admin"]["frontend"]["image"]):
        MIRRORED.add(f"{prefix}/{image['repository']}:{image['tag']}")
    pin = RELEASE["addons"]["rds_iam_bootstrap_image"]
    MIRRORED.add(f"{prefix}/naya-technologies-by-epam/{pin['repository']}:{pin['tag']}")
    return {
        ("helm", "template"): real_helm_template,
        ("/usr/bin/crane", "digest"): crane_digest,
        ("/usr/bin/crane", "copy"): crane_copy,
        # listing works (permission probe); a lookup by name finds nothing, so every repository is created
        ("aws", "ecr", "describe-repositories"): lambda argv: Result(255, "", "RepositoryNotFoundException") if "--repository-names" in argv else Result(0, "{}"),
    }


def cluster_fakes(chart="naya-helm-deployment-2026.10.1"):
    def cilium_deployment(name, key):
        ref = ARTIFACTS["images"][f"cilium/{key}"]["image"]
        image = "123456789012.dkr.ecr.us-east-1.amazonaws.com/naya-technologies-by-epam/" + ref
        return ok_json({"spec": {"template": {"spec": {"containers": [{"name": name, "image": image}]}}}})

    return {
        ("kubectl", "--context", "dial-acme", "-n", "kube-system", "get", "daemonset/cilium"):
            cilium_deployment("cilium-agent", "agent"),
        ("kubectl", "--context", "dial-acme", "-n", "kube-system", "get", "deployment/cilium-operator"):
            cilium_deployment("cilium-operator", "operator"),
        ("kubectl", "--context", "dial-acme", "auth", "can-i"): Result(1, "no\n"),
        ("kubectl", "--context", "dial-acme", "-n", "istio-system", "get", "svc"): ok_json(
            {"status": {"loadBalancer": {"ingress": [{"hostname": "istio.elb.amazonaws.com"}]}}}),
        ("kubectl", "--context", "dial-acme", "-n", "dial", "get", "deployment", "-o"): ok_json(
            {"items": [{"metadata": {"name": "dial-core"}}]}),
        ("kubectl", "--context", "dial-acme", "-n", "dial", "get", "statefulset"): ok_json({"items": []}),
        ("kubectl", "--context", "dial-acme", "-n", "dial", "get", "pods"): ok_json(
            {"items": [{"metadata": {"name": "dial-core-1", "creationTimestamp": "2026-01-02T00:00:00Z"}}]}),
        ("kubectl", "--context", "dial-acme", "-n", "dial", "logs"): Result(
            0, "Core licensing database and IAM login are ready\nDIAL service key registration verified\n"),
        ("kubectl", "--context", "dial-acme", "-n", "dial", "get", "ingress"): ok_json({"items": [{
            "spec": {"rules": [{"host": "chat.dial.acme.example"}, {"host": "admin.dial.acme.example"}]},
            "status": {"loadBalancer": {"ingress": [{"hostname": "alb-1.elb.amazonaws.com"}]}}}]}),
        ("helm", "show", "values"): Result(0, CHART_VALUES_TEXT),
        ("helm", "list"): Result(0, json.dumps([{"chart": chart, "revision": "3", "status": "deployed"}])),
        ("helm", "get", "values"): Result(0, json.dumps({"global": {"region": "us-east-1"}, "x": {"secrets": {"a": "old"}}})),
    }


def options(**kw):
    return workflow.Options(config_path=ROOT / "examples" / "dial.minimal.yaml", **kw)


class Capture:
    def __init__(self):
        self.lines = []

    def __call__(self, message):
        self.lines.append(message)

    @property
    def text(self):
        return "\n".join(self.lines)


@contextmanager
def patched_tools():
    with mock.patch.multiple("dial_install.checks", shutil=mock.Mock(which=lambda tool: f"/usr/bin/{tool}")), \
            mock.patch.object(tools, "which", side_effect=lambda tool: f"/usr/bin/{tool}"):
        yield


class CheckTests(Base):
    def test_check_reports_previous_public_access_for_old_config_without_a_setting(self):
        for public in (True, False):
            with self.subTest(public=public):
                replies = {**aws_fakes(), ("aws", "eks", "describe-cluster"): ok_json({
                    "cluster": {"resourcesVpcConfig": {"endpointPublicAccess": public}}})}
                ctx, modules = workflow.build_context(options(), FakeRunner(replies))
                compute = next(m for m in modules if m.slot == "compute")
                messages = [f.message for f in compute.check(ctx)]
                self.assertEqual("the cluster API will be private" in messages, not public)
                self.assertEqual(ctx.cfg["kubernetes"]["public_endpoint"], public)

    def test_omitted_eks_access_uses_private_stack_default_and_preserves_previous_value_on_update(self):
        ctx, modules = workflow.build_context(options(), FakeRunner(aws_fakes()))
        ctx.outputs = FAKE_OUTPUTS
        compute = next(m for m in modules if m.slot == "compute")
        self.assertNotIn("PublicEndpoint", compute.parameters(ctx))
        self.assertFalse(ctx.cfg["kubernetes"]["public_endpoint"])

    def test_legacy_public_worker_and_auto_handoff_retain_cluster_access(self):
        for mode in ("public", "auto"):
            raw = workflow.config.load(options().config_path)
            raw["power"] = {"lambda_network": mode}
            replies = {("aws", "eks", "describe-cluster"): ok_json({
                "cluster": {"resourcesVpcConfig": {"endpointPublicAccess": True}}})}
            with self.subTest(mode=mode), mock.patch.object(workflow.config, "load", return_value=raw):
                ctx, modules = workflow.build_context(options(with_infra=True), FakeRunner(replies))
                self.assertTrue(ctx.cfg["kubernetes"]["public_endpoint"])
                with mock.patch.object(workflow.power, "vpc_reaches_aws", return_value=(False, "no route")):
                    self.assertEqual(workflow.power.network_mode(ctx), "public")
                ctx.outputs = FAKE_OUTPUTS
                compute = next(m for m in modules if m.slot == "compute")
                self.assertNotIn("PublicEndpoint", compute.parameters(ctx))

    def test_explicit_eks_access_is_passed_to_cloudformation(self):
        for public in (True, False):
            raw = workflow.config.load(options().config_path)
            raw["kubernetes"] = {"public_endpoint": public}
            with self.subTest(public=public), mock.patch.object(workflow.config, "load", return_value=raw):
                ctx, modules = workflow.build_context(options(), FakeRunner(aws_fakes()))
                ctx.outputs = FAKE_OUTPUTS
                compute = next(m for m in modules if m.slot == "compute")
                self.assertEqual(compute.parameters(ctx)["PublicEndpoint"], str(public).lower())

    def run_check(self, extra=None, **aws_kw):
        responses = {**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes(), **(extra or {})}
        runner = FakeRunner(responses)
        say = Capture()
        with patched_tools(), mock.patch.object(secrets, "fetch", wraps=secrets.fetch):
            code = workflow.cmd_check(options(), runner, say)
        return code, say.text, runner

    def test_healthy_environment_passes(self):
        code, text, _ = self.run_check()
        self.assertEqual(code, 0, text)
        self.assertIn("all 15 required keys are present", text)
        self.assertIn("issued and covers all 7 host names", text)

    def test_missing_secret_key_fails_with_fix(self):
        doc = secrets.generate()
        del doc["core_encryption_key"]
        code, text, _ = self.run_check({("aws", "secretsmanager", "get-secret-value"): Result(0, json.dumps(doc))})
        self.assertEqual(code, 1)
        self.assertIn("key core_encryption_key: missing", text)

    def test_certificate_not_covering_hosts(self):
        answers = {("aws", "acm", "describe-certificate"): ok_json(
            {"Certificate": {"Status": "ISSUED", "SubjectAlternativeNames": ["*.other.example"]}})}
        code, text, _ = self.run_check(answers)
        self.assertEqual(code, 1)
        self.assertIn("does not cover", text)

    def test_certificate_must_be_issued(self):
        answers = {("aws", "acm", "describe-certificate"): ok_json(
            {"Certificate": {"Status": "PENDING_VALIDATION", "SubjectAlternativeNames": CERT_NAMES}})}
        code, text, _ = self.run_check(answers)
        self.assertEqual(code, 1)
        self.assertIn("PENDING_VALIDATION", text)

    def test_wrong_account(self):
        runner = FakeRunner({**aws_fakes(deployed=False)})
        say = Capture()
        opts = options()
        with patched_tools(), mock.patch.object(workflow.config, "load", return_value={
                **yaml.safe_load((ROOT / "examples" / "dial.minimal.yaml").read_text()),
                "aws": {"region": "us-east-1", "account_id": "999999999999"}}):
            code = workflow.cmd_check(opts, runner, say)
        self.assertEqual(code, 1)
        self.assertIn("999999999999", say.text)

    def test_no_credentials_stops_early(self):
        code, text, _ = self.run_check({("aws", "sts", "get-caller-identity"): Result(255, "", "Unable to locate credentials")})
        self.assertEqual(code, 1)
        self.assertIn("cannot call AWS", text)
        self.assertNotIn("secret:", text)

    def test_missing_tool_is_reported_with_fix(self):
        runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()})
        say = Capture()
        with mock.patch("dial_install.checks.shutil.which", return_value=None), mock.patch.object(tools, "which", return_value=None):
            code = workflow.cmd_check(options(), runner, say)
        self.assertEqual(code, 1)
        self.assertIn("install-tools", say.text)

    def test_check_changes_nothing(self):
        _, _, runner = self.run_check()
        self.assertEqual(runner.writes, [])

    def test_wildcard_matching_rules(self):
        self.assertTrue(checks._covers("*.example.com", "chat.example.com"))
        self.assertFalse(checks._covers("*.example.com", "a.b.example.com"))
        self.assertFalse(checks._covers("*.example.com", "example.com"))
        self.assertTrue(checks._covers("chat.example.com", "CHAT.example.com"))


class PlanTests(Base):
    def test_private_only_network_plan_has_no_phantom_public_subnets_or_nat(self):
        settings = {**example(), "network": {"public_subnets": False}}
        runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()})
        say = Capture()
        with patched_tools(), mock.patch.object(workflow.config, "load", return_value=settings):
            self.assertEqual(workflow.cmd_plan(options(), runner, say), 0, say.text)
        self.assertIn("Two private subnets only", say.text)
        self.assertNotIn("two public and two private", say.text)
        self.assertIn("min/desired/max", say.text)
        self.assertIn("private only", say.text)
        self.assertFalse(runner.writes)

    def test_plan_lists_every_stack_and_changes_nothing(self):
        runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()})
        say = Capture()
        with patched_tools():
            code = workflow.cmd_plan(options(), runner, say)
        self.assertEqual(code, 0, say.text)
        for slot in ("network", "endpoints", "storage", "compute", "links", "cache", "database", "iam", "identity"):
            self.assertIn(f"acme-{slot}", say.text)
        self.assertIn("CREATE", say.text)
        self.assertIn("https://chat.dial.acme.example", say.text)
        self.assertIn("Aurora PostgreSQL 17.9, 1–128 ACU", say.text)
        self.assertIn("Core disk: 200 GiB", say.text)
        self.assertEqual(runner.writes, [])

    def test_plan_shows_custom_database_capacity_and_core_disk(self):
        settings = example()
        settings["database"] = {"engine_version": "16.6", "min_capacity": 0.5, "max_capacity": 8}
        settings["sizing"] = {"node_groups": {"core": {"disk_gb": 250}}}
        runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()})
        say = Capture()
        with patched_tools(), mock.patch.object(workflow.config, "load", return_value=settings):
            self.assertEqual(workflow.cmd_plan(options(), runner, say), 0, say.text)
        self.assertIn("Aurora PostgreSQL 16.6, 0.5–8 ACU", say.text)
        self.assertIn("Core disk: 250 GiB", say.text)
        self.assertEqual(runner.writes, [])


def run_full_apply(config_path=None, capture_platform=None):
    """A non-dry-run `apply` against the scripted fake: stacks appear once `cloudformation deploy` ran."""
    MIRRORED.clear()
    runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()})
    deployed = set()

    def describe(argv):
        return stack_outputs(argv) if argv[argv.index("--stack-name") + 1] in deployed else NO_STACK

    original = runner.run

    def run(argv, **kw):
        if argv[:3] == ["aws", "cloudformation", "deploy"]:
            deployed.add(argv[argv.index("--stack-name") + 1])
            if "acme-endpoints" in argv:
                from test_network import deployed_endpoint_responses
                runner.responses.update(deployed_endpoint_responses())
            if "acme-compute" in argv:
                runner.responses[("aws", "eks", "describe-cluster")] = deployed_cluster()
        if capture_platform is not None and argv[:4] == ["helm", "upgrade", "--install", "dial"]:
            capture_platform(yaml.safe_load(Path(argv[argv.index("--values") + 1]).read_text()))
        return original(argv, **kw)

    runner.responses[("aws", "cloudformation", "describe-stacks")] = describe
    runner.run = run
    say = Capture()
    with patched_tools(), mock.patch.object(tools, "which", side_effect=lambda tool: f"/usr/bin/{tool}"), \
            mock.patch.object(tools, "download_text", return_value=KNATIVE_SAMPLE), mock.patch("time.sleep"):
        opts = options() if config_path is None else workflow.Options(config_path=config_path)
        code = workflow.cmd_apply(opts, runner, say, ask=lambda _p: "y")
    return runner, code, say


class ApplyTests(Base):
    def full_runner(self, dry_run=False):
        MIRRORED.clear()
        return FakeRunner({**aws_fakes(deployed=dry_run is False), **cluster_fakes(), **registry_fakes()}, dry_run=dry_run)

    def run_apply(self, runner, **kw):
        say = Capture()
        with patched_tools(), mock.patch.object(tools, "which", side_effect=lambda tool: f"/usr/bin/{tool}"), \
                mock.patch.object(tools, "download_text", return_value=KNATIVE_SAMPLE), mock.patch("time.sleep"), \
                mock.patch.object(workflow, "installation_state", return_value=workflow.NEW):
            code = workflow.cmd_apply(options(**kw), runner, say, ask=lambda _p: "y")
        return code, say

    def test_variable_nodes_install_cluster_autoscaler_before_platform(self):
        raw = workflow.config.load(options().config_path)
        raw["sizing"] = {"node_groups": {"dynamic": {"max": 6}}}
        with mock.patch.object(workflow.config, "load", return_value=raw):
            runner, code, say = run_full_apply()
        self.assertEqual(code, 0, say.text)
        releases = [cmd[3] for cmd in runner.writes if cmd[:3] == ["helm", "upgrade", "--install"]]
        self.assertLess(releases.index("cluster-autoscaler"), releases.index("dial"))
        self.assertTrue(any(cmd[2].startswith(ARTIFACTS["registry"] + "/naya-dial-cluster-autoscaler@")
                            for cmd in runner.called("/usr/bin/crane", "copy")))

    def test_full_apply_order_and_result(self):
        runner, code, say = run_full_apply()
        self.assertEqual(code, 0, say.text)

        kinds = []
        for argv in runner.writes:
            if argv[:3] == ["aws", "cloudformation", "deploy"]:
                kinds.append("stack:" + argv[argv.index("--stack-name") + 1])
            elif argv[0] == "helm" and argv[1] == "upgrade" and "dial" in argv:
                kinds.append("helm:dial")
            elif argv[0] == "helm" and "cluster-autoscaler" in argv:
                kinds.append("helm:autoscaler")
        # The IAM policy uses the user pool ARN produced by the identity stack.
        order = ("network", "endpoints", "storage", "compute", "compute", "links", "cache", "database", "identity", "iam")
        self.assertEqual(kinds[:len(order)], [f"stack:acme-{s}" for s in order])
        deployments = runner.called("aws", "cloudformation", "deploy")
        self.assertIn("Phase=bootstrap", deployments[3])
        self.assertIn("Phase=final", deployments[4])
        self.assertLess(kinds.index("helm:autoscaler"), kinds.index("helm:dial"))
        creates = runner.called("aws", "cognito-idp", "admin-create-user")
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0][creates[0].index("--username") + 1], "admin@dial.ai")
        assignments = runner.called("aws", "cognito-idp", "admin-add-user-to-group")
        self.assertEqual(len(assignments), 1)
        self.assertEqual(assignments[0][assignments[0].index("--group-name") + 1], "FULL_ADMIN")
        administrator = runner.writes.index(assignments[0])
        platform = next(i for i, argv in enumerate(runner.writes) if argv[:2] == ["helm", "upgrade"] and "dial" in argv[3:4])
        self.assertLess(administrator, platform)
        self.assertIn("DIAL is installed: acme", say.text)
        self.assertIn("Admin -> Adapters", say.text)
        self.assertIn("AWS Private Bedrock", say.text)
        self.assertFalse(any("dial-adapter-names" in " ".join(a) for a in runner.calls))
        self.assertIn("chat.dial.acme.example", say.text)
        self.assertIn("alb-1.elb.amazonaws.com", say.text)
        self.assertFalse(any("lic-ins" in " ".join(argv) or "dial-license-init" in argv for argv in runner.writes))
        self.assertIn("Activate the tiers you need", say.text)

    def test_helm_is_never_run_with_wait_and_always_has_context(self):
        runner = self.full_runner()
        self.run_apply(runner)
        for argv in runner.calls:
            if argv[0] == "helm" and argv[1] not in ("registry", "show", "version", "template"):
                self.assertNotIn("--wait", argv)
                self.assertIn("--kube-context", argv)
            if argv[0] == "kubectl":
                self.assertEqual(argv[1], "--context")
            if argv[0] == "aws":
                self.assertIn("--region", argv)

    def test_first_install_uses_the_newly_created_identity_for_user_management(self):
        captured = []
        runner, code, say = run_full_apply(capture_platform=captured.append)
        self.assertEqual(code, 0, say.text)
        self.assertEqual(len(captured), 1)
        values = captured[0]
        core = values["dial"]["core"]["env"]
        group = runner.called("aws", "cognito-idp", "admin-add-user-to-group")[0]
        self.assertEqual(core["aidial.userManagement.bootstrapAdmin.group"], group[group.index("--group-name") + 1])
        self.assertEqual(core["aidial.userManagement.bootstrapAdmin.subject"], "bootstrap-test-subject")
        frontend = values["admin"]["frontend"]["env"]
        self.assertEqual(core["aidial.userManagement.bootstrapAdmin.issuer"], frontend["AUTH_COGNITO_HOST"])
        self.assertEqual(core["aidial.userManagement.enforceRequests"], "true")
        self.assertEqual(values["dial"]["chat"]["env"]["AUTH_COGNITO_ADMIN_ROLE_NAMES"], frontend["ADMIN_ROLE_NAMES"])
        temp = runner.called("aws", "cognito-idp", "admin-create-user")[0]
        self.assertNotIn(temp[temp.index("--temporary-password") + 1], json.dumps(values))

    def test_values_file_is_not_left_behind_and_not_passed_inline(self):
        runner = self.full_runner()
        self.run_apply(runner)
        helm = next(a for a in runner.writes if a[:2] == ["helm", "upgrade"] and "dial" in a[3:4])
        path = Path(helm[helm.index("--values") + 1])
        self.assertFalse(path.exists())
        self.assertFalse(any("encryption" in part for part in helm))

    def test_dry_run_changes_nothing_and_prints_plan(self):
        runner = self.full_runner(dry_run=True)
        code, say = self.run_apply(runner, dry_run=True)
        self.assertEqual(code, 0, say.text)
        self.assertGreater(len(runner.writes), 20)
        self.assertTrue(any(a[:3] == ["aws", "cloudformation", "deploy"] for a in runner.writes))

    def test_an_old_core_image_stops_the_install_before_evaluation_secrets_or_helm(self):
        from dial_install.errors import InstallerError
        runner = self.full_runner()
        runner.responses[("kubectl", "--context", "dial-acme", "-n", "dial", "logs")] = Result(
            0, "Core licensing database and IAM login are ready\n")
        with mock.patch.object(evaluation, "create_secrets") as create_secrets:
            with self.assertRaisesRegex(InstallerError, "did not confirm service key registration"):
                self.run_apply(runner)
        create_secrets.assert_not_called()
        self.assertFalse(runner.called("helm", "upgrade", "--install", "dial"))

    def test_blocking_problem_prevents_any_write(self):
        runner = FakeRunner({**aws_fakes(deployed=False),
                             ("aws", "acm", "describe-certificate"): ok_json({"Certificate": {"Status": "FAILED", "SubjectAlternativeNames": []}})})
        code, say = self.run_apply(runner)
        self.assertEqual(code, 1)
        self.assertEqual(runner.writes, [])

    def test_declining_confirmation_changes_nothing(self):
        runner = FakeRunner({**aws_fakes(deployed=False), **registry_fakes(),
                             ("helm", "show", "values"): Result(0, CHART_VALUES_TEXT)})
        say = Capture()
        with patched_tools():
            code = workflow.cmd_apply(options(), runner, say, ask=lambda _p: "n")
        self.assertEqual(code, 0)
        self.assertEqual(runner.writes, [])
        self.assertIn("Nothing was changed", say.text)


class UpgradeTests(Base):
    def run_upgrade(self, chart, extra=None, answer="y", **kw):
        MIRRORED.clear()
        runner = FakeRunner({**aws_fakes(), **cluster_fakes(chart), **registry_fakes(), **(extra or {})})
        say = Capture()
        with patched_tools(), mock.patch.object(tools, "which", side_effect=lambda tool: f"/usr/bin/{tool}"), \
                mock.patch.object(tools, "download_text", return_value=KNATIVE_SAMPLE), mock.patch("time.sleep"):
            code = workflow.cmd_upgrade(options(**kw), runner, say, ask=lambda _p: answer)
        return code, say, runner

    def test_upgrade_to_new_chart_shows_versions_and_rollback(self):
        code, say, runner = self.run_upgrade("naya-helm-deployment-2026.8.1-old")
        self.assertEqual(code, 0, say.text)
        self.assertIn("naya-helm-deployment-2026.8.1-old", say.text)
        self.assertIn(RELEASE["chart"]["version"], say.text)
        self.assertIn("helm rollback dial 3 --namespace dial --kube-context dial-acme", say.text)
        self.assertNotIn("AWS Private Bedrock", say.text)
        self.assertFalse(any("dial-adapter-names" in " ".join(a) for a in runner.calls))
        self.assertTrue(any(a[:2] == ["helm", "upgrade"] for a in runner.writes))
        infrastructure = [a for a in runner.writes if "cloudformation" in a and "dial-install:component=sleep-wake" not in a]
        self.assertFalse(infrastructure, "upgrade must not touch infrastructure by default (only the sleep / wake control is refreshed)")

    def test_direct_upgrade_checks_workload_digest_before_infrastructure_even_without_manager(self):
        raw = workflow.config.load(options().config_path)
        raw.update(registry={"provider": "public"}, features={"deployment_manager": False})

        def changed(argv):
            return Result(0, "sha256:" + "0" * 64) if "/naya-dial-core:" in argv[2] else crane_digest(argv)

        with mock.patch.object(workflow.config, "load", return_value=raw):
            code, output, runner = self.run_upgrade("naya-helm-deployment-2026.11.3", with_infra=True,
                                                   extra={("/usr/bin/crane", "digest"): changed})
        self.assertEqual(code, 1)
        self.assertIn("naya-dial-core", output.text)
        self.assertEqual(runner.writes, [])

    def test_resumed_upgrade_restores_identity_and_installed_admission_mode(self):
        ctx, _ = workflow.build_context(options(), FakeRunner(aws_fakes()))
        state = workflow.handoff.Progress(ctx, "upgrade").state
        state.update(done=["prepare"], facts={"confirmed": True}, outputs=FAKE_OUTPUTS)
        documents = []

        def platform(argv):
            documents.append(yaml.safe_load(Path(argv[argv.index("--values") + 1]).read_text()))
            return Result(0)

        with mock.patch.object(workflow.handoff, "load_state", return_value=state):
            code, output, _ = self.run_upgrade("naya-helm-deployment-2026.11.3",
                                               extra={("helm", "upgrade", "--install", "dial"): platform})
        self.assertEqual(code, 0, output.text)
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]["dial"]["core"]["env"]["aidial.userManagement.enforceRequests"], "false")
        self.assertIn("AUTH_COGNITO_HOST", documents[0]["admin"]["frontend"]["env"])

    def rendered_live_values(self, secret_doc, mutate=None):
        """What Helm would report for a release installed from exactly this config and secret."""
        from helpers import make_ctx
        ctx = make_ctx()
        ctx.secret = secret_doc
        ctx.cache["cognito"].update(client_secret="cognito-secret", admin_client_secret="cognito-secret")
        document = json.loads(json.dumps(deploy.render(ctx)))
        if mutate:
            mutate(document)
        return document

    def live(self, secret_doc, mutate=None):
        document = self.rendered_live_values(secret_doc, mutate)
        return {("helm", "get", "values"): Result(0, json.dumps(document)),
                ("aws", "secretsmanager", "get-secret-value"): Result(0, json.dumps(secret_doc))}

    def test_unchanged_release_is_a_noop(self):
        secret_doc = secrets.generate()
        code, say, runner = self.run_upgrade(f"naya-helm-deployment-{RELEASE['chart']['version']}", extra=self.live(secret_doc))
        self.assertEqual(code, 0, say.text)
        self.assertIn("Already up to date", say.text)
        self.assertEqual(runner.writes, [kw for kw in runner.writes if kw[0] == "aws" and "update-kubeconfig" in kw])

    def test_upgrade_registers_the_original_installation_keys_before_helm(self):
        secret_doc = secrets.generate()

        def change_project(document):
            document["dial"]["core"]["secrets"]["aidial.config.json"] = json.dumps(
                {"keys": {"other": {"project": "DIAL Admin", "roles": ["admin"]}}})

        with mock.patch.object(db_bootstrap, "manifests", wraps=db_bootstrap.manifests) as manifests:
            code, say, runner = self.run_upgrade("naya-helm-deployment-2026.12.1", extra=self.live(secret_doc, change_project))
        self.assertEqual(code, 0, say.text)
        inputs = manifests.call_args.kwargs["registration"]
        ctx = manifests.call_args.args[0]
        self.assertEqual(inputs["CORE_SERVICE_ADMIN_KEY"], secret_doc["core_admin_api_key"])
        self.assertEqual(inputs["CORE_SERVICE_EVALUATION_KEY"], evaluation.service_key(ctx))
        check = next(i for i, cmd in enumerate(runner.writes) if "--container=core-licensing" in cmd)
        helm = next(i for i, cmd in enumerate(runner.writes) if cmd[:4] == ["helm", "upgrade", "--install", "dial"])
        self.assertLess(check, helm)

    def test_retained_helm_override_cannot_redirect_service_key_registration(self):
        from dial_install.errors import InstallerError
        for path, value in (("dial.core.image.tag", "stale-image"), ("dial.core.image.repository", "other-image"),
                            ("dial.core.env.SPEC_STRING", "different-product"), ("ef-backend.enabled", False)):
            with self.subTest(path=path):
                def change(document):
                    target = document
                    for part in path.split(".")[:-1]:
                        target = target.setdefault(part, {})
                    target[path.split(".")[-1]] = value

                with mock.patch.object(workflow.handoff, "load_managed_paths", return_value=[]), \
                        mock.patch.object(db_bootstrap, "run") as bootstrap, mock.patch.object(deploy, "helm_upgrade") as helm:
                    with self.assertRaises(InstallerError) as raised:
                        self.run_upgrade("naya-helm-deployment-2026.11.3", extra=self.live(secrets.generate(), change))
                self.assertIn("Retained Helm setting " + path, raised.exception.message)
                self.assertNotIn("different-product", raised.exception.message)
                bootstrap.assert_not_called()
                helm.assert_not_called()

    def test_diff_shows_changes_and_hides_secrets(self):
        secret_doc = secrets.generate()

        def mutate(document):
            document["dial"]["chat"]["env"]["APP_COGNITO_LOGOUT_URI"] = "https://old.example"
            document["dial"]["chat"]["env"]["APP_HAND_ADDED_FLAG"] = "1"      # added by hand on the live release
            document["dial"]["core"]["secrets"]["aidial.identityProviders.cognito.loggingSalt"] = "OLDSALT"

        code, say, _ = self.run_upgrade(f"naya-helm-deployment-{RELEASE['chart']['version']}",
                                        extra=self.live(secret_doc, mutate))
        self.assertEqual(code, 0, say.text)
        self.assertIn("~ dial.chat.env.APP_COGNITO_LOGOUT_URI: https://old.example -> https://chat.dial.acme.example", say.text)
        self.assertIn("- dial.chat.env.APP_HAND_ADDED_FLAG", say.text)       # a manual override that the upgrade would drop
        self.assertIn("dial.core.secrets.aidial.identityProviders.cognito.loggingSalt: (value hidden)", say.text)
        self.assertNotIn("OLDSALT", say.text)
        self.assertNotIn(secret_doc["cognito_logging_salt"], say.text)

    def test_declining_upgrade_writes_nothing(self):
        _, say, runner = self.run_upgrade("naya-helm-deployment-2026.8.1-old", answer="n")
        self.assertFalse(any(a[:2] == ["helm", "upgrade"] for a in runner.writes))
        self.assertIn("Nothing was changed", say.text)

    def test_not_installed_is_a_clear_error(self):
        from dial_install.errors import InstallerError
        runner = FakeRunner({**aws_fakes(), **cluster_fakes(), **registry_fakes(), ("helm", "list"): Result(0, "[]")})
        with patched_tools(), self.assertRaises(InstallerError) as raised:
            workflow.cmd_upgrade(options(), runner, Capture(), ask=lambda _p: "y")
        self.assertIn("apply", raised.exception.hint)

    def test_release_not_in_package_is_read_from_the_marketplace_chart(self):
        manifest = yaml.safe_load((ROOT / "releases" / "2026.10.4.yaml").read_text())
        manifest.update(release="2027.1.0", notes="Adds feature X.\nNo infrastructure change.")
        manifest["chart"] = {"version": "2027.1.0"}

        def pull(argv):
            target = Path(argv[argv.index("--untardir") + 1]) / "naya-helm-deployment"
            target.mkdir()
            (target / "release.yaml").write_text(yaml.safe_dump(manifest))
            return Result(0)

        code, say, runner = self.run_upgrade("naya-helm-deployment-2026.8.1-old", release="2027.1.0",
                                              extra={("helm", "pull"): pull})
        self.assertEqual(code, 0, say.text)
        helm = next(a for a in runner.writes if a[:2] == ["helm", "upgrade"])
        self.assertEqual(helm[helm.index("--version") + 1], "2027.1.0")
        self.assertIn("from registry chart", say.text)
        self.assertIn("Adds feature X.", say.text)

    def test_unknown_release_gives_a_clear_error(self):
        from dial_install.errors import InstallerError
        runner = FakeRunner({**aws_fakes(), ("helm", "pull"): Result(1, "", "not found")})
        with patched_tools(), self.assertRaises(InstallerError) as raised:
            workflow.cmd_upgrade(options(release="1999.1"), runner, Capture(), ask=lambda _p: "y")
        self.assertIn("1999.1", raised.exception.message)

    def test_older_infrastructure_blocks_upgrade_until_with_infra(self):
        from dial_install.errors import InstallerError
        import test_workflow as me
        me.INFRA_REVISION["value"] = 0
        try:
            runner = FakeRunner({**aws_fakes(), **cluster_fakes("naya-helm-deployment-2026.8.1-old"), **registry_fakes()})
            with patched_tools(), self.assertRaises(InstallerError) as raised:
                workflow.cmd_upgrade(options(), runner, Capture(), ask=lambda _p: "y")
            self.assertIn("--with-infra", raised.exception.hint)
            self.assertEqual([w for w in runner.writes if w[0] == "helm"], [])
            _, _, runner = self.run_upgrade("naya-helm-deployment-2026.8.1-old", with_infra=True)
            stacks = [w for w in runner.writes if w[:3] == ["aws", "cloudformation", "deploy"] and "dial-install:component=sleep-wake" not in w]
            self.assertTrue(all(f"dial-install:infra-revision={RELEASE['infra_revision']}" in w for w in stacks))
        finally:
            me.INFRA_REVISION["value"] = RELEASE["infra_revision"]

    def test_with_infra_deploys_stacks_first(self):
        _, _, runner = self.run_upgrade("naya-helm-deployment-2026.8.1-old", with_infra=True)
        first = runner.writes[0]
        self.assertEqual(first[:3], ["aws", "cloudformation", "deploy"])

    def test_embedded_editor_upgrade_retires_the_old_host_and_resets_direct_search_overrides(self):
        def customize(document):
            document["flows"] = {"enabled": True}
            document["dial"]["chat"]["env"].update(APP_FLOWS_URL="https://legacy.example.org",
                                                    APP_WEB_SEARCH_TOOLSET_ID="old", OTHER_SETTING="keep")
            document["quickapps"]["env"]["MANAGED_CHAT_WEB_SEARCH_TOOLSET_ID"] = "old"
            document["flows-core"]["env"]["WEB_SEARCH_TOOLSET_ID"] = "old"
            document["global"]["webSearchToolsetId"] = "old"

        captured = []
        upgrade = deploy.helm_upgrade

        def inspect(ctx, say):
            captured.append(deploy.render(ctx))
            upgrade(ctx, say)

        with mock.patch.dict(INFRA_REVISION, value=6), \
                mock.patch.object(workflow.handoff, "load_managed_paths", return_value=[]), \
                mock.patch.object(deploy, "helm_upgrade", side_effect=inspect):
            code, output, runner = self.run_upgrade("naya-helm-deployment-2026.12.3", with_infra=True,
                                                    extra=self.live(secrets.generate(), customize))
        self.assertEqual(code, 0, output.text)
        self.assertTrue(any("FlowsHost=" in cmd and "FlowsCoreHost=flows-core.dial.acme.example" in cmd
                            for cmd in runner.writes if cmd[:3] == ["aws", "cloudformation", "deploy"]))
        document, = captured
        self.assertNotIn("flows", document)
        self.assertNotIn("APP_FLOWS_URL", document["dial"]["chat"]["env"])
        self.assertEqual(document["dial"]["chat"]["env"]["OTHER_SETTING"], "keep")
        self.assertEqual(document["global"]["webSearchToolsetId"], "")
        for component in (document["dial"]["chat"], document["quickapps"], document["flows-core"]):
            self.assertFalse(any(key.endswith("WEB_SEARCH_TOOLSET_ID") for key in component.get("env", {})))

    def test_declining_platform_after_infra_reports_the_completed_changes(self):
        _, output, runner = self.run_upgrade("naya-helm-deployment-2026.8.1-old", answer="n", with_infra=True)
        self.assertTrue(runner.called("aws", "cloudformation", "deploy"))
        self.assertFalse(runner.called("helm", "upgrade"))
        self.assertIn("Infrastructure changes have already been applied", output.text)
        self.assertNotIn("Nothing was changed", output.text)

    def test_diff_masks_exactly_the_sensitive_paths(self):
        hidden = ["a.password", "a.secrets.X", "dial.core.configuration.encryption.key", "x.INFLUX_API_TOKEN",
                  "superset.secrets.SUPERSET_METADATA_DATABASE_URI", "dial.core.secrets.aidial.config.json", "g.adminPassword"]
        shown = ["dial.chat.env.APP_COGNITO_LOGOUT_URI", "a.hosts", "ingress.alb.ingress.kubernetes.io/subnets", "monkey.name"]
        for path in hidden:
            self.assertIn("(value hidden)", deploy.diff("old", "new", path)[0], path)
        for path in shown:
            self.assertNotIn("(value hidden)", deploy.diff("old", "new", path)[0], path)

    def test_diff_masks_sensitive_paths(self):
        changes = deploy.diff({"a": {"password": "x", "region": "us"}}, {"a": {"password": "y", "region": "eu"}})
        self.assertIn("~ a.password: (value hidden)", changes)
        self.assertIn("~ a.region: us -> eu", changes)


class StatusTests(Base):
    def test_status_reports_stacks_chart_and_dns(self):
        runner = FakeRunner({**aws_fakes(), **cluster_fakes()})
        say = Capture()
        workflow.cmd_status(options(), runner, say)
        self.assertIn("acme-network", say.text)
        self.assertIn("revision 3", say.text)
        self.assertIn("alb-1.elb.amazonaws.com", say.text)


if __name__ == "__main__":
    unittest.main()


class GrantAccessTests(Base):
    def test_grants_admin_through_access_entries(self):
        runner = FakeRunner(aws_fakes())
        say = Capture()
        workflow.cmd_grant_access(options(), runner, say, "arn:aws:iam::123456789012:role/Ops")
        writes = [" ".join(w) for w in runner.writes]
        self.assertTrue(writes[0].startswith("aws eks create-access-entry --cluster-name acme-cluster --principal-arn arn:aws:iam::123456789012:role/Ops"))
        self.assertIn("AmazonEKSClusterAdminPolicy", writes[1])
        self.assertIn("aws eks update-kubeconfig", say.text)

    def test_existing_entry_is_not_an_error(self):
        runner = FakeRunner({**aws_fakes(), ("aws", "eks", "create-access-entry"): Result(254, "", "ResourceInUseException: exists")})
        workflow.cmd_grant_access(options(), runner, Capture(), "arn:aws:iam::123456789012:role/Ops")
        self.assertEqual(len(runner.writes), 2)

    def test_other_errors_are_reported(self):
        from dial_install.errors import InstallerError
        runner = FakeRunner({**aws_fakes(), ("aws", "eks", "create-access-entry"): Result(254, "", "AccessDenied")})
        with self.assertRaises(InstallerError):
            workflow.cmd_grant_access(options(), runner, Capture(), "arn:aws:iam::123456789012:role/Ops")


class CallerPrincipalTests(Base):
    """Whoever runs `apply` must get cluster access, whatever identity they use."""

    def principal(self, arn, role=None):
        responses = {("aws", "sts", "get-caller-identity"): ok_json({"Account": "123456789012", "Arn": arn})}
        if role:
            responses[("aws", "iam", "get-role")] = ok_json({"Role": {"Arn": role}})
        return make_ctx(responses=responses).caller_principal()

    def test_user_is_used_as_is(self):
        self.assertEqual(self.principal("arn:aws:iam::123456789012:user/ops"), "arn:aws:iam::123456789012:user/ops")

    def test_session_maps_to_the_role_with_its_real_path(self):
        sso = "arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/eu-west-1/AWSReservedSSO_Admin_abc"
        self.assertEqual(self.principal("arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_Admin_abc/me@example.com", sso), sso)

    def test_root_user_is_skipped(self):
        self.assertIsNone(self.principal("arn:aws:iam::123456789012:root"))


class LocalChartTests(Base):
    """`--chart <dir>` (vendor) installs a chart that is not published yet, so a release is tested before it is published."""

    def test_check_explains_how_to_replace_a_chart_with_the_retired_helper(self):
        chart = yaml.safe_load(CHART_VALUES_TEXT)
        chart["lic-ins"] = {"enabled": True}
        ctx = make_ctx(responses={("helm", "show", "values"): Result(0, yaml.safe_dump(chart))})
        finding = checks.chart_findings(ctx)[0]
        self.assertEqual(finding.level, "fail")
        self.assertIn("retired license installer", finding.message)
        self.assertIn("--chart ../charts/dial-platform", finding.fix)

    def test_direct_pulls_need_a_preloaded_image_only_for_legacy_database_bootstrap(self):
        for mode, expected in (("jdbc", "ok"), ("legacy", "fail")):
            ctx = make_ctx(cfg=resolved(registry={"provider": "public"}, database={"core_bootstrap": mode}))
            ctx.cache["local_chart"] = PLATFORM_CHART
            self.assertEqual(checks.chart_findings(ctx)[0].level, expected, mode)

    def test_helm_gets_the_directory_and_no_version(self):
        from helpers import make_ctx
        ctx = make_ctx(responses={("helm", "show", "values"): Result(0, CHART_VALUES_TEXT)})
        ctx.cache["local_chart"] = Path("/charts/dial-platform")
        deploy.helm_upgrade(ctx, lambda _m: None)
        call = next(w for w in ctx.cloud.runner.writes if w[0] == "helm" and "upgrade" in w)
        self.assertIn("/charts/dial-platform", call)
        self.assertNotIn("--version", call)
        self.assertNotIn("--wait", call)


    def test_a_local_chart_is_installed_even_when_its_version_is_unchanged(self):
        text = Path(workflow.__file__).read_text(encoding="utf-8")
        body = text[text.index("def _upgrade_review"):text.index("Already up to date")]
        self.assertIn('ctx.cache.get("local_chart")', body)




class LicenseReportTests(Base):
    """The installer reports how many license units the account has consumed (read only), so extra consumption is visible."""

    def ctx(self, rows):
        from helpers import make_ctx
        usage = {"LicenseUsage": {"EntitlementUsages": rows}}
        return make_ctx(responses={
            ("aws", "license-manager", "list-received-licenses"): ok_json({"Licenses": [ACTIVE_LICENSE]}),
            ("aws", "license-manager", "get-license-usage"): ok_json(usage)})

    def test_consumed_units_are_listed_and_the_marketplace_meter_is_ignored(self):
        from dial_install import licenses
        ctx = self.ctx([{"Name": "small", "ConsumedValue": "14", "MaxCount": 100},
                        {"Name": "large", "ConsumedValue": "0", "MaxCount": 100},
                        {"Name": "AWS::Marketplace::Usage", "ConsumedValue": "5"}])
        rows = licenses.consumed(ctx.cloud)
        self.assertEqual(rows, [("small", "14", "100")])
        self.assertEqual(licenses.describe(rows), "small 14/100")

    def test_check_tells_how_much_is_already_consumed(self):
        from dial_install import checks
        ctx = self.ctx([{"Name": "small", "ConsumedValue": "14", "MaxCount": 100}])
        finding = checks.license_findings(ctx)[0]
        self.assertIn("small 14/100", finding.message)
        self.assertEqual(finding.level, "ok")

    def test_check_says_so_when_nothing_is_consumed(self):
        from dial_install import checks
        ctx = self.ctx([])
        self.assertIn("units consumed in this account: none", checks.license_findings(ctx)[0].message)


class MirrorCommandTests(Base):
    """`mirror` copies only the images, so it can run in CloudShell while the infrastructure is being built."""

    def test_mirrors_only_the_selected_images_then_skips_verified_copies(self):
        for cni, maximum, expected in (("vpc-cni", 2, 38), ("vpc-cni", 6, 38), ("cilium", 2, 40), ("cilium", 6, 40)):
            MIRRORED.clear()
            raw = workflow.config.load(options().config_path)
            raw["kubernetes"] = {"cni": cni}
            raw["sizing"] = {"node_groups": {"dynamic": {"max": maximum}}}
            responses = {**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()}
            MIRRORED.clear()     # start with an empty destination
            runner = FakeRunner(responses)
            with patched_tools(), mock.patch.object(workflow.config, "load", return_value=raw):
                for _ in range(2):
                    self.assertEqual(workflow.cmd_mirror(options(), runner, Capture()), 0)
            copies = runner.called("/usr/bin/crane", "copy")
            self.assertFalse([cmd for cmd in runner.writes if cmd[0] == "aws" and cmd[1:3] != ["ecr", "create-repository"]])
            self.assertEqual(len(copies), expected)
            self.assertEqual(len(MIRRORED), expected)
            for command in copies:
                tag = command[3].rsplit("/", 1)[1]
                self.assertTrue(command[2].endswith("@" + DIGESTS[tag]))
                self.assertTrue(command[3].startswith("123456789012.dkr.ecr.us-east-1.amazonaws.com/"))
                self.assertNotIn("rag:", tag)
            self.assertEqual(sum(cmd[2].startswith(SOURCE_HOST + "/") for cmd in copies), 37)
            self.assertEqual(sum(cmd[2].startswith(ARTIFACTS["registry"] + "/") for cmd in copies), expected - 37)
            self.assertEqual(sum("/naya-dial-cluster-autoscaler@" in cmd[2] for cmd in copies), 1)
            self.assertEqual(sum("/naya-dial-cilium" in cmd[2] for cmd in copies), 2 if cni == "cilium" else 0)

    def test_copies_images_and_creates_nothing_else(self):
        runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()})
        say = Capture()
        with patched_tools(), mock.patch("dial_install.mirror.copy_images", return_value=(3, 35)) as copy:
            code = workflow.cmd_mirror(options(), runner, say)
        self.assertEqual(code, 0, say.text)
        copy.assert_called_once()
        self.assertFalse(runner.called("aws", "cloudformation", "deploy"))
        self.assertIn("Images are in your registry", say.text)

    def test_direct_marketplace_pulls_copy_only_selected_infrastructure_and_buildkit_bases(self):
        opts = options()
        for cni, maximum, infrastructure in (("vpc-cni", 2, 1), ("cilium", 6, 3)):
            MIRRORED.clear()
            runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes()})
            raw = workflow.config.load(opts.config_path)
            raw["registry"] = {"provider": "public"}
            raw["kubernetes"] = {"cni": cni}
            raw["sizing"] = {"node_groups": {"dynamic": {"max": maximum}}}
            with patched_tools(), mock.patch.object(workflow.config, "load", return_value=raw):
                self.assertEqual(workflow.cmd_mirror(opts, runner, Capture()), 0)
            copies = runner.called("/usr/bin/crane", "copy")
            self.assertEqual(len(copies), 2 + infrastructure)
            self.assertEqual(sum(cmd[2].startswith(ARTIFACTS["registry"] + "/") for cmd in copies), infrastructure)
            self.assertEqual(sum("/naya-dial-mcp-proxy@" in cmd[2] for cmd in copies), 2)


class UninstallTests(Base):
    """`uninstall` removes only what the installation owns, in an order that cannot get stuck."""

    def run_uninstall(self, extra=None, **kw):
        stack = {"Stacks": [{"StackStatus": "CREATE_COMPLETE", "Tags": [{"Key": "dial-install:infra-revision", "Value": "1"},
                                                                         {"Key": "dial-install:installation", "Value": "acme"}],
                             "Outputs": [{"OutputKey": "VPCId", "OutputValue": "vpc-0a1"}]}]}
        runner = FakeRunner({**aws_fakes(), ("aws", "cloudformation", "describe-stacks"): ok_json(stack),
                             ("aws", "cloudformation", "describe-stack-resources"): ok_json({"StackResources": [
                                 {"ResourceType": "AWS::RDS::DBCluster", "PhysicalResourceId": "acme-db"},
                                 {"ResourceType": "AWS::S3::Bucket", "PhysicalResourceId": "acme-bucket"},
                                 {"ResourceType": "AWS::ECR::Repository", "PhysicalResourceId": "aidial/code-app"}]}),
                             ("aws", "ecr", "describe-repositories"): ok_json({"repositories": []}),
                             ("aws", "license-manager", "list-received-licenses"): ok_json({"Licenses": []}),
                             **(extra or {})})
        say = Capture()
        code = workflow.cmd_uninstall(options(**kw), runner, say, ask=lambda _q: "acme")
        return code, say.text, runner

    def writes(self, runner):
        return [" ".join(w) for w in runner.writes]

    def test_asks_for_the_name_and_cancels_on_a_wrong_answer(self):
        runner = FakeRunner({**aws_fakes()})
        say = Capture()
        code = workflow.cmd_uninstall(options(), runner, say, ask=lambda _q: "something else")
        self.assertEqual(code, 0)
        self.assertEqual(runner.writes, [])
        self.assertIn("Nothing was changed", say.text)

    def test_load_balancers_go_before_the_application(self):
        _, _, runner = self.run_uninstall(extra={("aws", "eks", "describe-cluster"): deployed_cluster()}, assume_yes=True)
        writes = self.writes(runner)
        ingress = next(i for i, w in enumerate(writes) if "delete ingress" in w)
        helm = next(i for i, w in enumerate(writes) if "uninstall dial" in w)
        stacks = next(i for i, w in enumerate(writes) if "delete-stack" in w)
        self.assertLess(ingress, helm)
        self.assertLess(helm, stacks)

    def test_network_and_storage_are_deleted_last(self):
        _, _, runner = self.run_uninstall(assume_yes=True)
        order = [w.split("--stack-name ")[1].split()[0] for w in self.writes(runner) if "delete-stack" in w]
        self.assertEqual(order[-3:], ["acme-endpoints", "acme-network", "acme-storage"])
        self.assertIn("acme-compute", order[:-3])

    def test_security_groups_left_by_the_load_balancer_controller_go_before_the_network(self):
        groups = {"SecurityGroups": [{"GroupId": "sg-1", "GroupName": "k8s-traffic-acme", "VpcId": "vpc-0a1",
                                      "Tags": [{"Key": "elbv2.k8s.aws/cluster", "Value": "acme-cluster"},
                                               {"Key": "elbv2.k8s.aws/resource", "Value": "backend-sg"}]},
                                     {"GroupId": "sg-2", "GroupName": "default"}]}
        _, _, runner = self.run_uninstall(extra={("aws", "ec2", "describe-security-groups"): ok_json(groups)}, assume_yes=True)
        writes = self.writes(runner)
        group = next(i for i, w in enumerate(writes) if "delete-security-group --group-id sg-1" in w)
        network = next(i for i, w in enumerate(writes) if "delete-stack --stack-name acme-network" in w)
        self.assertLess(group, network)
        self.assertFalse(any("sg-2" in w for w in writes))

    def test_the_versioned_bucket_is_emptied_of_versions_and_delete_markers_before_its_stack_goes(self):
        pages = [{"Versions": [{"Key": "a", "VersionId": "v1"}], "DeleteMarkers": [{"Key": "b", "VersionId": "m1"}]}, {}]

        def listing(_argv):
            return Result(0, json.dumps(pages.pop(0) if pages else {}), "")

        _, _, runner = self.run_uninstall(extra={("aws", "s3api", "list-object-versions"): listing}, assume_yes=True)
        writes = self.writes(runner)
        delete = next(i for i, w in enumerate(writes) if "s3api delete-objects --bucket acme-bucket" in w)
        self.assertIn('"VersionId": "v1"', writes[delete])
        self.assertIn('"VersionId": "m1"', writes[delete])
        stack = next(i for i, w in enumerate(writes) if "delete-stack --stack-name acme-storage" in w)
        self.assertLess(delete, stack)

    def test_database_protection_is_switched_off_before_its_stack_is_deleted(self):
        _, _, runner = self.run_uninstall(assume_yes=True)
        writes = self.writes(runner)
        off = next(i for i, w in enumerate(writes) if "--no-deletion-protection" in w)
        delete = next(i for i, w in enumerate(writes) if "delete-stack --stack-name acme-database" in w)
        self.assertLess(off, delete)

    def test_keep_flags_are_respected(self):
        _, _, runner = self.run_uninstall(assume_yes=True, keep_secret=True, keep_images=True, keep_snapshot=True)
        text = " ".join(self.writes(runner))
        self.assertFalse(runner.called("aws", "secretsmanager"))
        self.assertNotIn("delete-db-cluster-snapshot", text)

    def run_secret_cleanup(self, responses):
        # At the final inventory all stacks and the cluster have already disappeared.
        runner = FakeRunner({**aws_fakes(deployed=False), **responses})
        say = Capture()
        code = workflow.cmd_uninstall(options(assume_yes=True), runner, say)
        return code, say.text, runner

    def test_waits_for_the_original_secret_even_when_the_list_is_stale(self):
        pending = {"ARN": SECRET_ARN, "Name": "dial/acme", "DeletedDate": "2026-12-23T15:13:00Z"}
        missing = Result(254, "", "An error occurred (ResourceNotFoundException) when calling the DescribeSecret operation")
        replies = iter([ok_json(pending), ok_json(pending), missing])
        code, text, runner = self.run_secret_cleanup({
            ("aws", "secretsmanager", "describe-secret"): lambda _: next(replies),
            ("aws", "secretsmanager", "list-secrets"): ok_json({"SecretList": [pending]}),
        })
        self.assertEqual(code, 0, text)
        self.assertEqual(len(runner.called("aws", "secretsmanager", "delete-secret", "--secret-id", SECRET_ARN)), 1)
        self.assertEqual(len(runner.called("aws", "secretsmanager", "describe-secret", "--secret-id", SECRET_ARN)), 3)
        self.assertEqual(uninstall.time.monotonic(), 2 * uninstall.SECRET_POLL_SECONDS)
        self.assertNotIn("Still present", text)

    def test_missing_secret_on_rerun_does_not_wait(self):
        code, _, runner = self.run_secret_cleanup({
            ("aws", "secretsmanager", "describe-secret"): Result(254, "", "ResourceNotFoundException"),
        })
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.called("aws", "secretsmanager", "describe-secret")), 1)
        self.assertEqual(uninstall.time.monotonic(), 0)

    def test_secret_timeout_reports_the_leftover_without_repeating_delete(self):
        code, text, runner = self.run_secret_cleanup({
            ("aws", "secretsmanager", "describe-secret"): ok_json({"ARN": SECRET_ARN, "Name": "dial/acme"}),
        })
        self.assertEqual(code, 1)
        self.assertIn("Still present", text)
        self.assertIn("secret dial/acme", text)
        self.assertEqual(len(runner.called("aws", "secretsmanager", "delete-secret")), 1)
        self.assertEqual(uninstall.time.monotonic(), uninstall.SECRET_DELETE_TIMEOUT_SECONDS)

    def test_secret_errors_are_not_mistaken_for_absence(self):
        for command in ("delete-secret", "describe-secret"):
            with self.subTest(command=command), self.assertRaisesRegex(CommandError, "AccessDenied"):
                self.run_uninstall(assume_yes=True, extra={
                    ("aws", "secretsmanager", command): Result(254, "", "AccessDeniedException"),
                })
        with self.assertRaises(SessionExpired):
            self.run_uninstall(assume_yes=True, extra={
                ("aws", "secretsmanager", "describe-secret"): Result(254, "", "ExpiredToken"),
            })
        self.assertEqual(uninstall.time.monotonic(), 0)

    def test_stack_without_the_installer_tag_is_left_alone(self):
        stack = {"Stacks": [{"StackStatus": "CREATE_COMPLETE", "Tags": []}]}
        runner = FakeRunner({**aws_fakes(), ("aws", "cloudformation", "describe-stacks"): ok_json(stack)})
        workflow.cmd_uninstall(options(assume_yes=True), runner, Capture(), ask=lambda _q: "acme")
        self.assertFalse(any("delete-stack" in w for w in self.writes(runner)))

    def test_dry_run_changes_nothing_and_needs_no_question(self):
        asked = []
        runner = FakeRunner({
            **aws_fakes(deployed=False),
            ("aws", "secretsmanager", "delete-secret"): lambda _: self.fail("Dry run executed DeleteSecret"),
            ("aws", "secretsmanager", "describe-secret"): ok_json({"ARN": SECRET_ARN, "Name": "dial/acme"}),
        }, dry_run=True)
        say = Capture()
        workflow.cmd_uninstall(options(dry_run=True), runner, say, ask=lambda q: asked.append(q) or "")
        self.assertIn("secret dial/acme", say.text)
        self.assertEqual(asked, [])
        self.assertEqual(len(runner.called("aws", "secretsmanager", "describe-secret")), 1)
        self.assertEqual(uninstall.time.monotonic(), 0)
