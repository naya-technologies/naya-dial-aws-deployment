"""Add-ons: optional products (AI Brain, ...) installed next to the base platform from Naya's own registry.

An add-on is described by a catalog entry, `addons/<id>/addon.yaml` (see docs/ADDONS.md). Installing one:

1. checks pinned images and either copies them to the customer's ECR or uses the public registry directly;
2. installs it as its own Helm release, `<platform release>-addon-<id>`, in the platform namespace;
3. registers its application types in DIAL Core, by upgrading the platform release with the add-on's schemas added
   to Core's configuration, and restarts Core so that it reads them.

Nothing about an installed add-on is kept on the machine that runs the installer. Its Helm release is the state: the
release exists (installed), its values say which version it is and which application types it registered. A later
`apply` or `upgrade` of the platform reads those values (deploy.prepare) and keeps the registrations in Core's
configuration; without that, upgrading the platform would silently unregister every add-on.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Callable

import yaml

from . import ROOT, __version__, deploy, mirror
from .context import Context
from .errors import CommandError, InstallerError
from .values import layer_over, placeholders, substitute

Say = Callable[[str], None]
API_VERSION = "dial-addon/v1"
_ID = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
_REQUIRED = ("id", "display_name", "description", "version", "source", "images", "chart", "values")


# ---- the catalog -----------------------------------------------------------------------------------------
def catalog_dir() -> Path:
    return ROOT / "addons"


def load_catalog() -> dict[str, dict]:
    """id -> catalog entry, for every add-on in this package (sorted by id)."""
    entries: dict[str, dict] = {}
    for path in sorted(catalog_dir().glob("*/addon.yaml")):
        entry = yaml.safe_load(path.read_text()) or {}
        entry["_dir"] = path.parent
        problem = _problem(entry, path)
        if problem:
            raise InstallerError(f"Add-on catalog entry {path} is not valid: {problem}",
                                 "Download the installer package again.")
        entries[entry["id"]] = entry
    return entries


def _problem(entry: dict, path: Path) -> str:
    if entry.get("apiVersion") != API_VERSION:
        return f"apiVersion must be {API_VERSION}"
    missing = [key for key in _REQUIRED if not entry.get(key)]
    if missing:
        return "missing " + ", ".join(missing)
    if not _ID.match(str(entry["id"])) or entry["id"] != path.parent.name:
        return "`id` must be lower-case letters, digits and dashes, and equal to the folder name"
    if not entry["source"].get("registry") or not all(i.get("repository") for i in entry["images"]):
        return "`source.registry` and a `repository` for every image are required"
    if "web_search_toolset_id" in entry:
        toolset = entry["web_search_toolset_id"]
        if not isinstance(toolset, str) or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*", toolset):
            return "`web_search_toolset_id` must be a DIAL toolset identifier"
    for key in ("chart", "values"):
        base = path.parent if key == "values" else catalog_dir()
        if not (base / entry[key]).is_file():
            return f"{key} file {entry[key]} does not exist"
    group = entry.get("node_group")
    if group and not all(group.get(key) for key in ("instance_type", "nodes", "workload")):
        return "`node_group` needs instance_type, nodes and workload"
    if group and not (catalog_dir() / "stacks" / "node-group.yaml").is_file():
        return "the node group template addons/stacks/node-group.yaml is missing"
    stack = entry.get("stack")
    if stack and group:
        return "an add-on has either `node_group` or `stack`, not both (one stack per add-on)"
    if stack and not (catalog_dir() / stack.get("template", "")).is_file():
        return f"stack template {stack.get('template')} does not exist"
    for name, option in (entry.get("options") or {}).items():
        if not option.get("required") and "default" not in option:
            return f"option {name} needs a `default` or `required: true`"
    attach = (entry.get("core") or {}).get("attach")
    if attach and attach.get("interceptor") not in ((entry.get("core") or {}).get("interceptors") or {}):
        return "`core.attach.interceptor` must name one of `core.interceptors`"
    for kind in entry.get("application_types", []):
        if not all(kind.get(key) for key in ("id", "display_name", "component", "deployment")):
            return "every application type needs id, display_name, component and deployment"
    return ""


def entry_for(name: str) -> dict:
    catalog = load_catalog()
    if name not in catalog:
        raise InstallerError(f"Unknown add-on '{name}'.", "Available add-ons: " + (", ".join(catalog) or "(none)") +
                             ". List them with: ./dial-install add-ons list")
    return catalog[name]


def hooks(entry: dict):
    """The add-on's own steps (`addons/<id>/hooks.py`), or None. Optional functions: validate(ctx, entry, options),
    preflight(ctx, entry, options, say), stack_parameters(ctx, entry, options), verify(ctx, entry, options, outputs, say)."""
    path = entry["_dir"] / "hooks.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(f"dial_addon_{entry['id'].replace('-', '_')}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hook(entry: dict, name: str):
    module = hooks(entry)
    return getattr(module, name, None) if module else None


_VERSION = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d+)$")
_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,100}$")


def latest_version(ctx: Context, entry: dict) -> str:
    """The highest `YYYY.M.N` tag of the add-on's first image in its registry, looked up now (never remembered between runs).
    Tags such as `sha-1234567` and untagged builds are not versions."""
    host, repository = entry["source"]["registry"], entry["images"][0]["repository"]
    config_dir = mirror._docker_config(ctx, [host])
    try:
        listing = ctx.cloud.runner.run([mirror.crane_path(ctx), "ls", f"{host}/{repository}"], check=False,
                                       env={"DOCKER_CONFIG": str(config_dir)})
    finally:
        shutil.rmtree(config_dir, ignore_errors=True)
    versions = sorted((tuple(int(part) for part in m.groups()), tag) for tag in listing.stdout.split()
                      if (m := _VERSION.match(tag)))
    if listing.returncode != 0 or not versions:
        if ctx.cloud.runner.dry_run and listing.returncode == 0:
            return "<latest>"
        raise InstallerError(
            f"Could not find the latest version of {entry['display_name']} in {host}/{repository}.\n{(listing.stderr or '').strip()[-400:]}",
            "Check that this machine can reach Naya's registry (for a private one, that your AWS account is allowed to read it: ask Naya), "
            "or name the version: --version <tag>.")
    return versions[-1][1]


def _check_pinned_version(entry: dict, version: str) -> None:
    """A digest for an image tagged with the add-on version binds that version, including across a handoff."""
    if version != str(entry["version"]) and any(image.get("digest") and not image.get("tag") for image in entry["images"]):
        raise InstallerError(f"{entry['display_name']} is pinned to {entry['version']} in this package.",
                             "Omit --version or use an installer package that contains the requested version.")


def pin(ctx: Context, entry: dict, requested: str | None = None) -> dict:
    """The entry with its version fixed: the one asked for, else the catalog's, and `latest` is looked up in the registry now."""
    memo = ctx.cache.setdefault("addon_versions", {})
    key = (entry["id"], requested)
    if key not in memo:
        version = str(requested or entry["version"])
        if not _TAG.match(version):
            raise InstallerError(f"'{version}' is not a valid version.", "Use a tag of the registry, for example 2026.11.1.")
        _check_pinned_version(entry, version)
        memo[key] = latest_version(ctx, entry) if version == "latest" else version
    return {**entry, "version": memo[key]}


