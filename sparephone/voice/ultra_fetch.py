"""`voice --fetch-ultra`: put the Parakeet Ultra Core ML model where the engine looks for it, once, with the network on.

With stt_whisper_fetch.py this is the only code that touches the network for speech and the only writer of model files.
It never runs during a call or at engine start. Only the files in ultra_manifest.FILES are fetched, over https, from the
pinned commit (never `main`); each goes to a temporary name next to the model folder and is renamed into place only after
its size and sha256 match. The marker file FluidAudio wants is written last, so an interrupted fetch never looks complete.
"""
import hashlib
import os
import platform
import shutil
import urllib.parse
import urllib.request
from pathlib import Path

from . import ultra_manifest as manifest
from .engines import (ULTRA_MODEL_DIR, ULTRA_MODEL_MARKER, ULTRA_NEED, Unavailable, ultra_model_complete,
                      ultra_model_path)

FETCH_COMMAND = "voice --fetch-ultra"
CHUNK = 1 << 20
DISK_MARGIN = 256 << 20          # free space wanted beyond the bytes still to fetch
TIMEOUT_S = 60


def _url(path):
    return f"https://huggingface.co/{manifest.REPO}/resolve/{manifest.COMMIT}/{urllib.parse.quote(path)}"


def _open_url(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sparephone-fetch"}), timeout=TIMEOUT_S)


def _target(dest, rel):
    """dest/rel, or Unavailable when rel is absolute or climbs out of dest."""
    p = (dest / rel).resolve()
    if os.path.isabs(rel) or ".." in Path(rel).parts or dest.resolve() not in p.parents:
        raise Unavailable(f"not available: the file list names a path outside the model folder ({rel}); nothing was fetched")
    return p


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _good(path, size, sha):
    return path.is_file() and path.stat().st_size == size and _sha256(path) == sha


def _free_bytes(path):
    p = path
    while not p.exists() and p.parent != p:
        p = p.parent
    return shutil.disk_usage(p).free


def _write_atomic(tmp, final, data):
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, final)


def _download(opener, rel, size, sha, tmp):
    """Stream one file to `tmp`, checking size and sha256 as it arrives; the caller deletes `tmp` on any failure."""
    h = hashlib.sha256()
    got = 0
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "wb") as out, opener(_url(rel)) as r:
        while True:
            chunk = r.read(CHUNK)
            if not chunk:
                break
            got += len(chunk)
            if got > size:
                break
            h.update(chunk)
            out.write(chunk)
    if got != size or h.hexdigest() != sha:
        raise Unavailable(f"not available: {rel} did not match its pinned size and checksum "
                          f"(got {got} bytes, wanted {size}); the model was not completed. "
                          f"Run  {FETCH_COMMAND}  again, and report this if it repeats")


def fetch_ultra(cfg, opener=None, out=print, system=None, machine=None, free_bytes=None):
    """Fetch the Parakeet Ultra model into the folder the engine resolves. Returns its path. Raises Unavailable."""
    if (system or platform.system()) != "Darwin" or (machine or platform.machine()) != "arm64":
        raise Unavailable(f"not available: Parakeet Ultra is for Apple silicon Macs ({ULTRA_NEED})")
    dest = ultra_model_path(cfg)
    if dest.name != ULTRA_MODEL_DIR:
        raise Unavailable(f"not available: the model folder must be named {ULTRA_MODEL_DIR} (ultra_model is {dest.name}); "
                          f"rename it or unset ultra_model")
    if ultra_model_complete(dest):
        out(f"model parakeet-ultra is already at {dest}")
        return str(dest)
    opener = opener or _open_url
    files = manifest.FILES
    targets = [_target(dest, rel) for rel, _, _ in files]                 # refuse any escaping path before any write
    out(f"Fetching Parakeet Ultra from huggingface.co/{manifest.REPO} at commit {manifest.COMMIT}: "
        f"{manifest.TOTAL_BYTES / 1e6:.0f} MB, license {manifest.LICENSE}; the weights are not part of sparephone.")
    marker = dest / ULTRA_MODEL_MARKER
    if marker.exists():
        marker.unlink()                                                   # a half-done folder must not look complete
    entries = list(enumerate(zip(files, targets), 1))
    have = {i for i, (f, t) in entries if _good(t, f[1], f[2])}
    need = sum(f[1] for i, (f, _) in entries if i not in have) + DISK_MARGIN
    free = (free_bytes or _free_bytes)(dest.parent)
    if free < need:
        raise Unavailable(f"not available: not enough free disk space for the model: {need / 1e6:.0f} MB wanted "
                          f"(including a margin), {free / 1e6:.0f} MB free. Free some space, then run  {FETCH_COMMAND}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    for i, ((rel, size, sha), target) in entries:
        if i in have:
            out(f"[{i}/{len(files)}] {rel}: already here")
            continue
        out(f"[{i}/{len(files)}] {rel}: fetching {size / 1e6:.1f} MB")
        tmp = dest.parent / f".{ULTRA_MODEL_DIR}-{i}.part"
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            _download(opener, rel, size, sha, tmp)
            os.replace(tmp, target)
        except Unavailable:
            raise
        except Exception as e:
            raise Unavailable(f"not available: could not fetch {rel} ({type(e).__name__}). Check the network, then run  "
                              f"{FETCH_COMMAND}  again; files already fetched are kept") from None
        finally:
            if tmp.exists():
                tmp.unlink()
    _write_atomic(dest.parent / f".{ULTRA_MODEL_DIR}-marker.part", marker, manifest.COMMIT.encode())
    out(f"model parakeet-ultra: {manifest.TOTAL_BYTES / 1e6:.0f} MB at {dest}")
    return str(dest)
