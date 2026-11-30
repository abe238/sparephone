"""Voice activity detection: one method, is_speech(frame) -> bool, for one 20 ms frame."""
from .audio import RATE, rms


class EnergyVad:
    """No dependency: a frame is speech when its RMS is at or above `floor`.

    The default floor sits above the level at which the agent's own voice came back as line echo
    in the demo (up to about 430) and below real speech on a call (1000 to 8000).
    Ceiling: a fixed floor goes deaf if the service delivers the far side far too quietly, and a
    noisy line reads as speech. WebrtcVad is the better detector when it is installed.
    """

    def __init__(self, floor=500):
        self.floor = floor

    def is_speech(self, frame):
        return rms(frame) >= self.floor


class WebrtcVad:
    """The webrtcvad package (optional) behind the same loudness floor: webrtcvad alone calls
    near-silence speech (RMS 3 of 32767 on a live call)."""

    def __init__(self, aggressiveness=2, floor=300):
        import webrtcvad
        self.floor = floor
        self._vad = webrtcvad.Vad(aggressiveness)

    def is_speech(self, frame):
        return rms(frame) >= self.floor and self._vad.is_speech(frame, RATE)


def make_vad(name="auto"):
    if name in ("auto", "webrtc"):
        try:
            return WebrtcVad()
        except ImportError:
            if name == "webrtc":
                raise
    return EnergyVad()