def split_settings(given: dict | None) -> tuple[str | None, dict]:
    """(version asked for, the other settings) from the flags."""
    given = dict(given or {})
    return given.pop("version", None), given


def image_tag(entry: dict, image: dict) -> str:
    return str(image.get("tag") or entry["version"])


def source_images(entry: dict) -> list[tuple[str, str]]:
    """[(source reference, `repository:tag`)] for every image of the add-on."""
    host = entry["source"]["registry"]
    return [(f"{host}/{i['repository']}:{image_tag(entry, i)}", f"{i['repository']}:{image_tag(entry, i)}") for i in entry["images"]]


# ---- what is installed ------------------------------------------------------------------------------------------
def release_prefix(ctx: Context) -> str:
    return f"{ctx.release['helm_release']['name']}-addon-"


def release_name(ctx: Context, name: str) -> str:
    return release_prefix(ctx) + name


def installed(ctx: Context) -> dict[str, dict]:
    """id -> {"release", "version", "schemas"} for the add-ons installed in the cluster (read only; {} when unreachable)."""
    namespace = ctx.release["helm_release"]["namespace"]
    prefix = release_prefix(ctx)
    listing = ctx.cloud.helm("list", "--namespace", namespace, "--filter", f"^{prefix}", "--output", "json", check=False)
    if listing.returncode != 0 or not listing.stdout.strip():
        return {}
    found: dict[str, dict] = {}
    for row in json.loads(listing.stdout):
        release = row.get("name", "")
        if not release.startswith(prefix):
            continue
        values = ctx.cloud.helm("get", "values", release, "--namespace", namespace, "--output", "json", check=False)
        marker = (json.loads(values.stdout or "{}") or {}).get("addon", {}) if values.returncode == 0 else {}
        name = release.removeprefix(prefix)
        found[name] = {
            "release": release, "version": marker.get("version", "?"), "schemas": marker.get("applicationTypeSchemas", []),
            "options": marker.get("options", {}), "applications": marker.get("applications", {}),
            "interceptors": marker.get("interceptors", {}), "attachments": marker.get("interceptorAttachments", []),
            "stackOutputs": marker.get("stackOutputs", {}),
        }
        if marker.get("id") == name and marker.get("webSearchToolsetId"):
            found[name]["webSearchToolsetId"] = marker["webSearchToolsetId"]
            found[name]["deployed"] = row.get("status") == "deployed"
    return found


def registered_schemas(ctx: Context, states: dict | None = None) -> list[dict]:
    """The application type schemas of the installed add-ons, which the platform's Core configuration must keep.
    `ctx.cache["addon_exclude"]` names add-ons that are being removed."""
    skip = set(ctx.cache.get("addon_exclude", ()))
    return [schema for name, state in sorted((states if states is not None else installed(ctx)).items())
            if name not in skip for schema in state["schemas"]]


def registered_applications(ctx: Context, states: dict | None = None) -> dict[str, dict]:
    """The applications of the installed add-ons (Core's configuration format), kept in Core's configuration like the schemas."""
    skip = set(ctx.cache.get("addon_exclude", ()))
    found: dict[str, dict] = {}
    for name, state in sorted((states if states is not None else installed(ctx)).items()):
        if name not in skip:
            found.update(state.get("applications") or {})
    return found


def _search_id(entry: dict, options: dict) -> str:
    if str(options.get("enabled", "true")).lower() != "true":
        return ""
    return entry.get("web_search_toolset_id", "")


def _active_search_id(states: dict) -> str:
    """Only accept a deployed release whose marker matches the current catalog."""
    active = {name: state for name, state in states.items() if state.get("deployed") and state.get("webSearchToolsetId")}
    if not active:
        return ""
    catalog = load_catalog()
    ids = {state["webSearchToolsetId"] for name, state in active.items()
           if state["webSearchToolsetId"] == _search_id(catalog.get(name, {}), state["options"])}
    if len(ids) > 1:
        raise InstallerError("Multiple installed add-ons supply different web search toolsets.")
    return next(iter(ids), "")


def remember_registrations(ctx: Context) -> None:
    """Read the registrations of the installed add-ons once; the platform's Core configuration is built from them."""
    states = installed(ctx)
    skip = set(ctx.cache.get("addon_exclude", ()))
    ctx.cache["addon_schemas"] = registered_schemas(ctx, states)
    ctx.cache["addon_applications"] = registered_applications(ctx, states)
    kept = {name: state for name, state in sorted(states.items()) if name not in skip}
    ctx.cache["web_search_toolset_id"] = _active_search_id(kept)
    ctx.cache["addon_interceptors"] = {k: v for state in kept.values() for k, v in (state.get("interceptors") or {}).items()}
    ctx.cache["addon_interceptor_attachments"] = [a for state in kept.values() for a in state.get("attachments") or []]


