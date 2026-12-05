"""Guardrails enforced inside the service, not by the agent.

Owner config lives outside the repo at paths.config_file(), mode 0600:

    owner = "+1XXXXXXXXXX"        # the owner's own number (never logged)
    allowlist = ["owner"]         # "owner", a contact name or E.164 numbers; nothing else is reachable
    calls_per_hour = 4
    sms_per_hour = 10
    inbound_answer = "off"        # "off" | "allowlist" | "any" (any includes hidden callers)
    phone_name = "sparephone"     # the phone's Bluetooth name (a file WITHOUT this key means the pre-rename name)
    auto_answer = false           # answer allowed calls without an agent asking
    opener = "Hi, this is an AI assistant on a recorded line."
                                  # the first sentence of every call, said by code (opener.py): one sentence, at
                                  # most 120 characters, the word AI and "recorded line", no digits
    greeting = "..."              # spoken after auto-answer (after the opener), then the service hangs up
    greeting_voice = "auto"       # "auto": the local speech server (Phonon) if one answers on this machine,
                                  # else flite | "flite": always flite
    sms_body_access = false       # may read_sms return message bodies at all
    mask_codes = true             # hide one-time codes in bodies (default on)
    fast_reconnect = true         # Linux audio watch: try two Bluetooth connect requests
                                  # before the WirePlumber restart (docs/SERVICE.md)
    keep_awake = "plugged_in"     # Linux: "off" | "plugged_in" | "always": a closed lid does not
                                  # suspend the computer while the service runs (sparephone/keep_awake.py)
    voicemail = false             # with auto_answer: after the greeting, a tone, then record the caller's message
                                  # (sparephone/voicemail.py). On only with a greeting that says so (record + message)
    voicemail_max_s = 120         # 10-300: the longest message
    voicemail_silence_s = 4.0     # 2-15: this much quiet after the caller spoke ends the message
    forward_texts = false         # send each new text that arrives to the owner's own number ("Text from ...: body"),
                                  # codes not masked (only the owner gets it); never a text from the owner. Needs
                                  # "owner" on the allowlist. The forwarded copies sit in the phone's sent folder,
                                  # where read_sms (with sms_body_access) shows them, senders' numbers included
    forward_per_hour = 60         # 1-200: forwards have their own hourly cap, apart from sms_per_hour

    [contacts]                    # optional: names the owner gives numbers; an agent can say "pharmacy"
    pharmacy = "+1XXXXXXXXXX"     # and never sees the number. A name resolves inside Config.resolve exactly
                                  # as "owner" does and then passes the same checks; it is reachable only when it
                                  # (or its number) is on the allowlist. 1-32 of letters, digits, - and _, at
                                  # least one letter, not "owner". Only the owner's config file defines them.

Dial/DTMF validation follows the technique in tether's telephony.cpp (MIT) and
BlueFerry's emergency list (GPL, so rebuilt here, not copied).
"""
import json
import os
import re
import stat
import threading
import tomllib
from dataclasses import dataclass, field

from . import _legacy_hook, paths
from . import opener as _opener
from .opener import DEFAULT_OPENER, with_opener, without_opener, without_openers  # noqa: F401 (DEFAULT_OPENER: re-exported)

# The phone's Bluetooth pairing name is the config key `phone_name`. Kept here (stdlib only) so the audio watch,
# which runs every 15 s, does not import dbus and gi just to read it.
#   config present, key readable        that value
#   config present, no readable key     LEGACY_PHONE_NAME: every install made under the earlier name, whose phone is
#                                       named that on the iPhone (also an unreadable file: a typo in an existing
#                                       box's config must not make the guard lose the phone). Without the legacy
#                                       module it is the new default.
#   no config file                      DEFAULT_PHONE_NAME: a new install, before setup has written the file
DEFAULT_PHONE_NAME = "sparephone"
LEGACY_PHONE_NAME = _legacy_hook.get("LEGACY_PHONE_NAME", DEFAULT_PHONE_NAME)

# Emergency, crisis and special short numbers seen worldwide. Dialing is refused
# for these whatever the allowlist says. All numbers shorter than 7 digits are
# refused as well (short codes, premium and MMI-style numbers).
EMERGENCY = frozenset("""
000 08 100 101 102 103 104 106 108 110 111 112 113 115 117 118 119 120 122 123
124 125 127 128 131 132 133 140 150 155 160 166 190 191 192 193 194 197 199 911
933 988 999 1122 1515 15 16 17 18 19 911911 112112
""".split())

