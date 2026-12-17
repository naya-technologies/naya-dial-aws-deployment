"""The files the installer applies are shipped in the package, and they fit the chart that pins their images."""

import re
import unittest
from pathlib import Path

import yaml

from helpers import Base, PLATFORM_CHART, ROOT, make_ctx
from dial_install import mirror, releases, tools

RELEASE = releases.from_local_chart(PLATFORM_CHART)


class PackagedAssetsTests(Base):
    def test_assets_exist_for_the_local_chart_and_all_bundled_releases(self):
        defaults = releases.load_defaults()
        bundled = [releases.merge(defaults, releases.load_bundled(version)) for version in releases.bundled_ids()]
        for release in [RELEASE, *bundled]:
            with self.subTest(release=release["release"]):
                addons = release["addons"]
                knative = ROOT / "assets" / "knative" / addons["knative"]["version"]
                for name in ("serving-crds.yaml", "serving-core.yaml", "net-istio.yaml"):
                    self.assertTrue((knative / name).is_file(), name)
                self.assertTrue((ROOT / "assets" / "istio" / f"istio-{addons['istio']['version']}.yaml").is_file())
                charts = ROOT / "assets" / "charts"
                self.assertTrue((charts / f"cluster-autoscaler-{addons['cluster_autoscaler']['chart_version']}.tgz").is_file())
                self.assertTrue((charts / f"cilium-{release['cilium']['chart_version']}.tgz").is_file())

    def test_istio_gateway_load_balancer_is_internal_and_left_to_the_aws_controller(self):
        """Without `type: external` Kubernetes tries to build a Classic load balancer itself and rejects the
        controller-only annotations, so the gateway never gets an address."""
        path = ROOT / "assets" / "istio" / f"istio-{RELEASE['addons']['istio']['version']}.yaml"
        service = next(d for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
                       if d and d["kind"] == "Service" and d["metadata"]["name"] == "istio-ingressgateway")
        prefix = "service.beta.kubernetes.io/aws-load-balancer-"
        annotations = service["metadata"]["annotations"]
        self.assertEqual(annotations[prefix + "type"], "external")
        self.assertEqual(annotations[prefix + "scheme"], "internal")
        self.assertEqual(annotations[prefix + "nlb-target-type"], "instance")

    def test_istio_gateway_exposes_only_the_ports_something_serves(self):
        path = ROOT / "assets" / "istio" / f"istio-{RELEASE['addons']['istio']['version']}.yaml"
        service = next(d for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
                       if d and d["kind"] == "Service" and d["metadata"]["name"] == "istio-ingressgateway")
        self.assertEqual(sorted(p["port"] for p in service["spec"]["ports"]), [80, 15021])
        source = yaml.safe_load((ROOT / "assets" / "istio" / "operator.yaml").read_text(encoding="utf-8"))
        declared = source["spec"]["components"]["ingressGateways"][0]["k8s"]["service"]["ports"]
        self.assertEqual(sorted(p["port"] for p in declared), [80, 15021])

    def test_istio_manifest_matches_its_source_annotations(self):
        source = yaml.safe_load((ROOT / "assets" / "istio" / "operator.yaml").read_text(encoding="utf-8"))
        wanted = source["spec"]["components"]["ingressGateways"][0]["k8s"]["serviceAnnotations"]
        path = ROOT / "assets" / "istio" / f"istio-{RELEASE['addons']['istio']['version']}.yaml"
        service = next(d for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
                       if d and d["kind"] == "Service" and d["metadata"]["name"] == "istio-ingressgateway")
        self.assertEqual(service["metadata"]["annotations"], wanted)

    def test_knative_serving_and_net_istio_match_their_releases_and_pinned_images(self):
        images = mirror.cluster_images(make_ctx(release=RELEASE))["knative"]
        knative = RELEASE["addons"]["knative"]
        directory = ROOT / "assets" / "knative" / knative["version"]
        used = []
        for name in ("serving-crds.yaml", "serving-core.yaml", "net-istio.yaml"):
            version = knative["net_istio_version"] if name == "net-istio.yaml" else knative["version"]
            out = mirror.redirect_knative(images, (directory / name).read_text())
            self.assertNotIn("gcr.io", out, name)
            documents = [doc for doc in yaml.safe_load_all(out) if doc]
            versions = {doc["metadata"].get("labels", {}).get("app.kubernetes.io/version") for doc in documents}
            self.assertEqual(versions - {None}, {version.removeprefix("knative-v")}, name)
            for doc in documents:
                if doc["kind"] == "Deployment":
                    pod = doc["spec"]["template"]["spec"]
                    used.extend(c["image"] for c in pod.get("initContainers", []) + pod["containers"])
                elif doc["kind"] == "Image":
                    used.append(doc["spec"]["image"])
                elif doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == "config-deployment":
                    used.append(doc["data"]["queue-sidecar-image"])
        # The queue proxy is used by both the image cache and the sidecar injector.
        self.assertCountEqual(used, [*images.values(), images["serving-queue"]])

    def test_istio_asset_has_exactly_the_tokens_the_installer_replaces(self):
        text = (ROOT / "assets" / "istio" / f"istio-{RELEASE['addons']['istio']['version']}.yaml").read_text()
        self.assertEqual(set(re.findall(r"registry\.invalid/[a-z-]+", text)), {"registry.invalid/dial-hub"})
        for token in ("dial-image-tag", "dial-pilot-image", "dial-proxy-image"):
            self.assertIn(token, text)
        documents = [doc for doc in yaml.safe_load_all(text) if doc]
        versions = {doc["metadata"]["labels"]["app.kubernetes.io/version"] for doc in documents}
        self.assertEqual(versions, {RELEASE["addons"]["istio"]["version"]})
        kinds = {d["kind"] for d in documents}
        self.assertIn("CustomResourceDefinition", kinds)
        self.assertIn("Deployment", kinds)

    def test_istio_workloads_and_injector_use_the_pinned_images(self):
        images = mirror.cluster_images(make_ctx(release=RELEASE))["istio"]
        text = (ROOT / "assets" / "istio" / f"istio-{RELEASE['addons']['istio']['version']}.yaml").read_text()
        out = mirror.redirect_istio(images, text)
        documents = [doc for doc in yaml.safe_load_all(out) if doc]
        workloads = {}
        for doc in documents:
            if doc["kind"] == "Deployment":
                pod = doc["spec"]["template"]["spec"]
                self.assertEqual(pod["nodeSelector"], {"workload": "dynamic"}, doc["metadata"]["name"])
                workloads[doc["metadata"]["name"]] = [c["image"] for c in pod.get("initContainers", []) + pod["containers"]]
        self.assertEqual(workloads, {"istiod": [images["pilot"]], "istio-ingressgateway": [images["proxy"]]})
        injector = next(doc["data"] for doc in documents
                        if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == "istio-sidecar-injector")
        settings = yaml.safe_load(injector["values"])["global"]
        self.assertFalse(settings["variant"])  # The pinned image tag already includes its variant.
        for role in ("proxy", "proxy_init"):
            self.assertEqual(f"{settings['hub']}/{settings[role]['image']}:{settings['tag']}", images["proxy"])
        config = yaml.safe_load(injector["config"])
        self.assertEqual(config["defaultTemplates"], ["sidecar"])
        self.assertIn(f"image: {images['busybox']}", config["templates"]["grpc-simple"])
        self.assertNotIn("image: busybox:", out)

    def test_the_installer_never_downloads_when_the_package_carries_the_file(self):
        from dial_install.bootstrap import Bootstrap
        from unittest import mock
        with mock.patch.object(tools, "download_text", side_effect=AssertionError("download")):
            bootstrap = Bootstrap(make_ctx(release=RELEASE), lambda _m: None)
            knative = RELEASE["addons"]["knative"]["version"]
            text = bootstrap._manifest(f"knative/{knative}/serving-core.yaml", "https://example.invalid/x")
        self.assertIn("knative-serving", text)

    def test_missing_pinned_knative_manifest_is_not_downloaded(self):
        from dial_install.bootstrap import Bootstrap
        from dial_install.errors import InstallerError
        from unittest import mock
        bootstrap = Bootstrap(make_ctx(release=RELEASE), lambda _m: None)
        with mock.patch.object(tools, "download_text", side_effect=AssertionError("download")):
            with self.assertRaisesRegex(InstallerError, "net-istio.yaml"):
                bootstrap._manifest("knative/missing/net-istio.yaml", "https://example.invalid/net-istio.yaml")

    def test_an_asset_missing_from_the_package_is_a_clear_error(self):
        from dial_install.bootstrap import Bootstrap
        from dial_install.errors import InstallerError
        with self.assertRaises(InstallerError):
            Bootstrap(make_ctx(), lambda _m: None)._manifest("istio/istio-0.0.0.yaml", None)

    def test_packaged_tools_are_preferred(self):
        from unittest import mock
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "helm").write_text("#!/bin/sh\n")
            (Path(directory) / "helm").chmod(0o755)
            with mock.patch.object(tools, "PACKAGED_BIN", Path(directory)), \
                    mock.patch.object(tools.platform, "system", return_value="Linux"):
                self.assertEqual(tools.which("helm"), str(Path(directory) / "helm"))


class OfflineHygieneTests(Base):
    def test_downloads_exist_only_as_a_fallback_in_tools_and_bootstrap(self):
        callers = []
        for path in (ROOT / "src").rglob("*.py"):
            text = path.read_text()
            if re.search(r"urlopen|download_text|_fetch\(", text):
                callers.append(path.name)
        # desktop.py only asks the customer's own environment and Cognito (the connection file checks); it downloads nothing.
        self.assertEqual(sorted(set(callers)), ["bootstrap.py", "desktop.py", "tools.py"])


if __name__ == "__main__":
    unittest.main()