def registers_in_core(entry: dict) -> bool:
    core = entry.get("core") or {}
    return bool(entry.get("application_types") or core.get("applications") or core.get("interceptors"))


def attachable_deployments(ctx: Context, states: dict, entry: dict | None = None) -> list[str]:
    """Deployments an interceptor can be attached to: the models the installer registers and the applications of add-ons
    (in DIAL Core's configuration). Deployments created in DIAL Admin are not part of that file."""
    names = [model["key"] for model in ctx.release.get("models", [])]
    for state in states.values():
        names += list((state.get("applications") or {}).keys())
    if entry:
        names += list(((entry.get("core") or {}).get("applications") or {}).keys())
    return sorted(set(names))


def check_attachments(ctx: Context, entry: dict, options: dict[str, str], states: dict) -> None:
    known = attachable_deployments(ctx, states, entry)
    for attach in attachments(entry, options):
        unknown = [name for name in attach["deployments"] if name not in known]
        if unknown:
            raise InstallerError(f"{entry['display_name']} cannot be attached to: {', '.join(unknown)}.",
                                 "It can be attached to: " + ", ".join(known) + ". Or use --guardrail-global for every deployment.")


# ---- values ----------------------------------------------------------------------------------------------------
def image_registry(ctx: Context, entry: dict) -> str:
    """Private add-on images must be verified and copied to the customer's ECR before the cluster can use them."""
    if ctx.cfg["registry"]["provider"] == "ecr-mirror":
        return mirror.target_host(ctx)
    source = entry["source"]["registry"]
    if not mirror.is_public_registry(source):
        raise InstallerError(f"{entry['display_name']} requires a private image from {source}.",
                             "Set registry.provider: ecr-mirror in dial.yaml and request pull access from Naya.")
    return source


_PATTERNS = {                       # how each built-in setting must look (catalog options may give their own `pattern`)
    "model": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,120}$"),
    "instance_type": re.compile(r"^[a-z][a-z0-9]*\.[a-z0-9]+$"),
    "nodes": re.compile(r"^([1-9]|10)$"),
    "dedicated_nodes": re.compile(r"^(true|false)$"),
}
_FLAGS = {"instance_type": "--instance-type", "nodes": "--nodes", "dedicated_nodes": "--no-dedicated-nodes"}


def declared_options(entry: dict) -> dict[str, dict]:
    """name -> {"default"|"required", "pattern", "flag"}: the settings of the catalog (`options`) and, for an add-on with its own
    nodes, the node settings."""
    options = {name: dict(option) for name, option in (entry.get("options") or {}).items()}
    group = entry.get("node_group")
    if group:
        options["instance_type"] = {"default": group["instance_type"]}
        options["nodes"] = {"default": str(group["nodes"])}
        options["dedicated_nodes"] = {"default": "true"}
    return options


def flag_of(name: str, option: dict | None = None) -> str:
    return (option or {}).get("flag") or _FLAGS.get(name, "--" + name.replace("_", "-"))


def resolve_options(entry: dict, state: dict | None, given: dict[str, str] | None, region: str | None = None) -> dict[str, str]:
    """The settings of an add-on: what the customer gave now, else what is installed, else the default. `{region}` in a default
    is the region of the installation."""
    declared = declared_options(entry)
    given = {k: str(v) for k, v in (given or {}).items() if v is not None}
    unknown = sorted(set(given) - set(declared))
    if unknown:
        raise InstallerError(f"{entry['display_name']} has no setting '{unknown[0]}'.",
                             "Its settings: " + (", ".join(flag_of(name, option) for name, option in declared.items()) or "(none)"))
    chosen = {}
    for name, option in declared.items():
        value = given.get(name) or (state or {}).get("options", {}).get(name)
        if not value:
            if option.get("required"):
                raise InstallerError(f"{entry['display_name']} needs {flag_of(name, option)}.",
                                     f"{flag_of(name, option)}: {option.get('description', '')}".rstrip(": "))
            value = str(option["default"])
        value = str(value)
        if "{region}" in value:
            value = value.replace("{region}", region or "")
        pattern = re.compile(option["pattern"]) if option.get("pattern") else _PATTERNS.get(name, _PATTERNS["model"])
        if not pattern.match(value):
            raise InstallerError(f"'{value}' is not a valid value for {flag_of(name, option)}.",
                                 option.get("description") or ("Use letters, digits and . _ : / - only." if name == "model" else
                                 {"instance_type": "For example c6i.xlarge.", "nodes": "A number from 1 to 10."}.get(name, "")))
        chosen[name] = value
    return chosen


def check_given(entry: dict, given: dict[str, str] | None) -> None:
    """Fail early (before anything is read from AWS) on an unknown setting or a value of the wrong form."""
    declared = declared_options(entry)
    given = {k: str(v) for k, v in (given or {}).items() if v is not None}
    unknown = sorted(set(given) - set(declared))
    if unknown:
        raise InstallerError(f"{entry['display_name']} has no setting '{unknown[0]}'.",
                             "Its settings: " + (", ".join(flag_of(name, option) for name, option in declared.items()) or "(none)"))
    for name, value in given.items():
        option = declared[name]
        pattern = re.compile(option["pattern"]) if option.get("pattern") else _PATTERNS.get(name, _PATTERNS["model"])
        if not pattern.match(value):
            raise InstallerError(f"'{value}' is not a valid value for {flag_of(name, option)}.", option.get("description", ""))


def is_current(entry: dict, state: dict | None, given: dict[str, str] | None = None, region: str | None = None) -> bool:
    """True when the installed add-on already has this entry's version and the settings that would be installed.
    `entry` has its version fixed (see `pin`)."""
    if not state or state["version"] != str(entry["version"]):
        return False
    options = resolve_options(entry, state, given, region)
    return (options == (state.get("options") or {})
            and _search_id(entry, options) == state.get("webSearchToolsetId", "")
            and state.get("deployed", True))


