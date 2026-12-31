"""Running in two places (an ordinary CloudShell and a CloudShell inside the VPC), keeping everything in S3, restoring dial.yaml
in a new CloudShell, and keeping Helm values someone changed by hand."""

import io
import json
import time
import tarfile
import tempfile
from pathlib import Path
from unittest import mock

from helpers import Base, ROOT, make_ctx, ok_json
from dial_install import deploy, handoff
from dial_install.errors import InstallerError
from dial_install.runner import FakeRunner, Result

BUCKET = "dial-storage-123456789012-us-east-1"


class S3:
    """A scripted S3 (cp up and down, rm, list) shared by every runner of a test."""

    def __init__(self, objects=None):
        self.objects = dict(objects or {})

    def responses(self):
        return {("aws", "s3", "cp"): self.cp, ("aws", "s3", "rm"): self.rm, ("aws", "s3api", "list-objects-v2"): self.list}

    def cp(self, argv):
        source, target = argv[3], argv[4]
        if target.startswith("s3://"):
            self.objects[target] = Path(source).read_bytes()
            return Result(0)
        if source not in self.objects:
            return Result(1, "", "404 Not Found")
        Path(target).write_bytes(self.objects[source])
        return Result(0)

    def rm(self, argv):
        self.objects.pop(argv[3], None)
        return Result(0)

    def list(self, argv):
        bucket = argv[argv.index("--bucket") + 1]
        names = sorted({k.split("/")[4] for k in self.objects if k.startswith(f"s3://{bucket}/dial-install/")})
        return ok_json({"CommonPrefixes": [{"Prefix": f"dial-install/{n}/"} for n in names]})

    def get(self, name):
        """The object of installation acme, in whatever bucket the installation's storage stack has."""
        return next((body for key, body in self.objects.items() if key.endswith(f"/dial-install/acme/{name}")), None)


def place(s3, outside=True, cluster=True, extra=None):
    responses = {**s3.responses(),
                 ("aws", "cloudformation", "list-stacks"): Result(0 if outside else 255, "{}", "" if outside else "Connect timeout"),
                 ("kubectl", "--context", "dial-acme", "--request-timeout=15s"): Result(0 if cluster else 1, "ok", "" if cluster else "i/o timeout"),
                 **(extra or {})}
    ctx = make_ctx(responses=responses)
    ctx.outputs["storage"]["S3BucketName"] = BUCKET            # the storage bucket every installation has
    return ctx


