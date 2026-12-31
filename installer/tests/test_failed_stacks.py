"""A stack whose creation failed (ROLLBACK_COMPLETE) is removed by `apply`, with the repository it leaves behind."""

from helpers import Base, make_ctx, ok_json, owned_stack
from dial_install import infra
from dial_install.findings import FAIL, WARN
from dial_install.runner import Result

STACKS = ("aws", "cloudformation", "describe-stacks")
REPOS = ("aws", "ecr", "describe-repositories")
TAGS = ("aws", "ecr", "list-tags-for-resource")
IMAGES = ("aws", "ecr", "list-images")
GONE = Result(254, "", "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id acme-storage does not exist")
REPO = {"repositories": [{"repositoryArn": "arn:aws:ecr:us-east-1:123456789012:repository/aidial/deployment-manager"}]}


def storage(ctx):
    return next(m for m in ctx.modules if m.slot == "storage")


class FailedStackTests(Base):
    def ctx(self, statuses, tag="acme-storage-deployment-manager-repository", images=(), extra=None):
        remaining = list(statuses)

        def stacks(_argv):
            status = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            return GONE if status is None else ok_json({"Stacks": [owned_stack("storage", status)]})

        return make_ctx(responses={STACKS: stacks, REPOS: lambda argv: ok_json(REPO) if "aidial/deployment-manager" in argv else Result(254, "", "RepositoryNotFoundException"), TAGS: ok_json({"tags": [{"Key": "Name", "Value": tag}]}),
                                   IMAGES: ok_json({"imageIds": [{"imageTag": t} for t in images]}), **(extra or {})})

    def clear(self, ctx):
        said = []
        infra.clear_failed(ctx, storage(ctx), said.append)
        return said

    def test_a_stack_that_failed_at_creation_is_deleted_and_its_empty_repository_with_it(self):
        ctx = self.ctx(["ROLLBACK_COMPLETE", None])
        said = self.clear(ctx)
        runner = ctx.cloud.runner
        self.assertTrue(runner.called("aws", "cloudformation", "delete-stack", "--stack-name", "acme-storage"))
        self.assertTrue(runner.called("aws", "cloudformation", "wait", "stack-delete-complete"))
        self.assertTrue(runner.called("aws", "ecr", "delete-repository", "--repository-name", "aidial/deployment-manager"))
        self.assertEqual(len(said), 2)

    def test_a_repository_of_someone_else_or_with_images_is_kept(self):
        for kwargs in ({"tag": "other-storage-deployment-manager-repository"}, {"images": ["v1"]}):
            ctx = self.ctx(["ROLLBACK_COMPLETE", None], **kwargs)
            self.clear(ctx)
            self.assertFalse(ctx.cloud.runner.called("aws", "ecr", "delete-repository"), kwargs)

    def test_only_a_rolled_back_creation_is_deleted(self):
        for status in ("CREATE_FAILED", "ROLLBACK_FAILED", "DELETE_FAILED", "UPDATE_ROLLBACK_COMPLETE", "CREATE_COMPLETE"):
            ctx = self.ctx([status])
            self.clear(ctx)
            self.assertFalse(ctx.cloud.runner.called("aws", "cloudformation", "delete-stack"), status)
            self.assertFalse(ctx.cloud.runner.called("aws", "ecr", "delete-repository"), status)

    def test_a_repository_left_without_its_stack_is_removed(self):
        ctx = self.ctx([None])
        self.clear(ctx)
        self.assertFalse(ctx.cloud.runner.called("aws", "cloudformation", "delete-stack"))
        self.assertTrue(ctx.cloud.runner.called("aws", "ecr", "delete-repository"))

    def test_an_installed_stack_keeps_its_repository(self):
        ctx = self.ctx(["CREATE_COMPLETE"])
        self.clear(ctx)
        self.assertFalse(ctx.cloud.runner.called("aws", "ecr", "delete-repository"))

    def test_nothing_is_deleted_in_a_dry_run(self):
        ctx = make_ctx(dry_run=True, responses={STACKS: ok_json({"Stacks": [owned_stack("storage", "ROLLBACK_COMPLETE")]})})
        self.clear(ctx)
        self.assertFalse(ctx.cloud.runner.writes)

    def test_check_warns_and_does_not_fail(self):
        ctx = self.ctx(["ROLLBACK_COMPLETE"])
        levels = {f.level for f in infra.state_findings(ctx, [storage(ctx)])}
        self.assertEqual(levels, {WARN})
        ctx = self.ctx([None], extra={("aws", "s3api", "head-bucket"): Result(254, "", "404 Not Found")})
        findings = storage(ctx).check(ctx)
        self.assertNotIn(FAIL, {f.level for f in findings})
        self.assertTrue(any("left behind" in f.message for f in findings))


class FailedStackIsAbsentTests(Base):
    """The checks of a module must not read a rolled-back stack as if it were installed (it has no outputs)."""

    def ctx(self, status):
        return make_ctx(responses={STACKS: ok_json({"Stacks": [owned_stack("identity", status)]})})

    def test_a_rolled_back_stack_is_absent_for_the_modules(self):
        self.assertIsNone(infra.deployed_stack(self.ctx("ROLLBACK_COMPLETE"), "identity"))
        self.assertIsNotNone(infra.deployed_stack(self.ctx("CREATE_COMPLETE"), "identity"))

    def test_the_identity_check_does_not_fail_on_a_rolled_back_stack(self):
        ctx = self.ctx("ROLLBACK_COMPLETE")
        hooks = next(m for m in ctx.modules if m.slot == "identity")._hooks
        self.assertEqual(hooks._pool_findings(ctx), [])


class CognitoPrivateLinkMessageTests(Base):
    def test_the_message_names_the_privatelink_limit_and_the_fix(self):
        from dial_install import deploy
        from dial_install.errors import InstallerError
        error = ("An error occurred (InvalidParameterException) when calling the DescribeUserPoolClient operation: "
                 "PrivateLink access is disabled for the user pool that has ManagedLogin configured.")
        ctx = make_ctx(responses={("aws", "cognito-idp", "describe-user-pool-client"): Result(254, "", error)})
        with self.assertRaises(InstallerError) as raised:
            deploy.prepare(ctx, first_install=True)
        self.assertIn("PrivateLink access is disabled", raised.exception.message)
        self.assertIn("--no-private-dns-enabled", raised.exception.hint)