INBOUND_MODES = ("off", "allowlist", "any")
KEEP_AWAKE_MODES = ("off", "plugged_in", "always")
# Every call opens with the configured opener (key `opener`, opener.py); the greeting a caller hears is
# with_opener(greeting, opener). DEFAULT_GREETING_TEXT is the default's own words, DEFAULT_GREETING as heard with the
# default opener.
DEFAULT_GREETING_TEXT = ("You have reached an automated assistant. It cannot talk on calls yet. "
                         "Please send a text message instead. Goodbye.")
DEFAULT_GREETING = with_opener(DEFAULT_GREETING_TEXT, DEFAULT_OPENER)

# With voicemail on, the greeting must tell the caller the message is recorded (the owner's state requires the notice).
VOICEMAIL_NOTICE = ("with voicemail = true the greeting must tell callers their message is recorded: set greeting to a "
                    "sentence with the words record (or recorded, recording) and message, for example \"This call is "
                    "recorded. Please leave a message after the tone.\"")
_NOTICE_WORDS = (re.compile(r"\brecord", re.I), re.compile(r"\bmessage", re.I))

MIN_DIGITS = 7
MAX_DIGITS = 15
_DIAL_RE = re.compile(r"^\+?[0-9]+$")
_DTMF_RE = re.compile(r"^[0-9*#A-D]{1,32}$")
_CONTACT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class PolicyError(Exception):
    def __init__(self, rule, detail=""):
        super().__init__(rule)
        self.rule = rule
        self.detail = detail


def normalize(number: str) -> str:
    return re.sub(r"[\s\-().]", "", number or "")


def validate_dial(number: str) -> str:
    n = normalize(number)
    if not _DIAL_RE.match(n):
        # Rejects * and # too: MMI codes such as **21*...# change call forwarding.
        raise PolicyError("dial_format", "optional + then digits only")
    digits = n.lstrip("+")
    if digits in EMERGENCY or digits.lstrip("0") in EMERGENCY:
        raise PolicyError("emergency_number")
    if not MIN_DIGITS <= len(digits) <= MAX_DIGITS:
        raise PolicyError("dial_length", f"{MIN_DIGITS}-{MAX_DIGITS} digits")
    return n


def is_emergency(number: str) -> bool:
    """Emergency, crisis or short numbers: a call to or from one is never touched."""
    digits = re.sub(r"\D", "", number or "")
    return bool(digits) and (digits in EMERGENCY or digits.lstrip("0") in EMERGENCY
                             or len(digits) < MIN_DIGITS)


def valid_contact_name(name) -> bool:
    """1-32 of letters, digits, - and _; at least one letter (so a name never looks like a number); not owner."""
    return (isinstance(name, str) and bool(_CONTACT_RE.match(name)) and any(c.isalpha() for c in name)
            and name.lower() != "owner")


def validate_dtmf(digits: str) -> str:
    if not isinstance(digits, str) or not _DTMF_RE.match(digits):
        raise PolicyError("dtmf_format", "1-32 of 0-9 * # A-D")
    return digits


def greeting_announces_recording(text) -> bool:
    """Both words, "record..." and "message", appear in the greeting."""
    return isinstance(text, str) and all(rx.search(text) for rx in _NOTICE_WORDS)


def mask(number) -> str:
    """For logs: never more than the last two digits."""
    d = re.sub(r"\D", "", str(number or ""))
    return f"…{d[-2:]}" if len(d) >= 2 else "…"


DEFAULT_COUNTRY = "1"     # the owner's line is North American (NANP)


def canonical(number: str) -> str:
    """Full E.164 digits, no '+'. National 10-digit NANP input gets the default
    country code; '1' + 10 digits is taken as NANP. Everything else is kept as
    given, so a different country prefix or a trunk '0' never matches."""
    n = normalize(number)
    if n.startswith("+"):
        return n[1:]
    if n.startswith("011") and len(n) > 10:      # NANP international prefix
        return n[3:]
    if n.startswith("00") and len(n) > 9:        # international prefix elsewhere
        return n[2:]
    if len(n) == 10 and n.isdigit() and n[0] not in "01":
        return DEFAULT_COUNTRY + n
    return n


