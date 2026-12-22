import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from helpers import Base, RELEASE
from dial_install import config, secrets, wizard
from dial_install.errors import InstallerError


def scripted(answers, prompts=None):
    queue = list(answers)

    def ask(prompt):
        if prompts is not None:
            prompts.append(prompt)
        return queue.pop(0)

    return ask


CERT = "arn:aws:acm:us-east-1:123456789012:certificate/00000000-0000-0000-0000-000000000000"
SECRET = "arn:aws:secretsmanager:us-east-1:123456789012:secret:dial/x-AbCdEf"
# New VPC, public subnets, automatic split, managed endpoints, internal load balancer, default HTTPS CIDR.
NEW_VPC = ["1", "10.20.0.0/22", "", "", "", "1", ""]


class SecretTests(Base):
    def test_generated_document_is_complete_and_valid(self):
        data = secrets.generate()
        self.assertEqual(set(data), {k.name for k in secrets.REQUIRED_KEYS})
        self.assertTrue(all(v == "present" for v in secrets.audit(data).values()))
        self.assertGreaterEqual(len(data["dashboards_signing_secret"]), 32)
        self.assertGreaterEqual(len(data["grafana_admin_password"]), 12)
        self.assertEqual(len({v for v in data.values()}), len(data), "values must not repeat")

    def test_db_password_is_url_and_rds_safe(self):
        for _ in range(20):
            self.assertRegex(secrets.generate()["db_master_password"], r"^[A-Za-z0-9]{24}$")

    def test_audit_reports_missing_placeholder_short(self):
        data = secrets.generate()
        del data["dial_api_key"]
        data["influxdb_token"] = "CHANGEME"
        data["dashboards_signing_secret"] = "short"
        status = secrets.audit(data)
        self.assertEqual(status["dial_api_key"], "missing")
        self.assertEqual(status["influxdb_token"], "placeholder")
        self.assertIn("too short", status["dashboards_signing_secret"])

    def test_create_command(self):
        self.assertEqual(
            secrets.create_command("acme", "us-east-1"),
            "aws secretsmanager create-secret --name dial/acme --secret-string file://dial-secrets.json --region us-east-1")


