"""The customer-facing commands: check, plan, apply, upgrade, status."""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__, addons, adopt, checks, config, deploy, desktop, endpoints, handoff, infra, mirror, power, releases, screen, users
from . import cilium as cilium_mod, modules as modules_mod, uninstall as uninstall_mod
from .bootstrap import Bootstrap
from .cloud import Cloud
from .context import Context
from .errors import InstallerError, SessionExpired
from .findings import FAIL, WARN, Finding, blocking, fail, ok, render
from .modules import Module
from .runner import Runner


@dataclass
class Options:
    config_path: Path
    profile: str | None = None
    assume_yes: bool = False
    continue_run: bool = False
    log_path: Path | None = None                       # the file that keeps everything the screen showed
    dry_run: bool = False
    release: str | None = None
    chart_path: Path | None = None
    with_infra: bool = False
    keep_images: bool = False
    keep_secret: bool = False
    keep_snapshot: bool = False
    allow_missing_images: int = 0
    addon: str | None = None
    addon_settings: dict | None = None      # settings given by flags, e.g. {"model": "..."}


Say = Callable[[str], None]


def build_context(options: Options, runner: Runner, *, inspect_cluster: bool = True) -> tuple[Context, list[Module]]:
    raw = config.load(options.config_path)
    cloud = Cloud(runner, raw["aws"]["region"], options.profile, kube_context=f"dial-{raw['name']}")
    source = raw.get("registry", {}).get("source")
    repository = releases.chart_repository(releases.load_defaults(), source)[1]
    if options.chart_path:                      # vendor pre-publish check: the chart and its release.yaml are local
        release = releases.from_local_chart(options.chart_path, source)
    else:
        requested = releases.normalize(options.release or raw.get("release") or "latest")
        releases.require_version(requested)
        try:
            release = releases.resolve(requested, cloud,
                                       login=lambda: deploy.registry_login(cloud, repository), source=source)
        except InstallerError:
            if requested == "latest" or requested in releases.bundled_ids():
                raise  # A damaged bundled release cannot be repaired with an older saved chart.
            saved = handoff.saved_chart_dir(cloud, raw["name"], raw["aws"]["region"])    # inside a closed VPC: the kept chart
            if saved is None:
                raise
            release = releases.from_local_chart(saved, source)
            if release["release"] != requested or config.load_yaml(saved / "Chart.yaml")["version"] != requested:
                raise InstallerError(f"The saved chart does not match requested release {requested}.")
            options = dataclasses.replace(options, chart_path=saved)
    resolved = config.resolve(raw, release)
    ctx = Context(cfg=resolved, release=release, cloud=cloud)
    ctx.cache["preserve_public_endpoint"] = "public_endpoint" not in raw.get("kubernetes", {})
    # Old wizard files omitted this setting. Power validation and resumed operations need
    # the current API mode even when the compute module's preflight is not run.
    if inspect_cluster and ctx.cache["preserve_public_endpoint"] and not runner.dry_run:
        cluster = ctx.existing_cluster()
        if cluster:
            vpc = cluster.get("resourcesVpcConfig")
            public = vpc.get("endpointPublicAccess") if isinstance(vpc, dict) else None
            if not isinstance(public, bool):
                raise InstallerError(f"Cannot determine the current API access mode for {ctx.cluster_name}.")
            resolved["kubernetes"]["public_endpoint"] = public
    problems = config.semantic_errors(resolved)
    if problems:
        raise InstallerError(
            f"{options.config_path} has {len(problems)} problem(s):\n  - " + "\n  - ".join(problems),
            "Fix the lines above and run the command again.",
        )
    selected = modules_mod.select(resolved)
    ctx.modules = selected
    if options.chart_path:
        ctx.cache["local_chart"] = options.chart_path
    ctx.cache["allow_missing_images"] = options.allow_missing_images
    ctx.cache["preserve_user_management"] = "user_management" not in raw.get("features", {})
    ctx.cache["output_dir"] = options.config_path.resolve().parent        # where files for the customer (the Desktop connection file) go
    return ctx, selected


def _release_label(ctx: Context) -> str:
    return f"{ctx.release['release']} (from {ctx.release['release_source']})"


# ---- releases ---------------------------------------------------------------
def cmd_releases(options: Options, runner: Runner, say: Say) -> int:
    index = releases.bundled_index()
    say("Releases included in this installer:")
    for release_id in index["releases"]:
        marker = "  (latest)" if release_id == index["latest"] else ""
        manifest = releases.load_bundled(release_id)
        say(f"  {release_id}{marker}")
        for line in (manifest.get("notes") or "").strip().splitlines():
            say(f"      {line}")
    say("\nAny release published in the Marketplace registry can also be used: set `release: <id>` in dial.yaml.")
    return 0


# ---- check ------------------------------------------------------------------
def _artifact_findings(ctx: Context, *, include_cilium: bool = False) -> list[Finding]:
    try:
        if "images" in ctx.release:
            mirror.check_artifacts(ctx)
            if include_cilium and ctx.cfg["kubernetes"]["cni"] == "cilium":
                mirror.check_artifacts(ctx, cilium=True)
        mirror.check_artifact_destinations(ctx)
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("registry", error.message, error.hint)]
    return []


def collect_findings(ctx: Context, modules: list[Module], *, with_chart: bool = True) -> list[Finding]:
    findings: list[Finding] = [ok("config", "dial.yaml is valid")]
    findings += checks.tool_findings(ctx)
    identity = checks.identity_finding(ctx)
    findings += identity
    if any(f.level == FAIL for f in identity + [f for f in findings if f.subject == "tools"]):
        return findings                      # nothing else can be checked without tools and credentials
    findings += checks.secret_findings(ctx)
    findings += checks.certificate_findings(ctx)
    findings += checks.license_findings(ctx)
    chart = checks.chart_findings(ctx) if with_chart else []
    findings += chart
    for module in modules:
        if module.slot == "registry" and any(f.level == FAIL for f in chart):
            continue                          # the image list comes from the chart; nothing to check without it
        findings += module.check(ctx)
    if not any(f.subject in ("network", "endpoints") for f in blocking(findings)):
        findings += power.findings(ctx)
    if with_chart and not blocking(findings):
        findings += _artifact_findings(ctx)
    findings += infra.template_size_findings(modules)
    findings += infra.state_findings(ctx, modules)
    return findings


def cmd_check(options: Options, runner: Runner, say: Say) -> int:
    ctx, modules = build_context(options, runner)
    say(f"Checking installation '{ctx.name}' in {ctx.region}, release {_release_label(ctx)} ...")
    findings = collect_findings(ctx, modules)
    for finding in findings:
        say(render(finding))
    problems = blocking(findings)
    say("")
    if problems:
        say(f"{len(problems)} problem(s) must be fixed before `apply`. Run `./dial-install check` again afterwards.")
        return 1
    say("All checks passed. Next: ./dial-install plan")
    return 0