def same_number(a: str, b: str) -> bool:
    ca, cb = canonical(a), canonical(b)
    return bool(ca) and ca.isdigit() and ca == cb and len(ca) >= MIN_DIGITS


@dataclass
class Config:
    owner: str = ""
    allowlist: list = field(default_factory=list)
    contacts: dict = field(default_factory=dict)      # name -> validated number; the names are the only part shown
    calls_per_hour: int = 4
    sms_per_hour: int = 10
    inbound_answer: str = "off"
    auto_answer: bool = False
    opener: str = DEFAULT_OPENER  # the first sentence of every call (opener.py); a missing or invalid config: the default
    greeting: str = DEFAULT_GREETING
    sms_body_access: bool = False
    mask_codes: bool = True
    greeting_voice: str = "auto"
    fast_reconnect: bool = False  # this default is what a missing or invalid config gets: off
    keep_awake: str = "off"       # the same: a missing or invalid config never holds the lid switch
    uplink_fast_check_ms: int = 100   # the internal project notes (not published), "Noticing faster": 0 off, else 50-500
    voicemail: bool = False       # off unless a valid config turns it on with a greeting that announces the recording
    voicemail_max_s: float = 120.0
    voicemail_silence_s: float = 4.0
    forward_texts: bool = False
    forward_per_hour: int = 60
    loaded: bool = False
    problem: str = ""

    def is_owner(self, number: str) -> bool:
        """The configured owner exactly (not merely allowlisted). From caller ID,
        which the network does not authenticate: a hint, never a credential."""
        return bool(self.owner) and bool(number) and same_number(number, self.owner)

    def allowed_numbers(self):
        out = []
        for entry in self.allowlist:
            if entry == "owner":
                if self.owner:
                    out.append(self.owner)
            elif entry in self.contacts:
                out.append(self.contacts[entry])
            else:
                out.append(entry)
        return out

    def resolve(self, target: str) -> str:
        """Map a tool's `to` argument to a number on the allowlist and return the
        allowlist entry (as E.164) from config, never the caller's string.
        "owner" resolves inside the service so the model never sees the number."""
        if not self.loaded:
            raise PolicyError("no_config", self.problem)
        if target == "owner":
            if "owner" not in self.allowlist or not self.owner:
                raise PolicyError("not_on_allowlist")
            return "+" + canonical(validate_dial(self.owner))
        if target in self.contacts:
            number = validate_dial(self.contacts[target])      # the same validation a typed number gets
        else:
            try:
                number = validate_dial(target)
            except PolicyError as e:
                if e.rule == "dial_format" and isinstance(target, str) and re.search(r"[A-Za-z]", target):
                    raise PolicyError("dial_format", "not a phone number and not a contact name; "
                                                     "status lists the contact names") from None
                raise
        for entry in self.allowed_numbers():
            if same_number(number, entry):
                return "+" + canonical(validate_dial(entry))
        raise PolicyError("not_on_allowlist")

    def is_known(self, number: str) -> bool:
        return any(same_number(number, a) for a in self.allowed_numbers())


def _bool(data, key, default):
    """A real TOML boolean or the default; a string like "false" is an error,
    never truthy (it would otherwise fail open)."""
    v = data.get(key, default)
    if not isinstance(v, bool):
        raise PolicyError(key, "must be true or false")
    return v


def _int(data, key, default):
    v = data.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 1000:
        raise PolicyError(key, "must be a whole number 0-1000")
    return v


def _seconds(data, key, default, low, high):
    """A number of seconds within [low, high]; a bool, a string or anything out of range is an error."""
    v = data.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
        raise PolicyError(key, f"must be a number of seconds {low}-{high}")
    return float(v)


def _forward_cap(data):
    n = data.get("forward_per_hour", 60)
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 200:
        raise PolicyError("forward_per_hour", "a whole number 1-200")
    return n


