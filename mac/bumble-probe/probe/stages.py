"""USB stages: stage-a, stage-b, pair, call. Each is a separate process run with a hard watchdog."""
import asyncio
import logging
import os
import re
import sys
import time

from probe import boot, preflight, usbguard
from probe.preflight import check_firmware
from probe.util import (_legacy, Checkpoint, LogCapture, ProbeError, ask_blocking, clear_from, ensure_state_dir, file_mode,
                        load_config, read_marker, require_danger_flag, require_previous, say, setup_logging,
                        write_json_private, write_marker)

VERSION = "bumble-probe 1"
WATCHDOG_SECONDS = {"stage-a": 90, "stage-b": 90, "pair": 300, "call": 720}
CLOSE_TIMEOUT = 8.0
SIGINT_HARD_EXIT = 20.0  # after the first Ctrl-C: grace for the stage, then one close, then exit
STOP_GRACE = {"stage-a": 2.0, "stage-b": 2.0, "pair": 2.0, "call": 8.0}  # call needs time to send AT+CHUP
PAIR_WINDOW_SECONDS = 120.0
DLC_WAIT_SECONDS = 8.0  # how long to wait for the phone to open the hands-free channel before opening it ourselves
LEGACY_DEVICE_NAME = _legacy.LEGACY_DEVICE_NAME if _legacy else "sparephone Mac"   # an existing setup keeps what its iPhone knows


def device_name(state):
    """The adapter's pairing name: `device_name` in the state folder's config.json; absent means the legacy name (the
    new default where there is no legacy file), so a setup made under the earlier name keeps showing what its iPhone
    already knows. New setups get "sparephone Mac" written
    by the wizard's firmware step. Never changed for an existing state."""
    try:
        value = load_config(state).get("device_name")
    except ProbeError:
        return LEGACY_DEVICE_NAME
    ok = isinstance(value, str) and 1 <= len(value) <= 64 and value.isprintable() and value == value.strip()
    return value if ok else LEGACY_DEVICE_NAME
CLASS_OF_DEVICE = 0x240404  # audio/video, hands-free; same as Bumble's hands-free example
SCO_SPEC = {"stage-a": "", "stage-b": "+sco=0", "pair": "", "call": "+sco=0"}


class Recorder:
    """What the usb1 wrappers saw (claims, alt settings) and what the SCO sink completed."""

    def __init__(self):
        self.events = []
        self.alt_settings = []
        self.out_completed = 0
        self.out_queue_max = 0


class Ctx:
    pass


def refuse_root():
    if os.geteuid() == 0:
        raise ProbeError("refusing to run as root")


def apply_sco_alt_override(usb_mod, alt):
    """Opt-in (--sco-alt N): choose that USB alternate setting for SCO links when the adapter offers it.

    Bumble picks alt 6, else alt 1, for transparent links. Some Realtek parts are reported to behave
    better on another setting (alt 3 is the candidate); that is unverified here, hence opt-in and
    applied from this program, never in the vendored tree. Falls back to Bumble's choice otherwise.
    """
    cls = usb_mod.UsbTransport
    original = cls.select_sco_alternate_setting

    def select(self):
        if self.sco_links and alt in self.sco_settings:
            return alt
        return original(self)

    cls.select_sco_alternate_setting = select
    return original


def prepare_environment(state, cfg, cp, sco_alt=None):
    """Everything that must be true before bumble.transport.usb is imported and used."""
    refuse_root()
    if os.environ.get("BUMBLE_SNOOPER"):
        # A snoop file would hold every HCI packet: SCO audio and the link key reply included.
        raise ProbeError("BUMBLE_SNOOPER is set; refusing (it would write call audio and keys to disk)")
    ok, lines = check_firmware(cfg)
    for line in lines:
        say(f"firmware: {line}")
    if not ok:
        raise ProbeError("firmware files or expected hashes are not in order; run preflight")
    os.environ["BUMBLE_RTK_FIRMWARE_DIR"] = cfg["firmware_dir"]
    cp("libusb: forcing bundled dylib")
    found = usbguard.force_libusb()
    usbguard.check_libusb_images(usbguard.mapped_images(), found["path"])
    usbguard.install_usb_guards()
    import bumble.transport.usb as usb_mod  # noqa: E402  (vendored, verified)

    usb_mod.MAX_SCO_IN_PACKETS = 16
    usb_mod.NUMBER_OF_SCO_IN_TRANSFERS = 8
    usb_mod.load_libusb = lambda: None  # already forced; Bumble ignores loadLibrary's return value
    if sco_alt:
        apply_sco_alt_override(usb_mod, sco_alt)
        say(f"SCO alternate setting override: {sco_alt} (opt-in, unverified)")
    return found


