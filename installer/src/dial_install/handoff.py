"""Running from wherever the customer is: an ordinary CloudShell, or a CloudShell inside the VPC.

Every command is a list of steps, and each step needs one of two places:

    outside   AWS APIs that have no VPC endpoint (CloudFormation, Route 53, Lambda...) and the internet (AWS Marketplace,
              Naya's registry)
    cluster   the Kubernetes API of the cluster (kubectl, helm)

From an ordinary CloudShell both are usually reachable and a command simply runs to the end. When the cluster API is private
(only reachable inside the VPC), the command does everything it can, saves what the next part needs in the installation's own S3
bucket, and prints exactly where to continue and what to type. Running the same command there continues where it stopped; when
it needs the outside again, it says so in the same way.

Nothing lives only in CloudShell: `dial.yaml`, the progress of a command, the platform chart and the installer itself are kept in
S3 (`s3://dial-storage-<account>-<region>/dial-install/<name>/`), so a new or wiped CloudShell continues as if nothing happened.
The progress object may contain the initial administrator's temporary password until setup finishes.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from . import ROOT, config
from .errors import InstallerError
from .cloud import Cloud
from .context import Context

OUTSIDE, CLUSTER = "outside", "cluster"
Say = Callable[[str], None]
SKIP_IN_PACKAGE = ("__pycache__", ".pyc", "/dist/", "/.git/", "/tests/")


# ---- where it is kept ------------------------------------------------------------------------------------------------------
def bucket_name(account: str, region: str) -> str:
    """The storage bucket every installation has (storage stack), named only after the account and the region."""
    return f"dial-storage-{account}-{region}"


def bucket(ctx: Context) -> str:
    return ctx.outputs.get("storage", {}).get("S3BucketName") or bucket_name(ctx.account_id(), ctx.region)


def key(ctx: Context, name: str) -> str:
    return f"dial-install/{ctx.name}/{name}"


def _put(ctx: Context, name: str, body: bytes) -> None:
    handle, path = tempfile.mkstemp(prefix="dial-handoff-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(body)
        ctx.cloud.aws("s3", "cp", path, f"s3://{bucket(ctx)}/{key(ctx, name)}", "--only-show-errors", write=True)
    finally:
        os.unlink(path)


def _get(cloud: Cloud, bucket_: str, object_key: str) -> bytes | None:
    handle, path = tempfile.mkstemp(prefix="dial-handoff-")
    os.close(handle)
    try:
        result = cloud.aws("s3", "cp", f"s3://{bucket_}/{object_key}", path, "--only-show-errors", check=False)
        return Path(path).read_bytes() if result.returncode == 0 else None
    finally:
        os.unlink(path)


# ---- where are we ------------------------------------------------------------------------------------------------------------
def reaches(ctx: Context, place: str) -> bool:
    """Can this machine do the work of `place` right now? A dry run assumes both."""
    memo = ctx.cache.setdefault("reaches", {})
    if ctx.cloud.runner.dry_run:
        return True
    if place not in memo:
        memo[place] = _reaches_outside(ctx) if place == OUTSIDE else _reaches_cluster(ctx)
    return memo[place]


def _reaches_outside(ctx: Context) -> bool:
    """CloudFormation has no VPC endpoint in a closed network: answering means AWS APIs and the internet path are there."""
    result = ctx.cloud.runner.run(ctx.cloud._aws_argv(["cloudformation", "list-stacks", "--max-items", "1", "--output", "json",
                                                      "--cli-connect-timeout", "10", "--cli-read-timeout", "20"]),
                                  check=False, retry=False)
    return result.returncode == 0


def _reaches_cluster(ctx: Context) -> bool:
    ctx.cloud.aws("eks", "update-kubeconfig", "--name", ctx.cluster_name, "--alias", ctx.cloud.kube_context, write=True, check=False)
    result = ctx.cloud.runner.run(["kubectl", "--context", ctx.cloud.kube_context, "--request-timeout=15s", "get", "--raw", "/readyz"],
                                  check=False, retry=False)
    return result.returncode == 0


def here(ctx: Context) -> str:
    return "the cluster's VPC" if not reaches(ctx, OUTSIDE) else "an ordinary CloudShell"


# ---- progress of a command -------------------------------------------------------------------------------------------------
class _Heartbeat:
    """Says "still working" every so often while one long step runs, so a quiet screen is not mistaken for a hang."""

    def __init__(self, speak: Callable[[], None], seconds: float) -> None:
        self._speak = speak
        self._seconds = seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._seconds):
            self._speak()


class Progress:
    HEARTBEAT_SECONDS = 300                                    # a progress line every 5 minutes during a long step

    """The steps of one command and what they handed over to each other, kept in S3 between the two places."""

    def __init__(self, ctx: Context, command: str, argv: list[str] | None = None) -> None:
        self.ctx = ctx
        self.command = command
        self.argv = argv if argv is not None else sys.argv[1:]
        self.finished = False
        self.stored = False                                 # a saved progress exists in S3 (to be removed when done)
        self.state = {"command": command, "argv": self.argv, "done": [], "facts": {}, "outputs": {}, "account": None}
        saved = load_state(ctx)
        if saved and saved.get("command") == command and saved.get("argv") == self.argv and saved.get("done"):
            self.state = saved                           # the same command continues where it stopped
            self.stored = True
            ctx.cache["account_id"] = saved.get("account") or ctx.cache.get("account_id")

    @property
    def facts(self) -> dict:
        return self.state["facts"]

    def done(self, step: str) -> bool:
        return step in self.state["done"]

    def mark(self, step: str) -> None:
        self.state["done"].append(step)

    def save(self) -> None:
        if self.ctx.cloud.runner.dry_run:
            return
        self.state["outputs"] = self.ctx.outputs or self.state.get("outputs", {})
        self.state["account"] = self.ctx.cache.get("account_id") or self.state.get("account")
        _put(self.ctx, "progress.json", json.dumps(self.state, indent=1).encode())
        self.stored = True

    def finish(self) -> None:
        if self.ctx.cloud.runner.dry_run or not self.stored:
            return
        self.ctx.cloud.aws("s3", "rm", f"s3://{bucket(self.ctx)}/{key(self.ctx, 'progress.json')}", "--only-show-errors",
                           write=True, check=False)

    def run(self, steps: list[tuple[str, str, Callable[[], None]]], say: Say) -> bool:
        """Run the steps in order, skipping those already done. Returns False when it stopped to continue elsewhere."""
        total = len(steps)
        for name, place, action in steps:
            if self.done(name):
                continue
            if not reaches(self.ctx, place):
                self.save()
                if getattr(say, "is_screen", False):
                    say.close()                           # what to do next must be on the screen
                say(instructions(self.ctx, place, self.command_line()))
                return False
            say(f"[{len(self.state['done'])} of {total} steps done] now: {name}")
            beat = _Heartbeat(lambda: None if self.ctx.cache.get("board") else say(f"  ... still working on: {name} ({len(self.state['done'])} of {total} steps done, "
                                          f"{(time.monotonic() - started) // 60:.0f} min so far)"), self.HEARTBEAT_SECONDS)
            started = time.monotonic()
            beat.start()
            try:
                action()
            except Exception:
                if self.state["done"]:
                    self.save()                          # the next run continues after the steps that are done
                raise
            finally:
                beat.stop()
            self.mark(name)
        self.finish()
        self.finished = True
        return True

    def command_line(self) -> str:
        return "./dial-install " + " ".join(shlex.quote(part) for part in self.argv)


def load_state(ctx: Context) -> dict | None:
    if ctx.cloud.runner.dry_run:
        return None
    return _json(_get(ctx.cloud, bucket(ctx), key(ctx, "progress.json")))


def _json(body: bytes | None):
    try:
        return json.loads(body) if body else None
    except ValueError:
        return None


def save_managed_paths(ctx: Context, paths: list[str]) -> None:
    """The value paths the installer set in the platform release (names only, never values)."""
    if not ctx.cloud.runner.dry_run:
        _put(ctx, "managed-values.json", json.dumps(sorted(paths)).encode())


def load_managed_paths(ctx: Context) -> list[str] | None:
    found = _json(_get(ctx.cloud, bucket(ctx), key(ctx, "managed-values.json")))
    return found if isinstance(found, list) else None


def outputs_from_state(ctx: Context) -> dict | None:
    state = load_state(ctx)
    return (state or {}).get("outputs") or None


# ---- what the other place needs --------------------------------------------------------------------------------------------
def save_log(ctx: Context, path: Path | None, command: str) -> None:
    """The record of the installation (what the screen showed) in the installation's bucket. Lines that mention a password are left out."""
    if not path or not path.is_file() or ctx.cloud.runner.dry_run:
        return
    lines = [line for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if "password" not in line.lower()]
    _put(ctx, f"logs/{time.strftime('%Y%m%d-%H%M%S')}-{command}.log", ("\n".join(lines) + "\n").encode())
    detail = path.with_name("install-detail.log")
    if detail.is_file():
        kept = [line for line in detail.read_text(encoding="utf-8", errors="replace").splitlines() if "password" not in line.lower()]
        _put(ctx, f"logs/{time.strftime('%Y%m%d-%H%M%S')}-{command}-detail.log", ("\n".join(kept) + "\n").encode())