def _contacts(table):
    """[contacts]: valid names, each with a number that passes validate_dial. Anything else is a config error."""
    if not isinstance(table, dict):
        raise PolicyError("contacts", "must be a table of name = number")
    out = {}
    for name, number in table.items():
        if not valid_contact_name(name):
            raise PolicyError("contacts", "a name is 1-32 of letters, digits, - and _, with a letter, not owner")
        if not isinstance(number, str):
            raise PolicyError("contacts", "each contact is a number in quotes")
        out[name] = validate_dial(number)
    return out


def _valid_phone_name(value):
    return isinstance(value, str) and 1 <= len(value) <= 64 and value.isprintable() and value == value.strip()


def phone_name(path=None):
    """The phone's Bluetooth name, resolved at call time (never at import: a default argument would freeze it)."""
    path = path or paths.config_file()
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return DEFAULT_PHONE_NAME
    except OSError:
        return LEGACY_PHONE_NAME
    try:
        value = tomllib.loads(raw.decode("utf-8")).get("phone_name")
    except (ValueError, UnicodeDecodeError):
        return LEGACY_PHONE_NAME
    return value if _valid_phone_name(value) else LEGACY_PHONE_NAME


_phone_name_of = phone_name


def load_config(path=None) -> Config:
    path = path or paths.config_file()
    cfg = Config()
    try:
        st = os.stat(path)
    except (FileNotFoundError, PermissionError):
        cfg.problem = "config file missing"
        return cfg
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        cfg.problem = "config file must be mode 0600"
        return cfg
    if st.st_uid != os.getuid():
        cfg.problem = "config file not owned by this user"
        return cfg
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        owner = data.get("owner", "")
        if owner:
            owner = validate_dial(owner)
        contacts = _contacts(data.get("contacts", {}))
        allow = [e if e == "owner" or e in contacts else validate_dial(e) for e in data.get("allowlist", ["owner"])]
        inbound = data.get("inbound_answer", "off")
        if inbound not in INBOUND_MODES:
            raise PolicyError("inbound_answer", "off, allowlist or any")
        # plugged_in unless a valid config says otherwise (the owner's decision, 2026-11-29)
        keep_awake = data.get("keep_awake", "plugged_in")
        if not isinstance(keep_awake, str) or keep_awake not in KEEP_AWAKE_MODES:
            raise PolicyError("keep_awake", "off, plugged_in or always")
        greeting_voice = data.get("greeting_voice", "auto")
        if greeting_voice not in ("auto", "flite"):
            raise PolicyError("greeting_voice", "auto or flite")
        # The opener first: the greeting is judged after it. One sentence, at most 120 characters, the word AI and
        # "recorded line", no digits (opener.check).
        try:
            opener = _opener.check(data.get("opener", DEFAULT_OPENER))
        except ValueError as e:
            raise PolicyError("opener", str(e)) from None
        # The owner's own words are checked (length, the voicemail notice); the greeting kept and played always
        # begins with the opener: the configured text gets it prepended when it does not already start with it. Any
        # other opener-like sentence in front (an earlier or the default opener) comes off too (opener.without_openers).
        own_greeting = without_openers(str(data.get("greeting", DEFAULT_GREETING_TEXT)).strip(), opener)
        if not own_greeting or len(own_greeting) > 400:
            raise PolicyError("greeting", "1-400 characters")
        greeting = with_opener(own_greeting, opener)
        fast_ms = data.get("uplink_fast_check_ms", 100)
        if isinstance(fast_ms, bool) or not isinstance(fast_ms, int) or not (fast_ms == 0 or 50 <= fast_ms <= 500):
            raise PolicyError("uplink_fast_check_ms", "0 (off) or a whole number 50-500")
        voicemail = _bool(data, "voicemail", False)
        # The default greeting says nothing about a recording ("text message" is not a notice): it must be the
        # owner's own, and it must say so.
        # On the owner's own words: the opener's "recorded" must not count for half the notice.
        if voicemail and not ("greeting" in data and greeting_announces_recording(own_greeting)):
            raise PolicyError("voicemail_greeting", VOICEMAIL_NOTICE)
        if _bool(data, "forward_texts", False) and not (owner and "owner" in allow):
            raise PolicyError("forward_texts", "needs owner set and \"owner\" on the allowlist")
        cfg = Config(owner=owner, allowlist=allow, contacts=contacts,
                     calls_per_hour=_int(data, "calls_per_hour", 4),
                     sms_per_hour=_int(data, "sms_per_hour", 10),
                     inbound_answer=inbound,
                     auto_answer=_bool(data, "auto_answer", False),
                     opener=opener,
                     greeting=greeting,
                     greeting_voice=greeting_voice,
                     sms_body_access=_bool(data, "sms_body_access", False),
                     mask_codes=_bool(data, "mask_codes", True),
                     # on unless a valid config says false (decided 2026-11-28, docs/SERVICE.md)
                     fast_reconnect=_bool(data, "fast_reconnect", True),
                     keep_awake=keep_awake,
                     uplink_fast_check_ms=fast_ms,
                     voicemail=voicemail,
                     voicemail_max_s=_seconds(data, "voicemail_max_s", 120, 10, 300),
                     voicemail_silence_s=_seconds(data, "voicemail_silence_s", 4.0, 2, 15),
                     forward_texts=_bool(data, "forward_texts", False),
                     forward_per_hour=_forward_cap(data),
                     loaded=True)
    except PolicyError as e:
        cfg.problem = f"invalid config ({e.rule})"
        if e.rule in ("voicemail_greeting", "opener"):    # rules whose fix is not obvious from the name
            cfg.problem += f": {e.detail}"
    except (tomllib.TOMLDecodeError, ValueError, TypeError, OSError):
        cfg.problem = "config file unreadable"
    return cfg


