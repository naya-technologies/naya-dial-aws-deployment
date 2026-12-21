"""DIAL X buyer preflight for an actual install, including infrastructure updates."""

from unittest import mock

from helpers import Base, make_ctx, ok_json
from test_workflow import ACTIVE_LICENSE, Capture, aws_fakes, cluster_fakes, options, patched_tools, registry_fakes
from dial_install import checks, licenses, workflow
from dial_install.errors import SessionExpired
from dial_install.findings import fail, warn
from dial_install.runner import FakeRunner, Result

LIST = ("aws", "license-manager", "list-received-licenses")
USAGE = ("aws", "license-manager", "get-license-usage")


class LicensePreflightTests(Base):
    def test_only_first_active_dial_sku_is_read_in_installation_region(self):
        received = [
            {**ACTIVE_LICENSE, "ReceivedMetadata": {"ReceivedStatus": "DELETED"}},
            {**ACTIVE_LICENSE, "ProductSKU": "another-product"},
            {**ACTIVE_LICENSE, "LicenseArn": "arn:lic:chosen"},
            {**ACTIVE_LICENSE, "LicenseArn": "arn:lic:later"},
        ]
        ctx = make_ctx(responses={
            LIST: ok_json({"Licenses": received}),
            USAGE: ok_json({"LicenseUsage": {"EntitlementUsages": [
                {"Name": "small", "ConsumedValue": "0", "MaxCount": "20", "Unit": "Count"}]}}),
        })
        ctx.cloud.region = ctx.cfg["aws"]["region"] = "il-central-1"
        ctx.cloud.profile = "buyer"
        finding, = checks.license_findings(ctx)
        self.assertEqual(finding.level, "ok")
        self.assertIn("il-central-1", finding.message)
        self.assertIn("consumed in this account: none", finding.message)
        call, = ctx.cloud.runner.called(*LIST)
        self.assertEqual(call[call.index("--filters") + 1], f"Name=ProductSKU,Values={licenses.PRODUCT_SKU}")
        call, = ctx.cloud.runner.called(*USAGE)
        self.assertEqual(call[call.index("--license-arn") + 1], "arn:lic:chosen")
        for call in ctx.cloud.runner.calls:
            self.assertEqual(call[call.index("--region") + 1], "il-central-1")
            self.assertEqual(call[call.index("--profile") + 1], "buyer")
        self.assertEqual(ctx.cloud.runner.writes, [])

    def test_other_products_or_a_deleted_grant_do_not_prove_access(self):
        for other in ({"ProductSKU": "another-product"}, {"ReceivedMetadata": {"ReceivedStatus": "DELETED"}},
                      {"ReceivedMetadata": {}}):
            with self.subTest(other=other):
                ctx = make_ctx(responses={LIST: ok_json({"Licenses": [{**ACTIVE_LICENSE, **other}]})})
                finding, = checks.license_findings(ctx)
                self.assertEqual(finding.level, "fail")
                self.assertIn("No ACTIVE DIAL X", finding.message)
                self.assertFalse(ctx.cloud.runner.called(*USAGE))

    def test_api_failure_is_not_reported_as_no_consumption(self):
        for operation in (LIST, USAGE):
            with self.subTest(operation=operation):
                ctx = make_ctx(responses={**aws_fakes(), operation: Result(254, "", "AccessDenied")})
                finding, = checks.license_findings(ctx)
                self.assertEqual(finding.level, "fail")
                self.assertIn(operation[2], finding.message)
                self.assertIn("AccessDenied", finding.fix)
        ctx = make_ctx(responses={**aws_fakes(), USAGE: ok_json({})})
        self.assertEqual(checks.license_findings(ctx)[0].level, "fail")
        ctx = make_ctx(responses={LIST: Result(254, "", "ExpiredToken")})
        with self.assertRaises(SessionExpired):
            checks.license_findings(ctx)

    def test_missing_license_blocks_before_provisioning_even_when_chart_is_accessible(self):
        for cmd in (workflow.cmd_check, workflow.cmd_plan, workflow.cmd_apply, workflow.cmd_upgrade):
            with self.subTest(command=cmd.__name__), patched_tools(), mock.patch.object(workflow, "installation_state",
                                                                                       return_value=workflow.NEW):
                runner = FakeRunner({**aws_fakes(), **cluster_fakes(), **registry_fakes(), LIST: ok_json({"Licenses": []})})
                log = Capture()
                self.assertEqual(cmd(options(assume_yes=True, with_infra=True), runner, log), 1)
                self.assertIn("No ACTIVE DIAL X", log.text)
                self.assertFalse(runner.called("aws", "cloudformation", "deploy"))
                self.assertFalse(runner.called("helm", "upgrade"))
                self.assertFalse(runner.called("aws", "license-manager", "checkout-license"))

    def test_infrastructure_upgrade_checks_network_and_identity_before_writes(self):
        for slot in ("network", "endpoints", "identity"):
            with self.subTest(slot=slot), patched_tools():
                runner = FakeRunner({**aws_fakes(), **cluster_fakes(), **registry_fakes()})
                ctx, modules = workflow.build_context(options(), runner)
                module = next(m for m in modules if m.slot == slot)
                log = Capture()
                with mock.patch.object(workflow, "build_context", return_value=(ctx, modules)), \
                        mock.patch.object(module, "check", return_value=[warn(slot, "review this"), fail(slot, "cannot proceed")]):
                    self.assertEqual(workflow.cmd_upgrade(options(with_infra=True, assume_yes=True), runner, log), 1)
                self.assertIn("review this", log.text)
                self.assertIn("cannot proceed", log.text)
                self.assertFalse(runner.called("aws", "cloudformation", "deploy"))