def save_config(ctx: Context, path: Path) -> None:
    """`dial.yaml` (it holds no secret) in S3, so a new CloudShell finds it again."""
    if path.is_file() and not ctx.cloud.runner.dry_run:
        _put(ctx, "dial.yaml", path.read_bytes())


def save_chart(ctx: Context, say: Say) -> None:
    """The platform chart of this release, so the inside of a closed network installs it without the Marketplace."""
    from . import deploy
    repository, version = deploy.chart_ref(ctx)
    if ctx.cache.get("local_chart") or ctx.cloud.runner.dry_run:
        source = Path(repository)
        if ctx.cloud.runner.dry_run or not source.is_dir():
            return
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(str(source), arcname=source.name)
        _put(ctx, "chart.tgz", buffer.getvalue())
        return
    directory = Path(tempfile.mkdtemp(prefix="dial-chart-"))
    try:
        deploy.registry_login(ctx.cloud, repository)
        ctx.cloud.runner.run(["helm", "pull", repository, "--version", version, "--destination", str(directory)])
        archive = next(directory.glob("*.tgz"))
        _put(ctx, "chart.tgz", archive.read_bytes())
        say(f"  platform chart {version} kept for the second part")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def use_saved_chart(ctx: Context) -> bool:
    """Inside a closed network: install the chart that the outside part kept (same version, no Marketplace access)."""
    if ctx.cache.get("local_chart"):
        return True
    body = _get(ctx.cloud, bucket(ctx), key(ctx, "chart.tgz"))
    if not body:
        return False
    directory = Path(tempfile.mkdtemp(prefix="dial-chart-"))
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        archive.extractall(directory, filter="data") if hasattr(tarfile, "data_filter") else archive.extractall(directory)  # noqa: S202
    chart = next(path for path in directory.iterdir() if (path / "Chart.yaml").is_file())
    info = config.load_yaml(chart / "Chart.yaml")
    if (info.get("version"), info.get("name")) != (ctx.release["chart"]["version"], ctx.release["chart"]["name"]):
        raise InstallerError("The saved platform chart does not match the selected release.",
                             "Prepare the chart for this version in the outside CloudShell first.")
    ctx.cache["local_chart"] = chart
    return True


