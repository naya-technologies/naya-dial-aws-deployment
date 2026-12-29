import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import Base, RELEASE
from dial_install import cli, config, releases, secrets, wizard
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
DEFAULT_ACCESS_AND_SIZING = ["1", "1", ""]  # Cognito, password, accept proposed infrastructure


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

    def init_answers(self, secret=""):
        return self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", secret])

    def test_simple_flow(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        raw = config.load(self.write(wizard.render_config(answers)))
        self.assertFalse(raw["kubernetes"]["public_endpoint"])
        self.assertTrue(raw["network"]["create_vpc_endpoints"])
        self.assertIn("Create VPC endpoints", " ".join(self.prompts))
        self.assertIn("kubernetes.public_endpoint", " ".join(self.messages))
        cfg = config.resolve(raw, RELEASE)
        self.assertEqual(cfg["domain"]["hosts"]["chat"], "chat.dial.acme.example")
        self.assertEqual(cfg["network"]["provider"], "create")
        self.assertEqual(config.semantic_errors(cfg), [])

    def infrastructure_answers(self, replies, cni="1", auth="1", version="v202612.5"):
        return ["acme", "us-east-1", version, "dial.acme.example", "", CERT,
                cni, *NEW_VPC, "1", auth, *replies, "y", "n", "n", "y", "", SECRET]

    def test_init_shows_and_writes_effective_sizing_without_editing(self):
        for cni, answer in (("1", ""), ("2", "n")):
            with self.subTest(cni=cni), tempfile.TemporaryDirectory() as directory:
                answers = self.run_wizard(self.infrastructure_answers([answer], cni=cni))
                self.assertIn("Would you like to change these settings? [y/N]", " ".join(self.prompts))
                self.assertFalse(any("Instance type" in prompt for prompt in self.prompts))
                self.assertIn("17.9", " ".join(self.messages))
                self.assertIn("m6i.2xlarge", " ".join(self.messages))
                wizard.write_outputs(answers, Path(directory), self.messages.append)
                raw = config.load(Path(directory) / "dial.yaml")
                self.assertEqual(raw["database"], {"auth": "password", "engine_version": "17.9",
                                                   "min_capacity": 1, "max_capacity": 128})
                self.assertEqual(raw["sizing"]["node_groups"], RELEASE["node_groups"])
                self.assertEqual(raw["secrets"]["arn"], SECRET)

    def test_custom_sizing_retries_invalid_fields_and_preserves_iam(self):
        replies = ["y", "invalid", "16.10", "1.25", "0.5", "257", "0", "8.5",
                   "no spaces", "c6i.xlarge", "-1", "1", "0", "2", "1", "3", "19", "250",
                   "m6i.large", "0", "0", "1", "5", "", "", "", "", ""]
        answers = self.run_wizard(self.infrastructure_answers(replies, cni="2", auth="2"))
        with tempfile.TemporaryDirectory() as directory:
            wizard.write_outputs(answers, Path(directory), self.messages.append)
            raw = config.load(Path(directory) / "dial.yaml")
        self.assertEqual(raw["database"], {"auth": "iam", "engine_version": "16.10",
                                           "min_capacity": 0.5, "max_capacity": 8.5})
        groups = raw["sizing"]["node_groups"]
        self.assertEqual(groups["core"], {"instance_type": "c6i.xlarge", "min": 1, "desired": 2,
                                          "max": 3, "disk_gb": 250})
        self.assertEqual(groups["dynamic"], {"instance_type": "m6i.large", "min": 0, "desired": 1, "max": 5})
        self.assertEqual(groups["system"], RELEASE["node_groups"]["system"])
        self.assertEqual(self.messages.count("\nInfrastructure configuration"), 2)
        self.assertIn("Use these settings? [Y/n]", " ".join(self.prompts))
        self.assertEqual(raw["secrets"]["arn"], SECRET)

    def test_review_can_change_a_single_field_again_and_keeps_the_rest(self):
        replies = ["yes", "", "4", "2", "64", *([""] * 13), "no", "", "", "32", *([""] * 13), "yes"]
        answers = self.run_wizard(self.infrastructure_answers(replies))
        self.assertEqual(answers["database"], {"auth": "password", "engine_version": "17.9",
                                               "min_capacity": 4, "max_capacity": 32})
        self.assertEqual(answers["sizing"]["node_groups"], RELEASE["node_groups"])
        self.assertTrue(any("Maximum capacity (ACU) [64]" in prompt for prompt in self.prompts))
        self.assertEqual(self.messages.count("\nInfrastructure configuration"), 3)

    def test_cilium_reserves_a_pod_block_for_each_remaining_group(self):
        replies = ["y", "", "", "", "", "", "63", "62", "", "", "", "2", "", "", "", "", "", "", "", ""]
        answers = self.run_wizard(self.infrastructure_answers(replies, cni="2"))
        groups = answers["sizing"]["node_groups"]
        self.assertEqual([groups[g]["desired"] for g in config.NODE_GROUPS], [62, 1, 1])
        self.assertEqual(answers["secrets"]["arn"], SECRET)

    def test_selected_release_supplies_the_displayed_and_saved_engine_and_capacity(self):
        manifest = {"database": {"min_capacity": 2, "max_capacity": 16, "engine_version": "18.1"}}
        replies = self.infrastructure_answers([""], version="2027.1.2")
        answers = self.run_with_check(replies, lambda *_: manifest)
        self.assertEqual(answers["database"], {**manifest["database"], "auth": "password"})
        self.assertNotIn("engine_version", self.run_with_check(replies, lambda *_: None)["database"])

    def test_existing_vpc_saml_custom_hosts(self):
        hosts = ["h-chat.example.org", "h-admin.example.org", "h-core.example.org", "h-themes.example.org",
                 "h-grafana.example.org", "h-superset.example.org", "h-flows.example.org"]
        answers = self.run_wizard([
            "corp", "us-east-1", "2026.10.4", "example.org", "n", *hosts, CERT,
            "1", "2", "vpc-0123456789abcdef0", "subnet-0a1,subnet-0b2", "subnet-0c3,subnet-0d4",
            "y", "2", "10.0.0.0/8, 172.16.0.0/12",
            "2", "CorpIdP", "https://idp.example.org/metadata.xml", "y",
            "DIAL #1", "dial #1", "R&D", "",
            "2", "", "n", "n", "n", "n", "", SECRET])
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
        off = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "", "", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(off))), RELEASE)
        self.assertFalse(cfg["features"]["desktop_app"])
        self.assertNotIn("desktop_app", wizard.render_config(off))

    def test_saying_yes_writes_the_flag(self):
        on = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "y", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(on))), RELEASE)
        self.assertTrue(cfg["features"]["desktop_app"])
        self.assertTrue(cfg["features"]["analytics"])

    def test_both_features_can_be_changed_together(self):
        both = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "n", "y", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(both))), RELEASE)
        self.assertEqual((cfg["features"]["analytics"], cfg["features"]["desktop_app"]), (False, True))

    def run_with_check(self, answers, check):
        return wizard.Wizard(ask=scripted(answers), say=lambda _m: None, check_release=check).run()

    def test_the_release_is_asked_for_checked_in_the_marketplace_and_never_offered(self):
        asked = []
        answers = self.run_with_check(["acme", "us-east-1", "2026.11.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n",
                                       "y", "", SECRET], lambda region, release: asked.append((region, release)))
        self.assertEqual(answers["release"], "2026.11.1")
        self.assertEqual(asked, [("us-east-1", "2026.11.1")])

    def test_the_version_is_typed_as_the_marketplace_page_shows_it(self):
        asked = []
        answers = self.run_with_check(["acme", "us-east-1", "v202611.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n",
                                       "y", "", SECRET], lambda region, release: asked.append(release))
        self.assertEqual(answers["release"], "2026.11.1")          # the chart tag
        self.assertEqual(asked, ["2026.11.1"])

    def test_a_version_that_is_not_in_the_listing_is_refused_with_the_reason_and_asked_again(self):
        def check(region, release):
            return None if release == "2026.11.1" else f"{release} is not in the listing"
        answers = self.run_with_check(["acme", "us-east-1", "2026.12.9", "n", "2026.11.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC,
                                       *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET], check)
        self.assertEqual(answers["release"], "2026.11.1")

    def test_it_can_be_used_anyway_when_it_cannot_be_checked(self):
        answers = self.run_with_check(["acme", "us-east-1", "2026.11.1", "y", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y",
                                       "n", "n", "y", "", SECRET], lambda region, release: "no credentials")
        self.assertEqual(answers["release"], "2026.11.1")

    def test_a_version_must_look_like_one(self):
        answers = self.run_wizard(["acme", "us-east-1", "latest", "newest", "2026.11.1", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING,
                                   "y", "n", "n", "y", "", SECRET])
        self.assertEqual(answers["release"], "2026.11.1")

    def test_a_schedule_is_asked_with_defaults(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n",
                                   "y", "", "", "", "", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["power"]["schedule"], {"sleep": "19:30", "wake": "08:40", "days": "SUN-THU", "timezone": "Asia/Jerusalem"})

    def test_a_schedule_can_be_changed_and_bad_times_are_asked_again(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n",
                                   "y", "25:00", "20:15", "07:05", "MON-FRI", "UTC", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["power"]["schedule"], {"sleep": "20:15", "wake": "07:05", "days": "MON-FRI", "timezone": "UTC"})

    def test_without_a_schedule_the_control_is_still_created(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["power"], {"enabled": True, "lambda_network": "auto"})

    def test_group_names_default_and_can_be_changed(self):
        default = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(default))), RELEASE)
        self.assertEqual(cfg["identity"]["groups"], {"user": "user", "developer": "developer", "admin": "FULL_ADMIN"})
        named = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y",
                                 "n", "dial-users", "bad name!", "dial-devs", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(named))), RELEASE)
        self.assertEqual(cfg["identity"]["groups"], {"user": "dial-users", "developer": "dial-devs", "admin": "FULL_ADMIN"})

    def test_yaml_words_and_numeric_groups_remain_strings_through_init(self):
        group = 'מחלקה #1: "R&D" 📚'
        answers = self.run_wizard(["no", "us-east-1", "2026.10.4", "dial.acme.example", "", CERT, "1", *NEW_VPC,
                                   "2", "YES", "https://idp.example/metadata#part", "", group, "", "",
                                   "1", "", "", "", "", "", "n", "on", "001", ""])
        with tempfile.TemporaryDirectory() as directory:
            create = mock.Mock(return_value=SECRET)
            wizard.write_outputs(answers, Path(directory), self.messages.append, create)
            raw = config.load(Path(directory) / "dial.yaml")
            self.assertEqual(create.call_args.args[:2], ("no", "us-east-1"))
            self.assertEqual(raw["name"], "no")
            self.assertEqual(raw["identity"]["groups"], {"user": "on", "developer": "001"})
            self.assertEqual(raw["identity"]["saml"]["provider_name"], "YES")
            self.assertEqual(raw["identity"]["saml"]["group_mapping"], {"user": group})
            self.assertEqual(raw["secrets"]["arn"], SECRET)

    def test_custom_host_text_cannot_change_yaml_settings(self):
        answers = self.init_answers()
        host = 'chat.dial.acme.example # comment\nfeatures: {desktop_app: true}'
        answers["domain"]["hosts"] = {"chat": host}
        raw = config.load_yaml(self.write(wizard.render_config(answers)))
        self.assertEqual(raw["domain"]["hosts"]["chat"], host)
        self.assertNotIn("features", raw)

    def test_blank_secret_arn_leaves_a_todo_that_check_refuses(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", ""])
        path = self.write(wizard.render_config(answers))
        with self.assertRaises(InstallerError) as raised:
            config.load(path)
        self.assertIn("secrets.arn", raised.exception.message)

    def test_cilium_accepts_a_24_and_derives_subnets(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "2", "1", "10.30.0.0/24", "", "", "n", "1", "", *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        raw = config.load(self.write(wizard.render_config(answers)))
        self.assertEqual(raw["kubernetes"], {"cni": "cilium", "public_endpoint": False})
        self.assertFalse(raw["network"]["create_vpc_endpoints"])
        cfg = config.resolve(raw, RELEASE)
        self.assertEqual(cfg["network"]["subnet_cidrs"]["private"], ["10.30.0.64/26", "10.30.0.128/26"])
        self.assertEqual(config.semantic_errors(cfg), [])

    def test_manual_subnets(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", "1", "10.20.0.0/22", "", "n", "10.20.0.0/26", "10.20.0.64/26", "10.20.1.0/24", "10.20.2.0/24",
                                   "", "1", "", *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(cfg["network"]["subnet_cidrs"]["public"], ["10.20.0.0/26", "10.20.0.64/26"])

    def test_short_host_names_get_the_base_domain(self):
        hosts = [f"{n}-dt" for n in ("chat", "admin", "core", "themes", "grafana", "superset", "flows")]
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "example.org", "n", *hosts, CERT,
                                   "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        self.assertEqual(answers["domain"]["hosts"]["chat"], "chat-dt.example.org")
        self.assertEqual(answers["domain"]["hosts"]["flows-core"], "flows-core-dt.example.org")

    def test_embedded_editor_asks_only_for_the_backend_host(self):
        names = ["chat", "admin", "core", "themes", "grafana", "superset", "builder-api"]
        answers = self.run_wizard(["acme", "us-east-1", "v202612.4", "example.org", "n", *names, CERT,
                                   "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        hosts = answers["domain"]["hosts"]
        self.assertNotIn("flows", hosts)
        self.assertEqual(hosts["flows-core"], "builder-api.example.org")
        self.assertFalse(any("Host name for flows (" in p for p in self.prompts))
        self.assertTrue(any("Host name for flows-core (" in p for p in self.prompts))

    def test_new_vpc_without_public_subnets_requires_endpoints_and_internal_load_balancer(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", "1", "10.20.0.0/22", "n", "", "", *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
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
                                   *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        raw = config.load(self.write(wizard.render_config(answers)))
        self.assertEqual(raw["network"]["provider"], "shared-vpc")
        self.assertFalse(raw["network"]["create_vpc_endpoints"])
        self.assertNotIn("Create VPC endpoints", " ".join(self.prompts))
        self.assertIn("VPC owner", " ".join(self.messages))
        self.assertEqual(config.semantic_errors(config.resolve(raw, RELEASE)), [])

    def test_manual_private_subnets_only(self):
        answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT,
                                   "1", "1", "10.20.0.0/22", "n", "n", "10.20.0.0/24", "10.20.1.0/24", "", *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
        cfg = config.resolve(config.load(self.write(wizard.render_config(answers))), RELEASE)
        self.assertEqual(config.semantic_errors(cfg), [])

    def test_vpc_subnet_and_https_cidrs_are_reasked_before_accepting_ipv4_ranges(self):
        queue = ["1", "::/0", "10.0.0.0/8", "10.0.0.0/16", "n", "n",
                 "2001:db8::/64", "10.0.1.0/29", "10.0.1.0/24", "10.0.2.0/24",
                 "::/0", "10.0.0.0/8,2001:db8::/64", "10.0.0.1", "10.0.0.0/8"]
        network = wizard.Wizard(ask=scripted(queue), say=lambda _: None)._network()
        self.assertEqual(network["cidr"], "10.0.0.0/16")
        self.assertEqual(network["subnet_cidrs"], {"private": ["10.0.1.0/24", "10.0.2.0/24"]})
        self.assertEqual(network["allowed_cidrs"], ["10.0.0.0/8"])

    def test_manual_subnets_are_distinct_and_an_invalid_endpoint_answer_is_reasked(self):
        queue = ["2", "vpc-0abc", "subnet-1,subnet-1", "subnet-1,subnet-2",
                 "subnet-3", "subnet-1,subnet-3", "subnet-3,subnet-xx", "subnet-3,subnet-4", "ye", "Yes", "1", ""]
        network = wizard.Wizard(ask=scripted(queue), say=lambda _: None)._network()
        self.assertEqual(network["subnets"], {"private": ["subnet-1", "subnet-2"], "public": ["subnet-3", "subnet-4"]})
        self.assertTrue(network["create_vpc_endpoints"])
        self.assertEqual(network["exposure"], "internal")

    def test_only_active_default_igw_routes_are_proposed_for_public_subnets(self):
        subnets = [{"SubnetId": f"subnet-{i}", "AvailabilityZone": "a", "CidrBlock": f"10.0.{i}.0/24",
                    "State": "available", "AvailableIpAddressCount": 10} for i in range(6)]
        del subnets[4]["CidrBlock"]  # IPv6-only subnet
        subnets[5]["State"] = "pending"
        route = {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1", "State": "active"}
        tables = [{"Associations": [{"Main": True}], "Routes": [{"GatewayId": "local"}]},
                  {"Associations": [{"SubnetId": "subnet-1"}], "Routes": [route]},
                  {"Associations": [{"SubnetId": "subnet-2"}], "Routes": [{**route, "State": "blackhole"}]},
                  {"Associations": [{"SubnetId": "subnet-3"}], "Routes": [{**route, "DestinationCidrBlock": "10.0.0.0/8"}]}]
        found = wizard.classify_subnets(subnets, tables)
        self.assertEqual([(s["id"], s["public"]) for s in found], [("subnet-0", False), ("subnet-1", True), ("subnet-3", False)])

    def test_subnet_overrides_must_match_the_inspected_vpc_kind_and_zones(self):
        found = [{"id": f"subnet-{i}", "zone": zone, "cidr": "10.0.0.0/24", "public": i >= 3, "free": 100, "name": ""}
                 for i, zone in enumerate(("a", "a", "b", "a", "b"))]
        queue = ["2", "vpc-0abc", "subnet-0,subnet-1", "subnet-0,subnet-f", "subnet-0,subnet-4", "subnet-1,subnet-2",
                 "subnet-0,subnet-3", "", "", "2", ""]
        network = wizard.Wizard(ask=scripted(queue), say=lambda _: None, inspect_vpc=lambda *_: found)._network()
        self.assertEqual(network["subnets"], {"private": ["subnet-1", "subnet-2"], "public": ["subnet-3", "subnet-4"]})
        self.assertEqual(network["exposure"], "public")
        with self.assertRaisesRegex(InstallerError, "two Availability Zones"):
            wizard.Wizard(ask=scripted(["2", "vpc-0abc"]), say=lambda _: None, inspect_vpc=lambda *_: found[:2])._network()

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
            self.assertIn("reuse working customer endpoints and create only the missing ones", " ".join(said))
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
        answers = self.init_answers()
        with tempfile.TemporaryDirectory() as directory:
            seen = []
            wizard.write_outputs(answers, Path(directory), lambda *_: None,
                                 lambda name, region, values: seen.append(values) or SECRET)
            self.assertEqual(len(seen), 1)
            self.assertFalse((Path(directory) / "dial-secrets.json").exists())
            self.assertEqual(config.load(Path(directory) / "dial.yaml")["secrets"]["arn"], SECRET)

    def test_init_checks_rendered_yaml_and_semantics_before_any_write(self):
        answers = self.init_answers()
        valid = wizard.render_config(answers)
        for rendered, message in (
            (valid.replace('name: "acme"', "name: no"), "name: must be of type string"),
            (valid + "\ninvalid: [", "valid YAML"),
            (valid.replace(CERT, CERT.replace("us-east-1", "eu-west-1")), "domain.certificate_arn"),
            (valid + "\nidentity:\n  groups:\n    user: admin", "identity.groups.user"),
        ):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                create = mock.Mock()
                with mock.patch.object(wizard, "render_config", return_value=rendered), \
                        mock.patch.object(tempfile, "TemporaryDirectory") as stage, \
                        self.assertRaisesRegex(InstallerError, message):
                    wizard.write_outputs(answers, Path(directory), self.messages.append, create)
                stage.assert_not_called()
                create.assert_not_called()
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_init_validates_existing_and_returned_secret_arns(self):
        for supplied in ("TODO: invalid", "bad-arn", SECRET.replace("us-east-1", "eu-west-1"), ""):
            with self.subTest(supplied=supplied), tempfile.TemporaryDirectory() as directory:
                answers = self.init_answers(supplied)
                create = mock.Mock(return_value=SECRET.replace("us-east-1", "eu-west-1"))
                with self.assertRaisesRegex(InstallerError, "secrets.arn"):
                    wizard.write_outputs(answers, Path(directory), self.messages.append, create)
                self.assertEqual(create.call_count, 0 if supplied else 1)
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_init_uses_the_manifest_of_the_selected_unbundled_version(self):
        replies = ["acme", "us-east-1", "2027.1.2", "dial.acme.example", "y", CERT,
                   "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", ""]
        manifest = {"release": "2027.1.2", "database": {"min_capacity": 8, "max_capacity": 1, "engine_version": "15.13"},
                    "kubernetes": {"default_version": "1.35"}}

        real_wizard = wizard.Wizard

        def questionnaire(check_release, inspect_vpc):
            return real_wizard(ask=scripted(replies), say=lambda _m: None, check_release=check_release)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(Path, "cwd", return_value=Path(directory)), \
                mock.patch.object(wizard, "Wizard", side_effect=questionnaire), \
                mock.patch.object(releases, "fetch_from_chart", return_value=manifest) as fetch, \
                mock.patch.object(wizard, "create_secret_in_aws") as create:
            with self.assertRaisesRegex(InstallerError, "database.min_capacity"):
                cli._init(None)
            fetch.assert_called_once()
            create.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_unavailable_unbundled_version_keeps_the_explicit_choice_and_checks_known_settings(self):
        answers = self.init_answers(SECRET)
        answers["release"] = "2027.1.2"
        with tempfile.TemporaryDirectory() as directory:
            answers["groups"] = {"user": "admin"}
            with self.assertRaisesRegex(InstallerError, "identity.groups.user"):
                wizard.write_outputs(answers, Path(directory), self.messages.append)
            del answers["groups"]
            wizard.write_outputs(answers, Path(directory), self.messages.append)
            self.assertEqual(config.load(Path(directory) / "dial.yaml")["release"], "2027.1.2")
            self.assertIn("Release manifest unavailable", " ".join(self.messages))

    def test_init_checks_both_targets_before_requesting_a_secret_including_broken_symlinks(self):
        for target in ("dial.yaml", wizard.SECRETS_FILE):
            for symlink in (False, True):
                with self.subTest(target=target, symlink=symlink), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / target
                    if symlink:
                        path.symlink_to("missing")
                    else:
                        path.write_text("keep")
                    answers = self.init_answers()
                    create = mock.Mock(return_value=SECRET)
                    with self.assertRaisesRegex(InstallerError, "already exists"):
                        wizard.write_outputs(answers, Path(directory), self.messages.append, create)
                    create.assert_not_called()
                    self.assertEqual(list(Path(directory).iterdir()), [path])
                    self.assertEqual(os.readlink(path) if symlink else path.read_text(), "missing" if symlink else "keep")

    def test_existing_arn_does_not_use_or_touch_a_local_secret_file(self):
        answers = self.init_answers(SECRET)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / wizard.SECRETS_FILE
            path.write_text("keep")
            create = mock.Mock()
            wizard.write_outputs(answers, Path(directory), self.messages.append, create)
            create.assert_not_called()
            self.assertEqual(path.read_text(), "keep")
            self.assertEqual(config.load(Path(directory) / "dial.yaml")["secrets"]["arn"], SECRET)

    def test_manual_fallback_publishes_the_same_values_privately_and_leaves_an_explicit_todo(self):
        answers = self.init_answers()
        with tempfile.TemporaryDirectory() as directory:
            create = mock.Mock(return_value=None)
            wizard.write_outputs(answers, Path(directory), self.messages.append, create)
            path = Path(directory) / wizard.SECRETS_FILE
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            values = json.loads(path.read_text())
            self.assertEqual(values, create.call_args.args[2])
            self.assertFalse(any(v in " ".join(self.messages) for v in values.values()))
            self.assertIn("aws secretsmanager create-secret", " ".join(self.messages))
            with self.assertRaisesRegex(InstallerError, "secrets.arn"):
                config.load(Path(directory) / "dial.yaml")

    def test_collision_during_secret_creation_never_overwrites_or_leaves_half_the_fallback(self):
        for target in ("dial.yaml", wizard.SECRETS_FILE):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / target

                def race(*_):
                    path.write_text("keep")

                answers = self.init_answers()
                with self.assertRaisesRegex(InstallerError, "Cannot write"):
                    wizard.write_outputs(answers, Path(directory), self.messages.append, race)
                self.assertEqual(list(Path(directory).iterdir()), [path])
                self.assertEqual(path.read_text(), "keep")
                self.assertNotIn("Wrote ", " ".join(self.messages))

    def test_interrupted_fallback_keeps_only_a_complete_pair(self):
        link = os.link
        for stop_after in (wizard.SECRETS_FILE, "dial.yaml"):
            with self.subTest(stop_after=stop_after), tempfile.TemporaryDirectory() as directory:
                def interrupt(source, target):
                    link(source, target)
                    if target.name == stop_after:
                        raise KeyboardInterrupt

                answers = self.init_answers()
                with mock.patch.object(os, "link", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                    wizard.write_outputs(answers, Path(directory), self.messages.append)
                expected = {"dial.yaml", wizard.SECRETS_FILE} if stop_after == "dial.yaml" else set()
                self.assertEqual({p.name for p in Path(directory).iterdir()}, expected)

    def test_reasks_on_bad_input(self):
        answers = self.run_wizard(["BAD NAME", "acme", "us-east-1", "2026.10.4", "nodomain", "dial.acme.example", "y", "bad-arn", CERT,
                                   "1", "1", "bad", "10.20.0.0/28", "10.20.0.0/22", "", "", "", "1", "", "9", *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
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
            answers = self.run_wizard(["acme", "us-east-1", "2026.10.4", "dial.acme.example", "y", CERT, "1", *NEW_VPC, *DEFAULT_ACCESS_AND_SIZING, "y", "n", "n", "y", "", SECRET])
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
