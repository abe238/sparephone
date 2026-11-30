"""Vendored Bumble: verify every file against the committed manifest, then put vendor/ first on sys.path."""
import hashlib
import sys
from pathlib import Path

from probe.util import PROBE_DIR, ProbeError

VENDOR = PROBE_DIR / "vendor"
MANIFEST = PROBE_DIR / "bumble.manifest"


def read_manifest(manifest=MANIFEST):
    expected = {}
    for line in Path(manifest).read_text().splitlines():
        digest, path = line.split("  ", 1)
        expected[path] = digest
    return expected


def verify_vendor(vendor=VENDOR, manifest=MANIFEST):
    """Return the number of verified files. Raise ProbeError on any missing, extra or modified file.

    Extra files (including __pycache__ and .pyc) are refused: a stale .pyc would bypass a source hash.
    """
    vendor = Path(vendor)
    expected = read_manifest(manifest)
    if not (vendor / "bumble").is_dir():
        raise ProbeError(f"{vendor / 'bumble'} is missing. Run vendor_bumble.py first (see README).")
    for entry in sorted(vendor.iterdir()):
        # vendor/ is first on sys.path, so anything else in it would shadow a pinned package unverified.
        if entry.name != "bumble":
            raise ProbeError(f"vendor/ holds something other than the bumble package: {entry.name}")
    found = {}
    for path in sorted((vendor / "bumble").rglob("*")):
        if path.is_symlink():
            raise ProbeError(f"vendored tree contains a symlink: {path.relative_to(vendor)}")
        if path.is_file():
            found[str(path.relative_to(vendor))] = path
    for rel in sorted(set(found) - set(expected)):
        raise ProbeError(f"vendored file not in manifest: {rel}")
    for rel in sorted(set(expected) - set(found)):
        raise ProbeError(f"vendored file missing: {rel}")
    for rel, path in found.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected[rel]:
            raise ProbeError(f"vendored file modified: {rel}")
    return len(found)


def ensure_vendor(vendor=VENDOR, manifest=MANIFEST):
    """Verify, then import bumble from vendor/ only. Idempotent."""
    sys.dont_write_bytecode = True
    count = verify_vendor(vendor, manifest)
    vendor = Path(vendor).resolve()
    if str(vendor) not in sys.path[:1]:
        sys.path.insert(0, str(vendor))
    import bumble  # noqa: E402

    if vendor not in Path(bumble.__file__).resolve().parents:
        raise ProbeError(f"bumble was imported from {bumble.__file__}, not from the vendored tree")
    return count
