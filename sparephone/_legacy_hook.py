"""The one place that imports the optional `sparephone.legacy` package, if this copy has it.

`legacy` holds everything that exists only for a box set up under an earlier name: the earlier environment prefix,
folder, unit and file names, and the `migrate` command. A copy without that package (the public export) works the same
for a new install, with no fallbacks. Every other module asks here:

    get(name, default)    one value from legacy, or `default` when legacy is absent
    submodule(name)       a legacy submodule (for example "migrate"), or None when legacy is absent
    PRESENT               True when legacy is importable

Only a missing `sparephone.legacy` is tolerated. Any other import error inside it is a real bug and propagates."""
import importlib

try:
    _legacy = importlib.import_module(f"{__package__}.legacy")
except ModuleNotFoundError as _error:
    if _error.name != f"{__package__}.legacy":
        raise
    _legacy = None

PRESENT = _legacy is not None


def get(name, default=None):
    return getattr(_legacy, name, default) if PRESENT else default


def submodule(name):
    return importlib.import_module(f"{__package__}.legacy.{name}") if PRESENT else None
