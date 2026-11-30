"""Pairing policy: numeric comparison with a typed "yes", one device, nothing else.

Bumble's Classic path never calls delegate.accept(), so "one device" is enforced in the
pairing_config_factory by peer address, and every method other than numeric comparison is refused.
No auto-accept pairing.
"""
import logging

from probe import boot
from probe.util import ask_blocking, mask

boot.ensure_vendor()

from bumble.pairing import PairingConfig, PairingDelegate  # noqa: E402

log = logging.getLogger("probe.pairing")


class StrictDelegate(PairingDelegate):
    """Accepts only numeric comparison, and only after the operator types the word yes."""

    def __init__(self, prompt, say, allowed=True):
        super().__init__(io_capability=PairingDelegate.DISPLAY_OUTPUT_AND_YES_NO_INPUT)
        self.prompt = prompt  # blocking callable: text -> reply string
        self.say = say
        self.allowed = allowed
        self.asked = False
        self.refusals = []

    def _refuse(self, why):
        self.refusals.append(why)
        log.warning("pairing refused: %s", why)
        return False

    async def accept(self):
        return self.allowed

    async def confirm(self, auto=False):
        # Reached for Just Works and for any non-comparison confirmation: never automatic.
        return self._refuse("auto-confirm" if auto else "confirmation without comparison")

    async def compare_numbers(self, number, digits):
        if not self.allowed:
            return self._refuse("second device")
        if self.asked:
            return self._refuse("repeated comparison")
        self.asked = True
        self.say(f"Pairing request. Code shown by this Mac: {number:0{digits}d}")
        self.say("Compare it with the code on the phone. Type the word yes to accept; anything else refuses.")
        reply = await ask_blocking(self.prompt, "yes/no> ")
        if reply.strip().lower() != "yes":
            return self._refuse("operator did not type yes")
        return True

    async def get_number(self):
        self._refuse("passkey entry")
        return None

    async def get_string(self, max_length):
        self._refuse("pin entry")
        return None

    async def display_number(self, number, digits):
        # Passkey notification or Just Works display step: nothing is accepted from here.
        log.warning("pairing: display-only step ignored")


class PairingPolicy:
    """Installed as device.pairing_config_factory. The first peer to start pairing is the only one served."""

    def __init__(self, prompt, say):
        self.prompt = prompt
        self.say = say
        self.peer = None
        self.delegates = {}

    def factory(self, connection):
        peer = str(connection.peer_address)
        if self.peer is None:
            self.peer = peer
        if peer not in self.delegates:
            self.delegates[peer] = StrictDelegate(self.prompt, self.say, allowed=(peer == self.peer))
            if peer != self.peer:
                log.warning("pairing attempt from a second device refused (%s)", mask(peer))
        return PairingConfig(sc=True, mitm=True, bonding=True, delegate=self.delegates[peer])


def refuse_everything():
    """Policy for stages after pairing: a bonded phone that asks to pair again is refused, never auto-confirmed."""
    policy = PairingPolicy(prompt=lambda _t: "no", say=lambda _t: None)
    policy.peer = "nobody"  # no peer address can ever match
    return policy