class WizardTests(Base):
    def run_wizard(self, answers):
        self.prompts, self.messages = [], []
        return wizard.Wizard(ask=scripted(answers, self.prompts), say=self.messages.append).run()

    def test_simple_flow(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", *NEW_VPC, "1", "1", "y", "n", "n", "y", "", SECRET])
        raw = config.load(self.write(wizard.render_config(answers)))
        self.assertFalse(raw["kubernetes"]["public_endpoint"])
        self.assertTrue(raw["network"]["create_vpc_endpoints"])
        self.assertIn("Create VPC endpoints", " ".join(self.prompts))
        self.assertIn("kubernetes.public_endpoint", " ".join(self.messages))
        cfg = config.resolve(raw, RELEASE)
        self.assertEqual(cfg["domain"]["hosts"]["chat"], "chat.dial.acme.example")
        self.assertEqual(cfg["network"]["provider"], "create")
        self.assertEqual(config.semantic_errors(cfg), [])

    def test_existing_vpc_saml_custom_hosts(self):
        hosts = ["h-chat.example.org", "h-admin.example.org", "h-core.example.org", "h-themes.example.org",
                 "h-grafana.example.org", "h-superset.example.org", "h-flows.example.org"]
        answers = self.run_wizard([
            "corp", "us-east-1", "2026.10.4", "example.org", "n", *hosts, CERT,
            "1", "2", "vpc-0123456789abcdef0", "subnet-0a1,subnet-0b2", "subnet-0c3,subnet-0d4",
            "y", "2", "10.0.0.0/8, 172.16.0.0/12",
            "2", "CorpIdP", "https://idp.example.org/metadata.xml", "y",
            "DIAL #1", "dial #1", "R&D", "",
            "2", "n", "n", "n", "n", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["domain"]["hosts"]["chat"], "h-chat.example.org")
        self.assertEqual(cfg["network"]["subnets"]["private"], ["subnet-0a1", "subnet-0b2"])
        self.assertEqual(cfg["network"]["exposure"], "public")
        self.assertTrue(cfg["network"]["create_vpc_endpoints"])
        self.assertFalse(cfg["kubernetes"]["public_endpoint"])
        self.assertEqual(cfg["network"]["allowed_cidrs"], ["10.0.0.0/8", "172.16.0.0/12"])
        self.assertEqual(cfg["identity"]["provider"], "cognito-saml")
        self.assertEqual(cfg["identity"]["saml"]["group_mapping"], {"user": "DIAL #1", "developer": "R&D"})
        self.assertFalse(cfg["features"]["analytics"])
        self.assertEqual(cfg["database"]["auth"], "iam")
        self.assertEqual(config.semantic_errors(cfg), [])

    def test_saml_requires_an_explicit_group_and_never_defaults_admin(self):
        answers = ["2", "COGNITO", "Corp", "https://example.org", "", "", "", "", "[]", "Staff", "", ""]
        saml = wizard.Wizard(ask=scripted(answers), say=lambda _m: None)._identity()["saml"]
        self.assertEqual(saml["provider_name"], "Corp")
        self.assertEqual(saml["group_mapping"], {"user": "Staff"})

    def test_desktop_support_is_a_question_and_defaults_to_no(self):
        off = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "", "", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(off))), RELEASE)
        self.assertFalse(cfg["features"]["desktop_app"])
        self.assertNotIn("desktop_app", wizard.render_config(off))

    def test_saying_yes_writes_the_flag(self):
        on = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "y", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(on))), RELEASE)
        self.assertTrue(cfg["features"]["desktop_app"])
        self.assertTrue(cfg["features"]["analytics"])

    def test_both_features_can_be_changed_together(self):
        both = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "n", "y", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(both))), RELEASE)
        self.assertEqual((cfg["features"]["analytics"], cfg["features"]["desktop_app"]), (False, True))

    def run_with_check(self, answers, check):
        return wizard.Wizard(ask=scripted(answers), say=lambda _m: None, check_release=check).run()

    def test_the_release_is_asked_for_checked_in_the_marketplace_and_never_offered(self):
        asked = []
        answers = self.run_with_check(["acme", "us-east-1", "2026.11.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n", "n",
                                       "y", "", SECRET], lambda region, release: asked.append((region, release)))
        self.assertEqual(answers["release"], "2026.11.1")
        self.assertEqual(asked, [("us-east-1", "2026.11.1")])

    def test_the_version_is_typed_as_the_marketplace_page_shows_it(self):
        asked = []
        answers = self.run_with_check(["acme", "us-east-1", "v202611.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n", "n",
                                       "y", "", SECRET], lambda region, release: asked.append(release))
        self.assertEqual(answers["release"], "2026.11.1")          # the chart tag
        self.assertEqual(asked, ["2026.11.1"])

    def test_a_version_that_is_not_in_the_listing_is_refused_with_the_reason_and_asked_again(self):
        def check(region, release):
            return None if release == "2026.11.1" else f"{release} is not in the listing"
        answers = self.run_with_check(["acme", "us-east-1", "2026.12.9", "n", "2026.11.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1",
                                       "1", "y", "n", "n", "y", "", SECRET], check)
        self.assertEqual(answers["release"], "2026.11.1")

    def test_it_can_be_used_anyway_when_it_cannot_be_checked(self):
        answers = self.run_with_check(["acme", "us-east-1", "2026.11.1", "y", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y",
                                       "n", "n", "y", "", SECRET], lambda region, release: "no credentials")
        self.assertEqual(answers["release"], "2026.11.1")

    def test_a_version_must_look_like_one(self):
        answers = self.run_wizard(["acme", "us-east-1", "latest", "newest", "2026.11.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1",
                                   "y", "n", "n", "y", "", SECRET])
        self.assertEqual(answers["release"], "2026.11.1")

    def test_a_schedule_is_asked_with_defaults(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n",
                                   "y", "", "", "", "", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["power"]["schedule"], {"sleep": "19:30", "wake": "08:40", "days": "SUN-THU", "timezone": "Asia/Jerusalem"})

    def test_a_schedule_can_be_changed_and_bad_times_are_asked_again(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n",
                                   "y", "25:00", "20:15", "07:05", "MON-FRI", "UTC", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["power"]["schedule"], {"sleep": "20:15", "wake": "07:05", "days": "MON-FRI", "timezone": "UTC"})

    def test_without_a_schedule_the_control_is_still_created(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["power"], {"enabled": True, "lambda_network": "auto"})

    def test_group_names_default_and_can_be_changed(self):
        default = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(default))), RELEASE)
        self.assertEqual(cfg["identity"]["groups"], {"user": "user", "developer": "developer", "admin": "FULL_ADMIN"})
        named = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n", "n", "y",
                                 "n", "dial-users", "bad name!", "dial-devs", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(named))), RELEASE)
        self.assertEqual(cfg["identity"]["groups"], {"user": "dial-users", "developer": "dial-devs", "admin": "FULL_ADMIN"})

    def test_blank_secret_arn_leaves_a_todo_that_check_refuses(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n", "n", "y", "", ""])
        path = self.write(wizard.render_config(answers))
        with self.assertRaises(InstallerError) as raised:
            config.load(path)
        self.assertIn("secrets.arn", raised.exception.message)

    def test_cilium_accepts_a_24_and_derives_subnets(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "2", "1", "10.30.0.0/24", "", "", "n", "1", "", "1", "1", "y", "n", "n", "y", "", SECRET])
        raw = config.load(self.write(wizard.render_config(answers)))
        self.assertEqual(raw["kubernetes"], {"cni": "cilium", "public_endpoint": False})
        self.assertFalse(raw["network"]["create_vpc_endpoints"])
        cfg = config.resolve(raw, RELEASE)
        self.assertEqual(cfg["network"]["subnet_cidrs"]["private"], ["10.30.0.64/26", "10.30.0.128/26"])
        self.assertEqual(config.semantic_errors(cfg), [])

    def test_manual_subnets(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", "1", "10.20.0.0/22", "", "n", "10.20.0.0/26", "10.20.0.64/26", "10.20.1.0/24", "10.20.2.0/24",
                                   "", "1", "", "1", "1", "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["network"]["subnet_cidrs"]["public"], ["10.20.0.0/26", "10.20.0.64/26"])

    def test_short_host_names_get_the_base_domain(self):
        hosts = [f"{n}-dt" for n in ("chat", "admin", "core", "themes", "grafana", "superset", "flows")]
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "example.org", "n", *hosts, CERT,
                                   "1", *NEW_VPC, "1", "1", "y", "n", "n", "y", "", SECRET])
        self.assertEqual(answers["domain"]["hosts"]["chat"], "chat-dt.example.org")
        self.assertEqual(answers["domain"]["hosts"]["flows-core"], "flows-core-dt.example.org")

    def test_new_vpc_without_public_subnets_requires_endpoints_and_internal_load_balancer(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", "1", "10.20.0.0/22", "n", "", "", "1", "1", "y", "n", "n", "y", "", SECRET])
        raw = config.load(self.write(wizard.render_config(answers)))
        self.assertTrue(raw["network"]["create_vpc_endpoints"])
        self.assertNotIn("Create VPC endpoints", " ".join(self.prompts))
        self.assertIn("no NAT", " ".join(self.messages))
        cfg = config.resolve(raw, RELEASE)
        self.assertFalse(cfg["network"]["public_subnets"])
        self.assertEqual(cfg["network"]["exposure"], "internal")
        self.assertEqual(config.semantic_errors(cfg), [])

    def test_shared_vpc_leaves_endpoints_to_owner(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", "3", "vpc-0123456789abcdef0", "subnet-0a1,subnet-0b2", "", "",
                                   "1", "1", "y", "n", "n", "y", "", SECRET])
        raw = config.load(self.write(wizard.render_config(answers)))
        self.assertEqual(raw["network"]["provider"], "shared-vpc")
        self.assertFalse(raw["network"]["create_vpc_endpoints"])
        self.assertNotIn("Create VPC endpoints", " ".join(self.prompts))
        self.assertIn("VPC owner", " ".join(self.messages))
        self.assertEqual(config.semantic_errors(config.resolve(raw, RELEASE)), [])

    def test_manual_private_subnets_only(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", "1", "10.20.0.0/22", "n", "n", "10.20.0.0/24", "10.20.1.0/24", "", "1", "1", "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(config.semantic_errors(cfg), [])

    def test_subnets_are_public_only_with_a_route_to_an_internet_gateway(self):
        subnets = [{"SubnetId": s, "AvailabilityZone": "a", "CidrBlock": "c", "AvailableIpAddressCount": 1} for s in ("s1", "s2")]
        tables = [{"Associations": [{"Main": True}], "Routes": [{"GatewayId": "local"}]},
                  {"Associations": [{"SubnetId": "s2"}], "Routes": [{"GatewayId": "igw-1"}]}]
        self.assertEqual([s["public"] for s in wizard.classify_subnets(subnets, tables)], [False, True])

    def test_existing_vpc_is_read_and_questions_follow(self):
        def subnet(n, zone, public):
            return {"id": f"subnet-{n}", "zone": zone, "cidr": "c", "free": 100, "name": "", "public": public}
        for count, replies, endpoints, exposure in (
            (0, [""], False, "internal"),
            (1, ["y"], True, "internal"),  # one public management subnet
            (2, ["", "", "2"], False, "public"),
        ):
            found = [subnet("0a", "z1", False), subnet("0b", "z2", False)]
            found += [subnet("0c", "z1", True), subnet("0d", "z2", True)][:count]
            prompts, said = [], []
            queue = ["2", "vpc-0abc", "", *replies, ""]
            asked = wizard.Wizard(ask=scripted(queue, prompts), say=said.append, inspect_vpc=lambda _r, _v: found)
            network = asked._network()
            self.assertEqual(len(prompts), len(queue))
            self.assertIn("Create VPC endpoints", " ".join(prompts))
            self.assertEqual(network["create_vpc_endpoints"], endpoints)
            self.assertEqual(network["subnets"]["private"], ["subnet-0a", "subnet-0b"])
            self.assertEqual(network["exposure"], exposure)
            if count == 1:
                self.assertIn("public subnets in two Availability Zones", " ".join(said))
                self.assertNotIn("there are no public subnets", " ".join(said))
                self.assertNotIn("public", network["subnets"])

    def test_the_flows_backend_host_is_derived(self):
        self.assertEqual(wizard._flows_backend_host("flows-dt.example.org"), "flows-core-dt.example.org")
        self.assertEqual(wizard._flows_backend_host("h-flows.example.org"), "h-flows-core.example.org")

    def test_init_creates_the_secret_itself(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", *NEW_VPC, "1", "1", "y", "n", "n", "y", "", ""])
        with tempfile.TemporaryDirectory() as directory:
            seen = []
            wizard.write_outputs(answers, Path(directory), lambda *_: None,
                                 lambda name, region, values: seen.append(values) or "arn:aws:secretsmanager:us-east-1:1:secret:dial/acme-x")
            self.assertEqual(len(seen), 1)
            self.assertFalse((Path(directory) / "dial-secrets.json").exists())
            self.assertIn("arn:aws:secretsmanager", (Path(directory) / "dial.yaml").read_text())

    def test_reasks_on_bad_input(self):
        answers = self.run_wizard(["BAD NAME", "acme", "us-east-1", "2026.10.4", "nodomain", "dial.acme.example", "y", "bad-arn", CERT,
                                   "1", "1", "bad", "10.20.0.0/28", "10.20.0.0/22", "", "", "", "1", "", "9", "1", "1", "y", "n", "n", "y", "", SECRET])
        self.assertEqual(answers["name"], "acme")
        self.assertEqual(answers["domain"]["base"], "dial.acme.example")

    def test_secrets_file_is_private_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            message = wizard.write_secrets_file(Path(directory), "acme", "us-east-1")
            path = Path(directory) / wizard.SECRETS_FILE
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertTrue(all(v == "present" for v in secrets.audit(json.loads(path.read_text())).values()))
            self.assertIn("aws secretsmanager create-secret", message)
            with self.assertRaises(InstallerError):
                wizard.write_secrets_file(Path(directory), "acme", "us-east-1")

    def test_init_never_overwrites_config(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "dial.yaml").write_text("keep me")
            answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, "1", "1", "y", "n", "n", "y", "", SECRET])
            with self.assertRaises(InstallerError):
                wizard.write_outputs(answers, Path(directory), lambda _m: None)
            self.assertEqual((Path(directory) / "dial.yaml").read_text(), "keep me")

    def write(self, text):
        handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return Path(handle.name)


if __name__ == "__main__":
    unittest.main()