# ---- uninstall --------------------------------------------------------------
def cmd_uninstall(options: Options, runner: Runner, say: Say, ask: Callable[[str], str] = input) -> int:
    """Remove everything this installation created. Asks for the installation name unless --yes."""
    ctx, _ = build_context(options, runner)
    if ctx.cfg.get("adopt"):
        raise InstallerError("This installation was made by the earlier installer and adopted; `uninstall` does not remove it.",
                             "Its stacks belong to that installer. Delete them in CloudFormation (top stack "
                             f"{ctx.cfg['adopt']['stack']}) if you really want to remove it.")
    identity = checks.identity_finding(ctx)
    if any(f.level == FAIL for f in identity):
        for finding in identity:
            say(render(finding))
        return 1
    worker = uninstall_mod.Uninstaller(ctx, say, keep_images=options.keep_images, keep_secret=options.keep_secret,
                                       keep_snapshot=options.keep_snapshot)
    say(f"This will permanently remove installation '{ctx.name}' from account {ctx.account_id()} in {ctx.region}:")
    for line in worker.plan():
        say(f"  - {line}")
    say("\nThe database and everything stored in it will be deleted.")
    if not options.dry_run and not options.assume_yes:
        if ask(f"Type the installation name ({ctx.name}) to continue: ").strip() != ctx.name:
            say("Cancelled. Nothing was changed.")
            return 0
    left = worker.run()
    say("")
    if left:
        say("Still present (run `./dial-install uninstall` again, it continues):")
        for item in left:
            say(f"  - {item}")
        return 1
    say("Done. Nothing of this installation is left." + (" (dry run: nothing was changed)" if options.dry_run else ""))
    return 0


# ---- mirror -----------------------------------------------------------------
def cmd_mirror(options: Options, runner: Runner, say: Say) -> int:
    """Copy the product images into the account's private ECR and nothing else. `apply` does the same step
    and skips images that are already there, so this can run anywhere with fast access to both registries,
    for example AWS CloudShell, before or while the infrastructure is being created."""
    ctx, modules = build_context(options, runner, inspect_cluster=False)
    module = next((m for m in modules if m.slot == "registry" and m.has_hook("before_platform")), None)
    if "images" not in ctx.release and ctx.cfg["registry"]["provider"] == "public":
        say("registry.provider is `public`: there is nothing to copy.")
        return 0
    problems = blocking(checks.identity_finding(ctx)) or blocking(checks.chart_findings(ctx))
    if not problems and module:
        problems = blocking(module.check(ctx))
    if not problems:
        problems = _artifact_findings(ctx, include_cilium=True)
    if problems:
        for finding in problems:
            say(render(finding))
        return 1
    deploy.registry_login(ctx.cloud, ctx.release["chart"]["repository"])
    if ctx.cfg["kubernetes"]["cni"] == "cilium":
        copied, skipped = cilium_mod.copy_images(ctx, say)
        say(f"  Cilium images: {copied} copied, {skipped} already present")
    if "images" in ctx.release:
        mirror.copy_artifacts(ctx, say)
    if module is not None:
        module.before_platform(ctx, say)
    say("\nImages are in your registry. Run `./dial-install apply` to continue.")
    return 0


# ---- plan -------------------------------------------------------------------
def cmd_plan(options: Options, runner: Runner, say: Say) -> int:
    ctx, modules = build_context(options, runner)
    findings = collect_findings(ctx, modules)
    if blocking(findings):
        for finding in findings:
            say(render(finding))
        say("\nFix the problems above first (`./dial-install check` lists them).")
        return 1

    say(f"Plan for '{ctx.name}' in {ctx.region} (dial-install {__version__}, release {_release_label(ctx)})\n")
    for finding in findings:
        if finding.level == WARN or finding.subject in ("license", "endpoints"):
            say(render(finding))
    say("Infrastructure (CloudFormation stacks):")
    for module in modules:
        action_name = infra.planned_action(ctx, module).upper()
        name = ctx.stack_name(module.slot) if module.stack_file else "(no stack)"
        description = module.description
        if module.label == "network/create":
            public = ctx.cfg["network"]["public_subnets"]
            description = ("Two private and two public subnets, internet gateway and NAT." if public else
                           "Two private subnets only. No public subnets, internet gateway or NAT.")
        elif module.slot == "endpoints" and action_name == "SKIP":
            description = ("All required endpoints are provided by the customer." if module.stack_file else
                           "The network owner provides connectivity.")
        say(f"  {action_name:<7} {name:<28} {module.label}: {description}")
    say(f"  Load balancer: {ctx.cfg['network']['exposure']}. EKS API: "
        f"{'public and private' if ctx.cfg['kubernetes']['public_endpoint'] else 'private only'}.")
    if not ctx.cfg.get("adopt"):
        for group, sizing in ctx.cfg["sizing"]["node_groups"].items():
            say(f"  {group}: {sizing['instance_type']}, min/desired/max {sizing['min']}/{sizing['desired']}/{sizing['max']}")
        say(f"  Core disk: {ctx.cfg['sizing']['node_groups']['core']['disk_gb']} GiB")
    repository, version = deploy.chart_ref(ctx)
    say(f"\nPlatform: release {ctx.release['release']}, chart {version}")
    db = ctx.cfg["database"]
    capacity = "" if ctx.cfg.get("adopt") else f", {db['min_capacity']}–{db['max_capacity']} ACU"
    say(f"  Kubernetes {ctx.cfg['kubernetes']['version']}, Aurora PostgreSQL {db['engine_version']}{capacity}")
    hosts = ctx.cfg["domain"]["hosts"]
    say("Service host names:")
    for service, host in hosts.items():
        say(f"  {service:<9} https://{host}")
    say("\nAfter `apply` finishes you must:")
    say("  1. Create DNS records for the host names above (apply prints the exact records).")
    say("  2. Activate the tiers you need in DIAL Admin → License Management.")
    say("  3. Enable access to the Bedrock models you want to use in the AWS console.")
    say("\nNothing has been changed. To proceed: ./dial-install apply")
    return 0


# ---- apply ------------------------------------------------------------------
def _confirm(options: Options, say: Say, question: str, ask: Callable[[str], str] = input) -> bool:
    if options.assume_yes or options.dry_run:
        return True
    return ask(f"{question} [y/N]: ").strip().lower() in ("y", "yes")


