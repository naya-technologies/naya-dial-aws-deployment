"""A release id that was cut off or mistyped is refused at once, with no registry access."""

from helpers import Base
from dial_install import releases
from dial_install.errors import InstallerError


class ReleaseTypoTests(Base):
    def test_text_that_is_not_a_version_is_refused(self):
        for text in ("2026.12.", "2026.12", "v2026", "latest-ish", "", "2026.12.5.1x"):
            with self.subTest(text=text), self.assertRaises(InstallerError) as raised:
                releases.require_version(releases.normalize(text))
            self.assertIn("not a DIAL version", raised.exception.message)

    def test_versions_and_latest_pass(self):
        for text in ("2026.12.5", "v202612.5", "v2026.12.5", "latest"):
            releases.require_version(releases.normalize(text))


class HandoffTextTests(Base):
    def test_the_vpc_command_replaces_old_files_and_names_the_problem_when_known(self):
        from helpers import make_ctx
        from dial_install import handoff
        ctx = make_ctx()
        text = handoff.instructions(ctx, handoff.CLUSTER, "./dial-install apply --release 2026.12.5", step="cilium")
        self.assertIn("cd ~ && rm -rf dial-install dial-install.tar.gz && aws s3 cp", text)
        self.assertIn("cd dial-install && ./dial-install apply --release 2026.12.5", text)
        self.assertNotIn("cannot reach the EKS API", text)
        ctx.cache["cluster_problem"] = "dial tcp 10.0.1.5:443: i/o timeout"
        self.assertIn("i/o timeout", handoff.instructions(ctx, handoff.CLUSTER, "./dial-install apply", step="cilium"))
