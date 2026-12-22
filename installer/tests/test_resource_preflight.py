"""Installer preflight for account-wide names, cluster access and the exact ECR copy set."""

from unittest import mock

from helpers import Base, example, make_ctx, ok_json, resolved
from dial_install import cilium, mirror, workflow
from dial_install.bootstrap import Bootstrap
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import blocking
from dial_install.runner import FakeRunner, Result
from test_modules import template
import test_workflow as w

ROLE = ("aws", "iam", "get-role", "--role-name")
LICENSE_ROLE = "AWSServiceRoleForAWSLicenseManagerRole"
CLUSTER = ("aws", "eks", "describe-cluster")
BUCKET = ("aws", "s3api", "head-bucket")
REPO = ("aws", "ecr", "describe-repositories", "--repository-names")
DIGEST = ("/usr/bin/crane", "digest")
DENIED = Result(254, "", "AccessDenied")
CONFLICT = Result(0, "sha256:" + "f" * 64)


def module(ctx, slot):
    return next(m for m in ctx.modules if m.slot == slot)


class PreflightTests(Base):
    def command(self, command, extra, **sections):
        raw = {**example(), "kubernetes": {"public_endpoint": False}, **sections}
        say = w.Capture()
        with w.patched_tools(), mock.patch.object(workflow.config, "load", return_value=raw), \
                mock.patch.object(w, "MIRRORED", set()):
            runner = FakeRunner({**w.aws_fakes(deployed=False), **w.cluster_fakes(), **w.registry_fakes(),
                                 ("helm", "template"): Result(0, ""), **extra})
            code = command(w.options(assume_yes=True), runner, say)
        self.assertFalse(runner.writes)
        return code, say.text, runner

    def test_existing_names_block_every_install_command_before_network(self):
        extra = {BUCKET: Result(0), REPO: Result(0)}
        for role in ("acme-cluster-node-role", "acme-iam-core-service-role"):
            extra[(*ROLE, role)] = ok_json({"Role": {"Arn": f"arn:aws:iam::123456789012:role/{role}"}})
        for command in (workflow.cmd_check, workflow.cmd_plan, workflow.cmd_apply):
            with self.subTest(command=command.__name__):
                code, text, _ = self.command(command, extra)
                self.assertEqual(code, 1, text)
                for name in ("dial-storage-123456789012-us-east-1", "aidial/code-app", "aidial/deployment-manager",
                             "acme-cluster-node-role", "acme-iam-core-service-role"):
                    self.assertIn(name, text)

    def test_name_checks_match_every_named_template_role_and_condition(self):
        for logs in (False, True):
            ctx = make_ctx(cfg=resolved(features={"container_logs": logs}), responses=w.aws_fakes(deployed=False))
            expected = {LICENSE_ROLE}
            for slot in ("compute", "iam"):
                selected = module(ctx, slot)
                self.assertFalse(blocking(selected.check(ctx)))
                for spec in template(selected)["Resources"].values():
                    if spec["Type"] != "AWS::IAM::Role" or (spec.get("Condition") == "ContainerLogsEnabled" and not logs):
                        continue
                    pattern = spec["Properties"]["RoleName"]["Sub"]
                    expected.add(pattern.replace("${ClusterName}", ctx.cluster_name).replace("${AWS::StackName}", ctx.stack_name(slot))
                                 .replace("${DeploymentName}", ctx.name))
            self.assertCountEqual([args[4] for args in ctx.cloud.runner.called(*ROLE)], expected)
            self.assertFalse(ctx.cloud.runner.writes)

    def test_owned_stacks_do_not_need_free_names_on_resume(self):
        ctx = make_ctx(responses={**w.aws_fakes(), BUCKET: DENIED, REPO: DENIED})
        for slot in ("storage", "compute", "iam"):
            self.assertFalse(blocking(module(ctx, slot).check(ctx)))
        self.assertFalse(ctx.cloud.runner.called(*BUCKET))
        self.assertFalse(ctx.cloud.runner.called(*REPO))
        self.assertEqual([a[4] for a in ctx.cloud.runner.called(*ROLE)], [LICENSE_ROLE])

    def test_unreadable_resources_are_never_reported_available(self):
        for probe in (BUCKET, REPO, CLUSTER, (*ROLE, "acme-cluster-cluster-role"), (*ROLE, LICENSE_ROLE)):
            with self.subTest(probe=probe):
                code, text, _ = self.command(workflow.cmd_plan, {probe: DENIED})
                self.assertEqual(code, 1, text)
                self.assertIn("AccessDenied", text)

    def test_cluster_and_service_role_require_an_explicit_not_found_response(self):
        for response in (DENIED, Result(254, "", "timeout"), Result(0, "broken"), ok_json({}),
                         Result(254, "", "ExpiredToken")):
            with self.subTest(response=response):
                ctx = make_ctx(responses={CLUSTER: response, (*ROLE, LICENSE_ROLE): response})
                error = SessionExpired if response.stderr == "ExpiredToken" else InstallerError
                with self.assertRaises(error):
                    ctx.existing_cluster()
                with self.assertRaises(error):
                    module(ctx, "iam").before_platform(ctx, lambda _: None)
                self.assertFalse(ctx.cloud.runner.writes)

    def test_assumed_role_lookup_must_succeed_before_any_grant(self):
        caller = ok_json({"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/Ops/session"})
        for response in (DENIED, Result(254, "", "NoSuchEntity"), ok_json({"Role": {}}),
                         ok_json({"Role": {"Arn": "arn:aws:iam::111111111111:role/Ops"}})):
            with self.subTest(response=response):
                extra = {("aws", "sts", "get-caller-identity"): caller, (*ROLE, "Ops"): response}
                code, text, _ = self.command(workflow.cmd_apply, extra)
                self.assertEqual(code, 1, text)
                self.assertIn("Ops", text)
                ctx = make_ctx(responses=extra)
                with self.assertRaises(InstallerError):
                    Bootstrap(ctx, lambda _: None).grant_caller()
                self.assertFalse(ctx.cloud.runner.writes)

    def test_partial_grant_names_both_principals_and_session_expiry_is_preserved(self):
        first, second = ("arn:aws:iam::123456789012:user/" + name for name in ("first", "second"))
        associate = ("aws", "eks", "associate-access-policy")
        ctx = make_ctx(responses={associate: lambda argv: DENIED if second in argv else Result(0)})
        with self.assertRaises(InstallerError) as failed:
            Bootstrap(ctx, lambda _: None).grant_access([first, second])
        self.assertIn(first, failed.exception.hint)
        self.assertIn("AccessDenied", failed.exception.hint)
        self.assertIn(second, failed.exception.message)
        ctx.cloud.runner.responses[associate] = Result(254, "", "ExpiredToken")
        with self.assertRaises(SessionExpired):
            Bootstrap(ctx, lambda _: None).grant_access([second])

    def test_conflicting_and_unreadable_customer_tags_block_before_any_copy(self):
        ctx = make_ctx()
        target = f"{mirror.target_host(ctx)}/{mirror.source_prefix(ctx)}"
        for image, provider, cni in (("naya-dial-syft", "ecr-mirror", "vpc-cni"),
                                     ("naya-dial-mcp-proxy", "public", "vpc-cni"),
                                     ("naya-dial-cilium-operator", "public", "cilium")):
            ref = next(name for name in w.DIGESTS if name.startswith(image + ":"))
            destination = f"{target}/{ref}"
            for command in (workflow.cmd_check, workflow.cmd_plan, workflow.cmd_apply, workflow.cmd_mirror):
                with self.subTest(command=command.__name__, image=image):
                    response = DENIED if command == workflow.cmd_plan else CONFLICT
                    code, text, _ = self.command(command, {(*DIGEST, destination): response}, registry={"provider": provider},
                                                 kubernetes={"cni": cni, "public_endpoint": False})
                    self.assertEqual(code, 1, text)
                    self.assertIn(destination, text)

    def test_direct_pulls_probe_only_the_selected_customer_tags_once(self):
        ctx = make_ctx()
        target = f"{mirror.target_host(ctx)}/{mirror.source_prefix(ctx)}/"
        for manager in (False, True):
            code, text, runner = self.command(workflow.cmd_plan, {}, registry={"provider": "public"},
                                              features={"deployment_manager": manager})
            self.assertEqual(code, 0, text)
            wanted = [spec["image"] for key, spec in w.ARTIFACTS["images"].items() if not key.startswith("cilium/")]
            if manager:
                wanted.extend(name for name in w.DIGESTS if name.startswith("naya-dial-mcp-proxy:"))
            self.assertCountEqual([a[2].removeprefix(target) for a in runner.called(*DIGEST) if a[2].startswith(target)], wanted)

    def test_legacy_cilium_uses_the_source_digest_for_the_destination_check(self):
        ctx = make_ctx(cfg=resolved(kubernetes={"cni": "cilium"}), release={k: v for k, v in w.RELEASE.items() if k != "images"})
        pairs = cilium.image_pairs(ctx)
        destination = f"{mirror.target_host(ctx)}/{pairs['operator'][1]}"
        ctx.cloud.runner.responses[DIGEST] = lambda argv: Result(0, "sha256:" + "a" * 64)
        ctx.cloud.runner.responses[(*DIGEST, destination)] = CONFLICT
        with w.patched_tools(), self.assertRaisesRegex(InstallerError, "different digest"):
            mirror.check_artifact_destinations(ctx)
        self.assertFalse(ctx.cloud.runner.writes)

    def test_legacy_cilium_cannot_overwrite_a_tag_that_changed_after_preflight(self):
        ctx = make_ctx(cfg=resolved(kubernetes={"cni": "cilium"}), release={k: v for k, v in w.RELEASE.items() if k != "images"})
        pairs = cilium.image_pairs(ctx)
        target = f"{mirror.target_host(ctx)}/{pairs['agent'][1]}"
        answers = ctx.cloud.runner.responses
        answers[DIGEST] = lambda argv: Result(0, "sha256:" + "a" * 64)
        with w.patched_tools():
            mirror.check_artifact_destinations(ctx)
            answers[(*DIGEST, target)] = CONFLICT
            with self.assertRaisesRegex(InstallerError, "different digest"):
                cilium.copy_images(ctx, lambda _: None)
            self.assertFalse(ctx.cloud.runner.writes)
            del answers[(*DIGEST, target)]
            answers[(*DIGEST, pairs["agent"][0])] = CONFLICT
            with self.assertRaisesRegex(InstallerError, "tested with"):
                cilium.copy_images(ctx, lambda _: None)
            self.assertFalse(ctx.cloud.runner.writes)