def moniker_for(state, stage, override):
    marker = read_marker(state, "preflight") or {}
    base = override or marker.get("moniker")
    if not base:
        raise ProbeError("no USB moniker: run preflight, or pass --usb-moniker")
    core = base
    # Allowlist, not a denylist: Bumble treats any spec containing ':' (usb:2357:604, usb:0x2357:0x0604) as
    # VID:PID and opens EVERY device on the bus to read serial numbers; a trailing '!' also changes the mode.
    if not re.fullmatch(r"usb:(\d+|\d+-\d+(\.\d+)*)", core):
        raise ProbeError("use the index or bus-port moniker form (usb:0 or usb:<bus>-<port>), not the VID:PID form")
    return core + SCO_SPEC[stage]


def check_controller(ctx, host):
    """Firmware must not be missing; later stages must see the same controller version stage-a recorded."""
    if ctx.fw_log.count("not found"):
        raise ProbeError("Realtek firmware file not found by the Bumble driver")
    lv = host.local_version
    version = {k: int(getattr(lv, k)) for k in ("hci_version", "hci_subversion", "lmp_version", "lmp_subversion")}
    say(f"controller version: {version}")
    ctx.version = version
    if ctx.stage != "stage-a":
        recorded = (read_marker(ctx.state, "stage-a") or {}).get("local_version")
        if recorded != version:
            raise ProbeError("controller version differs from stage-a (firmware not loaded?); rerun stage-a after replugging")
    return version


async def close_transport(ctx):
    ctx.cp("closing transport (once)")
    try:
        await asyncio.wait_for(ctx.transport.close(), CLOSE_TIMEOUT)
        ctx.cp("transport closed")
    except Exception as error:
        ctx.cp(f"close failed: {type(error).__name__}")
        raise


async def hold(ctx, seconds):
    try:
        await asyncio.wait_for(ctx.stop.wait(), seconds)
    except asyncio.TimeoutError:
        pass


class LinkSnapshot:
    """Bumble puts the SCO interface back to alt 0 and zeroes the packet size when the link goes down,
    so what the call used must be captured while the link is up."""

    def __init__(self, rec, sink):
        self.rec, self.sink = rec, sink
        self.alt = None
        self.packet_size = 0

    def take(self):
        if self.rec.alt_settings and self.rec.alt_settings[-1][1] != 0:
            self.alt = self.rec.alt_settings[-1]
        self.packet_size = max(self.packet_size, self.sink.sco_packet_data_size)

    async def poll(self):
        while True:
            self.take()
            await asyncio.sleep(0.25)


# --- stage-a -------------------------------------------------------------------


async def body_stage_a(ctx):
    from bumble.host import Host
    from bumble import hci

    host = Host(ctx.transport.source, ctx.transport.sink)
    await asyncio.wait_for(host.reset(), 60)
    if not ctx.fw_log.count("loaded FW image"):
        raise ProbeError('the firmware-loaded log line is absent. If the adapter already holds firmware, unplug and replug it, then rerun stage-a.')
    version = check_controller(ctx, host)
    codecs = "unavailable"
    try:
        if host.supports_command(hci.HCI_Read_Local_Supported_Codecs_V2_Command.op_code):
            r = await asyncio.wait_for(host.send_sync_command(hci.HCI_Read_Local_Supported_Codecs_V2_Command()), 10)
            codecs = ", ".join(c.name for c in r.standard_codec_ids) or "none"
        elif host.supports_command(hci.HCI_Read_Local_Supported_Codecs_Command.op_code):
            r = await asyncio.wait_for(host.send_sync_command(hci.HCI_Read_Local_Supported_Codecs_Command()), 10)
            codecs = ", ".join(c.name for c in r.standard_codec_ids) or "none"
    except Exception as error:
        codecs = f"query failed ({type(error).__name__})"
    say(f"supported codecs: {codecs}")
    return {"local_version": version, "codecs": codecs}


# --- stage-b -------------------------------------------------------------------


