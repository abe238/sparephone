"""Which systemd unit family is installed: `sparephone*`, or (where the optional legacy module is present) the family
installed under the earlier name.

The two families must never both be enabled: two enabled units both start a daemon, and the loser of the lock
restart-loops every 5 seconds. Installers update whichever family is installed and refuse if both are; only
`sparephone migrate` swaps one for the other. Reads unit FILES under ~/.config/systemd/user; never calls systemctl.
Without the legacy module the earlier family is empty: only a new family can be installed."""
import os
from pathlib import Path

from . import _legacy_hook

NEW_SERVICE = "sparephone.service"
NEW_WATCH_SERVICE = "sparephone-audio-watch.service"
NEW_WATCH_TIMER = "sparephone-audio-watch.timer"
OLD_SERVICE = _legacy_hook.get("OLD_SERVICE", None)
OLD_WATCH_SERVICE = _legacy_hook.get("OLD_WATCH_SERVICE", None)
OLD_WATCH_TIMER = _legacy_hook.get("OLD_WATCH_TIMER", None)
OLD_BOOT_AUDIO = _legacy_hook.get("OLD_BOOT_AUDIO", None)   # retired before the rename; removed by migrate if still there
OLD_LABEL = _legacy_hook.get("OLD_UNIT_LABEL", None)        # what family() returns for the earlier family

NEW_FAMILY = (NEW_SERVICE, NEW_WATCH_SERVICE, NEW_WATCH_TIMER)
OLD_FAMILY = tuple(n for n in (OLD_SERVICE, OLD_WATCH_SERVICE, OLD_WATCH_TIMER, OLD_BOOT_AUDIO) if n)


class BothFamilies(Exception):
    pass


def unit_dir(home=None):
    return Path(home or os.environ.get("HOME", "~")).expanduser() / ".config" / "systemd" / "user"


def _present(home, names):
    d = unit_dir(home)
    return [n for n in names if (d / n).exists() or (d / n).is_symlink()]


def installed(home=None):
    """{'new': [names], 'old': [names]} of unit files present."""
    return {"new": _present(home, NEW_FAMILY), "old": _present(home, OLD_FAMILY)}


def family(home=None):
    """'sparephone', the earlier family's label, or None (none installed). Raises BothFamilies when both are."""
    got = installed(home)
    if got["new"] and got["old"]:
        raise BothFamilies(f"both the {NEW_SERVICE[:-8]} and the {OLD_LABEL} unit files are installed; "
                           "stop one family and run: sparephone migrate")
    return "sparephone" if got["new"] else OLD_LABEL if got["old"] else None


def names(fam):
    """(service, watch timer) for a family name; the new names for None (a box with none)."""
    return (OLD_SERVICE[:-8], OLD_WATCH_TIMER) if OLD_LABEL is not None and fam == OLD_LABEL else (NEW_SERVICE[:-8], NEW_WATCH_TIMER)