class ProgressTests(Base):
    def steps(self, log):
        return [("one", handoff.OUTSIDE, lambda: log.append("one")), ("two", handoff.CLUSTER, lambda: log.append("two")),
                ("three", handoff.OUTSIDE, lambda: log.append("three"))]

    def test_where_both_are_reachable_everything_runs_and_nothing_is_stored(self):
        s3, log, said = S3(), [], []
        ctx = place(s3)
        progress = handoff.Progress(ctx, "apply", ["apply"])
        self.assertTrue(progress.run(self.steps(log), said.append))
        self.assertEqual(log, ["one", "two", "three"])
        self.assertEqual(s3.objects, {})
        self.assertEqual(said[0], "[0 of 3 steps done] now: one")
        self.assertEqual(said[-1], "[2 of 3 steps done] now: three")

    def test_a_long_step_reports_every_so_often(self):
        said = []
        progress = handoff.Progress(place(S3()), "apply", ["apply"])
        progress.HEARTBEAT_SECONDS = 0.01
        progress.run([("slow", handoff.OUTSIDE, lambda: time.sleep(0.1))], said.append)
        self.assertTrue(any("still working on: slow (0 of 1 steps done" in line for line in said))

    def test_addon_upgrade_can_hand_off_before_its_first_cluster_step(self):
        s3 = S3()
        argv = ["add-ons", "upgrade", "ai-brain"]
        outside = handoff.Progress(place(s3, cluster=False), "add-ons ai-brain", argv)
        steps = [("read", handoff.CLUSTER, lambda: None)]
        self.assertFalse(outside.run(steps, lambda _m: None))
        inside = handoff.Progress(place(s3, outside=False), "add-ons ai-brain", argv)
        self.assertTrue(inside.run(steps, lambda _m: None))
        self.assertIsNone(s3.get("progress.json"))

    def test_upgrade_requires_the_same_infrastructure_option_but_allows_a_different_shell(self):
        s3 = S3()
        progress = handoff.Progress(place(s3), "upgrade", ["upgrade", "--with-infra", "--profile", "outside"], with_infra=True)
        progress.mark("prepare")
        progress.save()
        with self.assertRaisesRegex(InstallerError, "does not match"):
            handoff.Progress(place(s3), "upgrade", ["upgrade"])
        resumed = handoff.Progress(place(s3), "upgrade", ["upgrade", "--with-infra"], with_infra=True)
        self.assertTrue(resumed.done("prepare"))

    def test_a_private_cluster_moves_to_the_vpc_and_back_and_each_part_runs_once(self):
        s3, log = S3(), []
        outside = place(s3, cluster=False)
        outside.outputs.update({"network": {"VPCId": "vpc-1", "PrivateSubnet1Id": "subnet-1"}, "compute": {"ClusterSecurityGroupId": "sg-1"},
                                })
        said = []
        self.assertFalse(handoff.Progress(outside, "apply", ["apply"]).run(self.steps(log), said.append))
        text = "\n".join(said)
        for needed in ("Create VPC environment", "vpc-1", "subnet-1", "sg-1",
                       f"cd ~ && rm -rf dial-install dial-install.tar.gz && aws s3 cp s3://{BUCKET}/dial-install/acme/dial-install.tar.gz . && tar xzf dial-install.tar.gz",
                       "cd dial-install && ./dial-install apply"):
            self.assertIn(needed, text)
        self.assertEqual(log, ["one"])

        inside = place(s3, outside=False)
        said = []
        self.assertFalse(handoff.Progress(inside, "apply", ["apply"]).run(self.steps(log), said.append))
        self.assertEqual(log, ["one", "two"])
        self.assertIn("Go back to your ordinary CloudShell", "\n".join(said))

        back = place(s3)
        self.assertTrue(handoff.Progress(back, "apply", ["apply"]).run(self.steps(log), lambda _m: None))
        self.assertEqual(log, ["one", "two", "three"])
        self.assertIsNone(s3.get("progress.json"))                    # done: nothing is left behind

    def test_a_failure_keeps_what_is_done_and_the_next_run_continues(self):
        s3, log = S3(), []

        def broken():
            raise RuntimeError("network")
        steps = [("one", handoff.OUTSIDE, lambda: log.append("one")), ("two", handoff.CLUSTER, broken)]
        with self.assertRaises(RuntimeError):
            handoff.Progress(place(s3), "apply", ["apply"]).run(steps, lambda _m: None)
        steps[1] = ("two", handoff.CLUSTER, lambda: log.append("two"))
        handoff.Progress(place(s3), "apply", ["apply"]).run(steps, lambda _m: None)
        self.assertEqual(log, ["one", "two"])

    def test_another_command_cannot_overwrite_progress(self):
        s3 = S3({f"s3://{BUCKET}/dial-install/acme/progress.json": json.dumps({"command": "upgrade", "argv": ["upgrade"], "done": ["one"],
                                                                                 "facts": {}, "outputs": {}}).encode()})
        with self.assertRaisesRegex(InstallerError, "Another installer command"):
            handoff.Progress(place(s3), "apply", ["apply"])
        self.assertEqual(json.loads(s3.get("progress.json"))["command"], "upgrade")

    def test_the_probes_do_not_retry_and_have_short_timeouts(self):
        ctx = place(S3())
        handoff.reaches(ctx, handoff.OUTSIDE)
        handoff.reaches(ctx, handoff.CLUSTER)
        stacks = ctx.cloud.runner.called("aws", "cloudformation", "list-stacks")[0]
        self.assertIn("--cli-connect-timeout", stacks)
        self.assertTrue(ctx.cloud.runner.called("kubectl", "--context", "dial-acme", "--request-timeout=15s"))


class PackageTests(Base):
    def test_the_package_for_the_vpc_holds_the_installer_its_tools_and_dial_yaml(self):
        s3 = S3()
        ctx = place(s3)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "dial.yaml"
            config.write_text("name: acme\n")
            tool = Path(directory) / "helm"
            tool.write_text("#!/bin/sh\n")
            with mock.patch("dial_install.tools.which", side_effect=lambda name: str(tool) if name == "helm" else None):
                handoff.save_package(ctx, config)
        with tarfile.open(fileobj=io.BytesIO(s3.get("dial-install.tar.gz"))) as archive:
            names = set(archive.getnames())
        self.assertIn("dial-install/dial-install", names)
        self.assertIn("dial-install/dial.yaml", names)
        self.assertIn("dial-install/bin/helm", names)
        self.assertIn("dial-install/src/dial_install/handoff.py", names)
        self.assertTrue(any(n.startswith("dial-install/charts/dial-cluster-base/") for n in names))
        self.assertFalse(any("/tests/" in n or "__pycache__" in n for n in names))

    def test_the_chart_kept_outside_is_installed_inside(self):
        s3 = S3()
        ctx = place(s3)

        def pull(argv):
            destination = Path(argv[argv.index("--destination") + 1])
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                archive.add(str(ROOT.parent / "charts" / "dial-platform" / "Chart.yaml"), arcname="naya-helm-deployment/Chart.yaml")
            (destination / "naya-helm-deployment-2026.10.4.tgz").write_bytes(buffer.getvalue())
            return Result(0)
        ctx.cloud.runner.responses[("helm", "pull")] = pull
        handoff.save_chart(ctx, lambda _m: None)
        inside = place(s3, outside=False)
        self.assertTrue(handoff.use_saved_chart(inside))
        self.assertTrue((Path(inside.cache["local_chart"]) / "Chart.yaml").is_file())


