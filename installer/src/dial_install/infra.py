"""Infrastructure: one CloudFormation stack per module.

Each stack is named <name>-<slot>. Validate ownership before using its outputs
or resuming an update, including when an earlier run saved the stack ID in S3.
"""

from __future__ import annotations

import time
from typing import Callable

from . import __version__
from .board import Board
from .context import Context
from .errors import CommandError, InstallerError, SessionExpired
from .findings import Finding, fail, warn
from .modules import Module

# A stack in one of these states cannot be updated; the customer must look at it first.
_BLOCKING_STATES = {
    "ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "CREATE_FAILED", "DELETE_FAILED",
    "UPDATE_ROLLBACK_FAILED", "IMPORT_ROLLBACK_FAILED", "DELETE_IN_PROGRESS", "REVIEW_IN_PROGRESS",
}

# Creation failed and CloudFormation undid it: nothing is left in the stack, so it is removed and created again by `apply`.
FAILED_AT_CREATION = "ROLLBACK_COMPLETE"

_MAX_INLINE_TEMPLATE_BYTES = 51_200
REVISION_TAG = "dial-install:infra-revision"
POLL_SECONDS = 30                                              # how often a stack that is still changing is looked at
REPORT_SECONDS = 300                                           # and how often the customer is told it is still going


class Pending(dict):
    """Placeholder outputs used by --dry-run for stacks that do not exist yet."""

    def __missing__(self, key: str) -> str:
        return f"<{key}>"


def owned_stack(ctx: Context, name: str, *, component: str | None = None) -> dict | None:
    """Read again at each decision, including after a wait and immediately before deploy."""
    known_ids = ctx.cache.setdefault("stack_ids", {})
    try:
        data = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name", name)
    except CommandError as error:
        if "ValidationError" in error.stderr and "does not exist" in error.stderr:
            if name in known_ids:
                raise InstallerError(f"Stack {name} disappeared since it was checked. Check CloudFormation before retrying.")
            return None
        raise
    except ValueError as error:
        raise InstallerError(f"Cannot read the CloudFormation response for stack {name}.") from error
    stacks = data.get("Stacks") if isinstance(data, dict) else None
    if not isinstance(stacks, list) or len(stacks) != 1 or not isinstance(stacks[0], dict):
        raise InstallerError(f"Cannot determine the deployed state of stack {name}.")
    stack = stacks[0]
    status = stack.get("StackStatus")
    if stack.get("StackName", name) != name or not isinstance(status, str) or not status:
        raise InstallerError(f"Cannot determine the deployed state of stack {name}.")
    tags = {t.get("Key"): t.get("Value") for t in stack.get("Tags") or [] if isinstance(t, dict)}
    marker = "dial-install:component" if component else REVISION_TAG
    value = tags.get(marker)
    valid = value == component if component else isinstance(value, str) and value.isdecimal()
    if tags.get("dial-install:installation") != ctx.name or not valid:
        raise InstallerError(f"Cannot confirm that stack {name} belongs to this installation.",
                             f"Check the account, region, installation name and the dial-install:installation and {marker} tags.")
    stack_id = stack.get("StackId")
    if name in known_ids and stack_id != known_ids[name]:
        raise InstallerError(f"Stack {name} was replaced since it was checked. Check CloudFormation before retrying.")
    if stack_id:
        known_ids[name] = stack_id
    return stack


def deployed_stack(ctx: Context, slot: str) -> dict | None:
    """The slot's stack, or None when there is none that holds anything. A stack whose creation failed and was rolled back
    holds nothing (apply removes it), so the checks of the modules see it as absent and do not read outputs it never had."""
    stack = owned_stack(ctx, ctx.stack_name(slot))
    return None if stack and stack.get("StackStatus") == FAILED_AT_CREATION else stack


def stack_status(ctx: Context, stack: str) -> str | None:
    data = owned_stack(ctx, stack)
    return data["StackStatus"] if data else None


