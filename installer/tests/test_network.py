"""Read-only EC2 checks and the parameters handed from network to endpoints."""

import json
from unittest import mock

from helpers import Base, FAKE_OUTPUTS, created_vpc_responses, example, make_ctx, ok_json, resolved
from test_modules import template
from dial_install import endpoints, power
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
                self.assertEqual(module.parameters(ctx)["PrivateRouteTableIds"], expected)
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
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [{"Outputs": [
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

    def test_saml_checks_both_names_and_rejects_intercepting_cognito_dns(self):
        data = created_vpc_responses()
        identity = {"provider": "cognito-saml", "hosted_ui_domain_prefix": "my-pool"}
        ctx, network = existing(data, identity=identity)
        findings = network.check(ctx)
        self.assertFalse(blocking(findings))
        warnings = " ".join(f.fix for f in findings)
        self.assertIn("my-pool.auth.us-east-1.amazoncognito.com", warnings)
        self.assertIn("cognito-idp.us-east-1.amazonaws.com", warnings)
        data[(*EC2, "describe-vpc-endpoints")] = ok_json({"VpcEndpoints": [endpoint("cognito-idp")]})
        ctx, network = existing(data, identity=identity, managed=False)
        self.assertIn("cognito-idp", errors(network, ctx))

    def test_checks_private_dns_and_gateway_route_conflicts_before_creation(self):
        for service in ("eks", "cognito-idp", "s3"):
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

    def test_stack_ownership_allows_repeat_and_preserves_an_old_cognito_endpoint(self):
        data = owner_endpoints()
        inventory = json.loads(data[(*EC2, "describe-vpc-endpoints")].stdout)
        inventory["VpcEndpoints"].append(endpoint("cognito-idp"))
        # An older stack only attached the first table. Its own gateways must be updated in place.
        for item in inventory["VpcEndpoints"]:
            if item["VpcEndpointType"] == "Gateway":
                item["RouteTableIds"] = ["rtb-1"]
        old = json.loads(data[(*EC2, "describe-route-tables")].stdout)
        old["RouteTables"][1]["Routes"] = []
        data[(*EC2, "describe-route-tables")] = ok_json(old)
        data[(*EC2, "describe-vpc-endpoints")] = ok_json(inventory)
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [{"StackStatus": "UPDATE_COMPLETE", "Tags": [
            {"Key": "dial-install:installation", "Value": "acme"}]}]})
        resources = [{"LogicalResourceId": "CognitoIdpEndpoint" if e["VpcEndpointId"] == "vpce-cognito-idp" else e["VpcEndpointId"],
                      "PhysicalResourceId": e["VpcEndpointId"], "ResourceType": "AWS::EC2::VPCEndpoint", "ResourceStatus": "CREATE_COMPLETE"}
                     for e in inventory["VpcEndpoints"]]
        data[(*CFN, "describe-stack-resources")] = ok_json({"StackResources": resources})
        ctx, network = existing(data)
        self.assertFalse(errors(network, ctx))
        self.assertFalse(errors(network, ctx))
        ctx.outputs["network"] = network.finalize_outputs(ctx, {"VPCESecurityGroupId": "sg-1"})
        module = next(m for m in ctx.modules if m.slot == "endpoints")
        self.assertEqual(module.parameters(ctx)["PrivateRouteTableIds"], "rtb-1,rtb-2")
        self.assertEqual(module.parameters(ctx)["KeepCognitoEndpoint"], "true")
        self.assertFalse(ctx.cloud.runner.writes)
        inventory["VpcEndpoints"][2]["State"] = "pending"
        data[(*EC2, "describe-vpc-endpoints")] = ok_json(inventory)
        ctx, network = existing(data)
        self.assertIn("pending", errors(network, ctx))
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [{"StackStatus": "UPDATE_IN_PROGRESS", "Tags": [
            {"Key": "dial-install:installation", "Value": "acme"}]}]})
        ctx, network = existing(data)
        self.assertFalse(errors(network, ctx))
        self.assertFalse(ctx.cloud.runner.called(*CFN, "describe-stack-resources"))
        ctx.outputs["network"] = network.finalize_outputs(ctx, {"VPCESecurityGroupId": "sg-1"})
        inventory["VpcEndpoints"][2]["State"] = "available"
        ctx.cloud.runner.responses[(*EC2, "describe-vpc-endpoints")] = ok_json(inventory)
        ctx.cloud.runner.responses[(*CFN, "describe-stacks")] = ok_json({"Stacks": [{"StackStatus": "UPDATE_COMPLETE", "Tags": [
            {"Key": "dial-install:installation", "Value": "acme"}]}]})
        module.deploy_phases(ctx)
        self.assertEqual(module.parameters(ctx)["KeepCognitoEndpoint"], "true")
        data[(*CFN, "describe-stacks")] = ok_json({"Stacks": [{"StackStatus": "CREATE_COMPLETE", "Tags": []}]})
        ctx, network = existing(data)
        self.assertIn("belongs", errors(network, ctx))

    def test_created_network_checks_both_real_zones_after_getazs(self):
        data = created_vpc_responses()
        services = json.loads(data[(*EC2, "describe-vpc-endpoint-services")].stdout)
        for service in services["ServiceDetails"]:
            service["AvailabilityZones"] = ["us-east-1a", "us-east-1c"]
        data[(*EC2, "describe-vpc-endpoint-services")] = ok_json(services)
        ctx = make_ctx(responses=data)
        module = next(m for m in ctx.modules if m.slot == "endpoints")
        self.assertFalse(errors(module, ctx))
        with self.assertRaisesRegex(InstallerError, "us-east-1b"):
            module.deploy_phases(ctx)
        self.assertFalse(ctx.cloud.runner.writes)
        ctx, network = existing(data)
        self.assertIn("us-east-1b", errors(network, ctx))

    def test_new_template_and_service_preflight_match(self):
        ctx = make_ctx()
        module = next(m for m in ctx.modules if m.slot == "endpoints")
        tpl = template(module)
        self.assertEqual(tpl["Parameters"]["PrivateRouteTableIds"]["Type"], "CommaDelimitedList")
        self.assertEqual(module.parameters(ctx)["KeepCognitoEndpoint"], "false")
        self.assertEqual(module.parameters(ctx)["PrivateRouteTableIds"], FAKE_OUTPUTS["network"]["PrivateRouteTableId"])
        services = {}
        for item in tpl["Resources"].values():
            props = item["Properties"]
            name = props["ServiceName"]["Sub"].split("}.")[1]
            services[name] = props["VpcEndpointType"]
            if name in endpoints.GATEWAYS:
                self.assertEqual(props["RouteTableIds"], {"Ref": "PrivateRouteTableIds"})
            elif name == "cognito-idp":
                self.assertFalse(props["PrivateDnsEnabled"])
                self.assertEqual(item["Condition"], "HasCognitoEndpoint")
            else:
                self.assertTrue(props["PrivateDnsEnabled"])
                self.assertEqual(props["SubnetIds"], [{"Ref": "PrivateSubnet1Id"}, {"Ref": "PrivateSubnet2Id"}])
        self.assertEqual(set(services), set(endpoints.INTERFACES + endpoints.GATEWAYS + ("cognito-idp",)))
        self.assertTrue({"eks-auth", "license-manager"} <= set(endpoints.INTERFACES))
