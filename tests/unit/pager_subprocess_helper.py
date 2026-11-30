"""Runs sparephone.pager.main in its own process for test_pager.py: the real control-socket client against a fake
service, with the voice package's fake speech engines and a fake line. Never touches a real service or phone."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import pager  # noqa: E402
from voice_fakes import QUIET, FakeStt, FakeTts, FakeVad  # noqa: E402


class RealClock:
    @staticmethod
    def now():
        return time.monotonic()


class QuietLine:
    def write(self, frame):
        pass

    def read_frames(self):
        return [QUIET]

    def wait(self, timeout):
        time.sleep(timeout)

    def closed(self):
        return False

    def close(self):
        pass


clock = RealClock()
deps = {"engines": lambda: (FakeStt(clock, {}), FakeTts(clock, first_delay_s=0.05), FakeVad()),
        "line_factory": lambda call_id: QuietLine()}
sys.exit(pager.main(sys.argv[1:], deps))
