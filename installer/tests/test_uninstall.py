import json
import unittest

from helpers import Base, make_ctx, ok_json, resolved
from dial_install.bootstrap import Bootstrap
from dial_install.errors import InstallerError
from dial_install.runner import Result
from dial_install.uninstall import Uninstaller

VPC = "vpc-0a1"
ZONE = "dial.knative.acme.internal."
HOST = "istio.elb.amazonaws.com"
CLUSTER = {"elbv2.k8s.aws/cluster": "acme-cluster"}
ISTIO = {**CLUSTER, "service.k8s.aws/stack": "istio-system/istio-ingressgateway"}
DIAL = {**CLUSTER, "ingress.k8s.aws/stack": "dial-acme"}


def tags(values):
    return [{"Key": key, "Value": value} for key, value in values.items()]


class UninstallOwnershipTests(Base):
    def setUp(self):
        super().setUp()
        self.messages = []
        self.zone = {"Id": "/hostedzone/Z1", "Name": ZONE, "CallerReference": "dial-install-acme-1234567890",
                     "Config": {"PrivateZone": True, "Comment": "DIAL Knative private DNS for acme"}}
        self.vpcs = [{"VPCId": VPC, "VPCRegion": "us-east-1"}]
        self.records = [{"Name": ZONE, "Type": "NS"}, {"Name": ZONE, "Type": "SOA"},
                        {"Name": r"\052." + ZONE, "Type": "CNAME", "TTL": 30, "ResourceRecords": [{"Value": HOST + "."}]}]
        self.owners = {"istio": ISTIO, "dial": DIAL, "unrelated": {}, "other-app": {**CLUSTER, "ingress.k8s.aws/stack": "other"},
                       "other-cluster": {**ISTIO, "elbv2.k8s.aws/cluster": "other"}, "other-vpc": DIAL}

    def worker(self, provider="existing-vpc", *, vpc=VPC, extra=None):
        network = {"provider": provider}
        stack = {"Tags": tags({"dial-install:infra-revision": "5", "dial-install:installation": "acme"}),
                 "StackStatus": "CREATE_COMPLETE"}
        if provider == "create":
            stack["Outputs"] = [{"OutputKey": "VPCId", "OutputValue": vpc}]
        else:
            network.update(vpc_id=VPC, subnets={"private": ["subnet-a", "subnet-b"]})
            stack["Parameters"] = [{"ParameterKey": "VPCId", "ParameterValue": vpc}]

        def resources(prefix, arn):
            return [{arn: prefix + key, "VpcId": "vpc-other" if key == "other-vpc" else VPC,
                     "DNSName": HOST if key == "istio" else key + ".example"} for key in self.owners]

        def describe_tags(argv):
            arn = argv[argv.index("--resource-arns") + 1]
            return ok_json({"TagDescriptions": [{"ResourceArn": arn, "Tags": tags(self.owners[arn.split(":", 1)[1]])}]})

        responses = {
            ("aws", "cloudformation", "describe-stacks", "--stack-name", "acme-network"): ok_json({"Stacks": [stack]}),
            ("aws", "cloudformation", "describe-stacks", "--stack-name", "acme-endpoints"):
                Result(254, "", "ValidationError: Stack does not exist"),
            ("aws", "eks", "describe-cluster"): Result(1, "", "ResourceNotFoundException"),
            ("aws", "route53", "list-hosted-zones-by-name"): ok_json({"HostedZones": [self.zone]}),
            ("aws", "route53", "get-hosted-zone"): ok_json({"HostedZone": self.zone, "VPCs": self.vpcs}),
            ("aws", "route53", "list-resource-record-sets"): ok_json({"ResourceRecordSets": self.records}),
            ("aws", "elbv2", "describe-load-balancers"): ok_json({"LoadBalancers": resources("lb:", "LoadBalancerArn")}),
            ("aws", "elbv2", "describe-target-groups"): ok_json({"TargetGroups": resources("tg:", "TargetGroupArn")}),
            ("aws", "elbv2", "describe-tags"): describe_tags,
            **(extra or {}),
        }
        ctx = make_ctx(cfg=resolved(network=network), responses=responses, with_outputs=False)
        self.runner = ctx.cloud.runner
        return Uninstaller(ctx, self.messages.append)

    def test_disabled_managed_endpoints_stop_uninstall_before_any_cleanup(self):
        owned = {"StackStatus": "CREATE_COMPLETE", "Tags": tags({"dial-install:infra-revision": "6",
                                                                "dial-install:installation": "acme"})}
        worker = self.worker(extra={("aws", "cloudformation", "describe-stacks", "--stack-name", "acme-endpoints"):
                                    ok_json({"Stacks": [owned]})})
        with self.assertRaisesRegex(InstallerError, "acme-endpoints") as error:
            worker.run()
        self.assertIn("create_vpc_endpoints: true", error.exception.hint)
        self.assertFalse(self.runner.writes)

    def test_zone_is_removed_before_its_istio_balancer_for_each_network_provider(self):
        for provider in ("existing-vpc", "shared-vpc", "create"):
            with self.subTest(provider=provider):
                self.worker(provider).run()
                writes = self.runner.writes
                change, = self.runner.called("aws", "route53", "change-resource-record-sets")
                self.assertEqual(json.loads(change[change.index("--change-batch") + 1]),
                                 {"Changes": [{"Action": "DELETE", "ResourceRecordSet": self.records[-1]}]})
                delete, = self.runner.called("aws", "route53", "delete-hosted-zone", "--id", "Z1")
                self.assertLess(writes.index(change), writes.index(delete))
                self.assertLess(writes.index(delete), writes.index(self.runner.called("aws", "elbv2", "delete-load-balancer")[0]))

    def test_only_owned_controller_resources_in_the_stack_vpc_are_removed(self):
        groups = [{"GroupName": "k8s-" + name, "GroupId": "sg-" + name,
                   "VpcId": "vpc-other" if name == "other-vpc" else VPC, "Tags": tags(owner)}
                  for name, owner in self.owners.items()]
        groups.append({"GroupName": "k8s-traffic", "GroupId": "sg-backend", "VpcId": VPC,
                       "Tags": tags({**CLUSTER, "elbv2.k8s.aws/resource": "backend-sg"})})
        worker = self.worker(extra={("aws", "ec2", "describe-security-groups"): ok_json({"SecurityGroups": groups})})
        worker.vpc_id = VPC
        worker._remove_orphans()
        self.assertEqual({c[4] for c in self.runner.called("aws", "elbv2", "delete-load-balancer")}, {"lb:istio", "lb:dial"})
        self.assertEqual({c[4] for c in self.runner.called("aws", "ec2", "delete-security-group")},
                         {"sg-dial", "sg-istio", "sg-backend"})
        self.runner.responses[("aws", "elbv2", "describe-load-balancers")] = ok_json(
            {"LoadBalancers": [{"LoadBalancerArn": "lb:other-cluster", "VpcId": VPC}]})
        worker._remove_orphans()
        self.assertEqual({c[4] for c in self.runner.called("aws", "elbv2", "delete-target-group")}, {"tg:istio", "tg:dial"})

    def test_configuration_cannot_redirect_uninstall_to_another_vpc(self):
        with self.assertRaisesRegex(InstallerError, "VPC"):
            self.worker(vpc="vpc-different").run()
        self.assertEqual(self.runner.writes, [])

    def test_unowned_stack_cannot_authorize_network_or_dns_cleanup(self):
        stack = {"Tags": [], "StackStatus": "CREATE_COMPLETE", "Outputs": [{"OutputKey": "VPCId", "OutputValue": VPC}]}
        self.worker(extra={("aws", "cloudformation", "describe-stacks", "--stack-name", "acme-network"):
                           ok_json({"Stacks": [stack]})}).run()
        self.assertFalse(self.runner.called("aws", "route53"))
        self.assertFalse(self.runner.called("aws", "elbv2"))

    def test_mismatched_or_missing_owner_stops_before_write(self):
        for owner in ({"dial-install:installation": "other"}, {}):
            stack = {"Tags": tags({"dial-install:infra-revision": "6", **owner}),
                     "Parameters": [{"ParameterKey": "VPCId", "ParameterValue": VPC}]}
            with self.subTest(owner=owner), self.assertRaisesRegex(InstallerError, "belongs to this installation"):
                self.worker(extra={("aws", "cloudformation", "describe-stacks", "--stack-name", "acme-network"):
                                   ok_json({"Stacks": [stack]})}).run()
            self.assertEqual(self.runner.writes, [])

    def test_orphan_deletion_errors_preserve_the_network_stack_for_retry(self):
        group = {"VpcId": VPC, "GroupName": "k8s-acme", "GroupId": "sg-backend",
                 "Tags": tags({**CLUSTER, "elbv2.k8s.aws/resource": "backend-sg"})}
        for service, operation, error in (("elbv2", "delete-load-balancer", "AccessDenied"),
                                          ("elbv2", "delete-target-group", "AccessDenied"),
                                          ("ec2", "delete-security-group", "AccessDenied"),
                                          ("ec2", "delete-security-group", "DependencyViolation")):
            extra = {("aws", service, operation): Result(254, "", f"An error occurred ({error})"),
                     ("aws", "ec2", "describe-security-groups"): ok_json({"SecurityGroups": [group]})}
            with self.subTest(operation=operation, error=error), self.assertRaisesRegex(InstallerError, error):
                self.worker(extra=extra).run()
            self.assertFalse(self.runner.called("aws", "cloudformation", "delete-stack", "--stack-name", "acme-network"))
            self.assertEqual(len(self.runner.called("aws", service, operation)), 3 if error == "DependencyViolation" else 1)

    def test_already_deleted_load_balancers_and_target_groups_are_safe_to_retry(self):
        self.worker(extra={
            ("aws", "elbv2", "delete-load-balancer"): Result(254, "", "(LoadBalancerNotFound)"),
            ("aws", "elbv2", "delete-target-group"): Result(254, "", "(TargetGroupNotFound)"),
        }).run()
        self.assertTrue(self.runner.called("aws", "cloudformation", "delete-stack", "--stack-name", "acme-network"))

    def test_preexisting_customer_zone_is_preserved_and_reported(self):
        self.zone["CallerReference"] = "dial-install-acme-other-1234567890"
        self.worker().run()
        self.assertFalse([c for c in self.runner.writes if c[:2] == ["aws", "route53"]])
        self.assertTrue(any("Z1" in message for message in self.messages))

    def test_a_same_name_zone_in_another_region_is_untouched(self):
        self.vpcs[0]["VPCRegion"] = "eu-west-1"
        self.worker().run()
        self.assertFalse(self.runner.called("aws", "route53", "list-resource-record-sets"))
        self.assertFalse([c for c in self.runner.writes if c[:2] == ["aws", "route53"]])

    def test_retry_after_cname_removal_deletes_only_the_empty_owned_zone(self):
        self.records.pop()
        self.worker().run()
        self.assertFalse(self.runner.called("aws", "route53", "change-resource-record-sets"))
        self.assertTrue(self.runner.called("aws", "route53", "delete-hosted-zone", "--id", "Z1"))

    def test_record_change_rejection_stops_before_zone_or_load_balancer_removal(self):
        with self.assertRaisesRegex(InstallerError, "InvalidChangeBatch"):
            self.worker(extra={("aws", "route53", "change-resource-record-sets"): Result(1, "", "InvalidChangeBatch")}).run()
        self.assertEqual([c[:3] for c in self.runner.writes], [["aws", "route53", "change-resource-record-sets"]])

    def test_apply_reuses_the_same_zone_and_writes_the_expected_record(self):
        worker = self.worker()
        worker.ctx.outputs["network"] = {"VPCId": VPC}
        Bootstrap(worker.ctx, self.messages.append).knative_dns_record(HOST)
        self.assertFalse(self.runner.called("aws", "route53", "create-hosted-zone"))
        change, = self.runner.called("aws", "route53", "change-resource-record-sets", "--hosted-zone-id", "Z1")
        record = {**self.records[-1], "Name": "*." + ZONE.rstrip("."), "ResourceRecords": [{"Value": HOST}]}
        self.assertEqual(json.loads(change[change.index("--change-batch") + 1]),
                         {"Changes": [{"Action": "UPSERT", "ResourceRecordSet": record}]})

    def assert_zone_blocks_uninstall(self):
        with self.assertRaisesRegex(InstallerError, "Z1"):
            self.worker().run()
        self.assertEqual(self.runner.writes, [])

    def test_shared_zone_blocks_removal(self):
        self.vpcs.append({"VPCId": "vpc-other", "VPCRegion": "us-east-1"})
        self.assert_zone_blocks_uninstall()

    def test_unexpected_record_preserves_all_zone_records(self):
        self.records.append({"Name": "keep." + ZONE, "Type": "TXT"})
        self.assert_zone_blocks_uninstall()

    def test_wildcard_targeting_a_neighbour_is_preserved(self):
        self.records[-1]["ResourceRecords"] = [{"Value": "other-cluster.example."}]
        self.assert_zone_blocks_uninstall()

    def test_same_cluster_tag_without_istio_identity_does_not_prove_ownership(self):
        self.owners["istio"] = CLUSTER
        self.assert_zone_blocks_uninstall()

    def test_conflicting_service_and_ingress_tags_stop_removal(self):
        self.owners["istio"] = {**ISTIO, "ingress.k8s.aws/stack": "other"}
        with self.assertRaisesRegex(InstallerError, "Conflicting"):
            self.worker().run()
        self.assertEqual(self.runner.writes, [])

    def test_forbidden_eks_inventory_cannot_skip_workload_checks_and_continue_removing_stacks(self):
        worker = self.worker(extra={("aws", "eks", "describe-cluster"): Result(254, "", "AccessDenied")})
        with self.assertRaisesRegex(InstallerError, "DescribeCluster"):
            worker.cluster_workloads()
        self.assertFalse(self.runner.writes)

    def test_refused_kubeconfig_update_cannot_delete_workloads_in_an_old_context(self):
        worker = self.worker(extra={("aws", "eks", "describe-cluster"): ok_json({"cluster": {"name": "acme-cluster"}}),
                                    ("aws", "eks", "update-kubeconfig"): Result(1, "", "AccessDenied")})
        with self.assertRaisesRegex(InstallerError, "AccessDenied"):
            worker.cluster_workloads()
        self.assertFalse(self.runner.called("kubectl"))
        self.assertFalse(self.runner.called("helm"))

    def test_ownership_read_errors_are_not_treated_as_absence(self):
        for command in (("cloudformation", "describe-stacks", "--stack-name", "acme-endpoints"),
                        ("cloudformation", "describe-stacks", "--stack-name", "acme-network"),
                        ("route53", "get-hosted-zone"), ("route53", "list-resource-record-sets"), ("elbv2", "describe-tags")):
            with self.subTest(command=command), self.assertRaisesRegex(InstallerError, "AccessDenied"):
                self.worker(extra={("aws", *command): Result(1, "", "AccessDenied")}).run()
            self.assertEqual(self.runner.writes, [])


if __name__ == "__main__":
    unittest.main()