async def body_stage_b(ctx):
    say("SCO interface claimed and alternate setting switched at open; holding 5 seconds, no phone involved")
    events = [e[0] for e in ctx.rec.events]
    say(f"usb calls seen so far: {events}")
    claims = events.count("claimInterface")
    nonzero = [a for a in ctx.rec.alt_settings if a[1] != 0]
    if claims < 2 or not nonzero:
        raise ProbeError(f"the audio interface step did not happen (claims={claims}, nonzero alt settings={len(nonzero)}); "
                         "stage-b proves nothing")
    await hold(ctx, 5.0)
    return {"usb_calls": events, "alt_settings": ctx.rec.alt_settings}


# --- shared Bumble device ---------------------------------------------------------


def make_device(ctx, connectable):
    from bumble.device import Device, DeviceConfiguration
    keys = ctx.state / "keys.json"
    config = DeviceConfiguration(
        name=device_name(ctx.state),
        class_of_device=CLASS_OF_DEVICE,
        classic_enabled=True,
        le_enabled=False,
        classic_smp_enabled=False,
        classic_accept_any=False,
        connectable=connectable,
        discoverable=False,
        keystore=f"JsonKeyStore:{keys}",
    )
    device = Device.from_config_with_hci(config, ctx.transport.source, ctx.transport.sink)
    ctx.device = device  # so the runner can switch scanning off before it closes the transport
    return device, keys


async def scan_off(ctx):
    """HCI_Write_Scan_Enable(0): inquiry scan and page scan both off. Best effort, under a timeout."""
    device = getattr(ctx, "device", None)
    if device is None:
        return
    from bumble import hci

    try:
        await asyncio.wait_for(device.host.send_sync_command(hci.HCI_Write_Scan_Enable_Command(scan_enable=0)), 3)
        ctx.cp("scan enable switched off")
    except Exception as error:
        ctx.cp(f"could not switch scan off: {type(error).__name__}")


async def secure_link(connection):
    """Authenticate with the stored link key and encrypt. Address alone is not a credential."""
    await asyncio.wait_for(connection.authenticate(), 20)
    if not connection.is_encrypted:
        await asyncio.wait_for(connection.encrypt(), 20)
    if not (connection.is_encrypted and connection.authenticated):
        raise ProbeError("the link is not authenticated and encrypted; refusing to use it")


def tail(name):
    """Last two characters of the address part of a key store name (which may end in /P)."""
    return name.split("/")[0][-2:]


def register_hf(device, hf_config, acceptor):
    from bumble import hfp, rfcomm

    server = rfcomm.Server(device)
    channel = server.listen(acceptor)
    device.sdp_service_records = {0x00010001: hfp.make_hf_sdp_records(0x00010001, channel, hf_config)}
    return channel


async def stored_bonds(device):
    return [(name, keys) for name, keys in await device.keystore.get_all() if keys.link_key is not None]


# --- pair ----------------------------------------------------------------------------