class RestoreTests(Base):
    def run_restore(self, s3, answers):
        runner = FakeRunner({**s3.responses(), ("aws", "sts", "get-caller-identity"): ok_json({"Account": "123456789012"})})
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict("os.environ", {"AWS_REGION": "us-east-1"}):
            path = Path(directory) / "dial.yaml"
            said = []
            done = handoff.restore_config(path, runner, None, lambda _q: answers.pop(0), said.append)
            return done, (path.read_text() if path.exists() else None), said

    def test_a_new_cloudshell_gets_its_configuration_back(self):
        s3 = S3({f"s3://{BUCKET}/dial-install/acme/dial.yaml": b"name: acme\n"})
        done, text, _ = self.run_restore(s3, [""])
        self.assertTrue(done)
        self.assertEqual(text, "name: acme\n")

    def test_with_several_installations_it_asks_which(self):
        s3 = S3({f"s3://{BUCKET}/dial-install/acme/dial.yaml": b"name: acme\n", f"s3://{BUCKET}/dial-install/beta/dial.yaml": b"name: beta\n"})
        done, text, said = self.run_restore(s3, ["beta"])
        self.assertEqual((done, text), (True, "name: beta\n"))
        self.assertIn("acme, beta", said[0])

    def test_nothing_kept_means_nothing_restored(self):
        done, text, _ = self.run_restore(S3(), [])
        self.assertEqual((done, text), (False, None))

    def test_apply_and_upgrade_keep_the_configuration_in_s3(self):
        s3 = S3()
        ctx = place(s3)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "dial.yaml"
            config.write_text("name: acme\n")
            handoff.save_config(ctx, config)
        self.assertEqual(s3.get("dial.yaml"), b"name: acme\n")


class HandMadeValuesTests(Base):
    DEFAULTS = {"dial": {"core": {"replicaCount": 1, "env": {"A": "1"}}}, "grafana": {"enabled": True}}

    def ctx(self, live, previous):
        s3 = S3({f"s3://{BUCKET}/dial-install/acme/managed-values.json": json.dumps(previous).encode()} if previous is not None else {})
        ctx = place(s3, extra={("helm", "list"): ok_json([{"chart": "naya-helm-deployment-2026.10.4", "revision": "3", "status": "deployed"}]),
                                ("helm", "get", "values"): ok_json(live)})
        return ctx

    def test_a_value_set_by_hand_is_kept_and_the_installers_own_values_win(self):
        live = {"dial": {"core": {"replicaCount": 3, "env": {"A": "old"}}}, "removed": {"x": 1}}
        ctx = self.ctx(live, previous=["dial.core.env.A"])
        kept = deploy.hand_made(ctx, {"dial": {"core": {"env": {"A": "new"}}}}, self.DEFAULTS)
        self.assertEqual(kept, {"dial": {"core": {"replicaCount": 3}}})                  # `removed` is not in the new chart
        self.assertEqual(ctx.cache["kept_values"], ["dial.core.replicaCount"])

    def test_without_a_record_of_what_the_installer_set_nothing_is_kept(self):
        ctx = self.ctx({"dial": {"core": {"replicaCount": 3}}}, previous=None)
        self.assertEqual(deploy.hand_made(ctx, {}, self.DEFAULTS), {})

    def test_the_paths_are_names_only(self):
        self.assertEqual(deploy.leaf_paths({"a": {"b": 1, "c": [1, 2]}, "d": "x"}), {"a.b", "a.c", "d"})