def _config_body(path, owner, calls_per_hour, sms_per_hour, inbound_answer, phone_name):
    """Validate the arguments and return the config text. phone_name=None carries the CURRENT name forward (read
    before any replace): a fresh file gets the new name, an old file without the key gets its earlier name written
    out explicitly (legacy only), a file with the key keeps its value."""
    owner = validate_dial(owner)
    if phone_name is None:
        phone_name = _phone_name_of(path)
    if not _valid_phone_name(phone_name):
        raise PolicyError("phone_name", "1-64 printable characters")
    for key, value in (("calls_per_hour", calls_per_hour), ("sms_per_hour", sms_per_hour)):
        _int({key: value}, key, 0)             # the same 0-1000 whole-number rule load_config applies
    if inbound_answer not in INBOUND_MODES:
        raise PolicyError("inbound_answer", "off, allowlist or any")
    return (f'owner = "{owner}"\n'
            'allowlist = ["owner"]\n'
            f"calls_per_hour = {calls_per_hour}\n"
            f"sms_per_hour = {sms_per_hour}\n"
            f'inbound_answer = "{inbound_answer}"\n'
            f"phone_name = {json.dumps(phone_name)}\n"
            "auto_answer = false\n"
            "sms_body_access = false\n")


def _stage(path, body):
    """The new config as a private temp file beside `path`, never briefly readable through a looser mode."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
    return tmp


def write_config(path, owner: str, calls_per_hour=4, sms_per_hour=10, inbound_answer="off", phone_name=None):
    """Write the owner's config, REPLACING any file already there. For a caller that means to replace (the setup
    wizard after the owner confirmed); `sparephone config init` uses create_config."""
    path = os.fspath(path)
    body = _config_body(path, owner, calls_per_hour, sms_per_hour, inbound_answer, phone_name)
    tmp = _stage(path, body)
    os.replace(tmp, path)         # never briefly readable through an old, looser file


def create_config(path, owner: str, calls_per_hour=4, sms_per_hour=10, inbound_answer="off", phone_name=None):
    """Write the owner's config only if nothing is there: atomic and create-only. Raises PolicyError
    ("config_exists") when anything exists at `path` (a good file, a broken one, a link), and leaves it alone.
    Two creators racing: exactly one wins."""
    path = os.fspath(path)
    body = _config_body(path, owner, calls_per_hour, sms_per_hour, inbound_answer, phone_name)
    exists = PolicyError("config_exists", "a config file is already there and was left alone; to change it, "
                                          "edit it, or move it away first")
    if os.path.lexists(path):
        raise exists
    tmp = _stage(path, body)
    try:
        try:
            os.link(tmp, path)             # atomic, and fails when the name is taken
        except FileExistsError:
            raise exists from None
        except OSError:                    # a file system without hard links: create-only, not atomic
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                raise exists from None
            with os.fdopen(fd, "w") as f:
                f.write(body)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
