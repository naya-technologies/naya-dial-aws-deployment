#!/usr/bin/env python3
"""Check that a chart release is consistent before it is published.

    check_chart_release.py <version>      (the git tag, for example 2026.12.4)

The version must equal Chart.yaml, the `release` and `chart.version` of the manifest embedded in the chart, and
the id of the installer's release manifest. That manifest must be the same document as the embedded one, and
`image_lock_sha256` must be the SHA-256 of installer/releases/<version>.images.yaml, the way the installer
checks it (dial_install.releases.validate). Prints every problem and exits 1 if there is any.
"""

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "installer" / "vendor"))
import yaml  # noqa: E402 (the installer ships its own PyYAML, so the runner needs no pip install)

CHART = ROOT / "charts" / "dial-platform"
RELEASES = ROOT / "installer" / "releases"


def main(version: str) -> list[str]:
    problems: list[str] = []
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    embedded = yaml.safe_load((CHART / "release.yaml").read_text())
    if chart.get("name") != "naya-helm-deployment":
        problems.append(f"Chart.yaml name is {chart.get('name')!r}, expected 'naya-helm-deployment'")
    for label, found in (
        ("Chart.yaml version", chart.get("version")),
        ("release.yaml release", embedded.get("release")),
        ("release.yaml chart.version", (embedded.get("chart") or {}).get("version")),
    ):
        if str(found) != version:
            problems.append(f"{label} is {found!r}, but the tag is {version!r}")

    manifest_path = RELEASES / f"{version}.yaml"
    if not manifest_path.is_file():
        problems.append(f"installer/releases/{version}.yaml does not exist")
    elif yaml.safe_load(manifest_path.read_text()) != embedded:
        problems.append(f"installer/releases/{version}.yaml differs from charts/dial-platform/release.yaml")

    lock = embedded.get("image_lock_sha256")
    images_path = RELEASES / f"{version}.images.yaml"
    if not lock:
        problems.append("release.yaml has no image_lock_sha256")
    elif not images_path.is_file():
        problems.append(f"installer/releases/{version}.images.yaml does not exist")
    else:
        actual = hashlib.sha256(images_path.read_bytes()).hexdigest()
        if actual != lock:
            problems.append(f"image_lock_sha256 is {lock}, but installer/releases/{version}.images.yaml is {actual}")
    return problems


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    found = main(sys.argv[1])
    for problem in found:
        print(f"::error::{problem}")
    print("release consistency: " + ("FAILED" if found else f"ok for {sys.argv[1]}"))
    sys.exit(1 if found else 0)
