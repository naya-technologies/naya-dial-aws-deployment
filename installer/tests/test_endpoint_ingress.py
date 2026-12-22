"""The EKS control plane must grant workers access to managed endpoints before they start."""

from helpers import Base, example, make_ctx, ok_json, resolved
from test_modules import template
from dial_install import endpoints, infra
from dial_install.errors import InstallerError
from dial_install.runner import Result


DESCRIBE = ("aws", "cloudformation", "describe-stacks", "--stack-name")
MISSING = Result(254, "", "ValidationError: Stack does not exist")


def stack(status="CREATE_COMPLETE", cluster="sg-cluster", slot="compute", **parameters):
    return ok_json({"Stacks": [{
        "StackName": f"corp-{slot}", "StackId": f"arn:aws:cloudformation:il-central-1:123456789012:stack/corp-{slot}/1234",
        "Tags": [{"Key": "dial-install:installation", "Value": "corp"}, {"Key": infra.REVISION_TAG, "Value": "6"}],
        "StackStatus": status,
        "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()],
        "Outputs": [{"OutputKey": "ClusterSecurityGroupId", "OutputValue": cluster}],
    }]})


def installation(compute=MISSING, links=MISSING, *, managed=True, cni="vpc-cni"):
    cfg = resolved(example("full"), network={"provider": "existing-vpc", "create_vpc_endpoints": managed},
                   kubernetes={"cni": cni})
    ctx = make_ctx(cfg=cfg, responses={(*DESCRIBE, f"{cfg['name']}-compute"): compute,
                                      (*DESCRIBE, f"{cfg['name']}-links"): links})
    slots = {m.slot: m for m in ctx.modules}
    return ctx, slots["compute"], slots["links"]


