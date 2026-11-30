import types
import unittest

from probe import boot

boot.ensure_vendor()

from bumble import hci  # noqa: E402

from probe.pairing import PairingPolicy, StrictDelegate  # noqa: E402


def peer(tag):
    # Build address-shaped values from bytes, so no address literal sits in the source.
    return types.SimpleNamespace(peer_address=":".join(f"{b:02x}" for b in bytes([tag] * 6)))


class Prompt:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, text):
        self.calls.append(text)
        return self.reply


class DelegateTests(unittest.IsolatedAsyncioTestCase):
    def delegate(self, reply="yes", allowed=True):
        prompt, said = Prompt(reply), []
        return StrictDelegate(prompt, said.append, allowed), prompt, said

    async def test_typed_yes_is_required(self):
        d, prompt, said = self.delegate("yes")
        self.assertTrue(await d.compare_numbers(123456, 6))
        self.assertTrue(any("123456" in line for line in said))  # the six digits are shown
        self.assertEqual(len(prompt.calls), 1)

    async def test_anything_but_yes_is_refused(self):
        for reply in ("", "y", "no", "yes please", "ok", "1", "true"):
            d, _, _ = self.delegate(reply)
            self.assertFalse(await d.compare_numbers(1, 6), msg=reply)
            self.assertTrue(d.refusals)

    async def test_yes_is_trimmed_and_case_insensitive(self):
        d, _, _ = self.delegate("  YES \n")
        self.assertTrue(await d.compare_numbers(1, 6))

    async def test_auto_confirm_is_refused(self):
        d, prompt, _ = self.delegate("yes")
        self.assertFalse(await d.confirm(auto=True))
        self.assertFalse(await d.confirm())
        self.assertEqual(prompt.calls, [])  # never even asks

    async def test_wrong_methods_are_refused(self):
        d, _, _ = self.delegate("yes")
        self.assertIsNone(await d.get_number())
        self.assertIsNone(await d.get_string(6))
        self.assertEqual(len(d.refusals), 2)

    async def test_only_one_comparison_per_pairing(self):
        d, _, _ = self.delegate("yes")
        self.assertTrue(await d.compare_numbers(1, 6))
        self.assertFalse(await d.compare_numbers(1, 6))

    async def test_io_capability_is_display_yes_no(self):
        d, _, _ = self.delegate()
        self.assertEqual(d.classic_io_capability, hci.IoCapability.DISPLAY_YES_NO)


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_device_is_refused_without_prompting(self):
        prompt = Prompt("yes")
        policy = PairingPolicy(prompt, lambda _t: None)
        first = policy.factory(peer(0x11)).delegate
        again = policy.factory(peer(0x11)).delegate
        second = policy.factory(peer(0x22)).delegate
        self.assertIs(first, again)
        self.assertTrue(await first.accept())
        self.assertFalse(await second.accept())
        self.assertFalse(await second.compare_numbers(1, 6))
        self.assertEqual(prompt.calls, [])

    async def test_config_demands_mitm_and_bonding(self):
        cfg = PairingPolicy(Prompt("yes"), lambda _t: None).factory(peer(0x11))
        self.assertTrue(cfg.mitm and cfg.bonding and cfg.sc)


if __name__ == "__main__":
    unittest.main()