class ApplyInTwoPlacesTests(Base):
    """A full `apply` of an installation whose cluster API is private: outside, then inside the VPC, then outside again."""

    def runner(self, s3, outside, cluster, deployed, customer=()):
        import test_workflow as w
        from test_network import deployed_endpoint_responses
        runner = FakeRunner({**w.aws_fakes(deployed=False), **w.cluster_fakes(), **w.registry_fakes(), **s3.responses(),
                             ("aws", "cloudformation", "list-stacks"): Result(0 if outside else 255, "{}", "timeout"),
                             ("kubectl", "--context", "dial-acme", "--request-timeout=15s"): Result(0 if cluster else 1, "", "i/o timeout"),
                             ("helm", "pull"): self.pull})
        if "acme-endpoints" in deployed:
            runner.responses.update(deployed_endpoint_responses(customer))
        if "acme-compute" in deployed:
            runner.responses[("aws", "eks", "describe-cluster")] = w.deployed_cluster()
        runner.responses[("aws", "cloudformation", "describe-stacks")] = (
            lambda argv: w.stack_outputs(argv) if argv[argv.index("--stack-name") + 1] in deployed else w.NO_STACK)
        original = runner.run

        def run(argv, **kw):
            if argv[:3] == ["aws", "cloudformation", "deploy"]:
                deployed.add(argv[argv.index("--stack-name") + 1])
                if "acme-endpoints" in argv:
                    runner.responses.update(deployed_endpoint_responses(customer))
                if "acme-compute" in argv:
                    runner.responses[("aws", "eks", "describe-cluster")] = w.deployed_cluster()
            probe = "--cli-connect-timeout" in argv
            if not outside and not probe and argv[0] == "aws" and argv[1] in ("cloudformation", "route53", "lambda", "acm", "license-manager"):
                raise AssertionError(f"called outside work from inside the VPC: {argv[:3]}")
            touches_cluster = (argv[0] == "helm" and "--kube-context" in argv) or (argv[0] == "kubectl" and "--request-timeout=15s" not in argv)
            if not cluster and touches_cluster:
                raise AssertionError(f"called the cluster from outside: {argv[:4]}")
            return original(argv, **kw)
        runner.run = run
        return runner

    @staticmethod
    def pull(argv):
        destination = Path(argv[argv.index("--destination") + 1])
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(str(ROOT.parent / "charts" / "dial-platform"), arcname="naya-helm-deployment")
        (destination / "naya-helm-deployment-2026.10.4.tgz").write_bytes(buffer.getvalue())
        return Result(0)

    def apply(self, runner, config):
        import test_workflow as w
        from dial_install import tools, workflow
        say = w.Capture()
        with w.patched_tools(), mock.patch.object(tools, "which", side_effect=lambda tool: f"/usr/bin/{tool}"), \
                mock.patch.object(tools, "download_text", return_value=w.KNATIVE_SAMPLE), mock.patch("time.sleep"), \
                mock.patch.object(handoff, "save_package", lambda ctx, path: handoff._put(ctx, "dial-install.tar.gz", b"package")), \
                mock.patch("sys.argv", ["dial-install", "apply"]):
            code = workflow.cmd_apply(workflow.Options(config_path=config, assume_yes=True), runner, say, ask=lambda _p: "y")
        return code, say.text

    def test_outside_inside_outside(self):
        self._apply_with_handoff(outside_access=False)

    def test_fresh_vpc_shell_with_nat_still_uses_the_saved_chart(self):
        self._apply_with_handoff(outside_access=True)

    def _apply_with_handoff(self, outside_access):
        import test_workflow as w
        from helpers import FAKE_OUTPUTS
        original = FAKE_OUTPUTS["storage"]["S3BucketName"]
        FAKE_OUTPUTS["storage"]["S3BucketName"] = BUCKET            # the real name: dial-storage-<account>-<region>
        self.addCleanup(FAKE_OUTPUTS["storage"].__setitem__, "S3BucketName", original)
        s3, deployed = S3(), set()
        w.MIRRORED.clear()
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "dial.yaml"
            config.write_text((ROOT / "examples" / "dial.minimal.yaml").read_text())

            code, text = self.apply(self.runner(s3, outside=True, cluster=False, deployed=deployed), config)
            self.assertEqual(code, 0, text)
            self.assertIn("[1/3] Infrastructure", text)
            self.assertIn("Create VPC environment", text)
            self.assertNotIn("[2/3] Platform", text)
            for kept in ("dial.yaml", "chart.tgz", "dial-install.tar.gz", "progress.json"):
                self.assertIsNotNone(s3.get(kept), kept)

            inside = self.runner(s3, outside=outside_access, cluster=True, deployed=deployed)
            code, text = self.apply(inside, config)
            self.assertEqual(code, 0, text)
            self.assertIn("[2/3] Platform", text)
            self.assertNotIn("[1/3] Infrastructure", text)
            self.assertFalse(any(arg.startswith("oci://") for call in inside.calls if call[0] == "helm" for arg in call))
            helm = next(c for c in inside.calls if c[:3] == ["helm", "upgrade", "--install"] and c[3] == "dial")
            self.assertFalse(helm[4].startswith("oci://"), "inside the VPC the kept chart is installed, not the Marketplace one")

            if not outside_access:
                self.assertIn("Go back to your ordinary CloudShell", text)
                code, text = self.apply(self.runner(s3, outside=True, cluster=False, deployed=deployed), config)
                self.assertEqual(code, 0, text)
            self.assertIn("[3/3] Finishing", text)
            self.assertIn("DIAL is installed: acme", text)
            self.assertIsNone(s3.get("progress.json"))