def saved_chart_dir(cloud: Cloud, name: str, region: str) -> Path | None:
    """The chart the outside part kept, unpacked (before a context exists: inside a closed VPC the Marketplace cannot be asked
    for the release manifest, but the chart carries it)."""
    identity = cloud.aws_json("sts", "get-caller-identity", check=False)
    if not identity:
        return None
    body = _get(cloud, bucket_name(identity["Account"], region), f"dial-install/{name}/chart.tgz")
    if not body:
        return None
    directory = Path(tempfile.mkdtemp(prefix="dial-chart-"))
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        archive.extractall(directory, filter="data") if hasattr(tarfile, "data_filter") else archive.extractall(directory)  # noqa: S202
    return next((p for p in directory.iterdir() if (p / "Chart.yaml").is_file()), None)


def save_package(ctx: Context, config_path: Path) -> None:
    """This installer (with its tools and `dial.yaml`) for a CloudShell without internet access."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(ROOT.rglob("*")):
            text = str(path).replace(os.sep, "/") + ("/" if path.is_dir() else "")
            if path.is_file() and not any(part in text for part in SKIP_IN_PACKAGE):
                archive.add(str(path), arcname=f"dial-install/{path.relative_to(ROOT)}")
        source_charts = ROOT.parent / "charts" / "dial-cluster-base"        # a source checkout keeps the charts next to the installer
        if not (ROOT / "charts").is_dir() and source_charts.is_dir():
            archive.add(str(source_charts), arcname="dial-install/charts/dial-cluster-base")
        from . import tools
        for tool in ("kubectl", "helm", "crane"):                            # the VPC may have no internet to download them
            found = tools.which(tool)
            if found and not (ROOT / "bin" / tool).is_file():
                archive.add(found, arcname=f"dial-install/bin/{tool}")
        if config_path.is_file():
            archive.add(str(config_path), arcname="dial-install/dial.yaml")
    _put(ctx, "dial-install.tar.gz", buffer.getvalue())


def instructions(ctx: Context, place: str, command: str) -> str:
    """What to do next, in plain words."""
    if place == CLUSTER:
        network = ctx.outputs.get("network", {})
        compute = ctx.outputs.get("compute", {})
        url = f"s3://{bucket(ctx)}/{key(ctx, 'dial-install.tar.gz')}"
        return f"""
{'=' * 78}
  Part 1 is done. The cluster can only be reached from inside its network, so the
  rest runs in a CloudShell inside the VPC.

  1. AWS console > CloudShell > Actions > Create VPC environment
       Name             dial-{ctx.name}
       VPC              {network.get('VPCId', '?')}
       Subnet           {network.get('PrivateSubnet1Id', '?')}
       Security group   {compute.get('ClusterSecurityGroupId', '?')}
  2. In that new CloudShell, paste:

       aws s3 cp {url} . && tar xzf dial-install.tar.gz && cd dial-install && {command}

