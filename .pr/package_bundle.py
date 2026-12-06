#!/usr/bin/env python3
"""Package the repaired github-issue-to-pr bundle with a checksum.

Builds the tarball exactly as the automation service unpacks it - the files
listed in the catalog manifest, at the manifest's names - and writes
`github-issue-to-pr-<version>.tar.gz` plus a `.sha256` sidecar next to it.
The sidecar and the manifest version are the deployment's evidence of which
artifact is installed; the rollback checklist in `notes.md` step 6 reinstalls
the previous version from the same source.

Usage:

    python3 .pr/package_bundle.py --out-dir /tmp/bundle-artifacts

This script reads the repository only; it never uploads, deploys, or touches
a running automation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = REPO_ROOT / "automations/catalog/github-issue-to-pr/manifest.json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args()

    manifest = json.loads(MANIFEST.read_text())
    bundle = manifest["setup"]["bundle"]
    version = bundle["version"]
    files = bundle["files"]

    args.out_dir.mkdir(parents=True, exist_ok=True)
    artifact = args.out_dir / f"github-issue-to-pr-{version}.tar.gz"

    with tempfile.TemporaryDirectory() as tmpdir:
        build = Path(tmpdir)
        for name, source in files.items():
            target = build / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((REPO_ROOT / source).read_bytes())
        with tarfile.open(artifact, "w:gz") as tar:
            for name in sorted(files):
                tar.add(build / name, arcname=name)

    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    sidecar = artifact.with_suffix(artifact.suffix + ".sha256")
    sidecar.write_text(f"{digest}  {artifact.name}\n")

    print(f"packed {artifact} ({artifact.stat().st_size} bytes)")
    print(f"sha256 {digest}")
    print(f"bundle version {version}, files: {', '.join(sorted(files))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())