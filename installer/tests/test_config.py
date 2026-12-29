import copy
import unittest

from helpers import Base, RELEASE, example, make_ctx, ok_json, owned_stack, resolved
from dial_install import config, releases
from dial_install.errors import InstallerError
from dial_install.findings import WARN, blocking
from dial_install.runner import Result
from dial_install.schema import validate


class SchemaTests(Base):
    def setUp(self):
        self.schema = config.load_schema()

    def test_examples_are_valid(self):
        for name in ("minimal", "full"):
            self.assertEqual(validate(example(name), self.schema), [], name)

    def test_missing_required(self):
        raw = example()
        del raw["secrets"]
        self.assertIn("secrets: is required", validate(raw, self.schema))

    def test_unknown_setting_is_reported(self):
        raw = example()
        raw["netwrk"] = {}
        self.assertIn("netwrk: unknown setting", validate(raw, self.schema))

    def test_existing_vpc_needs_ids(self):
        raw = example()
        raw["network"] = {"provider": "existing-vpc"}
        problems = validate(raw, self.schema)
        self.assertIn("network.vpc_id: is required", problems)
        self.assertIn("network.subnets: is required", problems)

    def test_optional_public_subnets_must_be_supplied_as_a_pair(self):
        raw = example("full")
        raw["network"]["subnets"]["public"] = ["subnet-0aa"]
        self.assertTrue(any("network.subnets.public" in p for p in validate(raw, self.schema)))
        del raw["network"]["subnets"]["public"]
        self.assertEqual(validate(raw, self.schema), [])

    def test_aurora_capacity_bounds(self):
        raw = example()
        for key, value in (("min_capacity", -0.5), ("max_capacity", 0.5), ("max_capacity", 256.5)):
            with self.subTest(key=key, value=value):
                raw["database"] = {key: value}
                self.assertTrue(any(f"database.{key}" in p for p in validate(raw, self.schema)))
        raw["database"] = {"min_capacity": 0, "max_capacity": 256}
        self.assertEqual(validate(raw, self.schema), [])

    def test_saml_provider_needs_saml_block(self):
        raw = example()
        raw["identity"] = {"provider": "cognito-saml"}
        self.assertIn("identity.saml: is required", validate(raw, self.schema))

    def test_aurora_backup_retention_is_checked_before_stack_creation(self):
        raw = example()
        for days in (0, 1, 14, 35, 36, True, 1.5, "7"):
            with self.subTest(days=days):
                raw["database"] = {"backup_retention_days": days}
                problems = validate(raw, self.schema)
                if type(days) is int and 1 <= days <= 35:
                    self.assertEqual(problems, [])
                else:
                    self.assertTrue(any("database.backup_retention_days" in problem for problem in problems))

    def test_domain_needs_base_or_all_hosts(self):
        raw = example()
        del raw["domain"]["base"]
        self.assertTrue(validate(raw, self.schema))
        raw["domain"]["hosts"] = {"chat": "chat.example.org"}
        self.assertTrue(validate(raw, self.schema))

    def test_bad_enum_lists_choices(self):
        raw = example()
        raw["network"] = {"exposure": "everywhere"}
        self.assertTrue(any("internal, public" in p for p in validate(raw, self.schema)))


class LoadTests(Base):
    def test_placeholder_is_rejected_with_path(self):
        raw = example()
        raw["secrets"]["arn"] = "TODO: paste the ARN"
        path = self._write(raw)
        with self.assertRaises(InstallerError) as raised:
            config.load(path)
        self.assertIn("secrets.arn", raised.exception.message)

    def _write(self, raw):
        import tempfile, yaml, pathlib
        handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        yaml.safe_dump(raw, handle)
        handle.close()
        self.addCleanup(lambda: pathlib.Path(handle.name).unlink())
        return pathlib.Path(handle.name)


