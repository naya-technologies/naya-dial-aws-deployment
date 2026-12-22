"""Cluster add-ons that must exist before the DIAL chart is installed.

Every step is idempotent: `apply` can be re-run, and `upgrade` skips this file.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Callable

import yaml

from . import ROOT, charts, cilium, mirror, tools
from .values import placeholders
from . import screen
from .context import Context
from .errors import CommandError, InstallerError

ISTIO_NAMESPACE = "istio-system"
KNATIVE_NAMESPACE = "knative-serving"


class Bootstrap:
    def __init__(self, ctx: Context, say: Callable[[str], None]) -> None:
        self.ctx = ctx
        self.cloud = ctx.cloud
        self.say = say
        self.namespace = ctx.release["helm_release"]["namespace"]

    # ---- entry point ------------------------------------------------------
    def run(self) -> None:
        self.images = mirror.cluster_images(self.ctx)
        # Access is granted by the confirmed outside step, never by a new VPC shell.
        self.connect()
        self.pin_coredns()
        self.cluster_autoscaler()
        self.cluster_base()
        screen.step(self.say, "mesh")
        self.knative_with_istio()

    def grant_caller(self) -> None:
        """Cluster admin for the configured admins and for whoever runs the installer (also used by the outside part)."""
        caller = None if self.cloud.runner.dry_run else self.ctx.caller_principal()
        self.grant_access(list(dict.fromkeys([*self.ctx.cfg["kubernetes"]["admin_arns"], *([caller] if caller else [])])))

    # ---- steps ------------------------------------------------------------
    def connect(self) -> None:
        self.say("  Connecting kubectl to the cluster")
        self.cloud.aws("eks", "update-kubeconfig", "--name", self.ctx.cluster_name,
                       "--alias", self.cloud.kube_context, write=True)
        if self.cloud.runner.dry_run:
            return
        self.cloud.kubectl("wait", "--for=condition=Ready", "node", "--all", "--timeout=600s")
        if self.ctx.cfg["kubernetes"]["cni"] == "cilium" and not self.ctx.cfg.get("adopt"):
            for resource in ("daemonset/cilium", "deployment/cilium-operator"):
                self.cloud.kubectl("-n", "kube-system", "rollout", "status", resource, "--timeout=300s")

    def grant_access(self, principals: list[str]) -> None:
        """Give IAM users/roles cluster-admin through EKS access entries (idempotent)."""
        granted = []
        for arn in principals:
            self.say(f"  Granting cluster-admin to {arn}")
            created = self.cloud.aws("eks", "create-access-entry", "--cluster-name", self.ctx.cluster_name,
                                     "--principal-arn", arn, write=True, check=False)
            previous = "\nAlready granted cluster-admin in this run: " + ", ".join(granted) if granted else ""
            if created.returncode != 0 and "ResourceInUseException" not in created.stderr:
                raise InstallerError(f"Could not create an access entry for {arn}", created.stderr.strip() + previous)
            result = self.cloud.aws("eks", "associate-access-policy", "--cluster-name", self.ctx.cluster_name,
                                    "--principal-arn", arn,
                                    "--policy-arn", "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy",
                                    "--access-scope", "type=cluster", write=True, check=False)
            if result.returncode != 0:
                raise InstallerError(f"EKS access entry exists for {arn}, but cluster-admin association failed.",
                                     result.stderr.strip() + previous)
            if not self.cloud.runner.dry_run:
                granted.append(arn)
                self.say(f"  Granted cluster-admin to {arn}")

    def pin_coredns(self) -> None:
        self.say("  Placing CoreDNS on the system node group")
        patch = {"spec": {"template": {"spec": {
            "nodeSelector": {"workload": "system"},
            "tolerations": [{"key": "dedicated", "operator": "Equal", "value": "system", "effect": "NoSchedule"}],
        }}}}
        self.cloud.kubectl("-n", "kube-system", "patch", "deployment", "coredns",
                           "--type", "merge", "-p", json.dumps(patch), write=True)
        self.cloud.kubectl("-n", "kube-system", "rollout", "status", "deployment/coredns",
                           "--timeout=180s", check=False)

    def cluster_autoscaler(self) -> None:
        if not self.ctx.outputs.get("compute", {}).get("ClusterAutoscalerRoleArn", "x"):
            self.say("  Cluster Autoscaler: not used (the node groups of this cluster keep their sizes)")
            return
        addon = self.ctx.release["addons"]["cluster_autoscaler"]
        kube_version = self.ctx.cfg["kubernetes"]["version"]
        host, repository, tag = mirror.split_ref(self.images["clusterAutoscaler"])
        if addon["kubernetes"] != kube_version:
            raise InstallerError(
                f"The Cluster Autoscaler of this release is built for Kubernetes {addon['kubernetes']}, not {kube_version}.",
                f"Set kubernetes.version to {addon['kubernetes']} (the default), or use a release that supports {kube_version}.",
            )
        self.say("  Installing Cluster Autoscaler")
        bundled = ROOT / "assets" / "charts" / f"cluster-autoscaler-{addon['chart_version']}.tgz"
        if "images" in self.ctx.release and not bundled.is_file():
            raise InstallerError(f"Missing bundled chart {bundled.name}.")
        source = [str(bundled)] if bundled.is_file() else [
            "cluster-autoscaler", "--repo", "https://kubernetes.github.io/autoscaler", "--version", addon["chart_version"]]
        self.cloud.helm(
            "upgrade", "--install", "cluster-autoscaler", *source,
            "--namespace", "kube-system",
            "--values", str(ROOT / "assets" / "cluster-autoscaler-values.yaml"),
            "--set-string", f"autoDiscovery.clusterName={self.ctx.cluster_name}",
            "--set-string", f"awsRegion={self.ctx.region}",
            "--set-string", f"image.repository={host}/{repository}",
            "--set-string", f"image.tag={tag}",
            write=True,
        )

    def cluster_base(self) -> None:
        """Namespace, gp3 storage class, App Controller permissions and load balancer CRDs (chart dial-cluster-base)."""
        self.say("  Installing cluster prerequisites (chart dial-cluster-base)")
        directory = charts.chart_dir("dial-cluster-base")
        has_default = False
        if not self.cloud.runner.dry_run:
            classes = self.cloud.kubectl_json("get", "storageclass", check=False) or {"items": []}
            has_default = any(
                item["metadata"].get("annotations", {}).get("storageclass.kubernetes.io/is-default-class") == "true"
                for item in classes["items"] if item["metadata"]["name"] != "auto-ebs-gp3"
            )
        values = charts.filled_values(directory, {
            "NAMESPACE": self.namespace,
            "STORAGE_CLASS_IS_DEFAULT": str(not has_default).lower(),
        })
        values["appController"] = {"imageBuilds": self.ctx.release.get("code_apps", True)}
        self._apply_base(values, install=True)
        if not values["appController"]["imageBuilds"]:
            self._check_build_permissions()

    def _apply_base(self, values: dict, *, install: bool) -> None:
        directory = charts.chart_dir("dial-cluster-base")
        handle, path = tempfile.mkstemp(prefix="dial-base-values-", suffix=".yaml")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                yaml.safe_dump(values, stream)
            self.cloud.helm("upgrade", *(["--install"] if install else []), "dial-cluster-base", str(directory),
                            "--namespace", "kube-system", "--values", path, write=True, stream=True)
        finally:
            os.unlink(path)

    def _can_build(self) -> bool:
        """Kubernetes combines all grants, including bindings to service account groups."""
        if self.cloud.runner.dry_run:
            return False
        subject = f"system:serviceaccount:{self.namespace}:dial-app-controller"
        for resource in ("secrets", "jobs.batch"):
            result = self.cloud.kubectl("auth", "can-i", "create", resource, "-n", self.namespace,
                                        "--as", subject, "--as-group", "system:authenticated",
                                        "--as-group", "system:serviceaccounts",
                                        "--as-group", f"system:serviceaccounts:{self.namespace}", check=False)
            if result.returncode == 0 and result.stdout.strip() == "yes":
                return True
            if result.returncode != 1 or result.stdout.split()[:1] != ["no"]:
                raise InstallerError(f"Cannot check whether {subject} can create {resource}.",
                                     "Run the installer as an administrator who can check service account permissions.")
        return False

    def _check_build_permissions(self) -> None:
        if self._can_build():
            raise InstallerError("App Controller can still create build Secrets or Jobs.",
                                 "Check the other role bindings for dial-app-controller before continuing.")

    def restrict_builds(self) -> None:
        """Upgrades skip cluster bootstrap. Carry forward the installed base release's settings."""
        if self.ctx.release.get("code_apps", True) or not self._can_build():
            return
        result = self.cloud.helm("get", "values", "dial-cluster-base", "-n", "kube-system", "-o", "json")
        values = json.loads(result.stdout or "{}")
        controller = values.setdefault("appController", {})
        if values.get("namespace") != self.namespace or controller.get("serviceAccountName", "dial-app-controller") != "dial-app-controller":
            raise InstallerError("The cluster prerequisites do not match the DIAL namespace or App Controller account.")
        self.say("  Disabling new Code App builds in dial-cluster-base")
        controller["imageBuilds"] = False
        self._apply_base(values, install=False)
        self._check_build_permissions()

    def knative_with_istio(self) -> None:
        knative = self.ctx.release["addons"]["knative"]["version"]
        istio = self.ctx.release["addons"]["istio"]["version"]

        self.say(f"  Installing Knative Serving {knative}")
        self.cloud.kubectl("apply", "--server-side", "--force-conflicts", "-f", "-", write=True,
                           input_text=self._manifest(f"knative/{knative}/serving-crds.yaml", self._knative_url("serving", knative, "serving-crds.yaml")))
        self._apply_knative(knative, "serving-core.yaml", self._knative_url("serving", knative, "serving-core.yaml"))

        self.say(f"  Installing Istio {istio}")
        self.cloud.kubectl("apply", "-f", "-", write=True, input_text=f"apiVersion: v1\nkind: Namespace\nmetadata:\n  name: {ISTIO_NAMESPACE}\n")
        istio_manifest = mirror.redirect_istio(self.images["istio"], self._manifest(f"istio/istio-{istio}.yaml", None))
        self.cloud.kubectl("apply", "--server-side", "--force-conflicts", "-f", "-", write=True, input_text=istio_manifest)

        net_istio = self.ctx.release["addons"]["knative"].get("net_istio_version", knative)
        self._apply_knative(knative, "net-istio.yaml", self._knative_url("net-istio", net_istio, "net-istio.yaml"))
        knative_deployments = ["controller", "webhook", "activator", "autoscaler",
                               "net-istio-controller", "net-istio-webhook"]
        self._schedule(KNATIVE_NAMESPACE, knative_deployments, "system")

        if self.ctx.cfg["kubernetes"]["cni"] == "cilium":
            # The API server validates Knative objects through the webhook below; with an overlay network it can
            # only reach it on the node network, so this must come before any ConfigMap is changed.
            cilium.host_network_webhooks(self.ctx, self.say, self.namespace, KNATIVE_NAMESPACE)

        self._merge_patch(KNATIVE_NAMESPACE, "configmap/config-autoscaler", {"data": {"allow-zero-initial-scale": "true"}})
        self._merge_patch(KNATIVE_NAMESPACE, "configmap/config-network",
                          {"data": {"ingress-class": "istio.ingress.networking.knative.dev"}})
        self._merge_patch(KNATIVE_NAMESPACE, "configmap/config-features", {"data": {
            "kubernetes.podspec-nodeselector": "enabled", "kubernetes.podspec-tolerations": "enabled"}})
        # Knative must not try to resolve tags of images in these registries (the product images and applications built here).
        skipped = sorted({placeholders.image_registry(self.ctx) if not self.cloud.runner.dry_run else "<image registry>",
                          mirror.target_host(self.ctx) if not self.cloud.runner.dry_run else "<account registry>"})
        self._merge_patch(KNATIVE_NAMESPACE, "configmap/config-deployment",
                          {"data": {"registries-skipping-tag-resolving": ",".join(skipped)}})

        self.cloud.kubectl("label", "namespace", KNATIVE_NAMESPACE, "istio-injection=enabled", "--overwrite", write=True)

        # Restart by stopping and starting. A rolling restart starts the new pod before the old one stops, which needs
        # room for both, and the small system node is mostly full. These two controllers can pause briefly here.
        for count in ("0", "1"):
            self.cloud.kubectl("-n", KNATIVE_NAMESPACE, "scale", "deployment", "autoscaler", "controller",
                               f"--replicas={count}", write=True)
        self.say("  Waiting for Istio and Knative")
        for deployment in ("istiod", "istio-ingressgateway"):
            self.cloud.kubectl("-n", ISTIO_NAMESPACE, "rollout", "status", f"deployment/{deployment}", "--timeout=300s", write=True)
        for deployment in knative_deployments:
            self.cloud.kubectl("-n", KNATIVE_NAMESPACE, "rollout", "status", f"deployment/{deployment}", "--timeout=300s", write=True)

    @staticmethod
    def _knative_url(project: str, version: str, name: str) -> str:
        owner = "knative" if project == "serving" else "knative-extensions"
        repository = "serving" if project == "serving" else "net-istio"
        return f"https://github.com/{owner}/{repository}/releases/download/{version}/{name}"

    def _manifest(self, relative: str, url: str | None) -> str:
        """A manifest shipped inside the installer package; downloaded only when this package does not carry it."""
        path = ROOT / "assets" / relative
        if path.is_file():
            return path.read_text(encoding="utf-8")
        if not url or "images" in self.ctx.release:
            raise InstallerError(f"This installer package does not include {relative}.",
                                 "Download the installer package built for this release.")
        self.say(f"    {relative} is not in the package; downloading {url}")
        return tools.download_text(url)

    def _apply_knative(self, version: str, name: str, url: str) -> None:
        """Apply a Knative manifest with its images replaced by the ones the chart pins."""
        text = mirror.redirect_knative(self.images["knative"], self._manifest(f"knative/{version}/{name}", url))
        self.cloud.kubectl("apply", "-f", "-", write=True, input_text=text)

    # ---- Knative private DNS ---------------------------------------------
    def knative_private_dns(self) -> None:
        """Route53 private zone so application routes resolve inside the VPC only (both parts, in one place)."""
        hostname = self.knative_domain()
        self.knative_dns_record(hostname)

    def knative_domain(self) -> str | None:
        """The cluster part: Knative's domain, and the Istio load balancer the DNS record points at."""
        if self.cloud.runner.dry_run:
            return None
        hostname = self._wait_for_ingress_hostname()
        self._merge_patch(KNATIVE_NAMESPACE, "configmap/config-domain", {"data": {f"knative.{self.ctx.name}.internal": ""}})
        return hostname

    def knative_dns_record(self, hostname: str | None) -> None:
        """The outside part: the Route 53 private zone and its record (Route 53 has no VPC endpoint)."""
        ctx = self.ctx
        domain = f"knative.{ctx.name}.internal"
        zone_name = f"{self.namespace}.{domain}"
        vpc_id = ctx.outputs["network"]["VPCId"]
        self.say(f"  Configuring private DNS zone {zone_name}")
        if self.cloud.runner.dry_run or not hostname:
            self.cloud.aws("route53", "create-hosted-zone", "--name", zone_name, write=True)
            return
        zone = self._find_private_zone(zone_name, vpc_id)
        zone_id = zone["HostedZone"]["Id"].rsplit("/", 1)[-1] if zone else self._create_private_zone(zone_name, vpc_id)
        batch = json.dumps({"Changes": [{"Action": "UPSERT", "ResourceRecordSet": self.knative_record(zone_name, hostname)}]})
        self.cloud.aws("route53", "change-resource-record-sets", "--hosted-zone-id", zone_id,
                       "--change-batch", batch, write=True)

    @staticmethod
    def knative_record(zone_name: str, hostname: str) -> dict:
        return {"Name": f"*.{zone_name}", "Type": "CNAME", "TTL": 30, "ResourceRecords": [{"Value": hostname}]}

    def _wait_for_ingress_hostname(self, timeout: int = 600) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = self.cloud.kubectl_json("-n", ISTIO_NAMESPACE, "get", "svc", "istio-ingressgateway", check=False)
            ingress = (data or {}).get("status", {}).get("loadBalancer", {}).get("ingress", [])
            if ingress and ingress[0].get("hostname"):
                return ingress[0]["hostname"]
            time.sleep(10)
        raise InstallerError("Timed out waiting for the Istio load balancer.",
                             "Check `kubectl -n istio-system get svc istio-ingressgateway`.")

    def _find_private_zone(self, zone_name: str, vpc_id: str) -> dict | None:
        data = self.cloud.aws_json("route53", "list-hosted-zones-by-name", "--dns-name", zone_name) or {}
        match = None
        for zone in data.get("HostedZones", []):
            if zone["Name"].rstrip(".") != zone_name or not zone["Config"].get("PrivateZone"):
                continue
            zone_id = zone["Id"].rsplit("/", 1)[-1]
            detail = self.cloud.aws_json("route53", "get-hosted-zone", "--id", zone_id)
            if any(v["VPCId"] == vpc_id and v["VPCRegion"] == self.ctx.region for v in detail.get("VPCs", [])):
                if match:
                    raise InstallerError(f"More than one private DNS zone {zone_name} matches VPC {vpc_id}.")
                match = detail
        return match

    def _private_zone_markers(self) -> tuple[str, str]:
        return f"dial-install-{self.ctx.name}-", f"DIAL Knative private DNS for {self.ctx.name}"

    def owns_private_zone(self, zone: dict) -> bool:
        """The creation reference is immutable. A customer-provided zone can have the same name and VPC."""
        prefix, comment = self._private_zone_markers()
        reference = zone.get("CallerReference", "")
        return (reference.startswith(prefix) and reference[len(prefix):].isdigit()
                and zone["Config"].get("Comment") == comment)

    def _create_private_zone(self, zone_name: str, vpc_id: str) -> str:
        prefix, comment = self._private_zone_markers()
        try:
            data = self.cloud.aws_json(
                "route53", "create-hosted-zone", "--name", zone_name,
                "--vpc", f"VPCRegion={self.ctx.region},VPCId={vpc_id}",
                "--caller-reference", f"{prefix}{int(time.time())}",
                "--hosted-zone-config", f"Comment={comment},PrivateZone=true",
            )
        except CommandError as error:
            raise InstallerError(
                f"Could not create the private DNS zone {zone_name} for VPC {vpc_id}.\n{error.stderr}",
                "If the VPC is shared from another AWS account, the VPC owner must allow this account to associate it "
                "with a private hosted zone (Route 53 create-vpc-association-authorization), or create the zone for you.",
            ) from error
        return data["HostedZone"]["Id"].rsplit("/", 1)[-1]

    # ---- small helpers ----------------------------------------------------
    def _schedule(self, namespace: str, deployments: list[str], pool: str) -> None:
        patch = json.dumps({"spec": {"template": {"spec": {
            "nodeSelector": {"workload": pool},
            "tolerations": [{"key": "dedicated", "operator": "Equal", "value": pool, "effect": "NoSchedule"}],
        }}}})
        for deployment in deployments:
            self.cloud.kubectl("-n", namespace, "patch", "deployment", deployment, "--type", "merge", "-p", patch, write=True)

    def _merge_patch(self, namespace: str, resource: str, body: dict) -> None:
        self.cloud.kubectl("-n", namespace, "patch", resource, "--type", "merge", "-p", json.dumps(body), write=True)
