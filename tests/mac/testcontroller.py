"""A virtual controller that can reject a synchronous connection request, and records what it is sent.

Bumble's stock `Controller` handles only the enhanced accept command (and has no reject handler), so the real
audio decisions could not be exercised. `TestController` adds:

* `on_hci_reject_synchronous_connection_request_command`: Command Status SUCCESS, then a
  Synchronous Connection Complete event whose status is the reject reason and whose handle is 0. The peer's
  request is left unanswered (the stock controller never tells it either);
* a record of every synchronous data packet the host sends (`sco_sdus`, bounded) and a count of all of them;
* `reject_log` and `accept_log`: the commands that reached the controller, in order;
* `sco_log`: every synchronous data packet the host sent, unbounded, with a monotonic time (live audio tests read it);
* `inject_sco(handle, data, status)`: the controller delivers a synchronous data packet to its host, as the USB
  transport does for audio that arrived over the air.

`make_rig()` builds fakephone's PhoneRig with TestController on both sides. Every SCO test also patches
`Host.supports_command` the way mac/bumble-probe/tests/test_virtual_stages.py does (`patch_supports`): the
enhanced accept is "supported", the legacy one is not.
"""
import collections
import contextlib
import time
from unittest import mock

import fakephone as F

from bumble import hci
from bumble.controller import Controller
from bumble.host import Host


class TestController(Controller):
    __test__ = False          # not a unittest case, despite the name

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reject_log = []
        self.accept_log = []
        self.disconnect_log = []
        self.sco_sdus = collections.deque(maxlen=64)
        self.sco_sdu_count = 0
        self.sco_log = []                # (time.monotonic(), bytes) of every synchronous data packet from the host
        self.refuse_accept = False       # answer the enhanced accept with a failure status (retry tests)
        self.fail_setup_status = None    # accept the command, then complete the link with this failure status

    def on_hci_reject_synchronous_connection_request_command(self, command):
        self.reject_log.append((command.bd_addr, command.reason))
        self._send_hci_command_status(hci.HCI_ErrorCode.SUCCESS, command.op_code)
        self.send_hci_packet(hci.HCI_Synchronous_Connection_Complete_Event(
            status=command.reason, connection_handle=0, bd_addr=command.bd_addr,
            link_type=hci.HCI_Connection_Complete_Event.LinkType.ESCO, transmission_interval=0,
            retransmission_window=0, rx_packet_length=0, tx_packet_length=0, air_mode=0))
        return None

    def on_hci_enhanced_accept_synchronous_connection_request_command(self, command):
        self.accept_log.append(("enhanced", command.bd_addr))
        if self.refuse_accept:
            self._send_hci_command_status(hci.HCI_ErrorCode.UNKNOWN_HCI_COMMAND_ERROR, command.op_code)
            return None
        if self.fail_setup_status is not None:
            status, self.fail_setup_status = self.fail_setup_status, None      # once
            self._send_hci_command_status(hci.HCI_ErrorCode.SUCCESS, command.op_code)
            self.send_hci_packet(hci.HCI_Synchronous_Connection_Complete_Event(
                status=status, connection_handle=0, bd_addr=command.bd_addr,
                link_type=hci.HCI_Connection_Complete_Event.LinkType.ESCO, transmission_interval=0,
                retransmission_window=0, rx_packet_length=0, tx_packet_length=0, air_mode=0))
            return None
        return super().on_hci_enhanced_accept_synchronous_connection_request_command(command)

    def on_hci_disconnect_command(self, command):
        self.disconnect_log.append(command.connection_handle)
        return super().on_hci_disconnect_command(command)

    def inject_sco(self, handle, data, status=0):
        self.send_hci_packet(hci.HCI_SynchronousDataPacket(
            connection_handle=handle, packet_status=hci.HCI_SynchronousDataPacket.Status(status),
            data_total_length=len(data), data=data))

    def on_hci_packet(self, packet):
        if isinstance(packet, hci.HCI_SynchronousDataPacket):
            self.sco_sdu_count += 1
            self.sco_sdus.append(bytes(packet.data))
            self.sco_log.append((time.monotonic(), bytes(packet.data)))
            return
        super().on_hci_packet(packet)


_REAL_RIG = F.PhoneRig      # captured now: a test may patch F.PhoneRig to make_rig


def make_rig():
    """fakephone.PhoneRig with TestController as both controllers."""
    with mock.patch.object(F, "Controller", TestController):
        return _REAL_RIG()


@contextlib.contextmanager
def patch_supports():
    """Enhanced accept supported, legacy not (the stock virtual controller answers only the enhanced one)."""
    real = Host.supports_command
    accept_ops = (hci.HCI_ENHANCED_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND,)
    with mock.patch.object(Host, "supports_command", lambda host, op: op in accept_ops or real(host, op)):
        yield