class ResolveTests(Base):
    def test_cluster_api_is_private_by_default_for_any_load_balancer(self):
        for exposure in ("internal", "public"):
            with self.subTest(exposure=exposure):
                cfg = resolved(network={"exposure": exposure})
                self.assertFalse(cfg["kubernetes"]["public_endpoint"])
        self.assertTrue(resolved(kubernetes={"public_endpoint": True})["kubernetes"]["public_endpoint"])

    def test_defaults(self):
        cfg = resolved()
        self.assertEqual(cfg["network"]["provider"], "create")
        self.assertEqual(cfg["network"]["exposure"], "internal")
        self.assertTrue(cfg["network"]["create_vpc_endpoints"])
        self.assertEqual(cfg["network"]["subnet_cidrs"]["private"], ["10.0.10.0/24", "10.0.11.0/24"])
        self.assertEqual(cfg["kubernetes"]["version"], RELEASE["kubernetes"]["default_version"])
        self.assertEqual(cfg["release"], RELEASE["release"])
        self.assertTrue(cfg["features"]["analytics"])

    def test_default_node_groups_for_both_network_plugins(self):
        for cni in ("vpc-cni", "cilium"):
            with self.subTest(cni=cni):
                cfg = resolved(kubernetes={"cni": cni})
                self.assertEqual(cfg["sizing"]["node_groups"], {
                    "core": {"instance_type": "m6i.2xlarge", "min": 2, "desired": 2, "max": 2, "disk_gb": 200},
                    "dynamic": {"instance_type": "m6i.2xlarge", "min": 2, "desired": 2, "max": 2},
                    "system": {"instance_type": "m6i.xlarge", "min": 2, "desired": 2, "max": 2},
                })

    def test_hosts_derive_from_base(self):
        hosts = resolved()["domain"]["hosts"]
        self.assertEqual(hosts["chat"], "chat.dial.acme.example")
        self.assertEqual(set(hosts), set(config.SERVICES))

    def test_single_host_override(self):
        raw = example()
        raw["domain"]["hosts"] = {"chat": "ai.other.org"}
        hosts = config.resolve(raw, RELEASE)["domain"]["hosts"]
        self.assertEqual(hosts["chat"], "ai.other.org")
        self.assertEqual(hosts["admin"], "admin.dial.acme.example")

    def test_editor_hostname_depends_on_the_selected_release(self):
        raw = example()
        raw["domain"].pop("base")
        hosts = raw["domain"]["hosts"] = {s: f"{s}.example.org" for s in config.SERVICES}
        self.assertEqual(validate(raw, config.load_schema()), [])
        self.assertEqual(config.semantic_errors(config.resolve(raw, RELEASE)), [])
        previous = releases.merge(releases.load_defaults(), releases.load_bundled("2026.12.3"))
        missing = config.semantic_errors(config.resolve(raw, previous))
        self.assertTrue(any("domain.hosts.flows:" in problem for problem in missing), missing)
        hosts["flows"] = "legacy.example.org"
        self.assertEqual(validate(raw, config.load_schema()), [])
        self.assertEqual(config.resolve(raw, previous)["domain"]["hosts"], hosts)
        current = config.resolve(raw, RELEASE)["domain"]["hosts"]
        self.assertNotIn("flows", current)
        self.assertEqual(current["flows-core"], hosts["flows-core"])
        self.assertIn("flows", raw["domain"]["hosts"])

    def test_node_group_override_merges(self):
        cfg = resolved(sizing={"node_groups": {"core": {"instance_type": "c6i.xlarge", "desired": 3, "max": 4}}})
        core = cfg["sizing"]["node_groups"]["core"]
        self.assertEqual(core, {"instance_type": "c6i.xlarge", "min": 2, "desired": 3, "max": 4, "disk_gb": 200})

    def test_partial_system_override_keeps_cilium_defaults(self):
        cfg = resolved(kubernetes={"cni": "cilium"}, sizing={"node_groups": {"system": {"instance_type": "m6i.large"}}})
        self.assertEqual(cfg["sizing"]["node_groups"]["system"],
                         {"instance_type": "m6i.large", "min": 2, "desired": 2, "max": 2})
        self.assertEqual(RELEASE["node_groups"]["system"]["instance_type"], "m6i.xlarge")

    def test_bundled_releases_keep_the_vpc_cni_defaults(self):
        for version in releases.bundled_ids():
            with self.subTest(version=version):
                release = releases.merge(releases.load_defaults(), releases.load_bundled(version))
                cfg = config.resolve(example(), release)
                self.assertEqual(cfg["kubernetes"]["cni"], "vpc-cni")
                self.assertNotIn("pod_cidr", cfg["kubernetes"])
                self.assertEqual(cfg["sizing"]["node_groups"], release["node_groups"])
                self.assertEqual(config.semantic_errors(cfg), [])

    def test_existing_vpc_does_not_create_endpoints_by_default(self):
        cfg = config.resolve(example("full"), RELEASE)
        self.assertFalse(cfg["network"]["create_vpc_endpoints"])
        self.assertNotIn("cidr", cfg["network"])


