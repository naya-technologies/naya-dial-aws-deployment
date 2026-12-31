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