class ReleaseFromTheKeptChartTests(Base):
    """Inside a closed VPC the Marketplace cannot be asked for a release that is not in the package: the kept chart carries it."""

    def test_a_release_the_package_does_not_know_comes_from_the_chart_kept_in_s3(self):
        import yaml
        from dial_install import workflow
        from dial_install.errors import InstallerError
        s3 = S3()
        manifest = workflow.releases.load_bundled("2026.10.4")
        manifest["release"] = manifest["chart"]["version"] = "2099.1.1"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, doc in (("Chart.yaml", {"name": "naya-helm-deployment", "version": manifest["release"]}),
                              ("release.yaml", manifest)):
                body = yaml.safe_dump(doc).encode()
                info = tarfile.TarInfo("naya-helm-deployment/" + name)
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
        s3.objects[f"s3://dial-storage-123456789012-us-east-1/dial-install/acme/chart.tgz"] = buffer.getvalue()
        runner = FakeRunner({**s3.responses(), ("aws", "sts", "get-caller-identity"): ok_json({"Account": "123456789012"}),
                             ("aws", "eks", "describe-cluster"): Result(254, "", "ResourceNotFoundException"),
                             ("helm", "pull"): Result(1, "", "i/o timeout"), ("aws", "ecr", "get-login-password"): Result(1, "", "timeout")})
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "dial.yaml"
            import yaml
            raw = yaml.safe_load((ROOT / "examples" / "dial.minimal.yaml").read_text())
            raw["release"] = "2099.1.1"                        # not in the package
            config.write_text(yaml.safe_dump(raw))
            ctx, _ = workflow.build_context(workflow.Options(config_path=config), runner)
            with self.assertRaisesRegex(InstallerError, "does not match"):
                workflow.build_context(workflow.Options(config_path=config, release="2099.1.2"), runner)
        self.assertEqual(ctx.release["release"], "2099.1.1")
        self.assertTrue(Path(ctx.cache["local_chart"], "Chart.yaml").is_file())

    def test_without_a_kept_chart_the_error_is_the_marketplace_one(self):
        from dial_install import workflow
        from dial_install.errors import InstallerError
        runner = FakeRunner({**S3().responses(), ("aws", "sts", "get-caller-identity"): ok_json({"Account": "123456789012"}),
                             ("helm", "pull"): Result(1, "", "unknown chart"), ("aws", "ecr", "get-login-password"): Result(0, "t")})
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "dial.yaml"
            import yaml
            raw = yaml.safe_load((ROOT / "examples" / "dial.minimal.yaml").read_text())
            raw["release"] = "2099.1.1"
            config.write_text(yaml.safe_dump(raw))
            with self.assertRaises(InstallerError) as raised:
                workflow.build_context(workflow.Options(config_path=config), runner)
        self.assertIn("2099.1.1", raised.exception.message)


class RegistryReachTests(Base):
    """A VPC shell with a NAT can reach CloudFormation and still not the registry of the DIAL chart: it must not run the outside steps."""

    def reach(self, curl):
        from helpers import make_ctx
        ctx = make_ctx(responses={("aws", "cloudformation", "list-stacks"): Result(0, "{}"), ("curl",): curl})
        return handoff.reaches(ctx, handoff.OUTSIDE), ctx

    def test_outside_needs_the_registry_too(self):
        reached, ctx = self.reach(Result(0))
        self.assertTrue(reached)
        self.assertIn("/v2/", " ".join(ctx.cloud.runner.called("curl")[0]))
        for code in (28, 6, 7):
            self.assertFalse(self.reach(Result(code, "", "timed out"))[0], code)