def dedicated(entry: dict, options: dict[str, str]) -> bool:
    return bool(entry.get("node_group")) and options.get("dedicated_nodes") == "true"


def render_values(ctx: Context, entry: dict, options: dict[str, str] | None = None) -> dict:
    """Helm values of the add-on's release, including the `addon` marker that records what it registered in Core."""
    helm = ctx.release["helm_release"]
    options = resolve_options(entry, None, None) if options is None else options
    host, _, prefix = image_registry(ctx, entry).partition("/")
    mapping = {
        "DIAL_RELEASE_NAME": helm["name"],
        "DIAL_NAMESPACE": helm["namespace"],
        "DIAL_CORE_URL": placeholders._service_url(ctx, "core"),
        "SERVICE_URL": placeholders._service_url(ctx, entry.get("service") or _component(entry)),
        "THEMES_HOST": ctx.cfg["domain"]["hosts"]["themes"],
        "IMAGE_REGISTRY": host,
        "ADDON_VERSION": str(entry["version"]),
        "AWS_REGION": ctx.region,
        **{name.upper(): value for name, value in options.items()},
    }
    if entry.get("stack"):                           # outputs of the add-on's own stack, as STACK_<OUTPUT_NAME>
        mapping.update({"STACK_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper(): value
                        for key, value in stack_outputs(ctx, entry["id"]).items()})
    if "PLACEHOLDER_DIAL_API_KEY" in (entry["_dir"] / entry["values"]).read_text():           # the internal API key of the platform
        if not ctx.secret:
            raise InstallerError("The secret is not loaded.", "Run `./dial-install check` and fix what it reports.")
        mapping["DIAL_API_KEY"] = ctx.secret["dial_api_key"]
    chart_values = yaml.safe_load((entry["_dir"] / entry["values"]).read_text()) or {}
    try:
        document = substitute.fill(chart_values, mapping)
        applications = substitute.fill(copy.deepcopy((entry.get("core") or {}).get("applications") or {}), mapping)
        interceptors = substitute.fill(copy.deepcopy((entry.get("core") or {}).get("interceptors") or {}), mapping)
    except substitute.UnresolvedPlaceholders as error:
        raise InstallerError(f"Add-on {entry['id']} uses values this installer cannot provide: {', '.join(error.names)}",
                             "Download the latest installer package.") from error
    if prefix:                                      # dial-extension requires a hostname in image.registry
        document["image"]["repository"] = f"{prefix}/{document['image']['repository']}"
    if dedicated(entry, options):                    # only this add-on runs on its own nodes, and it tolerates exactly their taint
        label = entry["node_group"]["workload"]
        layer_over(document, {"nodeSelector": {"workload": label},
                              "tolerations": [{"key": "dedicated", "operator": "Equal", "value": label, "effect": "NoSchedule"}]})
    document["addon"] = {
        "id": entry["id"], "version": str(entry["version"]), "options": options,
        "applicationTypeSchemas": [placeholders.application_type_schema(ctx, kind) for kind in entry.get("application_types", [])],
        "applications": applications,
        "interceptors": interceptors,
        "interceptorAttachments": attachments(entry, options),
        "stackOutputs": stack_outputs(ctx, entry["id"]) if entry.get("stack") else {},
    }
    if entry.get("web_search_toolset_id"):
        document["addon"]["webSearchToolsetId"] = _search_id(entry, options)
    return document


def attachments(entry: dict, options: dict[str, str]) -> list[dict]:
    """Where the add-on's interceptor is attached in DIAL Core: [{"interceptor", "deployments", "global"}]."""
    attach = (entry.get("core") or {}).get("attach")
    if not attach:
        return []
    deployments = [name for name in options.get(attach.get("deployments_option", ""), "").split(",") if name]
    return [{"interceptor": attach["interceptor"], "deployments": deployments,
             "global": options.get(attach.get("global_option", ""), "false") == "true"}]


def _component(entry: dict) -> str:
    return entry.get("service") or (entry.get("application_types") or [{"component": entry["id"]}])[0]["component"]


def _service(ctx: Context, entry: dict) -> str:
    return f"{ctx.release['helm_release']['name']}-{_component(entry)}"


# ---- steps -------------------------------------------------------------------------------------------------------
def copy_images(ctx: Context, entry: dict, say: Say) -> None:
    pairs = source_images(entry)
    digests = {source: image["digest"] for (source, _), image in zip(pairs, entry["images"]) if image.get("digest")}
    if ctx.cfg["registry"]["provider"] != "ecr-mirror":
        source = image_registry(ctx, entry)
        mirror.verify_sources(ctx, digests)
        say(f"  registry.provider is `public`: the cluster pulls directly from {source}, nothing to copy.")
        return
    say(f"  Copying {len(pairs)} image(s) from {entry['source']['registry']} into your registry")
    copied, skipped = mirror.copy_pairs(
        ctx, pairs, lambda text: say("  " + text.strip()), source_hosts=(entry["source"]["registry"],),
        expected_digests=digests,
        hint=f"The images of {entry['display_name']} {entry['version']} are in Naya's registry "
             f"({entry['source']['registry']}). Check that this machine can reach it (for a private registry, that your AWS account is allowed to pull "
             "from it: ask Naya) and that this version has been published; then run the command again.")
    say(f"  {copied} copied, {skipped} already there")


# ---- the add-on's own node group ---------------------------------------------------------------------------------
def node_stack(ctx: Context, name: str) -> str:
    return f"{ctx.name}-addon-{name}"


def has_stack(entry: dict) -> bool:
    """The add-on owns a CloudFormation stack <name>-addon-<id>: a node group, or its own `stack` (an IAM role ...)."""
    return bool(entry.get("node_group") or entry.get("stack"))