{'=' * 78}"""
    return f"""
{'=' * 78}
  This part is done. The rest needs AWS services that are not reachable from inside
  the VPC. Go back to your ordinary CloudShell (not the VPC one), and in the
  dial-install folder run:

       {command}

{'=' * 78}"""


# ---- a new CloudShell ------------------------------------------------------------------------------------------------------
def restore_config(path: Path, runner, profile: str | None, ask: Callable[[str], str], say: Say) -> bool:
    """`dial.yaml` is missing (a new or wiped CloudShell): bring back the one kept in AWS. Returns True when it did."""
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if not region:
        return False
    cloud = Cloud(runner, region, profile, kube_context="")
    identity = cloud.aws_json("sts", "get-caller-identity", check=False)
    if not identity:
        return False
    bucket_ = bucket_name(identity["Account"], region)
    listing = cloud.aws_json("s3api", "list-objects-v2", "--bucket", bucket_, "--prefix", "dial-install/", "--delimiter", "/",
                             check=False) or {}
    names = sorted(p["Prefix"].split("/")[1] for p in listing.get("CommonPrefixes", []))
    names = [n for n in names if _get(cloud, bucket_, f"dial-install/{n}/dial.yaml") is not None]
    if not names:
        return False
    if len(names) == 1:
        name = names[0]
        if ask(f"No {path.name} here. Use the configuration of installation '{name}' kept in AWS? [Y/n]: ").strip().lower() not in ("", "y", "yes"):
            return False
    else:
        say("Installations found in this account and region: " + ", ".join(names))
        name = ask("Which one? ").strip()
        if name not in names:
            return False
    path.write_bytes(_get(cloud, bucket_, f"dial-install/{name}/dial.yaml"))
    say(f"Restored {path} of installation '{name}'.")
    return True
