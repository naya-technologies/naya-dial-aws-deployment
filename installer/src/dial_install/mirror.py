"""Copy the product images from the AWS Marketplace registry into the customer's private ECR.

What is copied is discovered, never hard-coded: the chart is rendered with placeholder values and every
image its workloads use (plus images named in its values) under the Marketplace registry is mirrored with
`crane copy`, which streams registry-to-registry, keeps every architecture and keeps the digest.
Images that already exist with the same digest are skipped, so upgrades only copy what changed.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
import shutil
import tempfile
from pathlib import Path
from typing import Callable

import yaml

from . import tools
from .board import CopyBoard
from .screen import ScreenCopy
from .context import Context
from .errors import CommandError, InstallerError
from .values import overlay, placeholders, registry, substitute

_WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet", "Job", "ReplicaSet", "Pod", "CronJob")


# ---- hosts ---------------------------------------------------------------------------------------
def source_host(ctx: Context) -> str:
    return placeholders.source_host(ctx)


def source_prefix(ctx: Context) -> str:
    return placeholders.source_prefix(ctx)


def target_host(ctx: Context) -> str:
    return f"{ctx.account_id()}.dkr.ecr.{ctx.region}.amazonaws.com"


def _region_of(host: str, fallback: str) -> str:
    match = re.search(r"\.ecr\.([a-z0-9-]+)\.amazonaws\.com$", host)
    return match.group(1) if match else fallback


def _split(ref: str, host: str) -> tuple[str, str]:
    """'host/path/name:tag' -> ('path/name', 'tag')"""
    path, _, tag = ref.removeprefix(host + "/").rpartition(":")
    return path, tag


# ---- discovery ---------------------------------------------------------------------------------------
def _filled(ctx: Context, chart_values: dict, registry_host: str) -> dict:
    """Chart values with dummy text in every placeholder and every image pointing at `registry_host`:
    enough to render the workloads and read every image reference, without any infrastructure."""
    document = substitute.overrides(chart_values, {name: "dummy" for name in substitute.find(chart_values)})
    _merge_rewrite(document, overlay.overlay(ctx, chart_values))
    effective = copy.deepcopy(chart_values)
    _merge_rewrite(effective, document)
    _merge_rewrite(document, registry.redirect_to(effective, registry_host, source_prefix(ctx)))
    return document


def _merge_rewrite(document: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(document.get(key), dict):
            _merge_rewrite(document[key], value)
        else:
            document[key] = value


def deploy_chart_ref(ctx: Context) -> tuple[str, str | None]:
    from . import deploy                      # imported late: deploy imports the values package, which this module uses
    return deploy.chart_ref(ctx)


def _render_images(ctx: Context, document: dict) -> set[str]:
    repository, version = deploy_chart_ref(ctx)
    memo = ctx.cache.setdefault("rendered_images", {})
    key = (repository, version, json.dumps(document, sort_keys=True))
    if key in memo:                          # check, mirror and verification all ask for the same render
        return set(memo[key])
    handle, path = tempfile.mkstemp(prefix="dial-render-", suffix=".yaml")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            yaml.safe_dump(document, stream)
        helm = ctx.cloud.runner.run(["helm", "template", ctx.release["helm_release"]["name"], repository,
                                     *(["--version", version] if version else []),
                                     "--namespace", ctx.release["helm_release"]["namespace"], "--values", path])
    except CommandError as error:
        raise InstallerError(f"Could not render the platform chart to list its images.\n{error.stderr}",
                             "Run `./dial-install check`; the chart must be reachable.") from error
    finally:
        os.unlink(path)
    images: set[str] = set()
    for item in yaml.safe_load_all(helm.stdout):
        if not item or item.get("kind") not in _WORKLOADS:
            continue
        spec = item["spec"]
        spec = spec["jobTemplate"]["spec"]["template"]["spec"] if item["kind"] == "CronJob" else \
            spec if item["kind"] == "Pod" else spec["template"]["spec"]
        for container in spec.get("containers", []) + spec.get("initContainers", []):
            images.add(container["image"])
    memo[key] = frozenset(images)
    return images


def split_ref(ref: str) -> tuple[str, str, str]:
    """'host/path/name:tag' -> ('host', 'path/name', 'tag')"""
    host, _, rest = ref.partition("/")
    repository, _, tag = rest.rpartition(":")
    return host, repository, tag


def addons(chart_values: dict) -> dict:
    """Read the Marketplace image references used during cluster setup."""
    try:
        return chart_values["installer"]["addons"]
    except KeyError:
        raise InstallerError("This release's chart does not pin the cluster add-on images (installer.addons).",
                             "Use a chart built for dial-install 2.x, or download a newer installer package.") from None


def artifact_pairs(ctx: Context, *, cilium: bool = False) -> dict[str, tuple[str, str]]:
    """Infrastructure images copied from ECR Public into the installation account."""
    # New clusters always get Cluster Autoscaler. Adopted clusters lack its role and discovery tags.
    if not cilium and ctx.cfg.get("adopt"):
        return {}
    catalog = ctx.release["images"]["artifacts"]
    return {name: (f"{catalog['registry']}/{spec['image']}", f"{source_prefix(ctx)}/{spec['image']}")
            for name, spec in catalog["images"].items() if name.startswith("cilium/") == cilium}


def artifact_digests(ctx: Context, *, cilium: bool = False) -> dict[str, str]:
    images = ctx.release["images"]["artifacts"]["images"]
    return {source: images[name]["digest"] for name, (source, _) in artifact_pairs(ctx, cilium=cilium).items()}


def copy_artifacts(ctx: Context, say: Callable[[str], None], *, cilium: bool = False) -> tuple[int, int]:
    pairs = artifact_pairs(ctx, cilium=cilium)
    if not pairs:
        return 0, 0
    return copy_pairs(ctx, list(pairs.values()), say,
                      source_hosts=(ctx.release["images"]["artifacts"]["registry"],),
                      expected_digests=artifact_digests(ctx, cilium=cilium))


def verify_sources(ctx: Context, expected: dict[str, str]) -> None:
    """Read the pinned manifests with credentials only for private registries."""
    if not expected or ctx.cloud.runner.dry_run:
        return
    directory = _docker_config(ctx, sorted({source.partition("/")[0] for source in expected}))
    try:
        _verify_sources(ctx, expected, {"DOCKER_CONFIG": str(directory)})
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def check_artifacts(ctx: Context, *, cilium: bool = False) -> None:
    verify_sources(ctx, artifact_digests(ctx, cilium=cilium))


def check_artifact_destinations(ctx: Context) -> None:
    """Check the infrastructure tags selected for copying. Older Cilium tags have no catalog pin."""
    if ctx.cloud.runner.dry_run:
        return
    use_cilium = ctx.cfg["kubernetes"]["cni"] == "cilium"
    if "images" in ctx.release:
        pairs = artifact_pairs(ctx)
        if use_cilium:
            pairs.update(artifact_pairs(ctx, cilium=True))
    elif use_cilium:
        from . import cilium
        pairs = cilium.image_pairs(ctx)
    else:
        return
    if not pairs:
        return
    target = target_host(ctx)
    directory = _docker_config(ctx, [target])
    try:
        crane = crane_path(ctx)
        env = {"DOCKER_CONFIG": str(directory)}
        legacy_pins = {}
        for name, (source, path) in pairs.items():
            if "images" in ctx.release:
                expected = ctx.release["images"]["artifacts"]["images"][name]["digest"]
            else:
                read = ctx.cloud.runner.run([crane, "digest", source], check=False)
                if read.returncode or not read.stdout.strip():
                    raise InstallerError(f"Cannot read the Cilium {name} image {source}.",
                                         "Allow access to its source registry or configure a Cilium mirror.")
                expected = read.stdout.strip()
                legacy_pins[source] = expected
            _already_present(ctx, crane, env, f"{target}/{path}", expected)
        if legacy_pins:
            ctx.cache["cilium_digests"] = legacy_pins
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def cluster_images(ctx: Context) -> dict:
    """Resolve the image addresses used by the cluster, including in a closed VPC."""
    from . import deploy, values
    result = addons(values.effective(ctx, deploy.chart_defaults(ctx)))
    if "images" not in ctx.release:
        return result
    for name, (_, path) in artifact_pairs(ctx).items():
        result[name] = f"{target_host(ctx)}/{path}"
    # The optional gRPC injector uses the BusyBox image already supplied with Grafana.
    busybox = next(ref for ref in ctx.release["images"]["marketplace"] if ref.startswith("naya-dial-busybox:"))
    result["istio"]["busybox"] = f"{placeholders.image_registry(ctx)}/{source_prefix(ctx)}/{busybox}"
    return result


def discover(ctx: Context, chart_values: dict) -> list[str]:
    """Every image reference under the source registry that this release needs, sorted: workloads, build tools named
    in the values, and the cluster add-ons."""
    host = source_host(ctx)
    document = _filled(ctx, chart_values, host)
    found = {image for image in _render_images(ctx, document) if image.startswith(host + "/")}
    effective = copy.deepcopy(chart_values)
    _merge_rewrite(effective, document)
    named = re.findall(re.escape(host) + r"/[A-Za-z0-9._/-]+:[A-Za-z0-9._-]+", json.dumps(effective))
    extra = set()
    database = ctx.cfg["database"]
    from . import db_bootstrap
    if db_bootstrap.requires_psql(ctx, effective) and not database.get("bootstrap_image"):
        extra.add(db_bootstrap.pinned_image(ctx, host))
    from . import evaluation
    if evaluation.enabled(effective) and evaluation.image(effective):      # also needed when analytics is off
        extra.add(evaluation.image(effective))
    return sorted(found | set(named) | extra)


def _preloaded(image: str, names: tuple[str, ...]) -> bool:
    return split_ref(image)[1].rsplit("/", 1)[-1] in names


def _marketplace_pin(ctx: Context, image: str) -> str | None:
    if "images" not in ctx.release:
        return None
    key = image.removeprefix(f"{source_host(ctx)}/{source_prefix(ctx)}/")
    expected = ctx.release["images"]["marketplace"].get(key)
    if not expected:
        raise InstallerError(f"{image} is not listed in the release image catalog.")
    return expected


def missing(ctx: Context, images: list[str], preloaded: tuple[str, ...] = (), *,
            copying: list[str] | None = None) -> list[str]:
    """Verify source images and local builds, checking customer tags only for actual copies."""
    source = source_host(ctx)
    copies = set(copying or ())
    target = target_host(ctx) if copies or any(_preloaded(image, preloaded) for image in images) else source
    config_dir = _docker_config(ctx, sorted({source, target}))

    try:
        crane = crane_path(ctx)
        env = {"DOCKER_CONFIG": str(config_dir)}
        absent = []
        for image in sorted(set(images) | copies):
            local = _preloaded(image, preloaded)
            destination = f"{target}/{image.removeprefix(source + '/')}"
            location = destination if local else image
            result = ctx.cloud.runner.run([crane, "digest", location], check=False, env=env)
            expected = None if local else _marketplace_pin(ctx, image)
            digest = result.stdout.strip()
            if result.returncode or (not ctx.cloud.runner.dry_run and (not digest or (expected and digest != expected))):
                absent.append(location)
            elif image in copies and location != destination:
                _already_present(ctx, crane, env, destination, digest)
        return absent
    finally:
        shutil.rmtree(config_dir, ignore_errors=True)


# ---- add-on manifests ----------------------------------------------------------------------------------------------
_KNATIVE_IMAGE = re.compile(r"gcr\.io/knative-releases/knative\.dev/(serving|net-istio)/cmd/([a-z-]+)@sha256:[a-f0-9]{64}")


def redirect_knative(images: dict, manifest: str) -> str:
    """Replace the images of an upstream Knative manifest with the references pinned by the chart."""
    def replace(match: re.Match) -> str:
        key = f"{match.group(1)}-{match.group(2)}"
        if key not in images:
            raise InstallerError(f"The Knative manifest uses an image the chart does not pin: {match.group(0)[:80]}",
                                 f"Add `{key}` under installer.addons.knative in the platform chart.")
        return images[key]

    return _KNATIVE_IMAGE.sub(replace, manifest)


def redirect_istio(images: dict, manifest: str) -> str:
    """Fill the image tokens of the pre-rendered Istio manifest (assets/istio, see tools/render_istio.py) with the pinned images."""
    pilot_host, pilot_repo, pilot_tag = split_ref(images["pilot"])
    proxy_host, proxy_repo, proxy_tag = split_ref(images["proxy"])
    hub, pilot_name = pilot_repo.rsplit("/", 1)
    proxy_hub, proxy_name = proxy_repo.rsplit("/", 1)
    if (pilot_host, hub, pilot_tag) != (proxy_host, proxy_hub, proxy_tag):
        raise InstallerError("The Istio pilot and proxy images must share registry, repository prefix and tag.")
    out = (manifest.replace("registry.invalid/dial-hub", f"{pilot_host}/{hub}").replace("dial-image-tag", pilot_tag)
           .replace("dial-pilot-image", pilot_name).replace("dial-proxy-image", proxy_name))
    if "busybox" in images:
        out = out.replace("image: busybox:1.28", f"image: {images['busybox']}")
    left = [token for token in ("registry.invalid", "dial-image-tag", "dial-pilot-image", "dial-proxy-image") if token in out]
    if left:
        raise InstallerError(f"The Istio manifest still contains unresolved tokens: {', '.join(left)}")
    return out


def outside_registry(ctx: Context, chart_values: dict) -> list[str]:
    """Workload images that would NOT come from the registry the cluster is configured to use (a chart that
    still names another registry directly, or a sub-chart default)."""
    host = placeholders.image_registry(ctx) if not ctx.cloud.runner.dry_run else source_host(ctx)
    document = _filled(ctx, chart_values, host)
    return sorted(i for i in _render_images(ctx, document) if not i.startswith(host + "/"))


# ---- copying -----------------------------------------------------------------------------------------------------
PUBLIC_REGISTRY_HOST = "public.ecr.aws"      # Amazon ECR Public: anyone may pull, no login (and no AWS account) needed


def is_public_registry(host: str) -> bool:
    """True for `public.ecr.aws` and for `public.ecr.aws/<alias>` (a registry reference may carry the alias)."""
    return host.split("/", 1)[0] == PUBLIC_REGISTRY_HOST


def _docker_config(ctx: Context, hosts: list[str]) -> Path:
    """A private docker config with a fresh ECR token per registry (never passed on a command line).
    A public registry (Amazon ECR Public) needs no login and gets no entry."""
    auths = {}
    for host in hosts:
        if is_public_registry(host):
            continue
        region = _region_of(host, ctx.region)
        argv = ["aws", "ecr", "get-login-password", "--region", region]
        if ctx.cloud.profile:
            argv += ["--profile", ctx.cloud.profile]
        token = ctx.cloud.runner.run(argv).stdout.strip()
        auths[host] = {"auth": base64.b64encode(f"AWS:{token}".encode()).decode()}
    directory = Path(tempfile.mkdtemp(prefix="dial-registry-"))
    directory.chmod(0o700)
    (directory / "config.json").write_text(json.dumps({"auths": auths}))
    (directory / "config.json").chmod(0o600)
    return directory


def _ensure_repository(ctx: Context, name: str) -> None:
    exists = ctx.cloud.aws("ecr", "describe-repositories", "--repository-names", name, check=False)
    if exists.returncode == 0:
        return
    if "RepositoryNotFoundException" not in exists.stderr:
        raise InstallerError(f"Could not verify the destination repository {name}.", "Check ecr:DescribeRepositories.")
    tags = [f"Key=dial-install:installation,Value={ctx.name}", *[f"Key={k},Value={v}" for k, v in ctx.cfg["tags"].items()]]
    try:
        ctx.cloud.aws("ecr", "create-repository", "--repository-name", name,
                      "--image-scanning-configuration", "scanOnPush=true", "--tags", *tags, write=True)
    except CommandError as error:
        # Two variants of BuildKit or MCP proxy may finish the existence check concurrently.
        if "RepositoryAlreadyExistsException" not in error.stderr:
            raise
        ctx.cloud.aws("ecr", "describe-repositories", "--repository-names", name)


def _destination_digest(ctx: Context, crane: str, env: dict, destination: str) -> str:
    if ctx.cloud.runner.dry_run:
        return ""
    result = ctx.cloud.runner.run([crane, "digest", destination], check=False, env=env)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    if result.returncode and any(reason in result.stderr for reason in ("MANIFEST_UNKNOWN", "NAME_UNKNOWN")):
        return ""
    raise InstallerError(f"Cannot verify the existing tag {destination}.", "Check ECR read access and connectivity.")


def _already_present(ctx: Context, crane: str, env: dict, destination: str, expected: str) -> bool:
    """An unreadable or conflicting tag must stop both preflight and the final check before copying."""
    present = _destination_digest(ctx, crane, env, destination)
    if present and present != expected:
        raise InstallerError(f"Refusing to overwrite {destination} with a different digest.",
                             f"Expected {expected}, found {present}. Check the repository and release tag.")
    return bool(present)


def crane_path(ctx: Context) -> str:
    path = tools.which("crane")
    if path:
        return path
    if ctx.cloud.runner.dry_run:
        return "crane"
    return str(tools.install_crane(ctx.release["tools"]["crane_version"]))


COPY_WORKERS = 6        # images copied at the same time; the network, not the CPU, is the limit


def copy_images(ctx: Context, images: list[str], say: Callable[[str], None],
                preloaded: tuple[str, ...] = ()) -> tuple[int, int]:
    """Copy `images` to the customer's ECR, several at a time. Returns (copied, skipped)."""
    source, target = source_host(ctx), target_host(ctx)
    crane = crane_path(ctx)
    config_dir = _docker_config(ctx, [source, target])
    env = {"DOCKER_CONFIG": str(config_dir)}
    runner = ctx.cloud.runner
    total = len(images)

    failures: list[str] = []
    allowed = 0 if "images" in ctx.release else int(ctx.cache.get("allow_missing_images", 0))

    def one(index: int, image: str) -> bool | None:
        """True when the image was copied, False when it was already there, None when it failed (and may be skipped)."""
        path, tag = _split(image, source)
        destination = f"{target}/{path}:{tag}"
        if _preloaded(image, preloaded):
            if runner.dry_run or runner.run([crane, "digest", destination], check=False, env=env).returncode == 0:
                board.event(image, "present", f"  [{index}/{total}] using preloaded image {destination}")
                return False
            raise InstallerError(f"Missing preloaded image: {destination}",
                                 "Publish the local build before running the installer.")
        expected = _marketplace_pin(ctx, image)
        read = runner.run([crane, "digest", image], check=False, env=env)
        wanted = read.stdout.strip() if not read.returncode else ""
        reference = _copy_reference(image, expected, wanted) if expected and not runner.dry_run else image
        if _already_present(ctx, crane, env, destination, wanted):
            board.event(image, "present", f"  [{index}/{total}] {path}:{tag} already in your registry")
            return False
        board.event(f"{path}:{tag}", "copying", f"  [{index}/{total}] copying {path}:{tag}")
        _ensure_repository(ctx, path)
        try:
            runner.run([crane, "copy", reference, destination], write=True, env=env)
        except CommandError as error:
            if allowed:
                failures.append(f"{path}:{tag}")
                board.event(f"{path}:{tag}", "failed", f"  [{index}/{total}] FAILED {path}:{tag} (allowed to continue)")
                return None
            raise InstallerError(
                f"Could not copy {image}\n{error.stderr[-600:]}",
                "Check that the AWS Marketplace subscription is active for this account and that your AWS user may "
                "push to ECR (ecr:CreateRepository, ecr:PutImage, ecr:InitiateLayerUpload, ecr:UploadLayerPart, "
                "ecr:CompleteLayerUpload, ecr:BatchCheckLayerAvailability).",
            ) from error
        if expected and not runner.dry_run:
            _verify_copy(ctx, crane, env, destination, expected)
        board.event(f"{path}:{tag}", "copied", f"  [{index}/{total}] done {path}:{tag}")
        return True

    if getattr(say, "is_screen", False):
        say.step("images", f"0 of {total}")
        board = ScreenCopy(say, total)
    else:
        board = CopyBoard(total, say, live=False if runner.dry_run else None)
    outer = ctx.cache.get("board")
    ctx.cache["board"] = True
    try:
        with board, ThreadPoolExecutor(max_workers=1 if runner.dry_run else COPY_WORKERS) as pool:
            results = list(pool.map(lambda pair: one(*pair), enumerate(images, 1)))
    finally:
        ctx.cache["board"] = outer
        shutil.rmtree(config_dir, ignore_errors=True)
    if len(failures) > allowed:
        raise InstallerError(f"{len(failures)} images could not be copied (allowed: {allowed}):\n  " + "\n  ".join(failures),
                             "Run the command again; images already copied are skipped.")
    if failures:
        say("  WARNING: these images are missing and their components will not start: " + ", ".join(failures))
    copied = sum(1 for r in results if r is True)
    return copied, sum(1 for r in results if r is False)


