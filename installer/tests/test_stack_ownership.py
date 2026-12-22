"""A repeated install cannot transfer ownership of a matching stack name."""

from unittest import mock

from helpers import Base, make_ctx, ok_json, owned_stack
from dial_install import infra, workflow
from dial_install.errors import InstallerError, SessionExpired
from dial_install.runner import FakeRunner, Result
from test_workflow import Capture, NO_STACK, aws_fakes, cluster_fakes, options, patched_tools, registry_fakes


DESCRIBE = ("aws", "cloudformation", "describe-stacks", "--stack-name")


class OwnershipTests(Base):
    def test_unknown_or_foreign_storage_stops_check_plan_and_apply_even_with_yes(self):
        for reply in (
            ok_json({"Stacks": [owned_stack("storage", Tags=[])]}),
            ok_json({"Stacks": [owned_stack("storage", Tags=[{"Key": "dial-install:installation", "Value": "acme"}])]}),
            ok_json({"Stacks": [owned_stack("storage", name="other", StackName="acme-storage")]}),
            Result(254, "", "AccessDenied"),
            Result(254, "", "Profile does not exist"),
            Result(0, "not JSON"),
            ok_json({"Stacks": []}),
        ):
            for command in (workflow.cmd_check, workflow.cmd_plan, workflow.cmd_apply):
                with self.subTest(reply=reply, command=command.__name__), patched_tools():
                    runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes(),
                                         (*DESCRIBE, "acme-storage"): reply})
                    say = Capture()
                    if command == workflow.cmd_apply:
                        with self.assertRaises(InstallerError):
                            command(options(continue_run=True, assume_yes=True), runner, say)
                    else:
                        self.assertEqual(command(options(), runner, say), 1, say.text)
                        self.assertIn("storage", say.text)
                    self.assertFalse(runner.writes)

    def test_a_cluster_with_an_unrelated_compute_stack_is_not_ours(self):
        runner = FakeRunner({**aws_fakes(deployed=False), **cluster_fakes(), **registry_fakes(),
                             ("aws", "eks", "describe-cluster"): ok_json({"cluster": {"name": "acme-cluster",
                                 "resourcesVpcConfig": {"endpointPublicAccess": False}}}),
                             (*DESCRIBE, "acme-compute"): ok_json({"Stacks": [owned_stack("compute", Tags=[])]})})
        say = Capture()
        with patched_tools():
            self.assertEqual(workflow.cmd_plan(options(), runner, say), 1)
        self.assertIn("acme-compute belongs", say.text)
        self.assertNotIn("is available or owned", say.text)
        self.assertFalse(runner.writes)

    def test_owner_is_checked_again_after_planning_and_before_each_write(self):
        foreign = ok_json({"Stacks": [owned_stack("storage", Tags=[])]})
        for first, later, error in (
            (NO_STACK, foreign, "belongs"),
            (ok_json({"Stacks": [owned_stack("storage")]}), NO_STACK, "disappeared"),
            (ok_json({"Stacks": [owned_stack("storage")]}),
             ok_json({"Stacks": [owned_stack("storage", StackId="replacement")]}), "replaced"),
        ):
            with self.subTest(error=error):
                ctx = make_ctx(responses={DESCRIBE: first})
                storage = next(m for m in ctx.modules if m.slot == "storage")
                self.assertIn(infra.planned_action(ctx, storage), ("create", "update"))
                ctx.cloud.runner.responses[DESCRIBE] = later
                with self.assertRaisesRegex(InstallerError, error):
                    infra._deploy_stack(ctx, storage, "acme-storage", {}, lambda _: None)
                self.assertFalse(ctx.cloud.runner.writes)

    def test_owner_is_checked_when_an_in_progress_stack_finishes(self):
        replies = iter([ok_json({"Stacks": [owned_stack("compute", "CREATE_IN_PROGRESS")]}),
                        ok_json({"Stacks": [owned_stack("compute", Tags=[])]})])
        ctx = make_ctx(responses={DESCRIBE: lambda _: next(replies)})
        with mock.patch.object(infra, "POLL_SECONDS", 0), self.assertRaisesRegex(InstallerError, "belongs"):
            infra.wait_for_stack(ctx, "acme-compute", lambda _: None)
        self.assertFalse(ctx.cloud.runner.writes)

    def test_ambiguous_or_failed_stack_is_not_redeployed(self):
        for state in ("DELETE_IN_PROGRESS", "REVIEW_IN_PROGRESS", "ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_FAILED"):
            with self.subTest(state=state):
                ctx = make_ctx(responses={DESCRIBE: ok_json({"Stacks": [owned_stack("storage", state)]})})
                storage = next(m for m in ctx.modules if m.slot == "storage")
                with self.assertRaisesRegex(InstallerError, state):
                    infra._deploy_stack(ctx, storage, "acme-storage", {}, lambda _: None)
                self.assertFalse(ctx.cloud.runner.writes)

    def test_expired_session_during_each_probe_is_not_a_creation_request(self):
        ctx = make_ctx(responses={DESCRIBE: Result(254, "", "ExpiredToken")})
        with self.assertRaises(SessionExpired):
            infra.state_findings(ctx, ctx.modules)
        with self.assertRaises(SessionExpired):
            next(m for m in ctx.modules if m.slot == "compute").check(ctx)
        self.assertFalse(ctx.cloud.runner.writes)