def stack_outputs(ctx: Context, name: str) -> dict[str, str]:
    """Outputs of the add-on's stack (read from CloudFormation, the only state). Placeholders in a dry run without the stack."""
    memo = ctx.cache.setdefault("addon_stack_outputs", {})
    if name not in memo:
        data = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name", node_stack(ctx, name), check=False)
        outputs = {o["OutputKey"]: o["OutputValue"] for o in ((data or {}).get("Stacks") or [{}])[0].get("Outputs", [])}
        if not outputs and ctx.cloud.runner.dry_run:
            return {"RoleArn": "<role-arn>"}
        memo[name] = outputs
    return memo[name]


def deploy_addon_stack(ctx: Context, entry: dict, options: dict[str, str], say: Say) -> None:
    """Create or update the add-on's own stack (`stack:` in the catalog); its parameters come from the add-on's hooks."""
    parameters = _hook(entry, "stack_parameters")
    params = parameters(ctx, entry, options) if parameters else {}
    stack = node_stack(ctx, entry["id"])
    say(f"  CloudFormation stack {stack}")
    _cloudformation(ctx, entry, stack, catalog_dir() / entry["stack"]["template"], params, capabilities=["CAPABILITY_NAMED_IAM"])
    ctx.cache.setdefault("addon_stack_outputs", {}).pop(entry["id"], None)          # read the new outputs


def _cloudformation(ctx: Context, entry: dict, stack: str, template: Path, params: dict, capabilities: list[str] = ()) -> None:
    try:
        ctx.cloud.aws("cloudformation", "deploy", "--stack-name", stack, "--template-file", str(template),
                      "--no-fail-on-empty-changeset", *(["--capabilities", *capabilities] if capabilities else []),
                      "--tags", f"dial-install:installation={ctx.name}", f"dial-install:version={__version__}",
                      f"dial-install:addon={entry['id']}", *[f"{k}={v}" for k, v in ctx.cfg["tags"].items()],
                      "--parameter-overrides", *[f"{k}={v}" for k, v in params.items()], write=True, stream=True)
    except CommandError as error:
        raise InstallerError(
            f"CloudFormation stack {stack} failed.\n{error.stderr}",
            f"See what failed:\n  aws cloudformation describe-stack-events --stack-name {stack} --region {ctx.region} --max-items 15 "
            "--query 'StackEvents[?contains(ResourceStatus,`FAILED`)].[LogicalResourceId,ResourceStatusReason]' --output table\n"
            "If the stack is in ROLLBACK_COMPLETE, delete it first. Then run the same command again.") from error


def node_stack_exists(ctx: Context, name: str) -> bool:
    data = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name", node_stack(ctx, name), check=False)
    if not data or not data.get("Stacks"):
        return False
    return "dial-install:addon" in {t["Key"] for t in data["Stacks"][0].get("Tags", [])}


def deploy_node_group(ctx: Context, entry: dict, options: dict[str, str], say: Say) -> None:
    """Create or update the stack with the add-on's dedicated node group (a node label and taint nobody else uses)."""
    group = entry["node_group"]
    instance_type = options["instance_type"]
    offered = ctx.cloud.aws_json("ec2", "describe-instance-type-offerings", "--location-type", "region",
                                 "--filters", f"Name=instance-type,Values={instance_type}", check=False)
    if offered is not None and not offered.get("InstanceTypeOfferings"):
        raise InstallerError(f"Instance type {instance_type} is not offered in {ctx.region}.", "Choose another with --instance-type.")
    stack = node_stack(ctx, entry["id"])
    template = catalog_dir() / "stacks" / "node-group.yaml"
    say(f"  Node group for {entry['display_name']}: {options['nodes']} x {instance_type} (stack {stack}); this takes a few minutes")
    params = {
        "ClusterName": ctx.cluster_name, "NodeRoleArn": ctx.outputs["compute"]["NodeRoleArn"],
        "PrivateSubnet1Id": ctx.outputs["network"]["PrivateSubnet1Id"], "PrivateSubnet2Id": ctx.outputs["network"]["PrivateSubnet2Id"],
        "InstanceType": instance_type, "Nodes": options["nodes"], "DiskSize": group.get("disk_gb", 50), "WorkloadLabel": group["workload"],
    }
    _cloudformation(ctx, entry, stack, template, params)


def delete_node_group(ctx: Context, name: str, say: Say) -> None:
    """Delete the add-on's stack (its node group, or its own resources such as an IAM role)."""
    stack = node_stack(ctx, name)
    say(f"  Deleting the stack {stack}")
    ctx.cloud.aws("cloudformation", "delete-stack", "--stack-name", stack, write=True)
    if not ctx.cloud.runner.dry_run:
        ctx.cloud.aws("cloudformation", "wait", "stack-delete-complete", "--stack-name", stack, check=False)


def helm_install(ctx: Context, entry: dict, say: Say, options: dict[str, str] | None = None) -> None:
    helm = ctx.release["helm_release"]
    release = release_name(ctx, entry["id"])
    chart = catalog_dir() / entry["chart"]
    handle, path = tempfile.mkstemp(prefix="dial-addon-values-", suffix=".yaml")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            yaml.safe_dump(render_values(ctx, entry, options), stream, default_flow_style=False, allow_unicode=True)
        say(f"  helm upgrade --install {release} ({entry['display_name']} {entry['version']}" + (f", {options}" if options else "") + ")")
        ctx.cloud.helm("upgrade", "--install", release, str(chart), "--namespace", helm["namespace"],
                       "--values", path, "--timeout", "10m", write=True, stream=True)
    finally:
        os.unlink(path)


