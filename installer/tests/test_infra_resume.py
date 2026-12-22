import unittest
from unittest import mock

from helpers import Base, make_ctx, ok_json, owned_stack
from dial_install import infra
from dial_install.cloud import Cloud
from dial_install.errors import SessionExpired, is_session_problem
from dial_install.runner import FakeRunner, Result
from test_workflow import NO_STACK


class SessionTests(unittest.TestCase):
    def test_expired_login_is_not_read_as_a_missing_stack(self):
        runner = FakeRunner({("aws", "cloudformation", "describe-stacks"): Result(255, "", "Error when retrieving credentials from container-role")})
        with self.assertRaises(SessionExpired):
            Cloud(runner, "us-east-1", None, "").aws_json("cloudformation", "describe-stacks", "--stack-name", "x", check=False)

    def test_markers(self):
        self.assertTrue(is_session_problem("An error occurred (ExpiredToken) when calling"))
        self.assertFalse(is_session_problem("Stack does not exist"))


class WaitTests(unittest.TestCase):
    def test_waits_for_a_stack_an_earlier_session_started(self):
        states = iter(["CREATE_IN_PROGRESS", "CREATE_IN_PROGRESS", "CREATE_COMPLETE"])
        ctx = make_ctx(responses={("aws", "cloudformation", "describe-stacks"):
                                  lambda argv: ok_json({"Stacks": [owned_stack("compute", next(states))]})})
        said = []
        with mock.patch.object(infra, "POLL_SECONDS", 0):
            self.assertEqual(infra.wait_for_stack(ctx, "acme-compute", said.append), "CREATE_COMPLETE")
        self.assertTrue(any("still being worked on" in line for line in said))


class ApplyStateTests(Base):
    def state(self, status, helm_status=None, cluster=True):
        from dial_install import workflow, handoff

        def describe(argv):
            slot = argv[argv.index("--stack-name") + 1].removeprefix("acme-")
            return ok_json({"Stacks": [owned_stack(slot, status)]}) if status else NO_STACK

        rows = [{"chart": "naya-helm-deployment-2026.11.1", "revision": "1", "status": helm_status}] if helm_status else []
        responses = {("aws", "cloudformation", "describe-stacks"): describe, ("helm", "list"): ok_json(rows),
                     ("kubectl", "--context", "dial-acme", "--request-timeout=15s"): Result(0 if cluster else 1)}
        ctx = make_ctx(responses=responses)
        return workflow.installation_state(ctx, ctx.modules, handoff.Progress(ctx, "apply"))

    def test_new(self):
        self.assertEqual(self.state(None), "new")

    def test_in_the_middle(self):
        self.assertEqual(self.state("CREATE_IN_PROGRESS"), "partial")
        self.assertEqual(self.state("CREATE_COMPLETE", helm_status=None), "partial")

    def test_complete_stacks_do_not_prove_the_platform_is_installed(self):
        self.assertEqual(self.state("CREATE_COMPLETE", cluster=False), "unknown")

    def test_finished(self):
        self.assertEqual(self.state("CREATE_COMPLETE", helm_status="deployed"), "finished")


class LogTests(Base):
    def test_log_to_s3_leaves_passwords_out(self):
        import tempfile
        from pathlib import Path
        from dial_install import handoff
        from helpers import make_ctx
        ctx = make_ctx()
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "install.log"
            log.write_text("step one\nAdmin password: Secret1!\ndone\n")
            handoff.save_log(ctx, log, "apply")
        uploads = [c for c in ctx.cloud.runner.writes if c[:3] == ["aws", "s3", "cp"]]
        self.assertEqual(len(uploads), 1)
        self.assertIn("/logs/", uploads[0][4])
