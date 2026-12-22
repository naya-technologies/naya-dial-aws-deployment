"""Pods pull Marketplace images directly. BuildKit authenticates to the customer's ECR."""

from dial_install import deploy, mirror
from dial_install.errors import InstallerError, SessionExpired
from dial_install.findings import fail, ok


def check(ctx):
    if "images" not in ctx.release:
        return []
    chart = deploy.chart_defaults(ctx)
    images = mirror.discover(ctx, chart)
    try:
        missing = mirror.missing(ctx, images, tuple(chart["installer"].get("preloadedImages", [])),
                                 copying=_proxy_sources(ctx))
    except SessionExpired:
        raise
    except InstallerError as error:
        return [fail("registry", error.message, error.hint)]
    if missing:
        return [fail("registry", "Missing images or unexpected digests", "\n".join(missing))]
    return [ok("registry", f"Verified {len(images)} Marketplace image references")]


def _proxy_sources(ctx):
    if "images" not in ctx.release or not ctx.cfg["features"]["deployment_manager"]:
        return []
    prefix = f"{mirror.source_host(ctx)}/{mirror.source_prefix(ctx)}"
    return [f"{prefix}/{ref}" for ref in ctx.release["images"]["marketplace"] if ref.startswith("naya-dial-mcp-proxy:")]


def before_platform(ctx, say):
    images = _proxy_sources(ctx)
    if images:
        mirror.copy_images(ctx, images, say)


def value_overrides(ctx, chart_values):
    images = _proxy_sources(ctx)
    if not images:
        return {}
    config = chart_values["deployment-manager"]["env"]["SPRING_APPLICATION_JSON"]
    for image in images:
        config = config.replace(image, image.replace(mirror.source_host(ctx), mirror.target_host(ctx), 1))
    return {"deployment-manager": {"env": {"SPRING_APPLICATION_JSON": config}}}