async def body_pair(ctx):
    from probe.hf import hf_configuration
    from probe.pairing import PairingPolicy

    device, keys_path = make_device(ctx, connectable=False)
    policy = PairingPolicy(prompt=input, say=say)
    device.pairing_config_factory = policy.factory
    # The phone may open the hands-free channel while pairing; this stage serves nothing, so drop it.
    register_hf(device, hf_configuration("msbc"), lambda dlc: asyncio.ensure_future(dlc.disconnect()))
    await asyncio.wait_for(device.power_on(), 60)
    check_controller(ctx, device.host)
    if await stored_bonds(device):
        raise ProbeError("a bond already exists in the key store; remove keys.json deliberately to pair again")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + PAIR_WINDOW_SECONDS
    await device.set_connectable(True)
    await device.set_discoverable(True)
    say(f'Discoverable as "{device_name(ctx.state)}" for up to {int(PAIR_WINDOW_SECONDS)} seconds. On the phone: Settings, Bluetooth.')
    connection = None
    switch_off_failed = False
    try:
        connection = await asyncio.wait_for(device.accept(timeout=PAIR_WINDOW_SECONDS), PAIR_WINDOW_SECONDS)
        say("A device connected. Waiting for pairing to finish.")
        done = loop.create_future()
        connection.on(connection.EVENT_LINK_KEY, lambda: done.done() or done.set_result("ok"))
        connection.on(connection.EVENT_CLASSIC_PAIRING_FAILURE, lambda status: done.done() or done.set_result(f"failure {status}"))
        connection.on(connection.EVENT_DISCONNECTION, lambda reason: done.done() or done.set_result("disconnected"))
        outcome = await asyncio.wait_for(done, max(deadline - loop.time(), 1))
        if outcome != "ok":
            raise ProbeError(f"pairing did not complete: {outcome}")
    finally:
        # Never discoverable again after this window, whatever happened.
        for step in (lambda: device.set_discoverable(False), lambda: device.set_connectable(False)):
            try:
                await asyncio.wait_for(step(), 10)
            except Exception:
                switch_off_failed = True
                ctx.cp("could not switch discoverable/connectable off")
        if switch_off_failed:
            await scan_off(ctx)
    if switch_off_failed:
        raise ProbeError("could not switch discoverable/connectable off; unplug the adapter before doing anything else")

    for _ in range(50):  # the key store is written asynchronously after the link key event
        bonds = await stored_bonds(device)
        if bonds:
            break
        await asyncio.sleep(0.1)
    if len(bonds) != 1:
        raise ProbeError(f"expected exactly one stored bond, found {len(bonds)}")
    name, keys = bonds[0]
    if not keys.link_key.authenticated:
        await device.keystore.delete_all()
        raise ProbeError("the stored link key is not authenticated (numeric comparison was not used); bond deleted")
    mode = file_mode(keys_path)
    if mode != 0o600:
        raise ProbeError(f"key store file mode is {oct(mode)}, expected 0o600")
    say(f"Paired with the device ending {tail(name)}. Key store mode {oct(mode)}.")
    try:
        await asyncio.wait_for(connection.disconnect(), 8)
    except Exception:
        ctx.cp("disconnect after pairing did not complete")
    return {"peer_tail": tail(name), "key_store_mode": oct(mode)}


# --- call ----------------------------------------------------------------------------


async def bonded_address(device):
    from bumble import hci

    bonds = await stored_bonds(device)
    if len(bonds) != 1:
        raise ProbeError(f"expected exactly one bonded device in the key store, found {len(bonds)}")
    name, keys = bonds[0]
    if not keys.link_key.authenticated:
        raise ProbeError("the bonded link key is not authenticated; pair again")
    return hci.Address(name), name