class _Stop(Exception):
    """Ends a command early with an exit code (a refused check, a cancelled question); nothing is marked done."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _outputs(ctx: Context, modules: list[Module]) -> None:
    """Stack outputs: from CloudFormation, or, inside a closed VPC, from what the outside part saved."""
    if ctx.outputs:
        return
    if handoff.reaches(ctx, handoff.OUTSIDE):
        infra.load_outputs(ctx, modules)
        return
    saved = handoff.outputs_from_state(ctx)
    if not saved:
        raise InstallerError("This CloudShell cannot reach CloudFormation, and nothing was prepared for it yet.",
                             "Start in an ordinary CloudShell (not a VPC one) with the same command.")
    ctx.outputs.update(saved)


def _cluster_ready(ctx: Context, modules: list[Module], say: Say, *, chart_saved: bool = False) -> None:
    """Before cluster work: outputs, a kubeconfig, and in a closed VPC the chart the outside part kept."""
    _outputs(ctx, modules)
    ctx.verify_cluster()
    # The outside preflight may have run before the domain existed or in another network.
    if ctx.cfg["network"]["provider"] in ("existing-vpc", "shared-vpc") and "cognito" not in ctx.cache:
        for finding in endpoints.cognito_reachability(ctx, ctx.outputs["identity"]["CognitoHostedUIUrl"]):
            say(render(finding))
    fresh_shell = ctx.secret is None
    if fresh_shell:
        from . import secrets as secrets_mod
        ctx.secret = secrets_mod.fetch(ctx.cloud, ctx.secret_arn)
    if not ctx.cloud.runner.dry_run:
        ctx.cloud.aws("eks", "update-kubeconfig", "--name", ctx.cluster_name, "--alias", ctx.cloud.kube_context, write=True)
    # A new VPC shell can reach CloudFormation over NAT without having a Helm registry login.
    if chart_saved or not handoff.reaches(ctx, handoff.OUTSIDE):
        if not handoff.use_saved_chart(ctx):
            raise InstallerError("The platform chart was not prepared for this CloudShell.",
                                 "Resume in the original shell to prepare the VPC package.")
    elif fresh_shell and not ctx.cache.get("local_chart"):
        deploy.registry_login(ctx.cloud, ctx.release["chart"]["repository"])


def _run(progress: handoff.Progress, steps: list, say: Say, *, options: Options | None = None) -> int:
    def stage_for_vpc(step: str):
        # A first handoff can also happen after a connected run failed in the cluster.
        ctx, facts = progress.ctx, progress.facts
        need_chart = step != "cilium" or ctx.release["release"] not in releases.bundled_ids()
        outside = handoff.reaches(ctx, handoff.OUTSIDE)
        if facts.get("package_saved") and (not need_chart or facts.get("chart_saved")) and not outside:
            return
        if not outside:
            raise InstallerError("The VPC package has not been prepared.",
                                 "Resume from an ordinary CloudShell with access to AWS and the image registries.")
        facts["package_saved"] = False               # the package is made again at every handoff: it carries this installer's code
        if need_chart and not facts.get("chart_saved"):
            handoff.save_chart(ctx, say)
            facts["chart_saved"] = True
        if not facts.get("package_saved"):
            handoff.save_package(ctx, options.config_path)
            facts["package_saved"] = True
        progress.save()

    try:
        progress.run(steps, say, before_cluster_handoff=stage_for_vpc if options else None)
    except _Stop as stop:
        if (stop.code == 0 and progress.command == "upgrade" and progress.done("prepare")
                and not progress.done("platform") and not progress.facts.get("confirmed")):
            if handoff.load_state(progress.ctx) != progress.state:
                raise InstallerError("Upgrade cancelled, but the saved progress changed. Its current record was kept.")
            progress.finish()  # An explicit decline ends this attempt. Errors retain the checkpoint.
        return stop.code
    return 0


NEW, PARTIAL, FINISHED, UNKNOWN = "new", "partial", "finished", "unknown"


def _compute_index(modules: list[Module]) -> int:
    return next(i for i, module in enumerate(modules) if module.slot == "compute")


def _needs_cilium_bootstrap(ctx: Context, progress: handoff.Progress) -> bool:
    """Never send an existing cluster with workers back to its empty control-plane phase."""
    if ctx.cfg.get("adopt") or ctx.cfg["kubernetes"]["cni"] != "cilium":
        return False
    if progress.state["done"]:
        return progress.done("control-plane")
    if progress.facts.get("stacks_ready") or progress.facts.get("check_release"):
        return False
    stack = infra.settled_stack(ctx, "compute")
    if not stack:
        return True
    return any(p["ParameterKey"] == "Phase" and p.get("ParameterValue") == "bootstrap"
               for p in stack.get("Parameters", []))


def installation_state(ctx: Context, modules: list[Module], progress: handoff.Progress) -> str:
    """A complete set of stacks cannot tell us whether the platform or final setup ran."""
    outside = handoff.reaches(ctx, handoff.OUTSIDE)
    stacks_ready = progress.facts.get("stacks_ready") is True
    if outside:
        statuses = [infra.module_status(ctx, m) for m in modules if m.stack_file]
        complete = all(s in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "IMPORT_COMPLETE", "EXTERNAL_COMPLETE") for s in statuses)
        if not progress.stored:
            if all(s in (None, "EXTERNAL_COMPLETE") for s in statuses):
                return NEW
            if not complete:
                return PARTIAL
            if not handoff.reaches(ctx, handoff.CLUSTER):
                return UNKNOWN
            release = deploy.installed(ctx)
            return FINISHED if release and release["status"] == "deployed" else PARTIAL
        if (stacks_ready or progress.done("infrastructure")) and not complete:
            raise InstallerError("The saved installation progress no longer matches the infrastructure stacks.",
                                 "Check CloudFormation before resuming. The saved progress was left unchanged.")
    if not progress.stored:
        raise InstallerError("CloudFormation is unreachable and there is no saved progress to resume.",
                             "Start in an ordinary CloudShell with CloudFormation access.")
    if progress.done("finish"):
        return PARTIAL
    if progress.facts.get("confirmed") is not True:
        raise InstallerError("The saved progress has no installation confirmation. Check progress.json before resuming.")
    if progress.done("platform") and not progress.facts.get("noop"):
        if not {"account", "records", "power", "istio_hostname"}.issubset(progress.facts):
            raise InstallerError("The saved progress is missing platform results needed to finish the installation.")
    if progress.done("infrastructure") and not stacks_ready:
        raise InstallerError("The saved progress is missing the completed infrastructure checkpoint.")
    if stacks_ready or progress.done("control-plane"):
        ready_modules = modules if stacks_ready else modules[:_compute_index(modules) + 1]
        saved = progress.state["outputs"]
        if (any(not isinstance(saved.get(m.slot), dict) or not set(m.provides).issubset(saved[m.slot]) for m in ready_modules)
                or saved["storage"]["S3BucketName"] != handoff.bucket(ctx)
                or saved["compute"]["ClusterName"] != ctx.cluster_name):
            raise InstallerError("The saved infrastructure outputs are incomplete or belong to another installation.")
        if outside:
            if progress.done("infrastructure"):   # otherwise collect_findings checks the network before preparation
                problems = blocking([f for m in modules if m.slot in ("network", "endpoints") for f in m.check(ctx)])
                if problems:
                    raise InstallerError("Cannot verify the network for the interrupted installation.",
                                         "\n".join(render(f) for f in problems))
            infra.load_outputs(ctx, ready_modules)
            if any(saved[m.slot] != ctx.outputs[m.slot] for m in ready_modules):
                raise InstallerError("Stack outputs changed after the installation paused. Check the stacks before resuming.")
            if progress.done("infrastructure"):
                endpoints.verify_deployed(ctx)
        else:
            ctx.outputs.update({m.slot: saved[m.slot] for m in ready_modules})
    return PARTIAL


def _already_installed(ctx: Context, say: Say) -> None:
    say(f"\nHelm reports the DIAL release for '{ctx.name}' as deployed. No platform changes will be made.\n\n"
        "What you can do next:\n"
        "  ./dial-install status                 show the installation, the DNS records and the sign-in file for DIAL X Desktop\n"
        "  ./dial-install upgrade                move to a newer DIAL version (update release in the existing dial.yaml)\n"
        "  ./dial-install upgrade --with-infra   also bring the AWS infrastructure (network, cluster, database) up to date\n"
        "  ./dial-install add-ons list           optional products (AI Brain, AI RAG, ...)\n"
        "  ./dial-install sleep / wake           stop the environment to save cost, and start it again\n"
        "  ./dial-install uninstall              remove everything this installation created")


def cmd_apply(options: Options, runner: Runner, say: Say, ask: Callable[[str], str] = input) -> int:
    ctx, modules = build_context(options, runner)
    progress = handoff.Progress(ctx, "apply")
    facts = progress.facts
    state = NEW if runner.dry_run else installation_state(ctx, modules, progress)
    if state == FINISHED:
        _already_installed(ctx, say)
        return 0
    if state == UNKNOWN:
        if not options.continue_run:
            raise InstallerError("The stacks exist, but there is no saved progress and the cluster API is unreachable.",
                                 "Check the release from a network with cluster access. If installation stopped during preparation, "
                                 "run `./dial-install apply --continue` with the original configuration to repeat preparation.")
        facts["check_release"] = True
    if progress.done("finish"):
        say("Installation steps have finished. Retrying progress cleanup only.")
    elif progress.stored:
        say("Resuming the interrupted installation with its saved settings.\n")
    elif state != NEW:
        say("Existing infrastructure found without saved progress. Checking the installation before proceeding.\n")

    if getattr(say, "is_screen", False):
        say.plan([*[(m.slot, f"AWS: {m.slot}") for m in modules], ("images", "Copy product images"),
                  ("cluster", "Prepare the cluster"), ("mesh", "Install Knative and Istio"), ("databases", "Prepare the databases"),
                  ("platform", "Install DIAL"), ("services", "Wait for DIAL services"),
                  ("signin", "Users and sign-in"), ("dns", "Private DNS"), ("power", "Sleep / wake control"), ("finish", "Finishing")])

    def show(done: list[str]) -> None:
        if getattr(say, "is_screen", False) and not say.shown:
            say.done_before(done)
            say.start()
            ctx.cache["board"] = True

    infra_rows = [*[m.slot for m in modules], "images"]
    split_cilium = _needs_cilium_bootstrap(ctx, progress)
    compute = _compute_index(modules)
    resumed_after_control_plane = progress.done("control-plane")

    def storage_ready():
        facts["confirmed"] = True
        progress.save()
        handoff.save_config(ctx, options.config_path)

    def preflight():
        findings = collect_findings(ctx, modules)
        for finding in findings:
            say(render(finding))
        if blocking(findings):
            say("\nFix the problems above first, then run `./dial-install apply` again.")
            raise _Stop(1)
        question = ("Repeat image and cluster access preparation using the existing stacks?" if facts.get("check_release")
                    else "Create or update the resources listed by `plan`?")
        principal = None if runner.dry_run else ctx.caller_principal()
        if not facts.get("confirmed"):
            if not _confirm(options, say, "\n" + question, ask):
                say("Cancelled. Nothing was changed.")
                raise _Stop(0)
        elif principal and principal != facts.get("grant_principal") and principal not in ctx.cfg["kubernetes"]["admin_arns"]:
            # A saved confirmation, including an earlier --yes, never grants a new principal cluster-admin.
            if ask(f"Resume as a different identity and grant cluster-admin to {principal}? [y/N]: ").strip().lower() not in ("y", "yes"):
                raise InstallerError("The new cluster administrator was not approved.",
                                     "Resume with the original IAM identity. The saved progress was left unchanged.")
        facts["grant_principal"] = principal
        say("\nIf the session ends, resume with the same account, configuration and release.\n"
            "  ./dial-install apply\nThe installer checks the last recorded stage and prints any required handoff.")
        power.require_awake(ctx)                    # an installation put to sleep has no nodes: wake it first
        say("\n[1/3] Infrastructure")

    def control_plane():
        preflight()
        show([])
        infra.deploy(ctx, modules[:compute + 1], say, on_storage_ready=storage_ready, compute_phase="bootstrap")
        ctx.verify_cluster()
        cilium_mod.prepare(ctx, say)

    def install_cilium():
        show(infra_rows[:compute])
        screen.step(say, "compute", "Installing Cilium before workers")
        cilium_mod.install(ctx, say)

    def infrastructure():
        if not split_cilium or resumed_after_control_plane:
            preflight()
        if facts.get("stacks_ready") is True:
            endpoints.verify_deployed(ctx)
            show(infra_rows[:-1])
            say("CloudFormation stacks and outputs verified. Repeating image and access preparation.")
        else:
            show([])
            if facts.get("check_release"):
                infra.load_outputs(ctx, modules)
                storage_ready()
            elif split_cilium:
                endpoints.verify_deployed(ctx)
                infra.deploy(ctx, modules[compute:], say, compute_phase="final")
            else:
                infra.deploy(ctx, modules, say, on_storage_ready=storage_ready)
            facts["stacks_ready"] = True
            progress.save()
        deploy.registry_login(ctx.cloud, ctx.release["chart"]["repository"])
        if "images" in ctx.release:
            mirror.copy_artifacts(ctx, say)
        _before_platform(ctx, say)
        ctx.verify_cluster()
        Bootstrap(ctx, say).grant_caller()

    def platform():
        _cluster_ready(ctx, modules, say, chart_saved=facts.get("chart_saved", False))
        if facts.get("check_release"):
            current = deploy.installed(ctx)
            if current and current["status"] == "deployed":
                facts["noop"] = True
                _already_installed(ctx, say)
                return
            # From now on, a deployed chart can be ours even if readiness or the final setup still fails.
            del facts["check_release"]
            progress.save()
        say("\n[2/3] Platform")
        show(infra_rows)
        screen.step(say, "cluster")
        deploy.prepare(ctx, first_install=True)
        Bootstrap(ctx, say).run()
        screen.step(say, "databases")
        _before_helm(ctx, say)
        screen.step(say, "platform")
        _prepare_admin(ctx, say, progress)
        deploy.helm_upgrade(ctx, say)
        screen.step(say, "services")
        _cluster_report(ctx, say, facts)

    def finish():
        if facts.get("noop"):
            return
        _outputs(ctx, modules)
        if ctx.secret is None:
            from . import secrets as secrets_mod
            ctx.secret = secrets_mod.fetch(ctx.cloud, ctx.secret_arn)
        say("\n[3/3] Finishing")
        show([*infra_rows, "cluster", "mesh", "databases", "platform", "services", "signin"])
        _finish(ctx, say, facts, options, first_install=True)
        handoff.save_log(ctx, options.log_path, "apply")

    steps = []
    if split_cilium:
        steps.extend([("control-plane", handoff.OUTSIDE, control_plane), ("cilium", handoff.CLUSTER, install_cilium)])
    steps.extend([("infrastructure", handoff.OUTSIDE, infrastructure), ("platform", handoff.CLUSTER, platform),
                  ("finish", handoff.OUTSIDE, finish)])
    return _run(progress, steps, say, options=options)


def _prepare_admin(ctx: Context, say: Say, progress: handoff.Progress, *, create: bool = True) -> None:
    account = users.prepare(ctx, say, progress.facts.get("account"), create=create)
    progress.facts["account"] = account
    ctx.cache["bootstrap_admin_subject"] = (account or {}).get("subject", "")
    if account and account.get("created"):
        progress.save()  # retain the temporary password if the Helm stage has to resume


def _cluster_report(ctx: Context, say: Say, facts: dict) -> None:
    """The cluster part of the end of an installation or upgrade; what the outside part needs goes into `facts`."""
    pending = deploy.wait_until_ready(ctx, say)
    # The Istio gateway's load balancer is created by the AWS Load Balancer Controller, which is part of the chart.
    facts["istio_hostname"] = Bootstrap(ctx, say).knative_domain()
    if pending:
        namespace = ctx.release["helm_release"]["namespace"]
        shown = _pods_not_running(ctx, namespace)
        raise InstallerError(
            "Some workloads are not ready yet: " + ", ".join(pending),
            (f"Pods that are not running:\n{shown}\n\n" if shown else "")
            + f"Look closer: kubectl --context {ctx.cloud.kube_context} -n {namespace} describe pod <pod name>\n"
            "Pods that are only starting (ContainerCreating, Pending) usually need a few more minutes; "
            "ImagePullBackOff means an image cannot be pulled.\nThen run `./dial-install apply` again: it continues from here.",
        )
    screen.step(say, "signin")
    facts["power"] = power.cluster_part(ctx, say)
    facts["records"] = {} if ctx.cloud.runner.dry_run else deploy.ingress_hostnames(ctx)


def _pods_not_running(ctx: Context, namespace: str) -> str:
    result = ctx.cloud.kubectl("-n", namespace, "get", "pods", check=False)
    lines = (result.stdout or "").strip().splitlines()
    if result.returncode != 0 or len(lines) < 2:
        return ""
    rows = [line for line in lines[1:] if " Completed " not in line and not _ready_pod(line)]
    return "\n".join("  " + line for line in [lines[0], *rows]) if rows else ""


def _ready_pod(line: str) -> bool:
    parts = line.split()
    if len(parts) < 3 or parts[2] != "Running":
        return False
    ready, _, total = parts[1].partition("/")
    return ready == total


def _finish(ctx: Context, say: Say, facts: dict, options: Options, *, first_install: bool) -> None:
    """The outside part: private DNS of Knative, sleep / wake, the Desktop file, and the summary."""
    screen.step(say, "dns")
    Bootstrap(ctx, say).knative_dns_record(facts.get("istio_hostname"))
    screen.step(say, "power")
    power.deploy(ctx, say, facts.get("power"))
    screen.step(say, "finish")
    if getattr(say, "is_screen", False):
        say.close()                                  # the summary is read, not folded away
    _deliver_desktop_file(ctx, say)
    handoff.save_config(ctx, options.config_path)
    if not ctx.cloud.runner.dry_run:
        say(users.summary(ctx, facts.get("records") or {}, facts.get("account"), first_install))


def _before_platform(ctx: Context, say: Say) -> None:
    for module in ctx.modules:
        if module.has_hook("before_platform"):
            say(f"  {module.label}")
            module.before_platform(ctx, say)


def _before_helm(ctx: Context, say: Say) -> None:
    for module in ctx.modules:
        if module.has_hook("before_helm"):
            module.before_helm(ctx, say)


def _managed_chat_id(ctx: Context) -> str:
    """The id of the managed chat application as the chart configures it for the chat (`APP_MANAGED_CHAT_APPLICATION_ID`)."""
    try:
        return deploy.chart_defaults(ctx)["dial"]["chat"]["env"]["APP_MANAGED_CHAT_APPLICATION_ID"]
    except (KeyError, TypeError):
        return "managed-model-chat"


def _deliver_desktop_file(ctx: Context, say: Say) -> None:
    """With features.desktop_app: write, check and print <name>.dialx.json (see desktop.py)."""
    if ctx.cfg["features"]["desktop_app"]:
        desktop.deliver(ctx, say, ctx.cache["output_dir"], _managed_chat_id(ctx))


def _print_dns(ctx: Context, say: Say) -> None:
    if ctx.cloud.runner.dry_run:
        return
    records = deploy.ingress_hostnames(ctx)
    say("\nCreate these DNS records (CNAME, or an ALIAS record in Route 53):")
    for host, target in records.items():
        say(f"  {host:<45} -> {target}")
    admin = ctx.cfg["domain"]["hosts"]
    say(f"\nOpen https://{admin['chat']} (chat) and https://{admin['admin']} (admin) once DNS resolves.")


# ---- upgrade ----------------------------------------------------------------
def _upgrade_review(ctx: Context, options: Options, say: Say, ask: Callable[[str], str], facts: dict) -> None:
    """Show what the upgrade changes and ask. Sets facts["noop"] when there is nothing to do."""
    current = deploy.installed(ctx)
    if current is None and not ctx.cloud.runner.dry_run:
        raise InstallerError("DIAL is not installed in this cluster yet.", "Run `./dial-install apply` first.")
    deploy.prepare(ctx)
    new_values = deploy.render(ctx)
    target = ctx.release["chart"]["version"]
    changes = [] if ctx.cloud.runner.dry_run or current is None else deploy.diff(deploy.live_values(ctx), new_values)
    say(f"\nInstalled chart : {current['chart'] if current else '(dry-run)'}")
    say(f"Target chart    : {target}")
    notes = (ctx.release.get("notes") or "").strip()
    if notes:
        say("\nRelease notes:\n" + "\n".join("  " + line for line in notes.splitlines()))
    kept = ctx.cache.get("kept_values") or []
    if kept:
        say(f"\nSettings changed in the cluster by hand are kept ({len(kept)}): " + ", ".join(kept[:10]) + (" ..." if len(kept) > 10 else ""))
    # A local chart (vendor test) keeps its version while its content changes, so it is always installed.
    if (current and current["chart"].endswith(target) and not changes and not ctx.cache.get("local_chart")
            and (ctx.release.get("code_apps", True) or not Bootstrap(ctx, say)._can_build())):
        say("\nInfrastructure applied. The platform is already up to date." if options.with_infra
            else "\nAlready up to date. Nothing to do.")
        facts["noop"] = True
        return
    if changes:
        say(f"\nConfiguration changes ({len(changes)}):")
        for line in changes[:40]:
            say("  " + line)
        if len(changes) > 40:
            say(f"  ... and {len(changes) - 40} more")
    if current:
        say(f"\nTo undo this upgrade later:\n  {deploy.rollback_command(ctx, current['revision'])}")
    if not _confirm(options, say, "\nUpgrade now?", ask):
        say("Platform upgrade cancelled. Infrastructure changes have already been applied." if options.with_infra
            else "Cancelled. Nothing was changed.")
        raise _Stop(0)
    facts["confirmed"] = True


def cmd_upgrade(options: Options, runner: Runner, say: Say, ask: Callable[[str], str] = input) -> int:
    ctx, modules = build_context(options, runner)
    progress = handoff.Progress(ctx, "upgrade", with_infra=options.with_infra)
    facts = progress.facts
    if progress.done("prepare") and not progress.done("finish") and not facts.get("noop"):
        # Carry the original cluster identity through the VPC hop even when CloudFormation is reachable again.
        saved = progress.state["outputs"]
        if not saved.get("compute") or not saved.get("network"):
            raise InstallerError("Saved upgrade progress has no cluster or network outputs.")
        if handoff.reaches(ctx, handoff.OUTSIDE):
            infra.load_outputs(ctx, modules)
            if saved["compute"] != ctx.outputs["compute"]:
                raise InstallerError("The compute stack changed after upgrade preparation.")
        else:
            ctx.outputs.update(saved)

    def prepare():
        say(f"Upgrading '{ctx.name}' to release {_release_label(ctx)} ...")
        problems = blocking(checks.tool_findings(ctx) + checks.identity_finding(ctx))
        if not problems:
            problems = blocking(checks.secret_findings(ctx) + checks.license_findings(ctx) + checks.chart_findings(ctx))
        if not problems and options.with_infra:
            for module in modules:
                if module.slot in ("network", "endpoints", "storage", "compute", "identity", "iam"):
                    findings = module.check(ctx)
                    for finding in findings:
                        if finding.level == WARN or finding.subject == "endpoints":
                            say(render(finding))
                    problems.extend(blocking(findings))
        if not problems and not options.with_infra:
            endpoints.require_no_managed_stack(ctx)
        if not problems:
            registry = next(module for module in modules if module.slot == "registry")
            problems = blocking(registry.check(ctx))
        if problems:
            for finding in problems:
                say(render(finding))
            raise _Stop(1)
        wanted = int(ctx.release.get("infra_revision", 0))
        deployed = infra.deployed_revision(ctx, modules)
        if deployed is not None and deployed < wanted and not options.with_infra:
            raise InstallerError(
                f"Release {ctx.release['release']} needs infrastructure updates (installed revision {deployed}, needed {wanted}).",
                "Run: ./dial-install upgrade --with-infra",
            )
        if options.with_infra:
            if _needs_cilium_bootstrap(ctx, progress):
                raise InstallerError("Finish the Cilium installation with `./dial-install apply` before upgrading.")
            say("Applying infrastructure now. The subsequent confirmation covers the platform upgrade only.")
            infra.deploy(ctx, modules, say)
        else:
            infra.load_outputs(ctx, modules)
        if handoff.reaches(ctx, handoff.CLUSTER):       # everything reachable: review and ask before anything is copied
            _cluster_ready(ctx, modules, say)
            power.require_awake(ctx)
            _upgrade_review(ctx, options, say, ask, facts)
            if facts.get("noop"):
                return
        deploy.registry_login(ctx.cloud, ctx.release["chart"]["repository"])
        _before_platform(ctx, say)                  # copies the images of the new release
        handoff.save_config(ctx, options.config_path)
        if not handoff.reaches(ctx, handoff.CLUSTER):
            ctx.verify_cluster()
            Bootstrap(ctx, say).grant_caller()

    def platform():
        if facts.get("noop"):
            return
        _cluster_ready(ctx, modules, say, chart_saved=facts.get("chart_saved", False))
        if not facts.get("confirmed"):
            _upgrade_review(ctx, options, say, ask, facts)
            if facts.get("noop"):
                return
        elif "cognito" not in ctx.cache:
            # A resumed command has the saved confirmation, but no in-memory identity or admission settings.
            deploy.prepare(ctx)
        Bootstrap(ctx, say).restrict_builds()
        _before_helm(ctx, say)
        _prepare_admin(ctx, say, progress, create=False)
        deploy.helm_upgrade(ctx, say)
        _cluster_report(ctx, say, facts)

    def finish():
        if facts.get("noop"):
            return
        _outputs(ctx, modules)
        if ctx.secret is None:
            from . import secrets as secrets_mod
            ctx.secret = secrets_mod.fetch(ctx.cloud, ctx.secret_arn)
        _finish(ctx, say, facts, options, first_install=False)
        handoff.save_log(ctx, options.log_path, "upgrade")

    return _run(progress, [("prepare", handoff.OUTSIDE, prepare), ("platform", handoff.CLUSTER, platform),
                           ("finish", handoff.OUTSIDE, finish)], say, options=options)


# ---- verify-release -----------------------------------------------------------
def cmd_verify_release(options: Options, runner: Runner, say: Say) -> int:
    """Vendor check: every image a release needs exists in the Marketplace registry."""
    ctx, _ = build_context(options, runner, inspect_cluster=False)
    if not options.chart_path:
        deploy.registry_login(ctx.cloud, ctx.release["chart"]["repository"])
    images = mirror.discover(ctx, deploy.chart_defaults(ctx))
    say(f"Release {_release_label(ctx)} needs {len(images)} images:")
    absent = mirror.missing(ctx, images)
    for image in images:
        say(f"  {'MISSING' if image in absent else 'ok     '} {image}")
    if absent:
        say(f"\n{len(absent)} image(s) are missing or not readable with these credentials.")
        return 1
    say("\nAll images exist.")
    return 0


# ---- grant access -----------------------------------------------------------
def cmd_grant_access(options: Options, runner: Runner, say: Say, principal_arn: str) -> int:
    ctx, _ = build_context(options, runner)
    Bootstrap(ctx, say).grant_access([principal_arn])
    say("\nDone. They can now run:  aws eks update-kubeconfig --name "
        f"{ctx.cluster_name} --region {ctx.region} --alias {ctx.cloud.kube_context}")
    return 0


# ---- status -----------------------------------------------------------------
def cmd_status(options: Options, runner: Runner, say: Say) -> int:
    ctx, modules = build_context(options, runner)
    say(f"Installation '{ctx.name}' in {ctx.region}\n")
    say("Infrastructure:")
    for module in modules:
        if module.stack_file:
            status = infra.module_status(ctx, module) or "NOT DEPLOYED"
            if status == "EXTERNAL_COMPLETE":
                status = "customer endpoints cover all services (no stack required)"
            say(f"  {ctx.stack_name(module.slot):<28} {status}")
    ctx.cloud.aws("eks", "update-kubeconfig", "--name", ctx.cluster_name, "--alias", ctx.cloud.kube_context, write=True)
    for finding in checks.license_findings(ctx):
        say("\n" + render(finding))
    current = deploy.installed(ctx)
    say("\nPlatform:")
    if current is None:
        say("  not installed")
        return 0
    say(f"  chart {current['chart']}  revision {current['revision']}  status {current['status']}")
    say(f"  configured release {_release_label(ctx)} = chart {ctx.release['chart']['version']}")
    _print_dns(ctx, say)
    if ctx.cfg["features"]["desktop_app"] and not runner.dry_run:
        identity = next(m for m in modules if m.slot == "identity")
        outputs = infra.read_outputs(ctx, identity)
        if outputs and outputs.get("DesktopClientId"):
            ctx.outputs["identity"] = outputs
            _deliver_desktop_file(ctx, say)                     # created again with the current values
        else:
            say("\nDIAL X Desktop: the sign-in client does not exist yet. Run `./dial-install apply` (or `upgrade --with-infra`).")
    return 0


# ---- add-ons -------------------------------------------------------------------------------------------------------
def _addon_context(options: Options, runner: Runner, say: Say) -> tuple[Context | None, list[Module]]:
    """The context for a command that changes an add-on, after the same safety checks `upgrade` makes; None if blocked."""
    ctx, modules = build_context(options, runner)
    problems = blocking(checks.tool_findings(ctx) + checks.identity_finding(ctx) + checks.secret_findings(ctx))
    if problems:
        for finding in problems:
            say(render(finding))
        return None, modules
    _outputs(ctx, modules)
    if handoff.reaches(ctx, handoff.CLUSTER):
        power.require_awake(ctx)
    if not handoff.reaches(ctx, handoff.OUTSIDE):
        handoff.use_saved_chart(ctx)                # Core's configuration is changed with the chart the outside part kept
    return ctx, modules


def _addon_steps_run(ctx: Context, options: Options, progress: handoff.Progress, steps: list, say: Say) -> int:
    if handoff.reaches(ctx, handoff.OUTSIDE) and not handoff.reaches(ctx, handoff.CLUSTER):
        handoff.save_config(ctx, options.config_path)
        handoff.save_chart(ctx, say)
        handoff.save_package(ctx, options.config_path)
    return _run(progress, steps, say)


def cmd_addons_list(options: Options, runner: Runner, say: Say) -> int:
    """Every add-on in this package; with an installation reachable, also which are installed. Changes nothing."""
    ctx = None
    if options.config_path.is_file():
        try:
            ctx, _ = build_context(options, runner)
            if deploy.installed(ctx) is None:
                ctx = None
                say("(The platform is not installed or the cluster is not reachable: showing the catalog only.)\n")
        except InstallerError as error:
            say(f"({error.message.splitlines()[0]} Showing the catalog only.)\n")
            ctx = None
    for row in addons.rows(ctx):
        say(f"{row['id']:<16} {row['version']:<12} {row['status'] or '':<32} {row['name']}")
        say(f"{'':<16} {row['description']}")
    say("\nInstall: ./dial-install add-ons install <id>     Remove: ./dial-install add-ons remove <id>")
    return 0


def cmd_addons_install(options: Options, runner: Runner, say: Say, ask: Callable[[str], str] = input) -> int:
    entry = addons.entry_for(options.addon)
    requested, settings = addons.split_settings(options.addon_settings)
    addons.check_given(entry, settings)                   # a wrong flag fails before anything is touched
    ctx, _ = _addon_context(options, runner, say)
    if ctx is None:
        return 1
    progress = handoff.Progress(ctx, f"add-ons {options.addon}")
    if not progress.state["done"]:
        if not _confirm(options, say, f"Install {entry['display_name']} (copies its images; registers it in DIAL Core and restarts Core "
                        "when it has something to register)?", ask):
            say("Cancelled. Nothing was changed.")
            return 0
    return _addon_steps_run(ctx, options, progress, addons.install_steps(ctx, options.addon, say, options.addon_settings, progress.facts), say)


def cmd_addons_upgrade(options: Options, runner: Runner, say: Say, ask: Callable[[str], str] = input) -> int:
    entry = addons.entry_for(options.addon)
    requested, settings = addons.split_settings(options.addon_settings)
    addons.check_given(entry, settings)
    ctx, _ = _addon_context(options, runner, say)
    if ctx is None:
        return 1
    progress = handoff.Progress(ctx, f"add-ons {options.addon}")
    if not progress.state["done"] and not _confirm(options, say, f"Upgrade {entry['display_name']} (or check it again when it is current)?", ask):
        say("Cancelled. Nothing was changed.")
        return 0
    return _addon_steps_run(ctx, options, progress, addons.upgrade_steps(ctx, options.addon, say, options.addon_settings, progress.facts), say)


def cmd_addons_remove(options: Options, runner: Runner, say: Say, ask: Callable[[str], str] = input) -> int:
    entry = addons.entry_for(options.addon)
    ctx, _ = _addon_context(options, runner, say)
    if ctx is None:
        return 1
    say(f"This removes {entry['display_name']}: its Helm release, its registration in DIAL Core (Core restarts), and "
        + ("" if options.keep_images else "its image repositories in your ECR. ")
        + "Applications you created from its application type are not deleted; they stop working.")
    if not (options.assume_yes or options.dry_run):
        if ask(f"Type the add-on name ({entry['id']}) to confirm: ").strip() != entry["id"]:
            say("Cancelled. Nothing was changed.")
            return 0
    progress = handoff.Progress(ctx, f"add-ons {options.addon}")
    code = _addon_steps_run(ctx, options, progress, addons.remove_steps(ctx, options.addon, say, progress.facts, options.keep_images), say)
    if code or not progress.finished:
        return code                                  # stopped early, or continues in the other place
    left = progress.facts.get("left", [])
    if left:
        say("\nSome things are still there; run the command again: " + "; ".join(left))
        return 1
    say(f"\n{entry['display_name']} is removed. Nothing of it is left." if not runner.dry_run else "\nDry run: nothing was changed.")
    return 0


# ---- sleep / wake ----------------------------------------------------------------------------------------------------------
def cmd_power(options: Options, runner: Runner, say: Say, action: str, ask: Callable[[str], str] = input) -> int:
    """Start the state machine <name>-sleep or <name>-wake and wait until it has finished."""
    ctx, modules = build_context(options, runner)
    infra.load_outputs(ctx, modules)
    question = ("Put the installation to sleep? Its nodes and database stop and DIAL is unavailable until `./dial-install wake`."
                if action == "sleep" else "Wake the installation up?")
    if not _confirm(options, say, question, ask):
        say("Cancelled. Nothing was changed.")
        return 0
    power.run(ctx, action, say)
    return 0


# ---- adopt -------------------------------------------------------------------------------------------------------------------
def cmd_adopt(options: Options, runner: Runner, say: Say, *, stack: str | None = None, region: str | None = None,
              ask: Callable[[str], str] = input) -> int:
    """Take over an installation made by the earlier installer: write dial.yaml and the secret from what exists."""
    import os
    path = options.config_path
    if path.is_file():
        raise InstallerError(f"{path} exists already: this folder belongs to an installation.", "Run adopt in an empty folder.")
    region = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if not region:
        raise InstallerError("Which region? CloudShell sets it by itself; elsewhere add --region <region>.")
    if not stack:
        found = adopt.installations(Cloud(runner, region, options.profile, kube_context=""))
        if not found:
            raise InstallerError(f"No installation of the earlier installer was found in {region}.",
                                 "If you know its top stack, name it: ./dial-install adopt --stack <name>")
        stack = found[0] if len(found) == 1 else ask(f"Installations found: {', '.join(found)}. Which one? ").strip()
        if stack not in found:
            say("Cancelled. Nothing was changed.")
            return 0
    release = releases.offline_latest()
    cfg = {"name": stack, "aws": {"region": region}, "tags": {}, "kubernetes": {"admin_arns": []},
           "adopt": {"stack": stack, "cluster_name": ""}}
    ctx = Context(cfg=cfg, release=release, cloud=Cloud(runner, region, options.profile, kube_context=f"dial-{stack}"))
    progress = handoff.Progress(ctx, "adopt", ["adopt", "--stack", stack, "--region", region])
    facts = progress.facts

    def use_record(record: dict) -> None:
        cfg["adopt"]["cluster_name"] = record["cluster_name"]
        ctx.outputs.update(record["slots"])

    def discover():
        say(f"Reading the installation {stack} made by the earlier installer (nothing is changed) ...")
        record = adopt.discover(ctx.cloud, stack)
        use_record(record)
        adopt.save_record(ctx, record)
        say(f"  cluster {record['cluster_name']}, network {record['slots']['network']['VPCId']}, "
            f"database {record['slots']['database']['DBEndpoint'].split('.')[0]}, user pool {record['slots']['identity']['UserPoolId']}")
        Bootstrap(ctx, say).grant_caller()          # so that whoever runs this may read the cluster (also from the VPC)
        if not handoff.reaches(ctx, handoff.CLUSTER):
            handoff.save_chart(ctx, say)
            handoff.save_package(ctx, path)

    def read():
        use_record(adopt.record(ctx))
        if not handoff.reaches(ctx, handoff.OUTSIDE):
            handoff.use_saved_chart(ctx)
        helm = ctx.release["helm_release"]
        listing = json.loads(ctx.cloud.helm("list", "--all-namespaces", "--output", "json").stdout or "[]")
        dial = next((r for r in listing if r["chart"].startswith("naya-helm-deployment")), None)
        if not dial:
            raise InstallerError("DIAL was not found in the cluster (no Helm release of naya-helm-deployment).")
        if (dial["name"], dial["namespace"]) != (helm["name"], helm["namespace"]):
            raise InstallerError(f"DIAL is installed as {dial['name']} in {dial['namespace']}; this installer manages {helm['name']} in "
                                 f"{helm['namespace']}.", "Contact Naya: this installation needs a manual step.")
        live = json.loads(ctx.cloud.helm("get", "values", dial["name"], "--namespace", dial["namespace"], "--output", "json").stdout or "{}")
        found = adopt.invert(deploy.chart_defaults(ctx), live)
        document, generated = adopt.secret_document(found)
        facts["secret_arn"] = adopt.create_secret(ctx, document, say)
        facts["settings"] = {key: found[key] for key in adopt.SETTINGS if key in found}
        facts["generated"] = generated
        facts["chart"] = dial["chart"]
        say(f"  DIAL {dial['chart']} read: {len(found)} settings found"
            + (f"; new values were made for: {', '.join(generated)}" if generated else ""))

    def write():
        record = adopt.record(ctx)
        use_record(record)
        adopt.write_config(ctx, path, adopt.config_text(ctx, record, facts))
        say(f"""
{'=' * 78}
  {stack} is adopted: {path} is written (and kept in AWS). Nothing was rebuilt.
  Next:
    ./dial-install check                  # what is ready and what is not
    ./dial-install upgrade --with-infra   # moves it to this installer's release
{'=' * 78}""")

    return _run(progress, [("discover", handoff.OUTSIDE, discover), ("read", handoff.CLUSTER, read),
                           ("write", handoff.OUTSIDE, write)], say)