class EndpointIngressTests(Base):
    def test_every_node_group_waits_for_bootstrap_with_the_eks_group_rule(self):
        ctx, compute, links = installation()
        phases = compute.deploy_phases(ctx)
        self.assertEqual(phases, [{"parameters": {"Phase": p, "VPCESecurityGroupId": "sg-vpce"}}
                                  for p in ("bootstrap", "final")])
        tpl = template(compute)
        self.assertEqual(tpl["Conditions"]["DeployNodes"], {"Equals": [{"Ref": "Phase"}, "final"]})
        nodes = {key: spec for key, spec in tpl["Resources"].items() if spec["Type"] == "AWS::EKS::Nodegroup"}
        self.assertEqual(set(nodes), {"CoreNodeGroup", "DynamicNodeGroup", "SystemNodeGroup"})
        self.assertTrue(all(spec["Condition"] == "DeployNodes" for spec in nodes.values()))
        rule = tpl["Resources"]["EndpointIngressFromCluster"]
        self.assertEqual(rule["Type"], "AWS::EC2::SecurityGroupIngress")
        self.assertEqual(rule["Properties"], {
            "GroupId": {"Ref": "VPCESecurityGroupId"}, "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
            "SourceSecurityGroupId": {"GetAtt": "EKSCluster.ClusterSecurityGroupId"},
        })
        for template_doc in (tpl, template(links)):
            self.assertEqual(template_doc["Parameters"]["VPCESecurityGroupId"]["Default"], "")
            condition = template_doc["Resources"]["EndpointIngressFromCluster"]["Condition"]
            self.assertEqual(template_doc["Conditions"][condition], {"Not": [{"Equals": [{"Ref": "VPCESecurityGroupId"}, ""]}]})
        self.assertNotIn("VPCESecurityGroupId", links.parameters(ctx))

    def test_failed_ingress_stops_before_final_or_links(self):
        ctx, compute, links = installation()
        ctx.cloud.runner.responses[("aws", "cloudformation", "deploy")] = Result(254, "", "ingress failed")
        with self.assertRaisesRegex(InstallerError, "ingress failed"):
            infra.deploy(ctx, [compute, links], lambda _: None)
        self.assertEqual(len(ctx.cloud.runner.writes), 1)
        self.assertIn("Phase=bootstrap", ctx.cloud.runner.writes[0])
        self.assertIn("VPCESecurityGroupId=sg-vpce", ctx.cloud.runner.writes[0])

    def test_bootstrap_resume_and_final_repeat_for_both_cnis(self):
        for cni in ("vpc-cni", "cilium"):
            with self.subTest(cni=cni):
                ctx, compute, _ = installation(stack(Phase="bootstrap"), cni=cni)
                phases = compute.deploy_phases(ctx)
                self.assertEqual([p["parameters"]["Phase"] for p in phases], ["bootstrap", "final"])
                self.assertNotIn("after", phases[0])  # Cilium runs in its own resumable step before final.
                self.assertTrue(all(p["parameters"]["VPCESecurityGroupId"] == "sg-vpce" for p in phases))
                ctx, compute, _ = installation(stack(Phase="final"), stack(slot="links", VPCESecurityGroupId=""), cni=cni)
                self.assertEqual(compute.deploy_phases(ctx), [phases[-1]])

    def test_legacy_links_keeps_rule_and_alb_without_duplication(self):
        old = stack(slot="links", VPCESecurityGroupId="sg-vpce", ClusterSecurityGroupId="sg-cluster")
        for existing in (stack(), stack(Phase="final")):
            ctx, compute, links = installation(existing, old)
            self.assertEqual(compute.deploy_phases(ctx), [{"parameters": {"Phase": "final"}}])
            self.assertEqual(links.parameters(ctx), {"ALBSecurityGroupId": "sg-alb", "ClusterSecurityGroupId": "sg-cluster"})
            resources = template(links)["Resources"]
            self.assertEqual(resources["EndpointIngressFromCluster"]["Properties"]["SourceSecurityGroupId"],
                             {"Ref": "ClusterSecurityGroupId"})
            for name in ("ClusterIngressFromALB", "ALBEgressToCluster"):
                self.assertNotIn("Condition", resources[name])

    def test_external_endpoints_do_not_create_an_ingress_rule(self):
        ctx, compute, links = installation(managed=False)
        self.assertEqual(compute.deploy_phases(ctx), [{"parameters": {"Phase": "final"}}])
        self.assertNotIn("VPCESecurityGroupId", links.parameters(ctx))
        self.assertNotIn("VPCESecurityGroupId", compute.parameters(ctx))
        self.assertEqual(ctx.cloud.runner.calls, [])

    def test_gateway_only_deployment_needs_no_managed_interface_ingress(self):
        ctx, compute, _ = installation()
        reused = {s: f"vpce-{s}" for s in endpoints.INTERFACES}
        ctx.cache["endpoint_plan"] = endpoints.EndpointPlan({}, reused, {s: {"rtb-1": None} for s in endpoints.GATEWAYS})
        self.assertEqual(compute.deploy_phases(ctx), [{"parameters": {"Phase": "final"}}])
        self.assertFalse(ctx.cloud.runner.calls)

    def test_ambiguous_ownership_or_unreadable_stack_stops_deploy(self):
        denied = Result(254, "", "AccessDenied")
        for current, links in ((denied, MISSING), (MISSING, denied), (ok_json({"Stacks": []}), MISSING),
                               (Result(0, ""), MISSING), (stack(Phase="invalid"), MISSING),
                               (Result(254, "", "Profile does not exist"), MISSING),
                               (stack(), stack(slot="links", VPCESecurityGroupId="sg-vpce", ClusterSecurityGroupId="sg-other")),
                               (stack(), stack(slot="links", VPCESecurityGroupId="sg-other", ClusterSecurityGroupId="sg-cluster"))):
            ctx, compute, _ = installation(current, links)
            with self.assertRaises(InstallerError):
                compute.deploy_phases(ctx)
            self.assertEqual(ctx.cloud.runner.writes, [])

    def test_in_flight_final_update_never_reverts_to_bootstrap(self):
        responses = iter([stack(status="UPDATE_IN_PROGRESS", Phase="bootstrap"),
                          stack(status="UPDATE_COMPLETE", Phase="final"), stack(Phase="final")])
        ctx, compute, _ = installation(lambda _: next(responses))
        self.assertEqual([p["parameters"]["Phase"] for p in compute.deploy_phases(ctx)], ["final"])