def _uses_customer_endpoints(ctx: Context, module: Module) -> bool:
    from . import endpoints

    return module.slot == "endpoints" and endpoints.fully_external(ctx)


def module_status(ctx: Context, module: Module) -> str | None:
    status = stack_status(ctx, ctx.stack_name(module.slot))
    if status is None and _uses_customer_endpoints(ctx, module):
        return "EXTERNAL_COMPLETE"
    return status


def settled_stack(ctx: Context, slot: str) -> dict | None:
    """A resumed update may still report the old phase until CloudFormation finishes."""
    stack = deployed_stack(ctx, slot)
    while stack and stack.get("StackStatus", "").endswith("_IN_PROGRESS"):
        name = ctx.stack_name(slot)
        if ctx.cloud.runner.dry_run or stack["StackStatus"] in _BLOCKING_STATES:
            raise InstallerError(f"Stack {name} is still changing. Run again after it finishes.")
        wait_for_stack(ctx, name, lambda _m: None)
        stack = deployed_stack(ctx, slot)
    return stack


def state_findings(ctx: Context, modules: list[Module]) -> list[Finding]:
    """Fail for stacks that need a human before they can be touched."""
    findings = []
    for module in modules:
        if not module.stack_file:
            continue
        stack = ctx.stack_name(module.slot)
        try:
            status = stack_status(ctx, stack)
        except SessionExpired:
            raise
        except InstallerError as error:
            findings.append(fail(module.slot, error.message, error.hint))
            continue
        if status == FAILED_AT_CREATION:
            findings.append(warn(module.slot, f"stack {stack} failed when it was created earlier",
                                 "`apply` removes it and creates it again; nothing in it is kept."))
        elif status in _BLOCKING_STATES:
            findings.append(fail(module.slot, f"stack {stack} is in state {status}",
                                 "Review the stack events and resolve the failure in CloudFormation before retrying."))
    return findings


def template_size_findings(modules: list[Module]) -> list[Finding]:
    findings = []
    for module in modules:
        if module.stack_file and module.stack_file.stat().st_size > _MAX_INLINE_TEMPLATE_BYTES:
            findings.append(fail(module.slot, f"template {module.label} exceeds the 51,200 byte CloudFormation limit"))
    return findings


def deployed_revision(ctx: Context, modules: list[Module]) -> int | None:
    """Infrastructure revision recorded on the deployed stacks (the lowest one), or None if unknown."""
    revisions = []
    for module in modules:
        if not module.stack_file:
            continue
        stack = deployed_stack(ctx, module.slot)
        if stack is None:
            if _uses_customer_endpoints(ctx, module):
                continue
            return None
        revisions.append(int(next(t["Value"] for t in stack["Tags"] if t["Key"] == REVISION_TAG)))
    return min(revisions) if revisions else None


def planned_action(ctx: Context, module: Module) -> str:
    if not module.stack_file:
        return "run" if module.has_hook("before_platform") else "skip"
    status = module_status(ctx, module)
    if status == "EXTERNAL_COMPLETE":
        return "skip"
    return "update" if status else "create"


def read_outputs(ctx: Context, module: Module) -> dict[str, str] | None:
    """Stack outputs passed through the module's finalize hook, or None if not deployed."""
    raw: dict[str, str] = {}
    if module.stack_file:
        stack = deployed_stack(ctx, module.slot)
        if stack is None:
            if _uses_customer_endpoints(ctx, module):
                return {}
            return None
        raw = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    outputs = module.finalize_outputs(ctx, raw)
    missing = [key for key in module.provides if key not in outputs]
    if missing:
        raise InstallerError(
            f"Module {module.label} did not produce: {', '.join(missing)}",
            "This is a bug in the installer package; please report it.",
        )
    return outputs


def load_outputs(ctx: Context, modules: list[Module]) -> None:
    """Fill ctx.outputs for every module; error if infrastructure is missing."""
    for module in modules:
        outputs = read_outputs(ctx, module)
        if outputs is None:
            raise InstallerError(
                f"Infrastructure stack {ctx.stack_name(module.slot)} does not exist.",
                "Run `./dial-install apply` first.",
            )
        ctx.outputs[module.slot] = outputs


