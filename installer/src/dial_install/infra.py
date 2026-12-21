"""Infrastructure: one CloudFormation stack per module.

CloudFormation is the only state. Stacks are named <name>-<slot>, so any machine
with the right credentials can re-read the outputs; nothing is stored locally.
"""

from __future__ import annotations

import time
from typing import Callable

from . import __version__
from .board import Board
from .context import Context
from .errors import CommandError, InstallerError, SessionExpired
from .findings import Finding, fail
from .modules import Module

# A stack in one of these states cannot be updated; the customer must look at it first.
_BLOCKING_STATES = {
    "ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "CREATE_FAILED", "DELETE_FAILED",
    "UPDATE_ROLLBACK_FAILED", "IMPORT_ROLLBACK_FAILED",
}

_MAX_INLINE_TEMPLATE_BYTES = 51_200
REVISION_TAG = "dial-install:infra-revision"
POLL_SECONDS = 30                                              # how often a stack that is still changing is looked at
REPORT_SECONDS = 300                                           # and how often the customer is told it is still going


class Pending(dict):
    """Placeholder outputs used by --dry-run for stacks that do not exist yet."""

    def __missing__(self, key: str) -> str:
        return f"<{key}>"


def deployed_stack(ctx: Context, slot: str) -> dict | None:
    """Read the raw stack for ownership and phase decisions. Only an explicit missing stack means absence."""
    name = ctx.stack_name(slot)
    try:
        data = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name", name)
    except CommandError as error:
        if "ValidationError" in error.stderr and "does not exist" in error.stderr:
            return None
        raise
    stacks = data.get("Stacks") if isinstance(data, dict) else None
    if not isinstance(stacks, list) or len(stacks) != 1 or not isinstance(stacks[0], dict) or not stacks[0]:
        raise InstallerError(f"Cannot determine the deployed state of stack {name}.")
    return stacks[0]


def stack_status(ctx: Context, stack: str) -> str | None:
    data = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name", stack, check=False)
    if not data or not data.get("Stacks"):
        return None
    return data["Stacks"][0]["StackStatus"]


def settled_stack(ctx: Context, slot: str) -> dict | None:
    """A resumed update may still report the old phase until CloudFormation finishes."""
    stack = deployed_stack(ctx, slot)
    while stack and stack.get("StackStatus", "").endswith("_IN_PROGRESS"):
        name = ctx.stack_name(slot)
        if ctx.cloud.runner.dry_run:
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
        status = stack_status(ctx, stack)
        if status is None:
            continue
        if status in _BLOCKING_STATES:
            findings.append(fail(module.slot, f"stack {stack} is in state {status}",
                                 "Open CloudFormation, read the failed events, delete the stack, then run again."))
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
        data = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name",
                                  ctx.stack_name(module.slot), check=False)
        if not data or not data.get("Stacks"):
            return None
        tags = {t["Key"]: t["Value"] for t in data["Stacks"][0].get("Tags", [])}
        revisions.append(int(tags.get(REVISION_TAG, 0)))
    return min(revisions) if revisions else None


def planned_action(ctx: Context, module: Module) -> str:
    if not module.stack_file:
        return "run" if module.has_hook("before_platform") else "skip"
    return "update" if stack_status(ctx, ctx.stack_name(module.slot)) else "create"


def read_outputs(ctx: Context, module: Module) -> dict[str, str] | None:
    """Stack outputs passed through the module's finalize hook, or None if not deployed."""
    raw: dict[str, str] = {}
    if module.stack_file:
        data = ctx.cloud.aws_json("cloudformation", "describe-stacks", "--stack-name",
                                  ctx.stack_name(module.slot), check=False)
        if not data or not data.get("Stacks"):
            return None
        raw = {o["OutputKey"]: o["OutputValue"] for o in data["Stacks"][0].get("Outputs", [])}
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
        if status is None or not status.endswith("_IN_PROGRESS") or ctx.cloud.runner.dry_run:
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
    if status in _BLOCKING_STATES:
        return "failed", status
    if status.endswith("_IN_PROGRESS"):
        return "waiting", "CloudFormation is still creating it"
    return "waiting", "exists, will be checked"


def deploy(ctx: Context, modules: list[Module], say: Callable[[str], None]) -> None:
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
                _deploy_module(ctx, module, board)
    finally:
        ctx.cache["board"] = outer


def _deploy_module(ctx: Context, module: Module, board: Board) -> None:
    stack = ctx.stack_name(module.slot)
    if not module.stack_file:
        ctx.outputs[module.slot] = module.finalize_outputs(ctx, {})
        board.set(module.slot, "done", "nothing to deploy")
        return

    action = planned_action(ctx, module)
    board.set(module.slot, "running", "creating" if action == "create" else "checking and updating")
    try:
        for phase in module.deploy_phases(ctx):
            _deploy_stack(ctx, module, stack, {**module.parameters(ctx), **phase.get("parameters", {})}, lambda _m: None)
            outputs = read_outputs(ctx, module)
            if outputs is None:
                if not ctx.cloud.runner.dry_run:
                    raise InstallerError(f"Stack {stack} has no outputs after deployment.")
                outputs = Pending()
            ctx.outputs[module.slot] = outputs
            after = phase.get("after")
            if after:
                after(ctx, board.message)
    except SessionExpired:
        raise
    except InstallerError:
        board.set(module.slot, "failed", f"stack {stack}")
        raise
    board.set(module.slot, "done", "done")


def _deploy_stack(ctx: Context, module: Module, stack: str, params: dict[str, str], say: Callable[[str], None]) -> None:
    status = wait_for_stack(ctx, stack, say)                   # carries on from a run whose session ended
    if status in _BLOCKING_STATES:
        raise InstallerError(f"CloudFormation stack {stack} is in state {status}.",
                             "Open CloudFormation, read the failed events, delete the stack, then run again.")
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