def wait_ready(ctx: Context, entry: dict, say: Say) -> None:
    if ctx.cloud.runner.dry_run:
        return
    namespace = ctx.release["helm_release"]["namespace"]
    service = _service(ctx, entry)
    say(f"  waiting for deployment/{service}")
    result = ctx.cloud.kubectl("-n", namespace, "rollout", "status", f"deployment/{service}", "--timeout=300s", check=False)
    if result.returncode != 0:
        raise InstallerError(
            f"{entry['display_name']} did not become ready.",
            f"See why: kubectl --context {ctx.cloud.kube_context} -n {namespace} describe pod -l app.kubernetes.io/instance="
            f"{release_name(ctx, entry['id'])}\nAn ImagePullBackOff means the image could not be pulled from {image_registry(ctx, entry)}. "
            "Run the same command again once it is fixed.")


def update_platform(ctx: Context, say: Say, *, core_changed: bool, sync_search: bool) -> None:
    """Refresh the installed chart. Only Core registrations require a manual restart."""
    if not (core_changed or sync_search):
        return
    before = deploy.installed(ctx)
    if not ctx.cache.get("local_chart"):                  # the chart the outside part kept needs no registry
        deploy.registry_login(ctx.cloud, ctx.release["chart"]["repository"])
    deploy.prepare(ctx)
    # The provider and platform are separate Helm releases. An interruption
    # between them can leave even a current provider out of sync.
    search_changed = False
    if sync_search:
        current = deploy.live_values(ctx).get("global", {}).get("webSearchToolsetId", "")
        search_changed = current != ctx.cache["web_search_toolset_id"]
    if not (core_changed or search_changed):
        return
    say("  Updating the platform's add-on settings")
    deploy.helm_upgrade(ctx, say)
    if ctx.cloud.runner.dry_run:
        return
    helm = ctx.release["helm_release"]
    if search_changed:
        # Do not remove the provider while callers still point to it.
        for component in ("chat", "quickapps", "flows-core"):
            name = f"deployment/{helm['name']}-{component}"
            ctx.cloud.kubectl("-n", helm["namespace"], "rollout", "status", name, "--timeout=600s")
    if not core_changed:
        return
    core = f"deployment/{helm['name']}-core"
    ctx.cloud.kubectl("-n", helm["namespace"], "rollout", "restart", core, write=True)      # Core reads its configuration at start
    result = ctx.cloud.kubectl("-n", helm["namespace"], "rollout", "status", core, "--timeout=600s", check=False)
    if result.returncode != 0:
        undo = f"\nTo go back to the previous Core configuration:\n  {deploy.rollback_command(ctx, before['revision'])}" if before else ""
        raise InstallerError("DIAL Core did not become ready after its configuration changed.",
                             f"Check: kubectl --context {ctx.cloud.kube_context} -n {helm['namespace']} get pods{undo}")


def require_platform(ctx: Context) -> None:
    """The platform must be installed, at the release this package resolves to: updating Core's configuration upgrades
    the platform release, and an add-on command must never move the platform to another version by accident."""
    current = deploy.installed(ctx)
    if current is None:
        if ctx.cloud.runner.dry_run:
            return
        raise InstallerError("DIAL is not installed in this cluster yet.", "Run `./dial-install apply` first.")
    target = ctx.release["chart"]["version"]
    if current["chart_version"] != target:
        raise InstallerError(
            f"The installed platform is {current['chart']}, but this configuration selects release {target}.",
            "Run `./dial-install upgrade` first, or set `release:` in dial.yaml to the installed release.")


def _verify(ctx: Context, entry: dict, options: dict[str, str], say: Say, outputs: dict | None = None) -> None:
    verify = _hook(entry, "verify")
    if verify and not ctx.cloud.runner.dry_run:
        say(f"  Checking that {entry['display_name']} works")
        verify(ctx, entry, options, outputs if outputs is not None else (stack_outputs(ctx, entry["id"]) if entry.get("stack") else {}), say)


# ---- the commands, as steps that may run in two places (see handoff.py) -----------------------------------------------
# A step needs either the outside (AWS APIs without a VPC endpoint, Naya's registry) or the cluster. `facts` carries what one
# step hands to the next; it is saved between the two places, so it holds only plain data and no secret.
def _here(ctx: Context, place: str) -> bool:
    from . import handoff
    return handoff.reaches(ctx, place)


def install_steps(ctx: Context, name: str, say: Say, given: dict[str, str] | None, facts: dict) -> list:
    from .handoff import CLUSTER, OUTSIDE
    requested, settings = split_settings(given)
    entry = entry_for(name)
    check_given(entry, settings)

    def prepare():
        options = resolve_options(entry, None, settings, ctx.region)
        if _here(ctx, CLUSTER):                       # everything reachable: check the cluster before anything is created
            _cluster_checks_for_install(ctx, entry, options)
        validate = _hook(entry, "validate")
        if validate:
            validate(ctx, entry, options)
        preflight = _hook(entry, "preflight")
        if preflight:
            preflight(ctx, entry, options, say)
        pinned = pin(ctx, entry, requested)
        say(f"Installing {pinned['display_name']} {pinned['version']}" + (f" ({_describe(options)})" if options else ""))
        copy_images(ctx, pinned, say)
        _deploy_stacks(ctx, pinned, options, say)
        facts.update(version=pinned["version"], options=options,
                     stack_outputs=stack_outputs(ctx, name) if entry.get("stack") else {})

    def deploy_in_cluster():
        pinned, options = _from_facts(ctx, entry, facts)
        _cluster_checks_for_install(ctx, pinned, options, continuing=facts["version"])
        helm_install(ctx, pinned, say, options)
        wait_ready(ctx, pinned, say)
        update_platform(ctx, say, core_changed=registers_in_core(pinned), sync_search=bool(pinned.get("web_search_toolset_id")))
        _verify(ctx, pinned, options, say, facts.get("stack_outputs") or {})
        facts["power"] = _power_cluster_part(ctx, say)
        say(f"\n{pinned['display_name']} {pinned['version']} is installed"
            + (" and registered in DIAL Core." if registers_in_core(pinned) else "."))
        _next_steps(ctx, pinned, say)

    return [("prepare", OUTSIDE, prepare), ("deploy", CLUSTER, deploy_in_cluster),
            ("sleep-wake", OUTSIDE, lambda: _power_outside_part(ctx, say, facts))]


