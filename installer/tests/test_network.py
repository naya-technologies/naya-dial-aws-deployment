"""Read-only EC2 checks and the parameters handed from network to endpoints."""

import json
import socket
import ssl
from unittest import mock

from helpers import Base, FAKE_OUTPUTS, created_vpc_responses, example, make_ctx, ok_json, owned_stack, resolved
from test_modules import template
from dial_install import endpoints, infra, power
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import blocking
from dial_install.runner import Result

EC2 = ("aws", "ec2")
CFN = ("aws", "cloudformation")
VPC = {"VpcId": "vpc-0a1", "OwnerId": "123456789012"}
PRIVATE = ["subnet-prv1", "subnet-prv2"]
NAT = {"DestinationCidrBlock": "0.0.0.0/0", "State": "active", "NatGatewayId": "nat-1"}


def tables():
    return [{**VPC, "RouteTableId": "rtb-1", "Associations": [{"SubnetId": PRIVATE[0]}], "Routes": [NAT]},
            {**VPC, "RouteTableId": "rtb-2", "Associations": [{"Main": True}], "Routes": [NAT]}]


def endpoint(service):
    item = {**VPC, "ServiceName": f"com.amazonaws.us-east-1.{service}", "State": "available", "VpcEndpointId": f"vpce-{service}"}
    if service in endpoints.GATEWAYS:
        return {**item, "VpcEndpointType": "Gateway", "RouteTableIds": ["rtb-1", "rtb-2"]}
    return {**item, "VpcEndpointType": "Interface", "PrivateDnsEnabled": True, "SubnetIds": PRIVATE, "Groups": [{"GroupId": "sg-1"}]}


def owner_endpoints():
    routes = [{"DestinationPrefixListId": f"pl-{s}", "GatewayId": f"vpce-{s}", "State": "active"} for s in endpoints.GATEWAYS]
    prefixes = [{"PrefixListId": f"pl-{s}", "PrefixListName": f"com.amazonaws.us-east-1.{s}"} for s in endpoints.GATEWAYS]
    groups = [{**VPC, "GroupId": "sg-1", "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                                                           "IpRanges": [{"CidrIp": "10.0.0.0/16"}]}]}]
    return {
        **created_vpc_responses(),
        (*EC2, "describe-route-tables"): ok_json({"RouteTables": [{**t, "Routes": routes} for t in tables()]}),
        (*EC2, "describe-prefix-lists"): ok_json({"PrefixLists": prefixes}),
        (*EC2, "describe-vpc-endpoints"): ok_json({"VpcEndpoints": [endpoint(s) for s in endpoints.GATEWAYS + endpoints.INTERFACES]}),
        (*EC2, "describe-security-groups"): ok_json({"SecurityGroups": groups}),
    }


def stack(slot="endpoints", status="UPDATE_COMPLETE"):
    name = f"acme-{slot}"
    return {"StackName": name, "StackId": f"arn:aws:cloudformation:us-east-1:123456789012:stack/{name}/1234",
            "StackStatus": status, "Tags": [{"Key": "dial-install:installation", "Value": "acme"},
                                          {"Key": infra.REVISION_TAG, "Value": "6"}]}


def mixed_endpoints(inventory, owned=()):
    """A VPC without NAT. Its route tables and CloudFormation resources are derived independently."""
    data = owner_endpoints()
    routes = tables()
    for table in routes:
        table["Routes"] = [{"DestinationPrefixListId": "pl-" + e["ServiceName"].split(".")[-1],
                            "GatewayId": e["VpcEndpointId"], "State": "active"}
                           for e in inventory if table["RouteTableId"] in e.get("RouteTableIds", [])]
    data[(*EC2, "describe-route-tables")] = ok_json({"RouteTables": routes})
    data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": inventory})
    if owned:
        names = {**endpoints.INTERFACE_NAMES, **endpoints.GATEWAY_NAMES, "cognito-idp": "CognitoIdp"}
        resources = [{"LogicalResourceId": names[s] + "Endpoint", "PhysicalResourceId": "vpce-" + s,
                      "ResourceType": "AWS::EC2::VPCEndpoint", "ResourceStatus": "CREATE_COMPLETE"} for s in owned]
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [stack()]})
        data[(*CFN, "describe-stack-resources")] = ok_json({"StackResources": resources})
    return data


def deployed_endpoint_responses(customer=()):
    """Completed single-table network/create or two-table existing-vpc with customer endpoints."""
    external = {e["ServiceName"] for e in customer}
    services = [s for s in endpoints.INTERFACES + endpoints.GATEWAYS if endpoint(s)["ServiceName"] not in external]
    inventory = [endpoint(name) for name in services]
    group_id = FAKE_OUTPUTS["network"]["VPCESecurityGroupId"]
    for item in inventory:
        if item["VpcEndpointType"] == "Interface":
            item["Groups"] = [{"GroupId": group_id}]
        elif not customer:
            item["RouteTableIds"] = [FAKE_OUTPUTS["network"]["PrivateRouteTableId"]]
    data = mixed_endpoints([*customer, *inventory], services)
    tables = json.loads(data[(*EC2, "describe-route-tables")].stdout)["RouteTables"]
    groups = []
    if customer:
        groups = json.loads(data[(*EC2, "describe-security-groups")].stdout)["SecurityGroups"]
    else:
        tables = [{**tables[0], "Associations": [{"Main": True}]}]
    rule = {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
            "UserIdGroupPairs": [{"GroupId": FAKE_OUTPUTS["compute"]["ClusterSecurityGroupId"]}]}
    groups.append({**VPC, "GroupId": group_id, "IpPermissions": [rule]})
    return {
        (*EC2, "describe-vpc-endpoints"): data[(*EC2, "describe-vpc-endpoints")],
        (*EC2, "describe-route-tables"): ok_json({"RouteTables": tables}),
        (*EC2, "describe-prefix-lists"): data[(*EC2, "describe-prefix-lists")],
        (*EC2, "describe-security-groups"): ok_json({"SecurityGroups": groups}),
        (*CFN, "describe-stack-resources", "--stack-name", owned_stack("endpoints")["StackId"]):
            data[(*CFN, "describe-stack-resources")],
    }


def existing(responses, managed=True, provider="existing-vpc", **config):
    network = {"provider": provider, "vpc_id": VPC["VpcId"], "subnets": {"private": PRIVATE}, "create_vpc_endpoints": managed}
    ctx = make_ctx(cfg=resolved(network=network, **config), responses=responses)
    return ctx, ctx.modules[0]


