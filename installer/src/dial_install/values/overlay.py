"""Installer settings supplied independently of chart placeholders."""

from __future__ import annotations

import json

from ..context import Context


def overlay(ctx: Context, chart_values: dict) -> dict:
    features = ctx.cfg["features"]
    result = {
        "superset": {"enabled": features["analytics"]},
        "deployment-manager": {"enabled": features["deployment_manager"]},
    }
    core = chart_values.get("dial", {}).get("core", {}).get("env", {})
    if core.get("aidial.storage.provider") == "aws-s3" and "aidial.storage.overrides" not in core:
        # The S3 gateway endpoint covers this region. jclouds otherwise probes the global endpoint.
        endpoint = f"https://s3.{ctx.region}.amazonaws.com"
        overrides = {
            "jclouds.endpoint": endpoint, "jclouds.region": ctx.region, "jclouds.regions": ctx.region,
            f"jclouds.region.{ctx.region}.endpoint": endpoint,
        }
        result["dial"] = {"core": {"env": {"aidial.storage.overrides": json.dumps(overrides, separators=(",", ":"))}}}
    if "realtime-analytics" in chart_values:
        # Empty values disable the image's startup download of the optional topic classifier.
        result["realtime-analytics"] = {"env": {"TOPIC_MODEL": "", "TOPIC_EMBEDDINGS_MODEL": ""}}
    if "webSearchToolsetId" in chart_values.get("global", {}):
        # Set the empty value explicitly on removal, including across upgrades.
        result["global"] = {"webSearchToolsetId": ctx.cache.get("web_search_toolset_id", "")}
    return result
