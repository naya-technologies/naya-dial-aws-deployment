"""The bucket's own Block Public Access settings are skipped only for a new stack in an account that blocks public access as a whole.

An organisation policy (SCP) can deny s3:PutBucketPublicAccessBlock even to administrators; the stack then cannot be created."""

from helpers import Base, make_ctx, ok_json, owned_stack
from dial_install.runner import Result
from test_modules import template

ACCOUNT = ("aws", "s3control", "get-public-access-block")
STACKS = ("aws", "cloudformation", "describe-stacks")
ALL_ON = {"PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "IgnorePublicAcls": True,
                                             "BlockPublicPolicy": True, "RestrictPublicBuckets": True}}
NOT_DEPLOYED = Result(254, "", "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id acme-storage does not exist")


def storage(ctx):
    return next(m for m in ctx.modules if m.slot == "storage")


class StoragePublicAccessTests(Base):
    def ctx(self, account, deployed=False):
        stacks = ok_json({"Stacks": [owned_stack("storage")]}) if deployed else NOT_DEPLOYED
        return make_ctx(responses={ACCOUNT: account, STACKS: stacks})

    def test_a_new_stack_relies_on_the_account_when_all_four_settings_are_on(self):
        ctx = self.ctx(ok_json(ALL_ON))
        self.assertEqual(storage(ctx).parameters(ctx), {"BucketPublicAccessBlock": "false"})

    def test_the_bucket_keeps_its_own_settings_when_the_account_does_not_block_everything(self):
        partial = {"PublicAccessBlockConfiguration": {**ALL_ON["PublicAccessBlockConfiguration"], "RestrictPublicBuckets": False}}
        for answer in (ok_json(partial), Result(254, "", "NoSuchPublicAccessBlockConfiguration"), Result(254, "", "AccessDenied")):
            ctx = self.ctx(answer)
            self.assertEqual(storage(ctx).parameters(ctx), {})

    def test_an_installed_stack_is_left_as_it_is(self):
        ctx = self.ctx(ok_json(ALL_ON), deployed=True)
        self.assertEqual(storage(ctx).parameters(ctx), {})

    def test_the_template_sets_the_bucket_block_only_when_asked(self):
        spec = template(storage(self.ctx(ok_json(ALL_ON))))
        self.assertEqual(spec["Parameters"]["BucketPublicAccessBlock"]["Default"], "true")
        self.assertIn("BlockAtBucket", spec["Conditions"])
        block = spec["Resources"]["DIALBucket"]["Properties"]["PublicAccessBlockConfiguration"]
        self.assertEqual(block["If"][0], "BlockAtBucket")

    def test_check_says_when_the_bucket_relies_on_the_account(self):
        ctx = self.ctx(ok_json(ALL_ON))
        ctx.cloud.runner.responses[("aws", "s3api", "head-bucket")] = Result(254, "", "404 Not Found")
        ctx.cloud.runner.responses[("aws", "ecr", "describe-repositories")] = Result(254, "", "RepositoryNotFoundException")
        text = " ".join(f.message for f in storage(ctx).check(ctx))
        self.assertIn("blocks public S3 access as a whole", text)