def errors(module, ctx):
    return " ".join(f.message for f in blocking(module.check(ctx)))


class NetworkTests(Base):
    def test_two_tables_main_and_explicit_or_one_shared(self):
        for association, expected in (([{"Main": True}], "rtb-1,rtb-2"), ([{"SubnetId": PRIVATE[1]}], "rtb-1,rtb-2"),
                                      ([{"Main": True}, {"SubnetId": PRIVATE[0]}], "rtb-2")):
            with self.subTest(association=association):
                routes = tables()
                routes[1]["Associations"] = association
                if len(association) == 2:
                    routes.pop(0)
                data = created_vpc_responses()
                data[(*EC2, "describe-route-tables")] = ok_json({"RouteTables": routes})
                ctx, network = existing(data)
                self.assertFalse(errors(network, ctx))
                ctx.outputs["network"] = network.finalize_outputs(ctx, {"VPCESecurityGroupId": "sg-1"})
                module = next(m for m in ctx.modules if m.slot == "endpoints")
                self.assertEqual(module.parameters(ctx)["S3RouteTableIds"], expected)
                self.assertEqual(module.parameters(ctx)["DynamoDBRouteTableIds"], expected)
                calls = ctx.cloud.runner.called(*EC2, "describe-route-tables")
                self.assertEqual(len(calls), 1)
                self.assertIn("Name=vpc-id,Values=vpc-0a1", calls[0])
                self.assertFalse(ctx.cloud.runner.writes)

    def test_unconfirmed_or_changing_associations_cannot_use_a_guess(self):
        for associations in ([], [{"Main": True}, {"SubnetId": PRIVATE[1], "AssociationState": {"State": "associating"}}]):
            data = created_vpc_responses()
            routes = tables()
            routes[1]["Associations"] = associations
            data[(*EC2, "describe-route-tables")] = ok_json({"RouteTables": routes})
            ctx, network = existing(data)
            self.assertIn(PRIVATE[1], errors(network, ctx))
            with self.assertRaises(InstallerError):
                network.finalize_outputs(ctx, {})

    def test_access_denied_does_not_become_absent_and_expired_session_can_resume(self):
        for command in ("describe-route-tables", "describe-vpc-endpoints", "describe-vpc-endpoint-services", "describe-subnets"):
            data = created_vpc_responses()
            data[(*EC2, command)] = Result(254, "", "AccessDenied")
            ctx, network = existing(data)
            self.assertIn("AccessDenied", errors(network, ctx))
            self.assertEqual(len(ctx.cloud.runner.called(*EC2, command)), 1)
            self.assertFalse(ctx.cloud.runner.writes)
        data[(*EC2, command)] = Result(254, "", "ExpiredToken")
        ctx, network = existing(data)
        with self.assertRaises(SessionExpired):
            network.check(ctx)

    def test_second_subnet_only_missing_or_broken_default(self):
        for route in ([], [{**NAT, "State": "blackhole"}], [{"State": "active", "DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1"}]):
            data = created_vpc_responses()
            routes = tables()
            routes[1]["Routes"] = route
            data[(*EC2, "describe-route-tables")] = ok_json({"RouteTables": routes})
            ctx, network = existing(data, managed=False)
            self.assertIn(PRIVATE[1], errors(network, ctx))
            self.assertFalse(power.vpc_reaches_aws(ctx)[0])
            self.assertEqual(len(ctx.cloud.runner.called(*EC2, "describe-route-tables")), 1)

    def test_upgrade_with_infra_stops_on_denied_route_read_before_writing(self):
        from test_workflow import UpgradeTests
        raw = example()
        raw["network"] = {"provider": "existing-vpc", "vpc_id": VPC["VpcId"], "subnets": {"private": PRIVATE},
                          "create_vpc_endpoints": True}
        denied = {(*EC2, "describe-route-tables"): Result(254, "", "AccessDenied")}
        with mock.patch("dial_install.config.load", return_value=raw):
            code, output, runner = UpgradeTests().run_upgrade("naya-helm-deployment-2026.11.3", with_infra=True, extra=denied)
        self.assertEqual(code, 1)
        self.assertIn("AccessDenied", output.text)
        self.assertFalse(runner.writes)

    def test_public_placement_requires_internet_gateway_in_each_zone(self):
        data = created_vpc_responses()
        subnets = json.loads(data[(*EC2, "describe-subnets")].stdout)["Subnets"]
        public = [{**s, "SubnetId": f"subnet-pub{i}"} for i, s in enumerate(subnets)]
        data[(*EC2, "describe-subnets")] = ok_json({"Subnets": subnets + public})
        public_table = {**VPC, "RouteTableId": "rtb-pub", "Associations": [{"SubnetId": "subnet-pub0"}],
                        "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "State": "active", "GatewayId": "igw-1"}]}
        data[(*EC2, "describe-route-tables")] = ok_json({"RouteTables": [*tables(), public_table]})
        ctx, network = existing(data)
        ctx.cfg["network"].update(exposure="public", subnets={"private": PRIVATE, "public": ["subnet-pub0", "subnet-pub1"]})
        self.assertIn("subnet-pub1", errors(network, ctx))

    def test_owner_and_zone_checks_apply_to_the_second_subnet(self):
        for field, value in (("AvailableIpAddressCount", 0), ("AvailableIpAddressCount", 8), ("OwnerId", "other"),
                             ("VpcId", "vpc-other"), ("State", "pending")):
            data = created_vpc_responses()
            subnets = json.loads(data[(*EC2, "describe-subnets")].stdout)
            subnets["Subnets"][1][field] = value
            data[(*EC2, "describe-subnets")] = ok_json(subnets)
            ctx, network = existing(data)
            self.assertIn(PRIVATE[1], errors(network, ctx))

    def test_shared_vpc_must_use_network_owner_endpoints(self):
        ctx, network = existing(created_vpc_responses(), provider="shared-vpc")
        ctx.cache["account_id"] = "other"
        self.assertIn("owner", errors(network, ctx))
        ctx, network = existing(created_vpc_responses())
        ctx.cache["account_id"] = "other"
        self.assertIn("another account", errors(network, ctx))
        ctx, network = existing(owner_endpoints(), provider="shared-vpc", managed=False)
        ctx.cache["account_id"] = "other"
        self.assertFalse(errors(network, ctx))
        data = mixed_endpoints([endpoint("sts")])
        ctx, network = existing(data, provider="shared-vpc", managed=False)
        ctx.cache["account_id"] = "other"
        self.assertIn("no active s3 gateway route", errors(network, ctx))
        self.assertFalse(ctx.cloud.runner.called(*CFN))
        self.assertFalse(ctx.cloud.runner.writes)

    def test_external_endpoints_can_replace_default_but_must_work_in_both_zones(self):
        ctx, network = existing(owner_endpoints(), managed=False)
        self.assertFalse(errors(network, ctx))
        for field, value in (("State", "failed"), ("OwnerId", "other"), ("PrivateDnsEnabled", False), ("SubnetIds", PRIVATE[:1])):
            data = owner_endpoints()
            inventory = json.loads(data[(*EC2, "describe-vpc-endpoints")].stdout)
            next(e for e in inventory["VpcEndpoints"] if e["VpcEndpointId"] == "vpce-eks-auth")[field] = value
            data[(*EC2, "describe-vpc-endpoints")] = ok_json(inventory)
            ctx, network = existing(data, managed=False)
            self.assertIn("eks-auth", errors(network, ctx))

    def test_external_second_subnet_gateway_or_https_missing(self):
        data = owner_endpoints()
        groups = json.loads(data[(*EC2, "describe-security-groups")].stdout)
        groups["SecurityGroups"][0]["IpPermissions"][0]["IpRanges"] = [{"CidrIp": "10.0.1.0/24"}]
        data[(*EC2, "describe-security-groups")] = ok_json(groups)
        route_data = json.loads(data[(*EC2, "describe-route-tables")].stdout)
        route_data["RouteTables"][1]["Routes"].pop()
        data[(*EC2, "describe-route-tables")] = ok_json(route_data)
        ctx, network = existing(data, managed=False)
        message = errors(network, ctx)
        self.assertIn(f"HTTPS from {PRIVATE[1]}", message)
        self.assertIn(f"dynamodb gateway route for {PRIVATE[1]}", message)

    def test_external_endpoint_sg_can_reference_the_actual_cluster_sg(self):
        data = owner_endpoints()
        groups = json.loads(data[(*EC2, "describe-security-groups")].stdout)
        groups["SecurityGroups"][0]["IpPermissions"] = [{"IpProtocol": "-1", "UserIdGroupPairs": [{"GroupId": "sg-cluster"}]}]
        data[(*EC2, "describe-security-groups")] = ok_json(groups)
        ctx, network = existing(data, managed=False)
        ctx.outputs.clear()  # preflight outside the VPC
        self.assertIn("does not allow HTTPS", errors(network, ctx))
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [{**stack("compute"), "Outputs": [
            {"OutputKey": "ClusterSecurityGroupId", "OutputValue": "sg-cluster"}]}]})
        ctx, network = existing(data, managed=False)
        ctx.outputs.clear()
        self.assertFalse(errors(network, ctx))
        self.assertTrue(ctx.cloud.runner.called(*CFN, "describe-stacks"))
        self.assertTrue(power.vpc_reaches_aws(ctx)[0])
        self.assertEqual(len(ctx.cloud.runner.called(*EC2, "describe-security-groups")), 1)
        data[(*CFN, "describe-stacks")] = Result(254, "", "CloudFormation unreachable")
        restored, _ = existing(data, managed=False)
        self.assertEqual(restored.outputs["compute"]["ClusterSecurityGroupId"], "sg-cluster")
        self.assertTrue(power.vpc_reaches_aws(restored)[0])
        self.assertFalse(restored.cloud.runner.called(*CFN))

    def test_saml_checks_both_names_and_preserves_customer_cognito_dns(self):
        data = created_vpc_responses()
        identity = {"provider": "cognito-saml", "hosted_ui_domain_prefix": "my-pool"}
        ctx, network = existing(data, identity=identity)
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        warnings = " ".join(f.fix for f in findings)
        self.assertIn("my-pool.auth.us-east-1.amazoncognito.com", warnings)
        self.assertIn("cognito-idp.us-east-1.amazonaws.com", warnings)
        data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": [endpoint("cognito-idp")]})
        for managed, provider in ((True, "existing-vpc"), (False, "existing-vpc"), (False, "shared-vpc")):
            with self.subTest(managed=managed, provider=provider), mock.patch("http.client.HTTPSConnection") as https:
                ctx, network = existing(data, identity=identity, managed=managed, provider=provider)
                https.return_value.getresponse.return_value.status = 403
                findings = network.check(ctx)
                self.assertFalse(blocking(findings))
                self.assertTrue(any(f.level == "warn" and "vpce-cognito-idp" in f.message for f in findings))
                self.assertEqual([c.args[0] for c in https.call_args_list],
                                 ["cognito-idp.us-east-1.amazonaws.com", "my-pool.auth.us-east-1.amazoncognito.com"])
                self.assertEqual(https.return_value.request.call_args_list, [mock.call("HEAD", "/")] * 2)
                self.assertEqual(https.return_value.close.call_count, 2)
                self.assertEqual(sum("HTTP 403" in f.message for f in findings), 2)
                self.assertFalse(ctx.cloud.runner.writes)

    @mock.patch("http.client.HTTPSConnection")
    def test_failed_cognito_probes_are_independent_advisories(self, https):
        ctx, network = existing(mixed_endpoints([endpoint("cognito-idp")]))
        https.return_value.request.side_effect = [socket.gaierror(), ssl.SSLCertVerificationError()]
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        warnings = " ".join(f.message for f in findings if f.level == "warn")
        self.assertIn("cognito-idp.us-east-1.amazonaws.com", warnings)
        self.assertIn("gaierror", warnings)
        self.assertIn("dial-users-123456789012.auth.us-east-1.amazoncognito.com", warnings)
        self.assertIn("SSLCertVerificationError", warnings)
        self.assertEqual(https.return_value.close.call_count, 2)
        self.assertFalse(ctx.cloud.runner.writes)

    @mock.patch("http.client.HTTPSConnection")
    def test_cognito_probes_skip_dry_run_and_reject_an_untrusted_domain(self, https):
        ctx, network = existing(mixed_endpoints([endpoint("cognito-idp")]),
                                identity={"hosted_ui_domain_prefix": "foreign.example/path"})
        ctx.cloud.runner.dry_run = True
        self.assertFalse(errors(network, ctx))
        https.assert_not_called()
        ctx.cloud.runner.dry_run = False
        https.return_value.getresponse.return_value.status = 302
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        self.assertTrue(any("hosted UI prefix" in f.message for f in findings))
        https.assert_called_once_with("cognito-idp.us-east-1.amazonaws.com", timeout=5)

    @mock.patch("http.client.HTTPSConnection")
    def test_disabled_cognito_private_dns_does_not_trigger_warning_or_probes(self, https):
        ctx, network = existing(mixed_endpoints([{**endpoint("cognito-idp"), "PrivateDnsEnabled": False}]))
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        self.assertFalse(any("vpce-cognito-idp" in f.message for f in findings))
        https.assert_not_called()

    def test_checks_private_dns_and_gateway_route_conflicts_before_creation(self):
        for service in ("eks", "s3"):
            data = created_vpc_responses()
            data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": [endpoint(service)]})
            ctx, network = existing(data)
            self.assertIn(service, errors(network, ctx))
        data = owner_endpoints()
        data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": []})
        ctx, network = existing(data)
        self.assertIn("conflicting", errors(network, ctx))
        data = created_vpc_responses()
        data[("aws", "route53", "list-hosted-zones-by-vpc")] = ok_json({"HostedZoneSummaries": [{"Name": "eks.us-east-1.amazonaws.com."}]})
        ctx, network = existing(data)
        self.assertIn("Private hosted zone", errors(network, ctx))

    @mock.patch("http.client.HTTPSConnection")
    def test_stack_ownership_allows_repeat_and_preserves_an_old_cognito_endpoint(self, https):
        services = endpoints.GATEWAYS + endpoints.INTERFACES + ("cognito-idp",)
        inventory = [endpoint(s) for s in services]
        # An older stack only attached the first table. Its own gateways must be updated in place.
        for item in inventory:
            if item["VpcEndpointType"] == "Gateway":
                item["RouteTableIds"] = ["rtb-1"]
        data = mixed_endpoints(inventory, services)
        ctx, network = existing(data)
        self.assertFalse(errors(network, ctx))
        self.assertFalse(errors(network, ctx))
        ctx.outputs["network"] = network.finalize_outputs(ctx, {"VPCESecurityGroupId": "sg-1"})
        module = next(m for m in ctx.modules if m.slot == "endpoints")
        self.assertEqual(module.parameters(ctx)["S3RouteTableIds"], "rtb-1,rtb-2")
        self.assertEqual(module.parameters(ctx)["DynamoDBRouteTableIds"], "rtb-1,rtb-2")
        self.assertEqual(module.parameters(ctx)["KeepCognitoEndpoint"], "true")
        self.assertFalse(ctx.cloud.runner.writes)
        inventory[2]["State"] = "pending"
        data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": inventory})
        ctx, network = existing(data)
        self.assertIn("pending", errors(network, ctx))
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [stack(status="UPDATE_IN_PROGRESS")]})
        ctx, network = existing(data)
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        self.assertFalse(any("Keeping private DNS" in f.message for f in findings))
        https.assert_not_called()
        self.assertFalse(ctx.cloud.runner.called(*CFN, "describe-stack-resources"))
        ctx.outputs["network"] = network.finalize_outputs(ctx, {"VPCESecurityGroupId": "sg-1"})
        inventory[2]["State"] = "available"
        ctx.cloud.runner.responses[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": inventory})
        ctx.cloud.runner.responses[(*CFN, "describe-stacks")] = ok_json({"Stacks": [stack()]})
        module.deploy_phases(ctx)
        self.assertEqual(module.parameters(ctx)["KeepCognitoEndpoint"], "true")
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [{**stack(), "Tags": []}]})
        ctx, network = existing(data)
        self.assertIn("belongs", errors(network, ctx))

    def test_new_network_selects_common_endpoint_zones_and_rechecks_actual_placement(self):
        data = created_vpc_responses()
        services = json.loads(data[(*EC2, "describe-vpc-endpoint-services")].stdout)
        for service in services["ServiceDetails"]:
            service["AvailabilityZones"] = ["us-east-1c", "us-east-1-atl-1a", "us-east-1a"]
        services["ServiceDetails"][0]["AvailabilityZones"].append("us-east-1b")
        data[(*EC2, "describe-vpc-endpoint-services")] = ok_json(services)
        ctx = make_ctx(responses=data)
        network, module = ctx.modules[:2]
        self.assertFalse(errors(module, ctx))
        params = network.parameters(ctx)
        self.assertEqual((params["Subnet1Zone"], params["Subnet2Zone"]), ("us-east-1a", "us-east-1c"))
        tpl = template(network)
        for subnet in ("PrivateSubnet", "PublicSubnet"):
            for index in (1, 2):
                zone = tpl["Resources"][f"{subnet}{index}"]["Properties"]["AvailabilityZone"]
                self.assertEqual(zone["If"][:2], ["UseEndpointZones", {"Ref": f"Subnet{index}Zone"}])
                self.assertEqual(zone["If"][2], {"Select": [index - 1, {"GetAZs": ""}]})
        with self.assertRaisesRegex(InstallerError, "us-east-1b"):
            module.deploy_phases(ctx)
        self.assertFalse(ctx.cloud.runner.writes)
        ctx, network = existing(data)
        self.assertIn("us-east-1b", errors(network, ctx))

    def test_existing_network_keeps_its_subnet_placement_and_no_racing_network_is_reconfigured(self):
        ctx = make_ctx(responses=created_vpc_responses())
        network, module = ctx.modules[:2]
        self.assertFalse(errors(module, ctx))
        outputs = [{"OutputKey": k, "OutputValue": v} for k, v in FAKE_OUTPUTS["network"].items()]
        ctx.cloud.runner.responses[(*CFN, "describe-stacks", "--stack-name", "acme-network")] = ok_json({
            "Stacks": [owned_stack("network", Outputs=outputs)]})
        with self.assertRaisesRegex(InstallerError, "appeared"):
            network.deploy_phases(ctx)
        self.assertFalse(errors(module, ctx))
        self.assertNotIn("Subnet1Zone", network.parameters(ctx))
        self.assertNotIn("Subnet2Zone", network.parameters(ctx))
        self.assertFalse(ctx.cloud.runner.writes)

    def test_existing_vpc_ranges_check_primary_secondary_and_visible_subnet_cidrs(self):
        for source in ("primary", "secondary", "associating", "subnet", "disassociated"):
            with self.subTest(source=source):
                data = created_vpc_responses()
                vpc = {**VPC, "CidrBlock": "10.0.0.0/16"}
                if source == "primary":
                    vpc["CidrBlock"] = "172.20.0.0/16"
                elif source == "subnet":
                    vpc = VPC
                    subnets = json.loads(data[(*EC2, "describe-subnets")].stdout)
                    subnets["Subnets"][1]["CidrBlock"] = "100.96.2.0/24"
                    data[(*EC2, "describe-subnets")] = ok_json(subnets)
                else:
                    state = "associated" if source == "secondary" else source
                    vpc["CidrBlockAssociationSet"] = [{"CidrBlock": "100.96.0.0/16", "CidrBlockState": {"State": state}}]
                data[(*EC2, "describe-vpcs")] = ok_json({"Vpcs": [vpc]})
                ctx, network = existing(data, managed=False, kubernetes={"cni": "cilium"})
                message = errors(network, ctx)
                if source == "disassociated":
                    self.assertFalse(message)
                else:
                    self.assertIn("overlaps", message)
                    self.assertIn("172.20." if source == "primary" else "100.96.", message)
                self.assertFalse(ctx.cloud.runner.writes)

    def test_capacity_includes_initial_workers_but_existing_clusters_do_not_reserve_twice(self):
        cfg = resolved()
        desired = sum(group["desired"] for group in cfg["sizing"]["node_groups"].values())
        reserve = 6 + (desired + 1) // 2
        self.assertEqual(endpoints.required_private_ips(cfg, 3), reserve + 3)
        data = created_vpc_responses()
        subnets = json.loads(data[(*EC2, "describe-subnets")].stdout)
        subnets["Subnets"][0]["AvailableIpAddressCount"] = reserve - 1
        data[(*EC2, "describe-subnets")] = ok_json(subnets)
        ctx, network = existing(data, managed=False)
        self.assertIn("initial workers", errors(network, ctx))
        ctx.cache["existing_cluster"] = {"name": ctx.cluster_name}
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        self.assertTrue(any("VPC CNI pods" in f.fix for f in findings))
        self.assertFalse(ctx.cloud.runner.writes)

    def test_small_new_private_subnets_warn_about_vpc_cni_pod_demand_only(self):
        subnets = {"private": ["10.0.1.0/27", "10.0.2.0/27"], "public": ["10.0.3.0/27", "10.0.4.0/27"]}
        for cni in ("cilium", "vpc-cni"):
            ctx = make_ctx(cfg=resolved(network={"subnet_cidrs": subnets}, kubernetes={"cni": cni}))
            warned = [f for f in ctx.modules[0].check(ctx) if "VPC CNI pods" in f.fix]
            self.assertEqual(len(warned), 2 if cni == "vpc-cni" else 0)

    def test_disabled_mode_detects_prior_stack_and_fails_closed_on_unverified_ownership(self):
        for reply, reason in ((ok_json({"Stacks": [stack()]}), "unmanaged"),
                              (ok_json({"Stacks": [{**stack(), "Tags": []}]}), "belongs"),
                              (Result(254, "", "AccessDenied"), "AccessDenied")):
            with self.subTest(reason=reason):
                ctx, _ = existing({(*CFN, "describe-stacks"): reply}, managed=False)
                failed, = blocking(ctx.modules[1].check(ctx))
                self.assertIn(reason, failed.message)
                if reason == "unmanaged":
                    self.assertIn("create_vpc_endpoints: true", failed.fix)
                self.assertFalse(ctx.cloud.runner.writes)
        ctx, _ = existing(created_vpc_responses(), managed=False)
        self.assertFalse(errors(ctx.modules[1], ctx))

    def test_s3_private_dns_requires_https_even_with_a_gateway_or_nat(self):
        interface = {**endpoint("sts"), "VpcEndpointId": "vpce-s3-interface",
                     "ServiceName": endpoint("s3")["ServiceName"], "Groups": []}
        for managed in (True, False):
            for inbound_only in (True, False):
                with self.subTest(managed=managed, inbound_only=inbound_only):
                    item = {**interface, "DnsOptions": {"PrivateDnsOnlyForInboundResolverEndpoint": inbound_only}}
                    data = owner_endpoints() if managed else created_vpc_responses()
                    inventory = json.loads(data[(*EC2, "describe-vpc-endpoints")].stdout)
                    inventory["VpcEndpoints"].append(item)
                    data[(*EC2, "describe-vpc-endpoints")] = ok_json(inventory)
                    ctx, network = existing(data, managed=managed)
                    message = errors(network, ctx)
                    if inbound_only:
                        self.assertFalse(message)
                    else:
                        self.assertIn("s3 endpoint does not allow HTTPS", message)
                    self.assertFalse(ctx.cloud.runner.writes)

    def test_new_template_and_service_preflight_match(self):
        ctx = make_ctx()
        module = next(m for m in ctx.modules if m.slot == "endpoints")
        tpl = template(module)
        self.assertEqual(module.parameters(ctx)["KeepCognitoEndpoint"], "false")
        services = {}
        for logical, item in tpl["Resources"].items():
            props = item["Properties"]
            name = props["ServiceName"]["Sub"].split("}.")[1]
            services[name] = props["VpcEndpointType"]
            if name in endpoints.GATEWAYS:
                self.assertEqual(logical, endpoints.GATEWAY_NAMES[name] + "Endpoint")
                param = endpoints.GATEWAY_NAMES[name] + "RouteTableIds"
                self.assertEqual(module.parameters(ctx)[param], FAKE_OUTPUTS["network"]["PrivateRouteTableId"])
                self.assertEqual(props["RouteTableIds"], {"Split": [",", {"Ref": param}]})
                self.assertEqual(tpl["Conditions"][item["Condition"]], {"Not": [{"Equals": [{"Ref": param}, ""]}]})
            elif name == "cognito-idp":
                self.assertEqual(logical, "CognitoIdpEndpoint")
                self.assertFalse(props["PrivateDnsEnabled"])
                self.assertEqual(item["Condition"], "HasCognitoEndpoint")
            else:
                self.assertEqual(logical, endpoints.INTERFACE_NAMES[name] + "Endpoint")
                param = "Manage" + endpoints.INTERFACE_NAMES[name]
                self.assertEqual(module.parameters(ctx)[param], "true")
                self.assertEqual(tpl["Conditions"][item["Condition"]], {"Equals": [{"Ref": param}, "true"]})
                self.assertTrue(props["PrivateDnsEnabled"])
                self.assertEqual(props["SubnetIds"], [{"Ref": "PrivateSubnet1Id"}, {"Ref": "PrivateSubnet2Id"}])
        self.assertEqual(set(services), set(endpoints.INTERFACES + endpoints.GATEWAYS + ("cognito-idp",)))
        self.assertTrue({"eks-auth", "license-manager"} <= set(endpoints.INTERFACES))