class SemanticTests(Base):
    def test_clean_examples(self):
        self.assertEqual(config.semantic_errors(resolved()), [])
        self.assertEqual(config.semantic_errors(config.resolve(example("full"), RELEASE)), [])

    def test_arn_region_must_match(self):
        cfg = resolved()
        cfg["secrets"]["arn"] = cfg["secrets"]["arn"].replace("us-east-1", "eu-west-1")
        self.assertTrue(any("secrets.arn" in p for p in config.semantic_errors(cfg)))

    def test_node_group_ordering(self):
        cfg = resolved(sizing={"node_groups": {"dynamic": {"min": 3, "desired": 1, "max": 2}}})
        self.assertTrue(any("min <= desired <= max" in p for p in config.semantic_errors(cfg)))

    def test_zero_desired_requires_a_scalable_group_and_no_sleep_wake(self):
        for group in ("system", "core", "dynamic"):
            for power in (True, False):
                with self.subTest(group=group, power=power):
                    cfg = resolved(sizing={"node_groups": {group: {"min": 0, "desired": 0}}}, power={"enabled": power})
                    errors = config.semantic_errors(cfg)
                    if group == "dynamic" and not power:
                        self.assertEqual(errors, [])
                    else:
                        self.assertTrue(any(f"{group}.desired" in p for p in errors))
        self.assertEqual(config.semantic_errors(resolved(sizing={"node_groups": {"dynamic": {"min": 0}}})), [])

    def test_aurora_checks_resolved_capacities_and_half_steps(self):
        for database in ({"min_capacity": 8, "max_capacity": 1}, {"min_capacity": 128.5},
                         {"min_capacity": 1.25}, {"max_capacity": float("nan")}):
            with self.subTest(database=database):
                self.assertTrue(any("database." in p for p in config.semantic_errors(resolved(database=database))))
        for minimum, maximum in ((0, 1), (1, 1), (1.5, 4.5)):
            self.assertEqual(config.semantic_errors(resolved(database={"min_capacity": minimum, "max_capacity": maximum})), [])

    def test_disk_only_for_core(self):
        cfg = resolved(sizing={"node_groups": {"dynamic": {"disk_gb": 100}}})
        self.assertTrue(any("disk_gb" in p for p in config.semantic_errors(cfg)))

    def test_subnets_are_derived_for_any_size(self):
        self.assertEqual(config._default_subnet_cidrs("10.20.0.0/22"), {
            "public": ["10.20.0.0/27", "10.20.0.32/27"], "private": ["10.20.1.0/24", "10.20.2.0/24"]})
        self.assertEqual(config._default_subnet_cidrs("10.20.0.0/24"), {
            "public": ["10.20.0.0/27", "10.20.0.32/27"], "private": ["10.20.0.64/26", "10.20.0.128/26"]})
        self.assertIsNone(config._default_subnet_cidrs("10.20.0.0/26"))

    def test_vpc_too_small_for_the_network_plugin(self):
        small = {**copy.deepcopy(example()), "network": {"cidr": "10.8.0.0/24"}}
        self.assertTrue(any("too small" in p for p in config.semantic_errors(config.resolve(small, RELEASE))))
        small["kubernetes"] = {"cni": "cilium"}
        self.assertFalse(any("too small" in p for p in config.semantic_errors(config.resolve(small, RELEASE))))

    def test_overlapping_subnets(self):
        cfg = resolved(network={"cidr": "10.8.0.0/20", "subnet_cidrs": {
            "public": ["10.8.0.0/24", "10.8.0.0/24"], "private": ["10.8.2.0/24", "10.8.3.0/24"]}})
        self.assertTrue(any("overlaps" in p for p in config.semantic_errors(cfg)))

    def test_ipv4_only_for_the_vpc_subnets_traffic_and_cilium_pool(self):
        for cidr in ("::/0", "2001:db8::/64", "10.0.0.1", "10.0.0.1/24", "10.0.0.0/255.255.0.0"):
            with self.subTest(cidr=cidr):
                cfg = resolved(network={"cidr": cidr, "allowed_cidrs": [cidr]},
                               kubernetes={"cni": "cilium", "pod_cidr": cidr})
                errors = config.semantic_errors(cfg)
                for name in ("network.cidr", "network.allowed_cidrs", "kubernetes.pod_cidr"):
                    self.assertTrue(any(name in p and "IPv4" in p for p in errors), errors)
        cfg = resolved()
        cfg["network"]["subnet_cidrs"]["private"][1] = "2001:db8::/64"
        self.assertTrue(any("subnet_cidrs.private" in p and "IPv4" in p for p in config.semantic_errors(cfg)))
        self.assertEqual(config.semantic_errors(resolved(network={"allowed_cidrs": ["10.0.0.0/8", "192.0.2.1/32"]})), [])

    def test_new_vpc_and_subnet_limits(self):
        for cidr in ("10.0.0.0/8", "127.0.0.0/16", "0.0.0.0/16", "169.254.0.0/16", "224.0.0.0/16"):
            with self.subTest(cidr=cidr):
                self.assertTrue(any("network.cidr" in p for p in config.semantic_errors(resolved(network={"cidr": cidr}))))
        cfg = resolved()
        cfg["network"]["subnet_cidrs"]["public"][0] = "10.0.1.0/29"
        self.assertTrue(any("subnet_cidrs.public" in p for p in config.semantic_errors(cfg)))

    def test_vpc_must_avoid_eks_services_and_cilium_pods(self):
        for cni in ("vpc-cni", "cilium"):
            cfg = resolved(network={"cidr": "172.20.4.0/22"}, kubernetes={"cni": cni})
            self.assertTrue(any("172.20.0.0/16" in p for p in config.semantic_errors(cfg)))
            self.assertEqual(config.vpc_cidr_problems(cfg["kubernetes"], "172.21.0.0/16"), [])
        kube = resolved(kubernetes={"cni": "cilium"})["kubernetes"]
        self.assertTrue(any("pod_cidr" in p for p in config.vpc_cidr_problems(kube, "100.96.1.0/24")))

    def test_new_private_subnets_budget_reserved_ips_endpoints_and_workers(self):
        subnets = {"public": ["10.0.0.0/27", "10.0.0.32/27"], "private": ["10.0.1.0/28", "10.0.2.0/27"]}
        network = {"subnet_cidrs": subnets}
        errors = config.semantic_errors(resolved(network=network))
        self.assertEqual(len(errors), 1)
        self.assertIn("10.0.1.0/28 has 11 usable IPs", errors[0])
        self.assertIn("15 interface endpoints", errors[0])
        network["create_vpc_endpoints"] = False
        # Eleven available IPs, six for EKS and five for workers in each AZ.
        for dynamic, fits in ((6, True), (7, False)):
            cfg = resolved(network=network, sizing={"node_groups": {"dynamic": {"desired": dynamic, "max": dynamic}}})
            self.assertEqual(not config.semantic_errors(cfg), fits)

    def test_cilium_capacity_uses_the_release_mask_and_all_desired_nodes(self):
        raw = example()
        raw["kubernetes"] = {"cni": "cilium", "pod_cidr": "10.88.0.0/20"}
        raw["sizing"] = {"node_groups": {"dynamic": {"desired": 18, "max": 18}}}
        errors = config.semantic_errors(config.resolve(raw, RELEASE))
        self.assertTrue(any("16 /24" in p and "22 desired nodes" in p for p in errors), errors)
        smaller_blocks = releases.merge(RELEASE, {"cilium": {"node_cidr_mask": 25}})
        self.assertEqual(config.semantic_errors(config.resolve(raw, smaller_blocks)), [])
        raw["sizing"]["node_groups"]["dynamic"]["desired"] = 12
        self.assertEqual(config.semantic_errors(config.resolve(raw, RELEASE)), [])

    def test_duplicate_hosts(self):
        raw = example()
        raw["domain"]["hosts"] = {"chat": "same.example.org", "admin": "same.example.org"}
        self.assertTrue(any("distinct" in p for p in config.semantic_errors(config.resolve(raw, RELEASE))))

    def test_public_exposure_needs_public_subnets(self):
        raw = copy.deepcopy(example("full"))
        raw["network"]["exposure"] = "public"
        del raw["network"]["subnets"]["public"]
        self.assertTrue(any("public subnets" in p for p in config.semantic_errors(config.resolve(raw, RELEASE))))