async def establish_connection(device, address, timeout):
    """Connect to the bonded phone, or accept its connection, whichever happens first."""
    from bumble.core import PhysicalTransport

    loop = asyncio.get_running_loop()
    tasks = {
        asyncio.ensure_future(device.connect(address, transport=PhysicalTransport.BR_EDR, timeout=20)): "outgoing",
        asyncio.ensure_future(device.accept(address, timeout=timeout)): "incoming",
    }
    deadline = loop.time() + timeout
    pending = set(tasks)
    winner = None
    while pending and winner is None and loop.time() < deadline:
        done, pending = await asyncio.wait(pending, timeout=deadline - loop.time(), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.exception() is None:
                winner = (task.result(), tasks[task])
                break
            logging.getLogger("probe").warning("%s connection attempt failed: %s", tasks[task], type(task.exception()).__name__)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    if winner is None:
        raise ProbeError("the bonded phone did not connect (Bluetooth on, in range, adapter selected as hands-free?)")
    return winner


def dlc_wait_seconds(direction):
    """Whoever opened the link opens the hands-free channel. Seen on the real iPhone (2026-11-27): after
    the Mac connected out and then sat idle waiting for the phone, the phone dropped the link."""
    return DLC_WAIT_SECONDS if direction == "incoming" else 0.0


async def body_call(ctx):
    from bumble import hci, hfp, rfcomm
    import usb1
    from probe import audio as audio_mod, hf as hf_mod, msbc, verdict as verdict_mod
    from probe.pairing import refuse_everything

    args = ctx.args
    loop = asyncio.get_running_loop()
    metrics = verdict_mod.CallMetrics(nominal_bytes_per_s=0)
    hf_cfg = hf_mod.hf_configuration(args.codec)
    dlc_future = loop.create_future()
    device, _keys = make_device(ctx, connectable=True)
    device.pairing_config_factory = refuse_everything().factory  # never re-pair; the default would auto-confirm
    register_hf(device, hf_cfg, lambda dlc: dlc_future.done() or dlc_future.set_result(dlc))
    await asyncio.wait_for(device.power_on(), 60)
    check_controller(ctx, device.host)
    address, bond_name = await bonded_address(device)
    say(f"Bonded phone found in the key store (device ending {tail(bond_name)}).")

    engines = {}
    for codec in ("msbc", "cvsd"):
        engine = audio_mod.AudioEngine(codec, send=lambda sdu: None, now=time.monotonic)
        engine.prepare()
        engines[codec] = engine

    sink = ctx.transport.sink
    original_cb = sink.sco_transfer_callback

    def counting_callback(transfer):
        if transfer.getStatus() == usb1.TRANSFER_COMPLETED:
            ctx.rec.out_completed += 1
        try:
            ctx.rec.out_queue_max = max(ctx.rec.out_queue_max, sink.sco_packets.qsize())
        except Exception:  # a sink without the queue (test doubles)
            pass
        return original_cb(transfer)

    sink.sco_transfer_callback = counting_callback
    ctx.rec.alt_settings.clear()  # only count alternate-setting changes made from here on
    snapshot = LinkSnapshot(ctx.rec, sink)

    connection, direction = await establish_connection(device, address, 90)
    say(f"Phone connected ({direction}).")
    # Whoever connected, the address alone proves nothing: authenticate with the stored key and encrypt.
    try:
        await secure_link(connection)
    except Exception as error:
        try:
            await asyncio.wait_for(connection.disconnect(), 8)
        except Exception:
            pass
        if isinstance(error, ProbeError):
            raise
        raise ProbeError(f"could not authenticate and encrypt the link ({type(error).__name__}); refusing") from error
    dlc = None
    try:
        dlc = await asyncio.wait_for(asyncio.shield(dlc_future), dlc_wait_seconds(direction))
    except asyncio.TimeoutError:
        pass
    if connection.handle not in device.host.connections:
        raise ProbeError("the phone dropped the link before the hands-free channel opened")
    if dlc is not None and dlc.multiplexer.l2cap_channel.connection is not connection:
        ctx.cp("a hands-free channel arrived on a different connection; dropped")
        asyncio.ensure_future(dlc.disconnect())
        dlc = None
    if dlc is None:
        found = await asyncio.wait_for(hfp.find_ag_sdp_record(connection), 20)
        if found is None:
            raise ProbeError("the phone offers no hands-free audio gateway record")
        mux = await asyncio.wait_for(rfcomm.Client(connection).start(), 20)
        dlc = await asyncio.wait_for(mux.open_dlc(found[0]), 20)

    hf = hf_mod.HardenedHf(dlc, hf_cfg)
    state = {"link": None, "engine": None, "out_task": None, "poll": None, "ups": 0, "active_t": None,
             "retried": False, "accepts": 0}

    def stop_link_tasks():
        for key in ("out_task", "poll"):
            if state[key] is not None:
                state[key].cancel()
                state[key] = None

    def on_sco_request(link_type):
        # Every accepted request drives a USB alternate-setting switch (the panic-class path), so the cap is
        # applied BEFORE the accept is sent, and nothing is accepted once the call is being wound down.
        if state["accepts"] >= verdict_mod.MAX_SCO_LINK_UPS or ctx.stop.is_set():
            metrics.link_problems.append("too many audio link requests; not accepting another")
            say("The phone keeps requesting audio links; refusing this one and ending the call.")
            ctx.stop.set()
            return
        state["accepts"] += 1
        codec = hf.negotiated_codec
        params, transparent = hf_mod.pick_esco(link_type, codec)

        def done(name, error):
            if error is None:
                return
            metrics.accept_error = f"{name}: {hf_mod.describe_error(error)}"
            say(f"Synchronous connection accept ({name}) was rejected: {hf_mod.describe_error(error)}")
            if not state["retried"]:
                # One retry with the other command, whichever was sent first.
                state["retried"] = True
                other = (hci.HCI_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND if name == "enhanced"
                         else hci.HCI_ENHANCED_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND)
                if not connection.device.host.supports_command(other):
                    say("The controller offers no other accept command; not retrying.")
                    return
                retry = hf_mod.accept_sco(connection, params, transparent, on_done=done, force_legacy=(name == "enhanced"))
                say(f"Retrying once with the {retry or 'NO'} accept command.")

        # Legacy command first: it is what the Linux kernel sends when it accepts an audio link
        # (sco_conn_defer_accept in net/bluetooth/sco.c), and Linux is the setup known to work with this
        # adapter and phone. The enhanced command is the fallback.
        name = hf_mod.accept_sco(connection, params, transparent, on_done=done, force_legacy=True)
        if name is None:
            name = hf_mod.accept_sco(connection, params, transparent, on_done=done)
        if name is None:
            metrics.accept_error = "the controller supports neither accept command"
            say("Synchronous connection request: the controller supports neither accept command; nothing was sent.")
            return
        say(f"Synchronous connection request: accept sent with the {name} command, codec {codec.name}.")

    def on_sco_failure(status):
        metrics.accept_error = f"link failed: status {status}"
        say(f"Synchronous connection failed: status {status}")

    def on_sco_down(link):
        metrics.sco_downs += 1
        if state["link"] is link:
            stop_link_tasks()
        say("eSCO link down.")

    def on_sco_connection(link):
        state["ups"] += 1
        metrics.sco_ups = state["ups"]
        stop_link_tasks()  # never two senders on one engine
        if state["ups"] > verdict_mod.MAX_SCO_LINK_UPS:
            metrics.link_problems.append("too many SCO link-ups; ending the call")
            say("The phone keeps cycling the audio link; ending the call.")
            ctx.stop.set()
            return
        metrics.sco_up = True
        metrics.link_type = hci.HCI_Connection_Complete_Event.LinkType(link.link_type).name
        metrics.air_mode = link.air_mode.name
        codec = "msbc" if hf.negotiated_codec == hfp.AudioCodec.MSBC else "cvsd"
        expected_air = hci.CodecID.TRANSPARENT if codec == "msbc" else hci.CodecID.CVSD
        if link.air_mode != expected_air:
            metrics.link_problems.append(f"air mode {link.air_mode.name} does not match codec {codec}")
        engine = engines[codec]
        engine.send = lambda sdu: device.host.send_sco_sdu(connection_handle=link.handle, sdu=sdu)
        link.sink = engine.on_sco_packet
        link.on(link.EVENT_DISCONNECTION, lambda *_: on_sco_down(link))
        state.update(link=link, engine=engine)
        if state["active_t"] is not None:
            engine.mark_active(state["active_t"])
        snapshot.take()
        state["poll"] = asyncio.ensure_future(snapshot.poll())
        state["out_task"] = asyncio.ensure_future(engine.run_output())
        say(f"eSCO link up: {metrics.link_type}, air mode {metrics.air_mode}, codec {codec}. Silence is sent until the call is active.")

    def on_active():
        state["active_t"] = time.monotonic()
        ctx.rec.out_completed = 0  # outbound is judged over the call window only
        ctx.rec.out_queue_max = 0
        if state["engine"] is not None:
            state["engine"].mark_active(state["active_t"])
        say("Call active. Beep, then speak: your voice returns after 2 seconds.")

    def on_end():
        for engine in engines.values():
            engine.mark_end()

    connection.on("sco_request", on_sco_request)
    connection.on("sco_connection", on_sco_connection)
    connection.on("sco_connection_failure", on_sco_failure)

    await asyncio.wait_for(hf.initiate_slc(), 30)  # errors propagate here, not into run()
    hf_task = asyncio.ensure_future(hf.run())
    say(f"Hands-free connection up. Waiting up to {int(args.wait)} seconds for ONE incoming call; it is answered after the second ring.")
    session = hf_mod.CallSession(hf, hf_task, wait_incoming=args.wait, max_call=args.max_call, stop_event=ctx.stop,
                                 on_active=on_active, on_end=on_end)
    outcome = await session.run()
    hf_alive = not hf_task.done()

    # Wind down: stop audio first, then the protocol loop and the link.
    on_end()
    snapshot.take()
    stop_link_tasks()
    for engine in engines.values():
        engine.stop = True
    hf_task.cancel()
    await asyncio.gather(hf_task, return_exceptions=True)
    try:
        await asyncio.wait_for(connection.disconnect(), 8)
    except Exception:
        ctx.cp("disconnect after call did not complete")

    engine = state["engine"]
    metrics.codec = engine.codec if engine else ""
    metrics.alt_settings_after_open = [snapshot.alt] if snapshot.alt else []
    metrics.out_completed = ctx.rec.out_completed
    metrics.out_queue_max = ctx.rec.out_queue_max
    metrics.out_packet_data_size = snapshot.packet_size
    metrics.hf_loop_alive = hf_alive
    metrics.hf_failures = ([hf.failure] if hf.failure else []) + (["protocol failed log line"] if ctx.hfp_log.count("HFP-HF protocol failed") else [])
    metrics.call_failure = outcome.failure
    metrics.in_iso_errors = ctx.usb_log.count("ISO packet status error")
    if engine:
        metrics.in_packets = engine.in_packets
        metrics.in_bytes = engine.in_bytes
        metrics.in_bad_status = engine.in_bad_status
        metrics.longest_gap_s = engine.longest_gap_total()
        metrics.audio_seconds = engine.audio_seconds()
        metrics.call_seconds = engine.call_seconds()
        metrics.nominal_bytes_per_s = engine.nominal_bytes_per_second()
        (metrics.in_units, metrics.in_resyncs, metrics.in_seq_gaps, metrics.in_dropped_bytes) = engine.framing_stats()
        try:
            pcm, rate = await loop.run_in_executor(None, engine.inbound_pcm)
        except Exception as error:  # lossy mSBC can make the decoder exit nonzero; still evaluate and report
            say(f"Decoding the inbound audio failed ({type(error).__name__}).")
            metrics.decode_failed = True
        else:
            total, above, peak = msbc.signal_windows(
                pcm, rate, skip_seconds=verdict_mod.BEEP_SECONDS + audio_mod.BEEP_DELAY, floor=verdict_mod.SILENCE_FLOOR_RMS)
            metrics.signal_windows_total, metrics.signal_windows_above, metrics.signal_max_rms = total, above, peak
            del pcm  # audio is never kept after analysis
    verdict = verdict_mod.evaluate(metrics)
    for name, ok, detail in verdict.checks:
        say(f"  {'PASS' if ok else 'FAIL'}  {name}: {detail}")
    say("CALL VERDICT: PASS" if verdict.passed else f"CALL VERDICT: FAIL ({verdict.first_failure})")

    result_path = ctx.state / "call-result.json"
    write_json_private(result_path, verdict_mod.result_record(verdict, metrics, None, None, VERSION))

    async def ask_operator():
        """Run by the stage runner AFTER the transport is closed, so the adapter is never held while a person types."""
        beep = echo = None
        if state["engine"] is None:
            return
        if not sys.stdin.isatty():
            say("stdin is not a terminal; the two questions were skipped.")
        else:
            try:
                beep = (await asyncio.wait_for(ask_blocking(input, "Did you hear the beep on the call? (yes/no) "), 300)).strip().lower() == "yes"
                echo = (await asyncio.wait_for(ask_blocking(input, "Did you hear your own voice come back? (yes/no) "), 300)).strip().lower() == "yes"
            except (asyncio.TimeoutError, EOFError):
                say("No answer to the questions; recorded as unanswered.")
        if beep is False or echo is False:
            say("NOTE: you answered no, so this call is NOT confirmed by ear, whatever the automatic verdict says.")
        write_json_private(result_path, verdict_mod.result_record(verdict, metrics, beep, echo, VERSION))

    ctx.after_close = ask_operator
    say(f"Result written to {result_path} (no audio, no phone numbers).")
    if not verdict.passed:
        raise ProbeError(f"call verdict FAIL: {verdict.first_failure}")
    return {"verdict": "PASS", "codec": metrics.codec}


BODIES = {"stage-a": body_stage_a, "stage-b": body_stage_b, "pair": body_pair, "call": body_call}


# --- runner ----------------------------------------------------------------------------


def require_tty(stage, stdin=None):
    """Pairing needs a person: a typed yes from a pipe (yes | ...) is not a human comparing six digits."""
    stdin = stdin if stdin is not None else sys.stdin
    if stage == "pair" and not stdin.isatty():
        raise ProbeError("pair must be run from an interactive terminal (stdin is not a terminal)")


def run_usb_stage(stage, args):
    """Gate checks, guards, then open the transport and run the stage body. Always exits the process."""
    code = 1
    try:
        require_danger_flag(stage, args.danger)
        require_tty(stage)
        state = ensure_state_dir(args.state_dir)
        require_previous(state, stage)
        clear_from(state, stage)  # a rerun invalidates this stage's marker and every later one
        setup_logging(state / f"{stage}.log")
        cp = Checkpoint(state / "checkpoints.log")
        cp(f"stage {stage} starting")
        cfg = load_config(state)
        say(f"vendored Bumble verified: {boot.ensure_vendor()} files match the manifest")
        prepare_environment(state, cfg, cp, getattr(args, "sco_alt", None))
        spec = moniker_for(state, stage, args.usb_moniker)
        dog = usbguard.Watchdog(WATCHDOG_SECONDS[stage], cp)
        dog.start()
        # Not asyncio.run: it waits for the default executor (up to 300 s) before returning, and Bumble's
        # close path can leave a thread there. The process exits with os._exit below either way.
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            code = loop.run_until_complete(_stage_main(stage, args, state, cp, spec, dog,
                                                       cfg.get("allow_interface_children", False)))
        finally:
            dog.cancel()
    except ProbeError as error:
        say(f"REFUSED/FAILED: {error}")
    except usbguard.ForbiddenUsbCall as error:
        say(f"FAILED: {error}")
    except Exception as error:  # USBError, TransportInitError, TimeoutError ...: print it masked, never a traceback
        say(f"FAILED: {type(error).__name__}: {error}")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)  # a pending input() thread must not keep the process alive