class MixedEndpointTests(Base):
    def test_blanket_deny_on_customer_endpoint_blocks_before_any_write(self):
        deny = {"Effect": "Deny", "Principal": "*", "Action": "*", "Resource": "*"}
        for managed in (True, False):
            for service in ("sts", "s3"):
                with self.subTest(managed=managed, service=service):
                    policy = json.dumps({"Statement": [deny]})
                    data = mixed_endpoints([{**endpoint(service), "PolicyDocument": policy}])
                    ctx, network = existing(data, managed=managed)
                    self.assertIn("denies all requests", errors(network, ctx))
                    self.assertFalse(ctx.cloud.runner.writes)
        conditional = {**deny, "Condition": {"StringEquals": {"aws:PrincipalOrgID": "o-example"}}}
        self.assertFalse(endpoints._denies_all({"PolicyDocument": {"Statement": conditional}}))

    def plan(self, data):
        ctx, network = existing(data)
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        ctx.outputs["network"] = network.finalize_outputs(ctx, {"VPCESecurityGroupId": "sg-vpce"})
        return ctx, ctx.modules[1], " ".join(f.message for f in findings)

    def test_missing_only_with_customer_s3_sts_and_ecr(self):
        data = mixed_endpoints([endpoint(s) for s in ("s3", "sts", "ecr.api", "ecr.dkr")])
        data[("aws", "route53", "list-hosted-zones-by-vpc")] = ok_json({"HostedZoneSummaries": [
            {"Name": "sts.us-east-1.amazonaws.com.", "Owner": {"OwningService": "vpce.amazonaws.com"}}]})
        ctx, module, details = self.plan(data)
        self.assertIn("sts (vpce-sts)", details)
        self.assertIn("rtb-2 reuse customer vpce-s3", details)
        self.assertIn("rtb-1 create managed gateway", details)
        self.assertEqual(module.deploy_phases(ctx), [{}])
        params = module.parameters(ctx)
        self.assertEqual({k for k, v in params.items() if k.startswith("Manage") and v == "false"},
                         {"ManageSTS", "ManageECRApi", "ManageECRDkr"})
        self.assertEqual(params["S3RouteTableIds"], "")
        self.assertEqual(params["DynamoDBRouteTableIds"], "rtb-1,rtb-2")
        self.assertFalse(any("vpce-" in v for v in params.values()))
        self.assertFalse(ctx.cloud.runner.writes)

    def test_gateway_coverage_is_independent_per_service_and_table(self):
        s3 = {**endpoint("s3"), "RouteTableIds": ["rtb-1", "rtb-unrelated"]}
        db = {**endpoint("dynamodb"), "RouteTableIds": ["rtb-2"]}
        ctx, module, _ = self.plan(mixed_endpoints([s3, db]))
        self.assertEqual(module.parameters(ctx)["S3RouteTableIds"], "rtb-2")
        self.assertEqual(module.parameters(ctx)["DynamoDBRouteTableIds"], "rtb-1")

        own = {**endpoint("s3"), "RouteTableIds": ["rtb-2"]}
        external = {**s3, "VpcEndpointId": "vpce-customer"}
        data = mixed_endpoints([own, external, db, endpoint("eks"), endpoint("sts")], ("s3", "eks"))
        ctx, module, details = self.plan(data)
        self.assertIn("rtb-1 reuse customer vpce-customer", details)
        self.assertIn("rtb-2 keep managed vpce-s3", details)
        self.assertEqual(module.deploy_phases(ctx), [{}])
        self.assertEqual(module.parameters(ctx)["S3RouteTableIds"], "rtb-2")
        self.assertEqual(module.parameters(ctx)["ManageEKS"], "true")
        self.assertEqual(module.parameters(ctx)["ManageSTS"], "false")
        self.assertIn(stack()["StackId"], ctx.cloud.runner.called(*CFN, "describe-stack-resources")[0])

    def test_external_interfaces_use_availability_zones_and_save_subnet_ips(self):
        data = mixed_endpoints([{**endpoint("sts"), "SubnetIds": ["subnet-third", PRIVATE[1]]}])
        subnets = json.loads(data[(*EC2, "describe-subnets")].stdout)["Subnets"]
        subnets += [{**subnets[0], "SubnetId": "subnet-third"}]
        subnets[0]["AvailableIpAddressCount"] = endpoints.required_private_ips(resolved(), len(endpoints.INTERFACES) - 1)
        data[(*EC2, "describe-subnets")] = ok_json({"Subnets": subnets})
        ctx, module, _ = self.plan(data)
        self.assertEqual(module.parameters(ctx)["ManageSTS"], "false")
        data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": []})
        ctx, network = existing(data)
        self.assertIn("too few free IP", errors(network, ctx))

    def test_new_interfaces_must_leave_space_for_a_new_cluster_in_both_subnets(self):
        reserve = endpoints.required_private_ips(resolved(), 0)
        for remaining in (0, 5, 6, reserve - 1, reserve):
            data = mixed_endpoints([endpoint("sts")])
            subnets = json.loads(data[(*EC2, "describe-subnets")].stdout)["Subnets"]
            subnets[1]["AvailableIpAddressCount"] = len(endpoints.INTERFACES) - 1 + remaining
            data[(*EC2, "describe-subnets")] = ok_json({"Subnets": subnets})
            ctx, network = existing(data)
            with self.subTest(remaining=remaining):
                self.assertEqual("new EKS cluster" in errors(network, ctx), remaining < reserve)
                self.assertFalse(ctx.cloud.runner.writes)
            data[("aws", "eks", "describe-cluster")] = ok_json({"cluster": {"name": "acme-cluster"}})
            ctx, network = existing(data)
            self.assertFalse(errors(network, ctx))

    def test_unusable_dns_and_gateway_paths_do_not_trigger_duplicate_creation(self):
        invalid = [
            ([{**endpoint("sts"), "State": "pending"}], "pending"),
            ([{**endpoint("sts"), "OwnerId": "other"}], "unexpected owner"),
            ([{**endpoint("sts"), "SubnetIds": PRIVATE[:1]}], "does not cover"),
            ([{**endpoint("sts"), "Groups": []}], "does not allow HTTPS"),
            ([{**endpoint("sts"), "VpcEndpointType": "Gateway"}], "sts"),
            ([endpoint("sts"), {**endpoint("sts"), "VpcEndpointId": "vpce-other"}], "Multiple"),
            ([{**endpoint("s3"), "State": "pending"}], "s3 gateway route"),
            ([{**endpoint("s3"), "OwnerId": "other"}], "s3 gateway route"),
            ([endpoint("s3"), {**endpoint("s3"), "VpcEndpointId": "vpce-other"}], "s3 gateway route"),
        ]
        for inventory, expected in invalid:
            with self.subTest(inventory=inventory):
                ctx, network = existing(mixed_endpoints(inventory))
                self.assertIn(expected, errors(network, ctx))
                self.assertFalse(ctx.cloud.runner.writes)
        data = mixed_endpoints([endpoint("sts")])
        data[(*EC2, "describe-security-groups")] = Result(254, "", "AccessDenied")
        ctx, network = existing(data)
        self.assertIn("AccessDenied", errors(network, ctx))

    def test_private_dns_off_and_disjoint_routes_do_not_count_as_coverage(self):
        data = mixed_endpoints([{**endpoint("eks"), "PrivateDnsEnabled": False},
                                {**endpoint("s3"), "RouteTableIds": ["rtb-unrelated"]}])
        ctx, module, details = self.plan(data)
        self.assertIn("without private DNS", details)
        self.assertEqual(module.parameters(ctx)["ManageEKS"], "true")
        self.assertEqual(module.parameters(ctx)["S3RouteTableIds"], "rtb-1,rtb-2")
        self.assertFalse(ctx.cloud.runner.called(*EC2, "describe-security-groups"))

    def test_external_paths_cannot_remove_or_replace_owned_resources(self):
        for inventory in ([], [{**endpoint("eks"), "ServiceName": endpoint("sts")["ServiceName"]}],
                          [{**endpoint("eks"), "PrivateDnsEnabled": False}]):
            ctx, network = existing(mixed_endpoints(inventory, ("eks",)))
            self.assertTrue(errors(network, ctx))
        ctx, network = existing(mixed_endpoints([{**endpoint("s3"), "RouteTableIds": ["rtb-other"]},
                                                {**endpoint("s3"), "VpcEndpointId": "vpce-customer"}], ("s3",)))
        self.assertIn("Cannot safely remove", errors(network, ctx))
        self.assertFalse(ctx.cloud.runner.writes)

    def test_refresh_stops_changes_in_route_associations_dns_and_access_before_endpoint_write(self):
        for change, expected in (("table", "route tables changed"), ("service", "coverage changed"),
                                 ("security", "does not allow HTTPS")):
            with self.subTest(change=change):
                ctx, module, _ = self.plan(mixed_endpoints([endpoint("sts")]))
                answers = ctx.cloud.runner.responses
                if change == "table":
                    routes = tables()
                    routes[1]["RouteTableId"] = "rtb-new"
                    answers[(*EC2, "describe-route-tables")] = ok_json({"RouteTables": routes})
                elif change == "service":
                    answers[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": [endpoint("sts"), endpoint("eks")]})
                else:
                    answers[(*EC2, "describe-security-groups")] = ok_json({"SecurityGroups": []})
                with self.assertRaisesRegex(InstallerError, expected):
                    module.deploy_phases(ctx)
                self.assertFalse(ctx.cloud.runner.writes)

    def test_interrupted_endpoint_update_is_rechecked_before_writing_the_network_stack(self):
        for change, reason in (("table", "route tables changed"), ("dns", "Private hosted zone")):
            with self.subTest(change=change):
                data = mixed_endpoints([endpoint("sts")], ("sts",))
                describe = (*CFN, "describe-stacks")
                data[(*describe, "--stack-name", "acme-endpoints")] = ok_json({"Stacks": [stack(status="UPDATE_IN_PROGRESS")]})
                data[describe] = Result(254, "", "ValidationError: Stack does not exist")
                ctx, network = existing(data)
                self.assertFalse(errors(network, ctx))
                answers = ctx.cloud.runner.responses
                answers[(*describe, "--stack-name", "acme-endpoints")] = ok_json({"Stacks": [stack()]})
                if change == "table":
                    routes = tables()
                    routes[1]["RouteTableId"] = "rtb-new"
                    answers[(*EC2, "describe-route-tables")] = ok_json({"RouteTables": routes})
                else:
                    answers[("aws", "route53", "list-hosted-zones-by-vpc")] = ok_json({
                        "HostedZoneSummaries": [{"Name": "eks.us-east-1.amazonaws.com."}]})
                with self.assertRaisesRegex(InstallerError, reason):
                    infra.deploy(ctx, [network, ctx.modules[1]], lambda _: None)
                self.assertFalse(ctx.cloud.runner.writes)

    def test_no_endpoint_stack_needed_when_all_services_are_external(self):
        ctx, module, _ = self.plan(owner_endpoints())
        self.assertTrue(endpoints.fully_external(ctx))
        self.assertEqual(infra.planned_action(ctx, module), "skip")
        infra.deploy(ctx, [module], lambda _: None)
        self.assertEqual(ctx.outputs["endpoints"], {})
        self.assertFalse(ctx.cloud.runner.writes)
        data = owner_endpoints()
        data[(*CFN, "describe-stacks", "--stack-name", "acme-network")] = ok_json({"Stacks": [stack("network")]})
        fresh, network = existing(data)
        self.assertEqual(infra.deployed_revision(fresh, [network, module]), 6)
        fresh.cache.pop("endpoint_plan")
        infra.load_outputs(fresh, [module])
        self.assertEqual(fresh.outputs["endpoints"], {})
        self.assertFalse(fresh.cloud.runner.writes)

    def test_status_explains_why_an_all_customer_vpc_has_no_endpoint_stack(self):
        from test_workflow import Capture, aws_fakes, cluster_fakes, options
        from dial_install import workflow
        from dial_install.runner import FakeRunner

        raw = example()
        raw["network"] = {"provider": "existing-vpc", "vpc_id": VPC["VpcId"],
                          "subnets": {"private": PRIVATE}, "create_vpc_endpoints": True}
        runner = FakeRunner({**aws_fakes(), **cluster_fakes(), **owner_endpoints()})
        say = Capture()
        with mock.patch.object(workflow.config, "load", return_value=raw):
            self.assertEqual(workflow.cmd_status(options(), runner, say), 0)
        self.assertIn("customer endpoints cover all services (no stack required)", say.text)

    def test_incomplete_customer_network_still_requires_the_stack_on_load(self):
        ctx, _ = existing(mixed_endpoints([endpoint("s3")]))
        with self.assertRaisesRegex(InstallerError, "acme-endpoints"):
            infra.load_outputs(ctx, [ctx.modules[1]])
        self.assertFalse(ctx.cloud.runner.writes)

    def test_deploy_and_update_do_not_submit_customer_resources(self):
        external = [endpoint("sts"), endpoint("s3"), {**endpoint("dynamodb"), "RouteTableIds": ["rtb-2"]}]
        for owned in ((), ("eks", "dynamodb")):
            with self.subTest(owned=owned):
                inventory = [{**e, "VpcEndpointId": e["VpcEndpointId"] + "-customer"} for e in external]
                if owned:
                    inventory.extend([endpoint("eks"), {**endpoint("dynamodb"), "RouteTableIds": ["rtb-1"]}])
                ctx, module, _ = self.plan(mixed_endpoints(inventory, owned))
                runner = ctx.cloud.runner

                def deploy(argv):
                    runner.responses[(*CFN, "describe-stacks")] = ok_json({"Stacks": [stack()]})
                    return Result(0)

                runner.responses[(*CFN, "deploy")] = deploy
                self.assertEqual(infra.planned_action(ctx, module), "update" if owned else "create")
                infra.deploy(ctx, [module], lambda _: None)
                self.assertEqual(len(runner.writes), 1)
                self.assertEqual(runner.writes[0][:5], [*CFN, "deploy", "--stack-name", "acme-endpoints"])
                for param in ("ManageSTS=false", "ManageEKS=true", "S3RouteTableIds=", "DynamoDBRouteTableIds=rtb-1"):
                    self.assertIn(param, runner.writes[0])
                self.assertNotIn("-customer", " ".join(runner.writes[0]))

    def test_installer_created_vpcs_still_reject_foreign_endpoints(self):
        data = created_vpc_responses()
        data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": [endpoint("sts")]})
        ctx = make_ctx(responses=data)
        with self.assertRaisesRegex(InstallerError, "conflicts"):
            ctx.modules[1].deploy_phases(ctx)
        self.assertFalse(ctx.cloud.runner.writes)

    def test_after_compute_checks_real_groups_placement_and_gateway_coverage(self):
        for change, reason in (("ok", ""), ("zone", "does not cover"), ("denied", "AccessDenied"),
                               ("ingress", "does not allow HTTPS"), ("missing", "ownership"),
                               ("gateway", "gateway routes")):
            with self.subTest(change=change):
                ctx = make_ctx(responses=created_vpc_responses())
                ctx.modules[1].deploy_phases(ctx)
                answers = ctx.cloud.runner.responses
                answers.update(deployed_endpoint_responses())
                answers[(*CFN, "describe-stacks")] = ok_json({"Stacks": [owned_stack("endpoints")]})
                inventory = json.loads(answers[(*EC2, "describe-vpc-endpoints")].stdout)
                if change == "zone":
                    inventory["VpcEndpoints"][0]["SubnetIds"] = PRIVATE[:1]
                elif change == "denied":
                    answers[(*EC2, "describe-security-groups")] = Result(254, "", "AccessDenied")
                elif change == "ingress":
                    ctx.outputs["compute"]["ClusterSecurityGroupId"] = "sg-other"
                elif change == "missing":
                    inventory["VpcEndpoints"].pop(0)
                    resources = (*CFN, "describe-stack-resources", "--stack-name", owned_stack("endpoints")["StackId"])
                    rows = json.loads(answers[resources].stdout)["StackResources"]
                    answers[resources] = ok_json({"StackResources": rows[1:]})
                elif change == "gateway":
                    inventory["VpcEndpoints"][-1]["RouteTableIds"] = []
                    route_data = json.loads(answers[(*EC2, "describe-route-tables")].stdout)
                    route_data["RouteTables"][0]["Routes"].pop()
                    answers[(*EC2, "describe-route-tables")] = ok_json(route_data)
                answers[(*EC2, "describe-vpc-endpoints")] = ok_json(inventory)
                if reason:
                    with self.assertRaisesRegex(InstallerError, reason):
                        endpoints.verify_deployed(ctx)
                else:
                    endpoints.verify_deployed(ctx)
                    self.assertTrue(ctx.cloud.runner.called(*EC2, "describe-security-groups"))
                self.assertFalse(ctx.cloud.runner.writes)

    @mock.patch("http.client.HTTPSConnection")
    def test_after_compute_preserves_customer_paths_and_uses_exact_managed_group(self, https):
        https.return_value.getresponse.return_value.status = 404
        customer = [endpoint(s) for s in ("sts", "ecr.api", "ecr.dkr", "s3", "cognito-idp")]
        ctx, _, _ = self.plan(mixed_endpoints(customer))
        self.assertEqual(ctx.cache["endpoint_plan"].reused["cognito-idp"], "vpce-cognito-idp")
        self.assertEqual(ctx.modules[1].parameters(ctx)["KeepCognitoEndpoint"], "false")
        answers = ctx.cloud.runner.responses
        answers.update(deployed_endpoint_responses(customer))
        answers[(*CFN, "describe-stacks")] = ok_json({"Stacks": [owned_stack("endpoints")]})
        endpoints.verify_deployed(ctx)
        inventory = json.loads(answers[(*EC2, "describe-vpc-endpoints")].stdout)
        next(e for e in inventory["VpcEndpoints"] if e["VpcEndpointId"] == "vpce-eks")["Groups"] = [{"GroupId": "sg-1"}]
        answers[(*EC2, "describe-vpc-endpoints")] = ok_json(inventory)
        with self.assertRaisesRegex(InstallerError, "planned subnets and security group"):
            endpoints.verify_deployed(ctx)
        self.assertFalse(ctx.cloud.runner.writes)

    def test_no_endpoint_readback_during_dry_run_or_without_infrastructure_phase(self):
        ctx = make_ctx()
        endpoints.verify_deployed(ctx)
        self.assertFalse(ctx.cloud.runner.calls)
        ctx, _, _ = self.plan(owner_endpoints())
        ctx.cloud.runner.dry_run = True
        before = list(ctx.cloud.runner.calls)
        endpoints.verify_deployed(ctx)
        self.assertEqual(ctx.cloud.runner.calls, before)
