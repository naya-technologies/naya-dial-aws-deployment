import unittest

from helpers import Base, make_ctx
from dial_install import db_bootstrap, evaluation, releases


class EvaluationTests(Base):
    VALUES = {"ef-backend": {"enabled": True}, "eval-metrics": {"enabled": True}}

    def test_only_when_the_chart_has_it(self):
        self.assertTrue(evaluation.enabled(self.VALUES))
        self.assertFalse(evaluation.enabled({}))
        self.assertFalse(evaluation.enabled({"ef-backend": {"enabled": False}}))

    def test_credentials_are_derived_stable_and_different(self):
        ctx = make_ctx()
        self.assertEqual(evaluation.database_password(ctx), evaluation.database_password(ctx))
        other = make_ctx()
        other.secret["db_master_password"] = "another"
        self.assertNotEqual(evaluation.database_password(ctx), evaluation.database_password(other))
        self.assertNotEqual(evaluation.database_password(ctx), evaluation.service_key(ctx))
        self.assertTrue(evaluation.database_password(ctx).isalnum())
        self.assertEqual(len(evaluation.service_key(ctx)), 48)

    def test_secrets_have_the_names_and_keys_the_chart_reads(self):
        ctx = make_ctx()
        first, second = evaluation.secret_documents(ctx)
        release = ctx.release["helm_release"]["name"]
        self.assertEqual(first["metadata"]["name"], f"{release}-ef-backend-env")
        self.assertEqual(set(first["stringData"]), {"POSTGRES_META_DATASOURCE_PASSWORD", "POSTGRES_ANALYTICS_DATASOURCE_PASSWORD", "DIAL_EF_API_KEY"})
        self.assertEqual(second["metadata"]["name"], f"{release}-eval-metrics-env")
        self.assertEqual(second["stringData"]["DIAL_API_KEY"], first["stringData"]["DIAL_EF_API_KEY"])

    def test_the_database_job_makes_the_role_and_both_databases(self):
        ctx = make_ctx()
        self.assertTrue(db_bootstrap.requires_psql(ctx, self.VALUES))
        docs = db_bootstrap.manifests(ctx, "psql-image", core=False, admin=False, evaluation_db=True)
        container = docs["job"]["spec"]["template"]["spec"]["containers"][0]
        for text in ("CREATE ROLE dial_ef", "dial_ef_meta OWNER dial_ef", "dial_ef_analytics OWNER dial_ef"):
            self.assertIn(text, container["args"][0])
        self.assertIn("ef_password", docs["secret"]["stringData"])
        self.assertNotIn(docs["secret"]["stringData"]["ef_password"], container["args"][0])      # never in the script

    def test_a_release_without_the_database_image_pin_still_has_one(self):
        defaults = releases.load_defaults()
        merged = releases.merge(defaults, {"addons": {"something_else": {"tag": "1"}}})
        self.assertEqual(merged["addons"]["rds_iam_bootstrap_image"]["repository"], "naya-dial-postgres")


if __name__ == "__main__":
    unittest.main()