def _copy_reference(source: str, expected: str, actual: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", expected) or actual != expected:
        raise InstallerError(f"{source} is not the image this installer was tested with.",
                             f"Expected {expected}, the registry has {actual or 'nothing'}. Check read access and the release tag.")
    return f"{source.rsplit(':', 1)[0]}@{expected}"


def _verify_sources(ctx: Context, expected: dict[str, str], env: dict) -> dict[str, str]:
    verified = {}
    if expected and not ctx.cloud.runner.dry_run:
        crane = crane_path(ctx)
        for source, digest in expected.items():
            read = ctx.cloud.runner.run([crane, "digest", source], check=False, env=env)
            verified[source] = _copy_reference(source, digest, read.stdout.strip() if not read.returncode else "")
    return verified


def _verify_copy(ctx: Context, crane: str, env: dict, destination: str, expected: str) -> None:
    result = ctx.cloud.runner.run([crane, "digest", destination], check=False, env=env)
    if result.returncode or result.stdout.strip() != expected:
        raise InstallerError(f"Image verification failed for {destination}.",
                             f"Expected {expected}, found {result.stdout.strip() or 'no image'}.")


def copy_pairs(ctx: Context, pairs: list[tuple[str, str]], say: Callable[[str], None], *,
               source_hosts: tuple[str, ...] = (), hint: str = "",
               expected_digests: dict[str, str] | None = None) -> tuple[int, int]:
    """Copy images that are not part of the product registry: `pairs` are (source reference, `path:tag` in the
    account's ECR). Used for images with their own upstream, such as Cilium and the optional add-ons. Public sources need
    no login; for a private ECR source, name its host in `source_hosts`. Returns (copied, skipped)."""
    target = target_host(ctx)
    crane = crane_path(ctx)
    config_dir = _docker_config(ctx, [target, *[host for host in source_hosts if host != target]])
    env = {"DOCKER_CONFIG": str(config_dir)}
    runner = ctx.cloud.runner
    copied = skipped = 0
    try:
        # Resolve every pinned tag before copying, then transfer the verified manifest even if a tag moves.
        verified = _verify_sources(ctx, expected_digests or {}, env)
        for source, destination in pairs:
            path, _, _ = destination.rpartition(":")
            wanted = (expected_digests or {}).get(source) or runner.run([crane, "digest", source], check=False, env=env).stdout.strip()
            if source in verified:
                present = _already_present(ctx, crane, env, f"{target}/{destination}", wanted)
            else:
                current = _destination_digest(ctx, crane, env, f"{target}/{destination}")
                present = bool(wanted and current == wanted)
            if present:
                skipped += 1
                continue
            say(f"    copying {source}")
            _ensure_repository(ctx, path)
            try:
                runner.run([crane, "copy", verified.get(source, source), f"{target}/{destination}"], write=True, env=env)
            except CommandError as error:
                raise InstallerError(f"Could not copy {source}\n{error.stderr[-600:]}",
                                     hint or "Check that this machine can reach the source registry and may push to your ECR.") from error
            if source in verified:
                _verify_copy(ctx, crane, env, f"{target}/{destination}", wanted)
            copied += 1
    finally:
        shutil.rmtree(config_dir, ignore_errors=True)
    return copied, skipped