async def run_body(ctx, body_coro, grace):
    """Run the stage body; on the first Ctrl-C give it `grace` seconds to wind down, then cancel it.

    The caller then runs the one transport close either way.
    """
    body = asyncio.ensure_future(body_coro)
    stopper = asyncio.ensure_future(ctx.stop.wait())
    done, _ = await asyncio.wait({body, stopper}, return_when=asyncio.FIRST_COMPLETED)
    stopper.cancel()
    if body not in done:
        ctx.cp("stop requested; giving the stage a moment to wind down")
        done, _ = await asyncio.wait({body}, timeout=grace)
        if body not in done:
            body.cancel()
            await asyncio.gather(body, return_exceptions=True)
            raise ProbeError("stopped by operator")
    return body.result()


def claimed_interfaces(spec):
    """The interfaces Bumble claims for this moniker: ACL (0), plus SCO (1) only with a +sco suffix."""
    return (0, 1) if "+sco=" in spec else (0,)


async def _stage_main(stage, args, state, cp, spec, dog=None, allow_children=False):
    from bumble.transport import open_transport

    ctx = Ctx()
    ctx.stage, ctx.args, ctx.state, ctx.cp = stage, args, state, cp
    ctx.rec = Recorder()
    ctx.stop = asyncio.Event()
    ctx.fw_log = LogCapture("bumble.drivers.rtk")
    ctx.hfp_log = LogCapture("bumble.hfp")
    ctx.usb_log = LogCapture("bumble.transport.usb")
    usbguard.install_sigint(asyncio.get_running_loop(), ctx.stop, cp, SIGINT_HARD_EXIT)
    # The preflight PASS may be old: look again, immediately before USB is enabled. A failure opens nothing.
    cp("ownership check (ioreg) before enabling USB")
    preflight.require_adapter_free(allow_children)
    cp(f"usb registry before the open: {preflight.snapshot_now()}")
    usbguard.enable_usb(cp, ctx.rec, expected_id=usbguard.ADAPTER_ID)
    say(f"Opening {spec}")
    cp(f"open_transport {spec}")
    ctx.transport = await asyncio.wait_for(open_transport(spec), 60)
    cp("transport open")
    failure = None
    result = None
    try:
        # Before the body (and so before any firmware download): this process must own what it claimed.
        preflight.require_owned_after_open(os.getpid(), claimed_interfaces(spec), note=cp)
        cp("ownership after open: this process holds the adapter exclusively")
        result = await run_body(ctx, BODIES[stage](ctx), STOP_GRACE[stage])
    except Exception as error:
        failure = error
        say(f"STAGE FAILED: {type(error).__name__}: {error}")
    if stage in ("pair", "call"):
        await scan_off(ctx)  # nothing may stay discoverable or connectable once the stage is over
    closed = True
    try:
        await close_transport(ctx)
    except Exception as error:
        closed = False
        failure = failure or error
        say(f"close problem: {type(error).__name__}: {error}")
    if closed and dog is not None:
        dog.cancel()  # the adapter is released; what follows waits for a person and must not be killed
    after_close = getattr(ctx, "after_close", None)
    if after_close is not None and closed:
        await after_close()
    if ctx.fw_log.count("not found") and failure is None:
        failure = ProbeError("firmware 'not found' warning was logged")
        say(f"STAGE FAILED: {failure}")
    if failure is not None:
        if not closed:
            say("The transport did not close cleanly. Unplug the adapter before running anything else.")
        return 1
    write_marker(state, stage, result or {})
    say(f"{stage.upper()} PASS (marker written)")
    return 0