class ManagedComputeChecks(Base):
    def findings(self, cfg, current_cni=None):
        replies = {
            ("aws", "cloudformation", "describe-stacks"): Result(254, "", "ValidationError: Stack does not exist"),
            ("aws", "iam", "get-role"): Result(254, "", "NoSuchEntity"),
            ("aws", "ec2", "describe-instance-type-offerings"): ok_json({
                "InstanceTypeOfferings": [{"InstanceType": "m6i.xlarge"}, {"InstanceType": "m6i.2xlarge"}]}),
        }
        if current_cni:
            stack = owned_stack("compute", Parameters=[{"ParameterKey": "Cni", "ParameterValue": current_cni}])
            replies[("aws", "cloudformation", "describe-stacks")] = ok_json({"Stacks": [stack]})
            replies[("aws", "eks", "describe-cluster")] = ok_json({"cluster": {"name": "acme-cluster"}})
        ctx = make_ctx(cfg=cfg, responses=replies)
        compute = next(m for m in ctx.modules if m.slot == "compute")
        findings = compute.check(ctx)
        self.assertFalse(ctx.cloud.runner.writes)
        return findings

    def test_autoscaler_mismatch_blocks_managed_compute_before_deploy(self):
        problems = blocking(self.findings(resolved(kubernetes={"version": "1.34"})))
        self.assertTrue(any("Cluster Autoscaler" in f.message and "1.35" in f.message for f in problems))
        self.assertFalse(blocking(self.findings(resolved())))

    def test_cannot_change_the_network_plugin_of_an_existing_cluster(self):
        for cni in ("vpc-cni", "cilium"):
            cfg = resolved(kubernetes={"cni": cni})
            self.assertFalse(blocking(self.findings(cfg, current_cni=cni)))
            other = "cilium" if cni == "vpc-cni" else "vpc-cni"
            self.assertTrue(any("CNI" in f.message for f in blocking(self.findings(cfg, current_cni=other))))

    def test_cilium_scheduling_and_scale_out_risks_are_warnings(self):
        cfg = resolved(kubernetes={"cni": "cilium", "pod_cidr": "10.88.0.0/20"}, features={"container_logs": True},
                       sizing={"node_groups": {"system": {"min": 1, "desired": 1}, "dynamic": {"max": 20}}})
        self.assertEqual(config.semantic_errors(cfg), [])
        findings = self.findings(cfg)
        self.assertFalse(blocking(findings))
        warnings = " ".join(f.message for f in findings if f.level == WARN)
        for text in ("container_logs", "Knative", "16 nodes"):
            self.assertIn(text, warnings)


if __name__ == "__main__":
    unittest.main()