def wait_for_stack(ctx: Context, stack: str, say: Callable[[str], None]) -> str | None:
    """Wait while CloudFormation still works on a stack (started by a run whose session ended). Returns the final status."""
    waited = 0
    last_said = 0
    while True:
        status = stack_status(ctx, stack)
        if status is None or status in _BLOCKING_STATES or not status.endswith("_IN_PROGRESS") or ctx.cloud.runner.dry_run:
            return status
        if waited == 0 or waited - last_said >= REPORT_SECONDS:
            say(f"  {stack} is still being worked on by CloudFormation ({status}); waiting for it ({waited // 60} min so far) ...")
            last_said = waited
        time.sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def _current(ctx: Context, module: Module) -> tuple[str, str]:
    """How a part stands before this run touches it: (kind, text) for the status table."""
    if not module.stack_file:
        return "waiting", "not started"
    status = stack_status(ctx, ctx.stack_name(module.slot))
    if status is None:
        return "waiting", "not started"
    if status == FAILED_AT_CREATION:
        return "waiting", "failed earlier: removed and created again"
    if status in _BLOCKING_STATES:
        raise InstallerError(f"CloudFormation stack {ctx.stack_name(module.slot)} is in state {status}.",
                             "Review the stack events and resolve the failure in CloudFormation before retrying.")
    if status.endswith("_IN_PROGRESS"):
        return "waiting", "CloudFormation is still creating it"
    return "waiting", "exists, will be checked"


def deploy(ctx: Context, modules: list[Module], say: Callable[[str], None], *,
           on_storage_ready: Callable[[], None] | None = None, compute_phase: str | None = None) -> None:
    if getattr(say, "is_screen", False):
        board = say                                       # the parts are lines of the installation's own list
    else:
        board = Board([module.slot for module in modules], say, live=False if ctx.cloud.runner.dry_run else None)
    for module in modules:
        kind, text = _current(ctx, module)
        board.state[module.slot] = (kind, text, None)
    outer = ctx.cache.get("board")
    ctx.cache["board"] = True                             # the table is the progress report: no "still working" lines
    try:
        with board:
            for module in modules:
                _deploy_module(ctx, module, board, compute_phase=compute_phase)
                if module.slot == "storage" and on_storage_ready:
                    on_storage_ready()
    finally:
        ctx.cache["board"] = outer


def _deploy_module(ctx: Context, module: Module, board: Board, *, compute_phase: str | None = None) -> None:
    from . import endpoints

    stack = ctx.stack_name(module.slot)
    if not module.stack_file:
        ctx.outputs[module.slot] = module.finalize_outputs(ctx, {})
        board.set(module.slot, "done", "nothing to deploy")
        return

    clear_failed(ctx, module, board.message)
    action = planned_action(ctx, module)
    board.set(module.slot, "running", {"create": "creating", "update": "checking and updating",
                                       "skip": "checking customer endpoints"}[action])
    try:
        phases = module.deploy_phases(ctx)
        if module.slot == "compute":
            if compute_phase:
                phases = [p for p in phases if p["parameters"]["Phase"] == compute_phase]
                if not phases:
                    raise InstallerError(f"Cannot return stack {stack} to {compute_phase}. Check the current EKS phase.")
            elif ctx.cfg["kubernetes"]["cni"] == "cilium" and len(phases) > 1:
                raise InstallerError("Finish Cilium bootstrap with `./dial-install apply` before upgrading.")
        for phase in phases:
            _deploy_stack(ctx, module, stack, {**module.parameters(ctx), **phase.get("parameters", {})}, lambda _m: None)
            outputs = read_outputs(ctx, module)
            if outputs is None:
                if not ctx.cloud.runner.dry_run:
                    raise InstallerError(f"Stack {stack} has no outputs after deployment.")
                outputs = Pending()
            ctx.outputs[module.slot] = outputs
            if module.slot == "compute":
                endpoints.verify_deployed(ctx)
            after = phase.get("after")
            if after:
                after(ctx, board.message)
    except SessionExpired:
        raise
    except InstallerError:
        board.set(module.slot, "failed", f"stack {stack}")
        raise
    board.set(module.slot, "done", "done")