def _cluster_checks_for_install(ctx: Context, entry: dict, options: dict[str, str], continuing: str | None = None) -> None:
    require_platform(ctx)
    states = installed(ctx)
    state = states.get(entry["id"])
    if state and state["version"] != continuing:      # the same version: this install was interrupted and continues
        raise InstallerError(f"{entry['display_name']} is already installed (version {state['version']}).",
                             f"To move to the newest version or change a setting: ./dial-install add-ons upgrade {entry['id']}")
    check_attachments(ctx, entry, options, states)


def upgrade_steps(ctx: Context, name: str, say: Say, given: dict[str, str] | None, facts: dict) -> list:
    from .handoff import CLUSTER, OUTSIDE
    requested, settings = split_settings(given)
    entry = entry_for(name)
    check_given(entry, settings)

    def read_state():
        require_platform(ctx)
        states = installed(ctx)
        state = states.get(name)
        if not state and not ctx.cloud.runner.dry_run:
            raise InstallerError(f"{entry['display_name']} is not installed.", f"Install it with: ./dial-install add-ons install {name}")
        facts.update(state=state, others={k: v for k, v in states.items() if k != name})

    def prepare():
        state = facts.get("state")
        pinned = pin(ctx, entry, requested)
        facts["version"] = pinned["version"]
        if is_current(pinned, state, settings, ctx.region):
            facts.update(noop=True, options=state["options"],
                         stack_outputs=stack_outputs(ctx, name) if entry.get("stack") else {})
            say(f"{entry['display_name']} is already at {pinned['version']} with these settings. Nothing to change in the add-on.")
            return
        options = resolve_options(entry, state, settings, ctx.region)
        validate = _hook(entry, "validate")
        if validate:
            validate(ctx, entry, options)
        preflight = _hook(entry, "preflight")
        if preflight:
            preflight(ctx, entry, options, say)
        say(f"Upgrading {entry['display_name']} {state['version'] if state else '?'} -> {pinned['version']}"
            + (f" ({_describe(options)})" if options else ""))
        copy_images(ctx, pinned, say)
        _deploy_stacks(ctx, pinned, options, say)
        facts.update(options=options, stack_outputs=stack_outputs(ctx, name) if entry.get("stack") else {},
                     drop_node_group=bool(entry.get("node_group")) and not dedicated(entry, options) and node_stack_exists(ctx, name))

    def deploy_in_cluster():
        pinned, options = _from_facts(ctx, entry, facts)
        state = facts.get("state")
        sync_search = bool(pinned.get("web_search_toolset_id") or (state or {}).get("webSearchToolsetId"))
        if facts.get("noop"):
            update_platform(ctx, say, core_changed=False, sync_search=sync_search)
            _verify(ctx, pinned, options, say, facts.get("stack_outputs") or {})
            return
        check_attachments(ctx, entry, options, facts.get("others") or {})
        helm_install(ctx, pinned, say, options)
        if state and entry.get("stack") and state.get("stackOutputs") and state["stackOutputs"] != facts.get("stack_outputs"):
            restart(ctx, pinned, say)                 # e.g. a new role: credentials are injected only when a pod starts
        wait_ready(ctx, pinned, say)
        rendered = render_values(ctx, pinned, options)["addon"]
        core_changed = state is None or any(state.get(key) != rendered[field] for key, field in (
                ("schemas", "applicationTypeSchemas"), ("applications", "applications"), ("interceptors", "interceptors"),
                ("attachments", "interceptorAttachments")))
        update_platform(ctx, say, core_changed=core_changed, sync_search=sync_search)
        _verify(ctx, pinned, options, say, facts.get("stack_outputs") or {})
        say(f"\n{entry['display_name']} is now at {pinned['version']}.")

    def finish():
        if facts.get("drop_node_group"):
            delete_node_group(ctx, name, say)         # switched to the shared nodes: the pod has moved, the node group is not needed

    def power_cluster():
        if not facts.get("noop"):
            facts["power"] = _power_cluster_part(ctx, say)

    def power_outside():
        if not facts.get("noop"):
            _power_outside_part(ctx, say, facts)

    return [("read", CLUSTER, read_state), ("prepare", OUTSIDE, prepare), ("deploy", CLUSTER, deploy_in_cluster),
            ("finish", OUTSIDE, finish), ("sleep-wake-config", CLUSTER, power_cluster), ("sleep-wake", OUTSIDE, power_outside)]


def remove_steps(ctx: Context, name: str, say: Say, facts: dict, keep_images: bool = False) -> list:
    from .handoff import CLUSTER, OUTSIDE
    entry = entry_for(name)

    def detach():
        state = installed(ctx).get(name)
        helm = ctx.release["helm_release"]
        if state:
            require_platform(ctx)
            ctx.cache["addon_exclude"] = {name}
            update_platform(ctx, say, core_changed=bool(state["schemas"] or state.get("applications") or state.get("interceptors")),
                            sync_search=bool(entry.get("web_search_toolset_id") or state.get("webSearchToolsetId")))
            say(f"  Removing the Helm release {state['release']}")
            ctx.cloud.helm("uninstall", state["release"], "--namespace", helm["namespace"], write=True)
        else:
            say(f"  {entry['display_name']} is not installed in the cluster.")
        facts["release_left"] = bool(not ctx.cloud.runner.dry_run and name in installed(ctx))

    def clean():
        if has_stack(entry) and node_stack_exists(ctx, name):
            delete_node_group(ctx, name, say)
        for repo in [] if keep_images else repositories(ctx, entry):
            say(f"  Deleting image repository {repo}")
            ctx.cloud.aws("ecr", "delete-repository", "--repository-name", repo, "--force", write=True)
        left = [f"Helm release {release_name(ctx, name)}"] if facts.get("release_left") else []
        if not ctx.cloud.runner.dry_run:
            if has_stack(entry) and node_stack_exists(ctx, name):
                left.append(f"stack {node_stack(ctx, name)}")
            if not keep_images:
                left += [f"image repository {repo}" for repo in repositories(ctx, entry)]
        facts["left"] = left

    def power_cluster():
        facts["power"] = _power_cluster_part(ctx, say)

    return [("detach", CLUSTER, detach), ("clean", OUTSIDE, clean), ("sleep-wake-config", CLUSTER, power_cluster),
            ("sleep-wake", OUTSIDE, lambda: _power_outside_part(ctx, say, facts))]


