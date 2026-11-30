"""Environment variables: SPAREPHONE_* is the name. Where the optional legacy module is present, the earlier spelling
(its prefix and one special name, both defined there) is still honored while the new one is unset, so a box that
exports an old name keeps working until its owner renames it. Without that module only SPAREPHONE_* exists.

    get(name, environ=None, *, presence=False) -> str | None
    is_set(name, environ=None) -> bool           either spelling is present (a refusal must fire on either)

`name` is the part after the prefix (CONFIG, STATE, BUMBLE_ARM, HOST ...). The new spelling wins when both are set.
With presence=True a variable that is set but empty counts as set (paths.py and the config check need that);
otherwise an empty value counts as unset, and callers keep their own `or` / equality rules on the string.

Exactly one warning line per process, on stderr only (the MCP server speaks on stdout), the first time any old
spelling is present in an environment this module reads. The fallbacks live in the optional legacy package (sparephone/legacy)."""
import os
import sys

from . import _legacy_hook

NEW_PREFIX = "SPAREPHONE_"
OLD_PREFIX = _legacy_hook.get("ENV_OLD_PREFIX", None)      # None: no earlier spelling is honored
OLD_SPECIAL = _legacy_hook.get("ENV_OLD_SPECIAL", {})      # old names that did not follow the prefix

_warned = False


def new_name(name):
    return NEW_PREFIX + name


def old_name(name):
    """The earlier spelling of `name`, or None when this copy has no legacy support."""
    if OLD_PREFIX is None:
        return None
    return OLD_SPECIAL.get(name, OLD_PREFIX + name)


def _old_names_in(environ):
    if OLD_PREFIX is None:
        return []
    return sorted(k for k in environ if k.startswith(OLD_PREFIX) or k in OLD_SPECIAL.values())


def _warn_once(environ):
    global _warned
    if _warned:
        return
    _warned = True
    olds = _old_names_in(environ)
    if not olds:
        return
    ignored = [k for k in olds if _new_for(k) in environ]
    line = f"sparephone: {', '.join(olds)} {'is an old name' if len(olds) == 1 else 'are old names'}; rename {'it' if len(olds) == 1 else 'them'} to SPAREPHONE_*"
    if ignored:
        line += f" (the new spelling wins; ignored: {', '.join(ignored)})"
    try:
        print(line, file=sys.stderr, flush=True)
    except Exception:
        pass


def _new_for(old):
    for suffix, spelled in OLD_SPECIAL.items():
        if old == spelled:
            return NEW_PREFIX + suffix
    return NEW_PREFIX + old[len(OLD_PREFIX):]


def _present(environ, key, presence):
    return key in environ if presence else bool(environ.get(key))


def get(name, environ=None, *, presence=False):
    environ = os.environ if environ is None else environ
    new, old = new_name(name), old_name(name)
    if old is not None and old in environ:
        _warn_once(environ)
    if _present(environ, new, presence):
        return environ[new]
    if old is not None and _present(environ, old, presence):
        return environ[old]
    return None


def is_set(name, environ=None):
    """True when EITHER spelling is present, even empty. For refusals: a stray old variable must still refuse."""
    environ = os.environ if environ is None else environ
    old = old_name(name)
    if old is not None and old in environ:
        _warn_once(environ)
    return new_name(name) in environ or (old is not None and old in environ)


def both_spellings(name):
    """Every spelling that counts for `name`: the new one, then the earlier one when there is legacy support."""
    old = old_name(name)
    return (new_name(name),) if old is None else (new_name(name), old)


def _reset_for_tests():
    global _warned
    _warned = False
