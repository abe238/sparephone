#!/usr/bin/env python3
"""Copy the bumble/ package out of a clone of tag v0.0.237 into vendor/bumble/.

Usage:
  python3 vendor_bumble.py CLONE_DIR            copy, after verifying commit and manifest
  python3 vendor_bumble.py CLONE_DIR --write-manifest   regenerate bumble.manifest

Files are read from git objects (git cat-file), never from the working tree, so
untracked or modified files in the clone cannot leak in. Nothing in the clone is
executed or imported. Standard library only.
"""
import hashlib
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMMIT = "34def7f112f970cf1cb46233b8b71d6af1ba9f81"
MANIFEST = HERE / "bumble.manifest"
DEST = HERE / "vendor"


def git(clone, *args):
    return subprocess.run(
        ["git", "-C", str(clone), *args], check=True, capture_output=True
    ).stdout


def tree_entries(clone):
    out = git(clone, "ls-tree", "-r", "-z", COMMIT, "bumble/").decode()
    entries = []
    for rec in filter(None, out.split("\0")):
        meta, path = rec.split("\t", 1)
        mode, kind, _blob = meta.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise SystemExit(f"refusing non-regular entry: {path} ({mode} {kind})")
        entries.append(path)
    return sorted(entries)


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    clone = Path(sys.argv[1])
    head = git(clone, "rev-parse", "HEAD").decode().strip()
    if head != COMMIT:
        raise SystemExit(f"clone HEAD {head} is not the expected commit {COMMIT}")
    tag = git(clone, "rev-parse", "v0.0.237^{commit}").decode().strip()
    if tag != COMMIT:
        raise SystemExit(f"tag v0.0.237 resolves to {tag}, expected {COMMIT}")
    entries = tree_entries(clone)
    blobs = {p: git(clone, "cat-file", "blob", f"{COMMIT}:{p}") for p in entries}
    if "--write-manifest" in sys.argv:
        lines = [f"{hashlib.sha256(blobs[p]).hexdigest()}  {p}" for p in entries]
        MANIFEST.write_text("\n".join(lines) + "\n")
        print(f"wrote {MANIFEST.name} with {len(lines)} files")
        return
    expected = dict(
        (line.split("  ", 1)[1], line.split("  ", 1)[0])
        for line in MANIFEST.read_text().splitlines()
    )
    if set(expected) != set(entries):
        raise SystemExit("clone file list differs from committed manifest")
    for p, data in blobs.items():
        if hashlib.sha256(data).hexdigest() != expected[p]:
            raise SystemExit(f"sha256 mismatch for {p}")
    for p, data in blobs.items():
        target = DEST / p
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    print(f"vendored {len(blobs)} files into {DEST}")


if __name__ == "__main__":
    main()