def account_blocks_public_access(ctx: Context) -> bool:
    """True when the whole account has all four S3 Block Public Access settings on (needs s3:GetAccountPublicAccessBlock).
    An organisation policy (SCP) can deny s3:PutBucketPublicAccessBlock even to administrators; where the account already
    blocks public access, a new bucket does not need to set it again."""
    found = ctx.cloud.aws_json("s3control", "get-public-access-block", "--account-id", ctx.account_id(), check=False) or {}
    settings = found.get("PublicAccessBlockConfiguration", {})
    keys = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
    return all(settings.get(key) is True for key in keys)


def clear_failed(ctx: Context, module: Module, say: Callable[[str], None]) -> None:
    """Removes this installation's stack when its creation failed and was rolled back, and what such a stack leaves behind.

    Only ROLLBACK_COMPLETE, and only a stack with this installation's tags (deployed_stack checks them). Such a stack holds
    nothing; it cannot be updated, only deleted."""
    if ctx.cloud.runner.dry_run:
        return
    stack = ctx.stack_name(module.slot)
    if stack_status(ctx, stack) == FAILED_AT_CREATION:
        say(f"  {stack} failed when it was created earlier; removing it")
        try:
            ctx.cloud.aws("cloudformation", "delete-stack", "--stack-name", stack, write=True)
            ctx.cloud.aws("cloudformation", "wait", "stack-delete-complete", "--stack-name", stack)
        except CommandError as error:
            raise InstallerError(f"Could not remove the failed stack {stack}.\n{error.stderr}",
                                 f"See why: aws cloudformation describe-stack-events --stack-name {stack} --region {ctx.region}"
                                 ) from error
        ctx.cache.get("stack_ids", {}).pop(stack, None)       # removed on purpose: not "disappeared since it was checked"
    hook = module._hook("clean_leftovers")
    if hook and stack_status(ctx, stack) is None:
        hook(ctx, say)


def _deploy_stack(ctx: Context, module: Module, stack: str, params: dict[str, str], say: Callable[[str], None]) -> None:
    status = wait_for_stack(ctx, stack, say)                   # carries on from a run whose session ended
    if status in _BLOCKING_STATES:
        raise InstallerError(f"CloudFormation stack {stack} is in state {status}.",
                             "Review the stack events and resolve the failure in CloudFormation before retrying.")
    argv = [
        "cloudformation", "deploy",
        "--stack-name", stack,
        "--template-file", str(module.stack_file),
        "--capabilities", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND",
        "--no-fail-on-empty-changeset",
        "--tags", f"dial-install:installation={ctx.name}", f"dial-install:version={__version__}",
        f"{REVISION_TAG}={ctx.release.get('infra_revision', 0)}",
        *[f"{key}={value}" for key, value in ctx.cfg["tags"].items()],
    ]
    if params:
        argv += ["--parameter-overrides", *[f"{k}={v}" for k, v in params.items()]]
    try:
        ctx.cloud.aws(*argv, write=True)               # quiet: the status table reports it
    except CommandError as error:
        raise InstallerError(
            f"CloudFormation stack {stack} failed.\n{error.stderr}",
            "See what failed:\n  aws cloudformation describe-stack-events --stack-name "
            f"{stack} --region {ctx.region} --max-items 15 "
            "--query 'StackEvents[?contains(ResourceStatus,`FAILED`)].[LogicalResourceId,ResourceStatusReason]' "
            "--output table\nFix the cause, then run `./dial-install apply` again (it resumes).",
        ) from error