def _from_facts(ctx: Context, entry: dict, facts: dict) -> tuple[dict, dict[str, str]]:
    """The pinned entry and the settings decided by an earlier step; the stack outputs it saw become known here too."""
    _check_pinned_version(entry, facts["version"])
    if facts.get("stack_outputs"):
        ctx.cache.setdefault("addon_stack_outputs", {})[entry["id"]] = facts["stack_outputs"]
    return {**entry, "version": facts["version"]}, dict(facts["options"])


def _deploy_stacks(ctx: Context, entry: dict, options: dict[str, str], say: Say) -> None:
    if dedicated(entry, options):
        deploy_node_group(ctx, entry, options, say)
    if entry.get("stack"):
        deploy_addon_stack(ctx, entry, options, say)


def _power_cluster_part(ctx: Context, say: Say) -> dict | None:
    """The sleep / wake configuration must know the add-on's node group and workloads (built from the cluster)."""
    from . import power
    if not power.enabled(ctx) or not power.control_exists(ctx):
        return None
    return power.cluster_part(ctx, say)


def _power_outside_part(ctx: Context, say: Say, facts: dict) -> None:
    from . import power
    if facts.get("power"):
        power.deploy(ctx, say, facts["power"])


def run_here(steps: list) -> None:
    """Run every step in this place (tests, and a machine that reaches both)."""
    for _name, _place, action in steps:
        action()


def install(ctx: Context, name: str, say: Say, given: dict[str, str] | None = None) -> None:
    run_here(install_steps(ctx, name, say, given, {}))


def _describe(options: dict[str, str]) -> str:
    return ", ".join(f"{name}: {value}" for name, value in options.items())


def upgrade(ctx: Context, name: str, say: Say, given: dict[str, str] | None = None) -> bool:
    """Move to the newest version (looked up now) or the one asked for, or change a setting. Returns False when nothing needs to
    change; an add-on with its own checks is then checked again."""
    facts: dict = {}
    run_here(upgrade_steps(ctx, name, say, given, facts))
    return not facts.get("noop")


def restart(ctx: Context, entry: dict, say: Say) -> None:
    namespace = ctx.release["helm_release"]["namespace"]
    say(f"  restarting deployment/{_service(ctx, entry)}")
    ctx.cloud.kubectl("-n", namespace, "rollout", "restart", f"deployment/{_service(ctx, entry)}", write=True)


def _next_steps(ctx: Context, entry: dict, say: Say) -> None:
    kinds = ", ".join(f"'{k['display_name']}'" for k in entry.get("application_types", []))
    if kinds:
        say(f"Application type(s) now available in DIAL: {kinds}. Create an application of that type to use it.")


def repositories(ctx: Context, entry: dict) -> list[str]:
    """Repositories in the customer's ECR that belong to this add-on and carry this installation's tag."""
    names = []
    for image in entry["images"]:
        repo = image["repository"]
        described = ctx.cloud.aws_json("ecr", "describe-repositories", "--repository-names", repo, check=False)
        if not described:
            continue
        tags = ctx.cloud.aws_json("ecr", "list-tags-for-resource", "--resource-arn",
                                  described["repositories"][0]["repositoryArn"], check=False) or {}
        if {t["Key"]: t["Value"] for t in tags.get("tags", [])}.get("dial-install:installation") == ctx.name:
            names.append(repo)
    return names


def remove(ctx: Context, name: str, say: Say, *, keep_images: bool = False) -> list[str]:
    """Remove everything the add-on created. Returns what is still left (empty when clean)."""
    facts: dict = {}
    run_here(remove_steps(ctx, name, say, facts, keep_images))
    return facts.get("left", [])


def leftovers(ctx: Context, entry: dict, *, keep_images: bool = False) -> list[str]:
    if ctx.cloud.runner.dry_run:
        return []
    left = []
    if entry["id"] in installed(ctx):
        left.append(f"Helm release {release_name(ctx, entry['id'])}")
    if has_stack(entry) and node_stack_exists(ctx, entry["id"]):
        left.append(f"stack {node_stack(ctx, entry['id'])}")
    if not keep_images:
        left += [f"image repository {repo}" for repo in repositories(ctx, entry)]
    return left


def release_names(ctx: Context) -> list[str]:
    """Helm releases of every installed add-on (used by `uninstall`)."""
    return [state["release"] for _, state in sorted(installed(ctx).items())]


# ---- listing -----------------------------------------------------------------------------------------------------
def rows(ctx: Context | None) -> list[dict]:
    """One row per catalog add-on. With a reachable installation `status` tells what is installed and the version is the newest
    one in the registry right now; otherwise `status` is None and a `latest` entry shows as `latest`."""
    current = installed(ctx) if ctx is not None else None
    result = []
    for name, entry in load_catalog().items():
        version = str(entry["version"])
        if ctx is not None and version == "latest":
            try:
                version = pin(ctx, entry)["version"]
            except InstallerError:
                pass                                  # the registry cannot be read from here: show `latest`
        state = (current or {}).get(name)
        if current is None:
            status = None
        elif not state:
            status = "not installed"
        elif state["version"] == version:
            status = f"installed {state['version']}" + (f" ({_describe(state['options'])})" if state.get("options") else "")
        elif version == "latest":
            status = f"installed {state['version']}"
        else:
            status = f"installed {state['version']} (upgrade to {version} available)"
        result.append({"id": name, "name": entry["display_name"], "version": version,
                       "description": entry["description"], "status": status})
    return result
