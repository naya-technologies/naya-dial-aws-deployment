"""Check every CloudFormation template, including both network modes used by the installer."""

import shutil
import subprocess
import unittest

from helpers import Base, ROOT, make_ctx, resolved

# Pre-existing, reviewed warnings inherited from the original templates. Anything new fails the build.
ACCEPTED_WARNINGS = {"W2001", "W3005"}


@unittest.skipUnless(shutil.which("cfn-lint"), "cfn-lint is not installed")
class LintTests(Base):
    @staticmethod
    def parameters(template):
        if template != ROOT / "modules/network/create/stack.yaml":
            return [[]]
        # The installer always supplies subnet CIDRs. Empty public CIDRs are only valid with PublicSubnets=false.
        cases = []
        for public in (True, False):
            ctx = make_ctx(cfg=resolved(network={"public_subnets": public}))
            module = next(m for m in ctx.modules if m.label == "network/create")
            cases.append(["--parameters", *[f"{k}={v}" for k, v in module.parameters(ctx).items()]])
        return cases

    def test_templates_have_no_lint_errors_or_new_warnings(self):
        problems = []
        for template in [*sorted((ROOT / "modules").glob("*/*/stack.yaml")), *sorted((ROOT / "addons" / "stacks").glob("*.yaml")),
                         ROOT / "assets" / "power" / "control.yaml", ROOT / "assets" / "power" / "artifacts.yaml"]:
            for parameters in self.parameters(template):
                result = subprocess.run(["cfn-lint", "-t", str(template), "--regions", "us-east-1", *parameters],
                                        capture_output=True, text=True)
                self.assertIn(result.returncode, (0, 4), result.stderr or result.stdout)
                for line in result.stdout.splitlines():
                    code = line.split(" ", 1)[0]
                    if code[:1] in "EW" and code[1:].isdigit() and code not in ACCEPTED_WARNINGS:
                        problems.append(f"{template.relative_to(ROOT)}: {line}")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
