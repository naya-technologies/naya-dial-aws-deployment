"""Recover an interrupted apply using new CloudShell processes and the same S3 bucket and stacks."""

import json
import tempfile
from pathlib import Path
from unittest import mock

import yaml

from helpers import Base, FAKE_OUTPUTS, example, make_ctx, ok_json, resolved
import test_handoff as shells
import test_network as net
import test_workflow as w
from dial_install import handoff, workflow
from dial_install.errors import InstallerError, SessionExpired
from dial_install.runner import Result

DENIED = Result(254, "", "AccessDenied")
STACK_DEPLOY = ("aws", "cloudformation", "deploy")
PROGRESS = f"s3://{shells.BUCKET}/dial-install/acme/progress.json"


class RecoveryTests(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(FAKE_OUTPUTS["storage"], S3BucketName=shells.BUCKET)
        patch.start()
        self.addCleanup(patch.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / "customer.yaml"
        self.config.write_text(yaml.safe_dump(example()))
        self.s3 = shells.S3()
        self.stacks = set()
        w.MIRRORED.clear()

    def apply(self, *, outside=True, cluster=False, extra=None, cont=False, yes=False, answer="y", config=None,
              customer=(), **opts):
        self.runner = shells.ApplyInTwoPlacesTests().runner(self.s3, outside, cluster, self.stacks, customer)
        self.runner.responses.update(extra or {})
        self.say, self.ask = w.Capture(), mock.Mock(return_value=answer)
        path = config or self.config
        argv = ["dial-install", "apply", "-c", str(path), *(["--continue"] if cont else []), *(["--yes"] if yes else [])]
        if opts.get("profile"):
            argv.extend(["--profile", opts["profile"]])
        options = workflow.Options(config_path=path, assume_yes=yes, continue_run=cont, **opts)
        with w.patched_tools(), mock.patch("sys.argv", argv), mock.patch("time.sleep"), \
                mock.patch.object(handoff, "save_package", lambda ctx, path: handoff._put(ctx, "dial-install.tar.gz", b"package")):
            return workflow.cmd_apply(options, self.runner, self.say, self.ask)

    def saved(self):
        return json.loads(self.s3.objects[PROGRESS])

    def complete_stacks(self):
        self.stacks.update(f"acme-{module.slot}" for module in make_ctx().modules if module.stack_file)

    def upgrade(self, *, outside, cluster, extra=None, answer="n"):
        self.runner = shells.ApplyInTwoPlacesTests().runner(self.s3, outside, cluster, self.stacks)
        self.runner.responses.update(extra or {})
        self.say, self.ask = w.Capture(), mock.Mock(return_value=answer)
        with w.patched_tools(), mock.patch("sys.argv", ["dial-install", "upgrade"]), mock.patch("time.sleep"), \
                mock.patch.object(handoff, "save_package", lambda ctx, path: handoff._put(ctx, "dial-install.tar.gz", b"package")):
            return workflow.cmd_upgrade(workflow.Options(config_path=self.config), self.runner, self.say, self.ask)

    def test_same_cluster_name_and_arn_with_new_endpoint_blocks_install_and_upgrade(self):
        replacement = json.loads(w.deployed_cluster().stdout)
        replacement["cluster"]["endpoint"] = "https://replacement"
        for operation in ("apply", "upgrade"):
            with self.subTest(operation=operation):
                self.s3 = shells.S3()
                if operation == "upgrade":
                    self.complete_stacks()
                start = getattr(self, operation)
                self.assertEqual(start(outside=True, cluster=False), 0, self.say.text)
                before = self.s3.objects[PROGRESS]
                with self.assertRaisesRegex(InstallerError, "saved control plane"):
                    start(outside=False, cluster=True, extra={("aws", "eks", "describe-cluster"): ok_json(replacement)})
                self.assertFalse([cmd for cmd in self.runner.writes if cmd[0] in ("kubectl", "helm")])
                self.assertFalse(self.runner.called("aws", "secretsmanager", "get-secret-value"))
                self.assertEqual(before, self.s3.objects[PROGRESS])

    def test_another_principal_needs_explicit_consent_after_ecr_failure(self):
        principal = "arn:aws:iam::123456789012:role/team/deployer"

        def identity(session):
            return {("aws", "sts", "get-caller-identity"): ok_json({
                        "Account": "123456789012", "Arn": f"arn:aws:sts::123456789012:assumed-role/deployer/{session}"}),
                    ("aws", "iam", "get-role", "--role-name", "deployer"): ok_json({"Role": {"Arn": principal}})}

        with self.assertRaises(InstallerError):
            self.apply(yes=True, extra={("aws", "ecr", "create-repository"): DENIED})
        previous = self.s3.objects[PROGRESS]
        self.assertEqual(self.saved()["facts"]["grant_principal"], "arn:aws:iam::123456789012:user/me")
        with self.assertRaisesRegex(InstallerError, "not approved"):
            self.apply(yes=True, answer="n", extra=identity("other"))
        self.ask.assert_called_once()
        self.assertIn(principal, self.ask.call_args[0][0])
        self.assertEqual(self.runner.writes, [])
        self.assertEqual(self.s3.objects[PROGRESS], previous)
        self.assertEqual(self.apply(extra=identity("other")), 0, self.say.text)
        self.assertIn(principal, self.runner.called("aws", "eks", "associate-access-policy")[0])

        self.s3, self.stacks = shells.S3(), set()
        w.MIRRORED.clear()
        with self.assertRaises(InstallerError):
            self.apply(extra={**identity("before"), ("aws", "ecr", "create-repository"): DENIED})
        self.assertEqual(self.apply(cont=True, extra=identity("renewed"), profile="relocated"), 0, self.say.text)
        self.ask.assert_not_called()

    def test_failed_connected_platform_can_prepare_a_new_handoff_later(self):
        with self.assertRaisesRegex(InstallerError, "Cognito"):
            self.apply(cluster=True, extra={("aws", "cognito-idp", "describe-user-pool-client"): DENIED})
        self.assertEqual(self.saved()["done"], ["infrastructure"])
        self.assertIsNone(self.s3.get("dial-install.tar.gz"))
        self.assertEqual(self.apply(), 0)
        self.assertIn("Create VPC environment", self.say.text)
        for key in ("dial-install.tar.gz", "chart.tgz"):
            self.assertIsNotNone(self.s3.get(key))
        self.assertFalse(self.runner.called(*STACK_DEPLOY))
        self.assertEqual(self.apply(outside=False, cluster=True), 0)
        self.assertEqual(self.saved()["done"], ["infrastructure", "platform"])

    def test_fresh_connected_shell_logs_back_into_oci(self):
        with self.assertRaises(InstallerError):
            self.apply(cluster=True, extra={("aws", "cognito-idp", "describe-user-pool-client"): DENIED})
        self.assertEqual(self.apply(cluster=True, cont=True), 0)
        calls = self.runner.calls
        login = next(i for i, a in enumerate(calls) if a[:3] == ["helm", "registry", "login"])
        upgrade = next(i for i, a in enumerate(calls) if a[:4] == ["helm", "upgrade", "--install", "dial"])
        self.assertLess(login, upgrade)
        self.assertFalse(self.runner.called("aws", "eks", "create-access-entry"))

    def test_failed_connected_cilium_stages_package_before_sending_to_vpc(self):
        self.use_cilium()
        with self.assertRaises(InstallerError):
            self.apply(cluster=True, extra={("helm", "upgrade", "--install", "cilium"): DENIED})
        self.assertEqual(self.saved()["done"], ["control-plane"])
        self.assertIsNone(self.s3.get("dial-install.tar.gz"))
        self.assertEqual(self.apply(), 0)
        self.assertIn("Create VPC environment", self.say.text)
        self.assertIsNotNone(self.s3.get("dial-install.tar.gz"))
        self.assertFalse(self.runner.called(*STACK_DEPLOY))

    def test_declining_a_private_upgrade_releases_its_own_checkpoint(self):
        self.complete_stacks()
        self.assertEqual(self.upgrade(outside=True, cluster=False), 0)
        self.assertEqual(self.saved()["done"], ["prepare"])
        self.assertEqual(self.upgrade(outside=False, cluster=True, answer="n"), 0)
        self.ask.assert_called_once()
        self.assertIsNone(self.s3.get("progress.json"))
        self.assertFalse(self.runner.called("helm", "upgrade"))
        self.assertFalse(self.runner.called("aws", "route53", "change-resource-record-sets"))
        self.assertIsNotNone(self.s3.get("dial.yaml"))

    def test_declining_an_upgrade_preserves_a_checkpoint_changed_by_another_operator(self):
        self.complete_stacks()
        self.assertEqual(self.upgrade(outside=True, cluster=False), 0)
        replacement = json.dumps({**self.saved(), "command": "apply"}).encode()

        def decline(*_args):
            self.s3.objects[PROGRESS] = replacement
            return False

        with mock.patch.object(workflow, "_confirm", side_effect=decline):
            with self.assertRaisesRegex(InstallerError, "progress changed"):
                self.upgrade(outside=False, cluster=True)
        self.assertEqual(self.s3.objects[PROGRESS], replacement)
        self.assertFalse(self.runner.called("aws", "s3", "rm"))

    def use_cilium(self):
        raw = {**example(), "kubernetes": {"cni": "cilium", "public_endpoint": False}}
        self.config.write_text(yaml.safe_dump(raw))

    def test_private_cilium_can_move_between_cloudshells_before_workers(self):
        self.use_cilium()
        self.assertEqual(self.apply(), 0, self.say.text)
        self.assertEqual(self.saved()["done"], ["control-plane"])
        self.assertIn("before creating worker nodes", self.say.text)
        self.assertIn("sg-cluster", self.say.text)
        self.assertIsNotNone(self.s3.get("dial-install.tar.gz"))
        self.assertTrue(any("Phase=bootstrap" in a for a in self.runner.called(*STACK_DEPLOY)))
        self.assertFalse(any("Phase=final" in a for a in self.runner.called(*STACK_DEPLOY)))
        self.assertFalse(self.runner.called("helm", "upgrade"))
        self.assertEqual(len(self.runner.called("/usr/bin/crane", "copy")), 2)

        # Opening the same outside shell again only repeats the directions.
        self.assertEqual(self.apply(cont=True), 0)
        self.assertIn("sg-cluster", self.say.text)
        self.assertFalse(self.runner.called(*STACK_DEPLOY))
        self.assertEqual(self.saved()["done"], ["control-plane"])

        cmd = ("helm", "upgrade", "--install", "cilium")
        with self.assertRaises(InstallerError):
            self.apply(outside=False, cluster=True, extra={cmd: Result(1, "", "upgrade failed")})
        self.assertEqual(self.saved()["done"], ["control-plane"])
        self.assertFalse(self.runner.called(*STACK_DEPLOY))
        self.assertEqual(self.apply(outside=False, cluster=True, cont=True), 0)
        self.assertEqual(self.saved()["done"], ["control-plane", "cilium"])
        self.assertEqual(len(self.runner.called(*cmd)), 1)
        self.assertFalse(self.runner.called("/usr/bin/crane"))
        self.assertFalse(self.runner.called("aws", "iam"))
        self.assertFalse(self.runner.called("aws", "ecr"))

        self.assertEqual(self.apply(), 0, self.say.text)
        self.assertEqual(self.saved()["done"][-1], "infrastructure")
        writes = self.runner.called(*STACK_DEPLOY)
        self.assertEqual(writes[0][4], "acme-compute")
        self.assertIn("Phase=final", writes[0])
        self.assertFalse(any("Phase=bootstrap" in w for w in writes))
        self.assertEqual(self.apply(outside=False, cluster=True), 0, self.say.text)
        self.assertEqual(self.saved()["done"][-1], "platform")
        self.assertTrue(self.runner.called("helm", "upgrade", "--install", "dial"))
        self.assertFalse(self.runner.called(*cmd))
        self.assertTrue(any("daemonset/cilium" in a for a in self.runner.called("kubectl") if "rollout" in a))
        self.assertEqual(self.apply(), 0)
        self.assertNotIn(PROGRESS, self.s3.objects)

    def test_cilium_requires_the_same_control_plane_and_verified_images(self):
        self.use_cilium()
        self.assertEqual(self.apply(), 0)
        mismatch = ok_json({"cluster": {"name": "acme-cluster", "arn": "other", "endpoint": "https://other"}})
        with self.assertRaisesRegex(InstallerError, "saved control plane"):
            self.apply(outside=False, cluster=True, extra={("aws", "eks", "describe-cluster"): mismatch})
        self.assertFalse(self.runner.called("helm", "upgrade"))
        with self.assertRaisesRegex(InstallerError, "expected image"):
            self.apply(outside=False, cluster=True, extra={
                ("kubectl", "--context", "dial-acme", "-n", "kube-system", "get", "daemonset/cilium"): ok_json({})})
        self.assertEqual(self.saved()["done"], ["control-plane"])
        self.assertFalse(self.runner.called(*STACK_DEPLOY))

    def test_cilium_with_both_network_paths_finishes_in_one_apply(self):
        self.use_cilium()
        self.assertEqual(self.apply(cluster=True), 0, self.say.text)
        commands = self.runner.writes
        bootstrap, final = [i for i, a in enumerate(commands) if "acme-compute" in a and a[:3] == list(STACK_DEPLOY)]
        cilium, = [i for i, a in enumerate(commands) if a[:4] == ["helm", "upgrade", "--install", "cilium"]]
        self.assertLess(bootstrap, cilium)
        self.assertLess(cilium, final)
        self.assertNotIn(PROGRESS, self.s3.objects)

    def test_cognito_errors_distinguish_permission_and_network_and_preserve_progress(self):
        self.assertEqual(self.apply(), 0)
        for failure, hint in ((DENIED, "DescribeUserPoolClient"), (Result(254, "", "timeout"), "cognito-idp.us-east-1")):
            with self.assertRaisesRegex(InstallerError, "Cannot read Cognito client") as raised:
                self.apply(outside=False, cluster=True, extra={("aws", "cognito-idp", "describe-user-pool-client"): failure})
            self.assertIn(hint, raised.exception.hint)
            self.assertEqual(self.saved()["done"], ["infrastructure"])
            self.assertFalse(self.runner.called("helm", "upgrade"))

    def test_eks_auth_failure_does_not_redirect_the_user_to_another_network(self):
        self.assertEqual(self.apply(), 0)
        with self.assertRaisesRegex(InstallerError, "authenticate"):
            self.apply(outside=False, cluster=True, extra={
                ("kubectl", "--context", "dial-acme", "--request-timeout=15s"): Result(1, "", "Forbidden")})
        self.assertNotIn("Create VPC environment", self.say.text)
        self.assertEqual(self.saved()["done"], ["infrastructure"])

    @mock.patch.object(net, "PRIVATE", ["subnet-01", "subnet-02"])
    @mock.patch.dict(FAKE_OUTPUTS["network"], PrivateSubnet1Id="subnet-01", PrivateSubnet2Id="subnet-02")
    @mock.patch("http.client.HTTPSConnection")
    def test_customer_endpoints_survive_an_ecr_failure_and_the_private_cluster_handoff(self, https):
        https.return_value.getresponse.return_value.status = 200
        config = example()
        config["network"] = {"provider": "existing-vpc", "vpc_id": net.VPC["VpcId"],
                             "subnets": {"private": net.PRIVATE}, "create_vpc_endpoints": True}
        self.config.write_text(yaml.safe_dump(config))
        inventory = [net.endpoint(s) for s in ("sts", "ecr.api", "ecr.dkr", "s3", "cognito-idp")]
        customer = net.mixed_endpoints(inventory)
        del customer[(*net.CFN, "describe-stacks")]  # keep the simulated installation's live stack inventory
        with self.assertRaisesRegex(InstallerError, "AccessDenied"):
            self.apply(extra={**customer, ("aws", "ecr", "create-repository"): DENIED}, customer=inventory)
        endpoint_call, = [a for a in self.runner.called(*STACK_DEPLOY) if "acme-endpoints" in a]
        self.assertIn("KeepCognitoEndpoint=false", endpoint_call)
        self.assertIn("vpce-cognito-idp", self.say.text)
        for arg in ("ManageSTS=false", "ManageECRApi=false", "ManageECRDkr=false", "S3RouteTableIds=",
                    "ManageBedrock=true", "ManageBedrockRuntime=true", "DynamoDBRouteTableIds=rtb-1,rtb-2"):
            self.assertIn(arg, endpoint_call)
        self.assertTrue(self.saved()["facts"]["stacks_ready"])

        self.assertEqual(self.apply(cont=True, customer=inventory), 0)
        self.assertFalse(self.runner.called(*STACK_DEPLOY))
        self.assertEqual(self.saved()["done"], ["infrastructure"])
        https.reset_mock()
        https.return_value.request.side_effect = [None, TimeoutError()]
        self.assertEqual(self.apply(outside=False, cluster=True, customer=inventory), 0)
        self.assertEqual([c.args[0] for c in https.call_args_list],
                         ["cognito-idp.us-east-1.amazonaws.com", "acme.auth.us-east-1.amazoncognito.com"])
        self.assertIn("TimeoutError", self.say.text)
        self.assertTrue(self.runner.called("aws", "cognito-idp", "describe-user-pool-client"))
        self.assertEqual(self.saved()["done"], ["infrastructure", "platform"])
        https.return_value.request.side_effect = None  # back in the outside shell
        original_stacks = self.stacks.copy()
        self.assertEqual(self.apply(customer=inventory), 0)
        # Finalization may create the sleep/wake stacks, but must not redeploy existing infrastructure.
        reapplied = {a[a.index("--stack-name") + 1] for a in self.runner.called(*STACK_DEPLOY)}
        self.assertFalse(reapplied & original_stacks)
        self.assertIsNone(self.s3.get("progress.json"))

    def test_autoscaler_digest_conflict_stops_before_infrastructure_and_progress(self):
        ctx = make_ctx()
        _, path = next(iter(workflow.mirror.artifact_pairs(ctx).values()))
        digest = ("/usr/bin/crane", "digest", f"{workflow.mirror.target_host(ctx)}/{path}")
        for cont in (False, True):
            self.assertEqual(self.apply(extra={digest: Result(0, "sha256:" + "f" * 64)}, cont=cont), 1)
            self.assertIn(path, self.say.text)
            self.assertIn("different digest", self.say.text)
            self.assertFalse(self.runner.writes)
            self.ask.assert_not_called()
            self.assertFalse(self.stacks)
            self.assertFalse(self.s3.objects)

    def test_preparation_failures_before_handoff_are_retried_with_a_private_api(self):
        for command in (("aws", "ecr", "create-repository"), ("aws", "eks", "associate-access-policy"),
                        ("aws", "iam", "create-service-linked-role")):
            with self.subTest(command=command):
                self.s3, self.stacks = shells.S3(), set()
                w.MIRRORED.clear()
                failures = {command: DENIED}
                if command[1] == "iam":
                    failures[("aws", "iam", "get-role", "--role-name", "AWSServiceRoleForAWSLicenseManagerRole")] = Result(254, "", "NoSuchEntity")
                for cont in (False, True):
                    with self.assertRaises(InstallerError):
                        self.apply(extra=failures, cont=cont)
                    self.assertTrue(self.runner.called(*command))
                    self.assertEqual(self.ask.call_count, int(not cont))
                    self.assertEqual(self.saved()["done"], [])
                    self.assertTrue(self.saved()["facts"]["stacks_ready"])
                    self.assertTrue(self.runner.called("aws", "license-manager", "list-received-licenses"))
                    self.assertEqual(bool(self.runner.called(*STACK_DEPLOY)), not cont)
                    self.assertIsNotNone(self.s3.get("dial.yaml"))
                    self.assertNotIn("installed and running", self.say.text)
                self.assertEqual(self.apply(), 0, self.say.text)
                self.assertIn("Create VPC environment", self.say.text)
                self.assertEqual(self.saved()["done"], ["infrastructure"])
                self.assertFalse(self.runner.called(*STACK_DEPLOY))
                self.assertFalse(self.runner.called("helm", "upgrade"))

    def test_missing_progress_never_implies_consent_or_a_running_platform(self):
        self.stacks.add("acme-storage")
        for cont in (False, True):
            self.assertEqual(self.apply(cont=cont, answer="n"), 0)
            self.ask.assert_called_once()
            self.assertEqual(self.runner.writes, [])
        self.complete_stacks()
        with self.assertRaisesRegex(InstallerError, "cluster API is unreachable"):
            self.apply(yes=True)
        self.assertFalse(self.runner.called(*STACK_DEPLOY))
        self.assertNotIn("installed and running", self.say.text)
        self.assertEqual(self.apply(cont=True, answer="n"), 0)
        self.ask.assert_called_once()
        self.assertEqual(self.s3.objects, {})
        self.assertEqual(self.apply(cont=True, yes=True), 0, self.say.text)
        self.ask.assert_not_called()
        self.assertFalse(self.runner.called(*STACK_DEPLOY))
        self.assertIn("Create VPC environment", self.say.text)
        self.assertEqual(self.apply(cluster=True, cont=True), 0, self.say.text)
        self.assertTrue(self.runner.called("helm", "list"))
        self.assertFalse(self.runner.called("helm", "upgrade"))
        self.assertNotIn("installed and running", self.say.text)

    def test_helm_read_failure_is_not_an_absent_release(self):
        self.complete_stacks()
        for reply in (DENIED, Result(0, "invalid"), ok_json({})):
            with self.assertRaises(InstallerError):
                self.apply(yes=True, cluster=True, extra={("helm", "list"): reply})
            self.assertFalse(self.runner.called(*STACK_DEPLOY))
            self.assertFalse(self.runner.called("helm", "upgrade"))

    def test_private_recovery_retries_unverified_workloads_even_after_helm_deployed(self):
        self.complete_stacks()
        self.assertEqual(self.apply(cont=True), 0, self.say.text)
        deployments = ("kubectl", "--context", "dial-acme", "-n", "dial", "get", "deployment", "-o")
        with self.assertRaisesRegex(InstallerError, "AccessDenied"):
            self.apply(cluster=True, extra={("helm", "list"): ok_json([]), deployments: DENIED})
        self.assertTrue(self.runner.called("helm", "upgrade", "--install", "dial"))
        self.assertEqual(self.saved()["done"], ["infrastructure"])
        self.assertNotIn("DIAL is installed", self.say.text)
        self.assertEqual(self.apply(cluster=True, cont=True), 0, self.say.text)
        self.assertTrue(self.runner.called(*deployments))
        self.assertIn("[3/3] Finishing", self.say.text)
        self.assertIsNone(self.s3.get("progress.json"))

    def test_continue_with_relocated_config_runs_platform_then_finish_once_even_if_cleanup_fails(self):
        self.assertEqual(self.apply(profile="original"), 0, self.say.text)
        self.assertNotIn(str(self.config), self.say.text)
        before = self.s3.objects[PROGRESS]
        moved = self.config.with_name("dial.yaml")
        moved.write_bytes(self.s3.get("dial.yaml") + b"\n# copied into the VPC\n")
        self.assertEqual(self.apply(config=moved, cont=True), 0)
        self.assertEqual(self.s3.objects[PROGRESS], before)
        for output in ("vpc-0a1", "subnet-prv1", "sg-cluster"):
            self.assertIn(output, self.say.text)
        self.assertEqual(self.apply(outside=False, cluster=True, config=moved, cont=True), 0, self.say.text)
        self.assertIn(f"./dial-install apply -c {self.config} --profile original", self.say.text)
        self.assertNotIn(str(moved), self.say.text)
        self.assertEqual(self.saved()["done"], ["infrastructure", "platform"])
        self.assertFalse(self.runner.called(*STACK_DEPLOY))
        self.assertTrue(self.runner.called("helm", "upgrade", "--install", "dial"))
        with self.assertRaisesRegex(InstallerError, "AccessDenied"):
            self.apply(cont=True, cluster=True, extra={("aws", "s3", "rm"): DENIED})
        self.assertTrue(self.runner.called("aws", "route53", "change-resource-record-sets"))
        self.assertEqual(self.saved()["done"], ["infrastructure", "platform", "finish"])
        self.assertEqual(self.saved()["facts"], {})
        self.assertEqual(self.apply(), 0, self.say.text)
        self.assertEqual(self.runner.writes, self.runner.called("aws", "s3", "rm"))
        self.assertIsNone(self.s3.get("progress.json"))

    def test_config_account_release_or_manifest_mismatch_cannot_skip_steps(self):
        self.assertEqual(self.apply(), 0, self.say.text)
        before = self.s3.objects[PROGRESS]
        changes = ({"aws": {"region": "us-east-1", "account_id": "111111111111"}},
                   {"kubernetes": {"admin_arns": ["arn:aws:iam::123456789012:user/someone-else"]}},
                   {"release": "2026.10.4"})
        for change in changes:
            self.config.write_text(yaml.safe_dump({**example(), **change}))
            with self.subTest(change=change), self.assertRaisesRegex(InstallerError, "account|configuration"):
                self.apply(yes=True, cluster=True, cont=True)
            self.assertEqual(self.runner.writes, [])
            self.assertEqual(self.s3.objects[PROGRESS], before)
        self.config.write_bytes(self.s3.get("dial.yaml"))
        with mock.patch.object(workflow.releases, "resolve", return_value={**w.RELEASE, "infra_revision": 999}):
            with self.assertRaisesRegex(InstallerError, "does not match"):
                self.apply(cont=True)
            self.assertEqual(self.runner.writes, [])
        for field in ({"account": "111111111111"}, {"target": {}}, {"outputs": {}}, {"done": ["platform"]},
                      {"done": ["infrastructure", "platform"]}, {"facts": {}}):
            stale = self.s3.objects[PROGRESS] = json.dumps({**json.loads(before), **field}).encode()
            with self.subTest(field=field), self.assertRaises(InstallerError):
                self.apply(yes=True, cluster=True)
            self.assertEqual(self.runner.writes, [])
            self.assertEqual(self.s3.objects[PROGRESS], stale)

    def test_read_or_probe_error_never_overwrites_progress(self):
        self.assertEqual(self.apply(), 0, self.say.text)
        saved = self.s3.objects[PROGRESS]
        for command, response, kind in (
            (("aws", "s3", "cp"), DENIED, InstallerError),
            (("aws", "cloudformation", "list-stacks"), DENIED, InstallerError),
            (("aws", "cloudformation", "list-stacks"), Result(254, "", "ExpiredToken"), SessionExpired),
            (("aws", "ec2", "describe-vpc-endpoints"), DENIED, InstallerError),
        ):
            with self.subTest(command=command), self.assertRaises(kind):
                self.apply(extra={command: response}, yes=True)
            self.assertEqual(self.runner.writes, [])
            self.assertEqual(self.s3.objects[PROGRESS], saved)
        for corrupt in (b"", b"broken", b"{}", b"[]"):
            self.s3.objects[PROGRESS] = corrupt
            with self.assertRaisesRegex(InstallerError, "progress.json"):
                self.apply(cont=True, yes=True)
            self.assertEqual(self.runner.writes, [])
            self.assertEqual(self.s3.objects[PROGRESS], corrupt)

    def test_new_installation_allows_only_explicit_missing_progress_or_bucket(self):
        errors = ("An error occurred (404) when calling the HeadObject operation: Key does not exist",
                  "An error occurred (NoSuchBucket) when calling the GetObject operation: The specified bucket does not exist")
        for message in errors:
            with self.subTest(message=message):
                cfg = resolved(network={"provider": "existing-vpc", "vpc_id": "vpc-0a1",
                                        "subnets": {"private": ["subnet-prv1", "subnet-prv2"]}})
                ctx = make_ctx(cfg=cfg, with_outputs=False, responses={("aws", "s3", "cp"): Result(1, "", message)})
                self.assertIsNone(handoff.load_state(ctx))
                self.assertIn(PROGRESS, ctx.cloud.runner.called("aws", "s3", "cp")[0])
                self.assertFalse(ctx.cloud.runner.writes)

    def test_a_replacement_with_the_same_name_and_tags_cannot_reuse_confirmation(self):
        self.assertEqual(self.apply(), 0)
        saved = self.s3.objects[PROGRESS]

        def replaced(argv):
            raw = json.loads(w.stack_outputs(argv).stdout)
            raw["Stacks"][0]["StackId"] += "-replacement"
            return ok_json(raw)

        with self.assertRaisesRegex(InstallerError, "replaced"):
            self.apply(yes=True, cont=True, extra={("aws", "cloudformation", "describe-stacks"): replaced})
        self.assertEqual(self.runner.writes, [])
        self.assertEqual(self.s3.objects[PROGRESS], saved)

    def test_cannot_prepare_more_resources_if_the_first_checkpoint_fails(self):
        def deny_upload(argv):
            return DENIED if argv[4] == PROGRESS else self.s3.cp(argv)

        with self.assertRaisesRegex(InstallerError, "AccessDenied"):
            self.apply(extra={("aws", "s3", "cp"): deny_upload})
        self.assertIn("acme-storage", self.stacks)
        self.assertNotIn("acme-compute", self.stacks)
        self.assertEqual(self.apply(cont=True, answer="n"), 0)
        self.ask.assert_called_once()
        self.assertFalse(self.runner.writes)
