"""`check` reads the SAML metadata and refuses what Cognito would refuse ("Input XML is invalid"), not only what does not answer."""

import urllib.error
from unittest import mock

from helpers import Base, make_ctx
from dial_install.findings import FAIL, OK, WARN

GOOD = ('<?xml version="1.0"?><EntityDescriptor xmlns="urn:oasis:names:tc:SAML:2.0:metadata" entityID="https://idp.example.org">'
        '<IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol"><KeyDescriptor use="signing">'
        '<KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#"><X509Data><X509Certificate>MIIC6j</X509Certificate></X509Data></KeyInfo>'
        '</KeyDescriptor></IDPSSODescriptor></EntityDescriptor>')
EXPIRED = ('<?xml version="1.0"?><Error><Code>AccessDenied</Code><Message>Request has expired</Message></Error>')


def module(ctx):
    return next(m for m in ctx.modules if m.slot == "identity")


class MetadataContentTests(Base):
    def check(self, body=None, error=None):
        ctx = make_ctx()
        hooks = module(ctx)._hooks
        reader = mock.Mock(return_value=(200, body.encode() if isinstance(body, str) else body), side_effect=error)
        with mock.patch.object(hooks, "_read_metadata", reader):
            return hooks._check_metadata("https://idp.example.org/metadata.xml")

    def test_valid_metadata_passes(self):
        self.assertEqual([f.level for f in self.check(GOOD)], [OK])

    def test_what_is_not_saml_metadata_fails_with_the_reason(self):
        cases = {
            "pMGJGN3Mhbr+vGMngsDe2Jz==MIIC6jCCAdKg": "not XML",
            EXPIRED: "expired",
            "<html><body>Sign in</body></html>": "not an EntityDescriptor",
            GOOD.replace("IDPSSODescriptor", "SPSSODescriptor"): "no IDPSSODescriptor",
            GOOD.replace("X509Certificate", "Other"): "no signing certificate",
            '<!DOCTYPE x [<!ENTITY a "b">]>' + GOOD: "document type",
            "<broken": "cannot be read",
        }
        for body, expected in cases.items():
            with self.subTest(expected=expected):
                findings = self.check(body)
                self.assertEqual([f.level for f in findings], [FAIL])
                self.assertIn(expected, findings[0].message)

    def test_a_download_that_cannot_be_made_here_is_only_a_warning(self):
        self.assertEqual([f.level for f in self.check(error=urllib.error.URLError("timed out"))], [WARN])

    def test_an_http_error_fails(self):
        error = urllib.error.HTTPError("https://x", 403, "Forbidden", {}, None)
        self.assertEqual([f.level for f in self.check(error=error)], [FAIL])
