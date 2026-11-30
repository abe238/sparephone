"""`page --fetch-speech-model`: download the configured Whisper model once, with the network on.

This is the ONLY code in the package that touches the network for speech, and the only writer of model files
(tests/unit/test_voice_stt_whisper.py pins both). It never runs during a call or at engine start. The files go to
<state dir>/models/whisper/<name>, the same place stt_whisper.resolve_model looks. The download itself is
faster-whisper's own download_model (Hugging Face Hub, the Systran CTranslate2 conversions, MIT license).
"""
import os

from .engines import Unavailable
from .stt_whisper import FETCH_COMMAND, models_dir, resolve_model


def fetch_model(name, fw_utils=None, out=print):
    """Download `name` (tiny.en, base.en, small.en, ...) and return its folder. Prints its size and where it is."""
    if os.sep in name or name.startswith((".", "~")):
        raise Unavailable("not available: whisper_model is a folder path, which is used as it is; to fetch a model "
                          "set whisper_model to its name, for example tiny.en")
    try:
        if fw_utils is None:
            from faster_whisper import utils as fw_utils
    except ImportError:
        raise Unavailable("not available: the faster-whisper package is not installed in the Python that runs "
                          "this:  .venv/bin/python -m pip install faster-whisper") from None
    dest = models_dir() / name
    if resolve_model(name):
        out(f"model {name} is already at {dest}")
    else:
        dest.mkdir(parents=True, exist_ok=True)
        try:
            fw_utils.download_model(name, output_dir=str(dest))
        except Exception as e:
            raise Unavailable(f"not available: could not download Whisper model {name} ({type(e).__name__}). "
                              f"Check the name and the network, then run  {FETCH_COMMAND}  again") from None
    size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file())
    out(f"model {name}: {size / 1e6:.0f} MB at {dest}")
    return str(dest)
