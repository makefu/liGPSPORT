"""Per-channel reassembly: frames on one channel must not corrupt another.

Regression for a corrupted activity download. While a FIT file
streams on the third channel, the BSC200 keeps sending its 20-byte
AGPS ephemeris request on the control channel. With one shared
buffer, that request was spliced into the FIT data at a notification
boundary. The file kept its expected length but failed its CRC, and
Strava rejected it as corrupt.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
from collections.abc import Callable

import pytest
from conftest import split_frames

from ligpsport import file_transfer, framing
from ligpsport.ble import BleakTransport
from ligpsport.bluez import BluezTransport
from ligpsport.client import IgpsportClient
from ligpsport.reassembly import TX_UUIDS, FrameReassembler
from ligpsport.simulator import (
    SimulatedActivityFile,
    Simulator,
    SimulatorState,
    build_activity_stream,
)
from ligpsport.transport import (
    Channel,
    LoopbackTransport,
    Transport,
    TransportClosed,
    make_loopback_pair,
)

# Verbatim AGPS ephemeris request captured from a BSC200 (PROTOCOL.md
# §2.4). These exact 20 bytes were found in the middle of a corrupted
# FIT download.
_AGPS_REQUEST = bytes.fromhex("030305ff01ffff00ffffffffffffffffffffffb3")

# Notification payload size at the MTU of 247 the BSC200 negotiates.
_NOTIFY_SIZE = 244

# The chunk after which the AGPS request is injected.
_INJECT_AFTER_CHUNK = 20

_FIT_BYTES = (pathlib.Path(__file__).parent / "fixtures" / "activity_bsc200.fit").read_bytes()
_FIT_TIMESTAMP = 1147795610


def _frame(payload: bytes) -> bytes:
    return framing.build_frame(framing.Frame(service=10, operation=2, payload=payload))


def _drain(transport: BleakTransport | BluezTransport) -> list[bytes]:
    """Pop every frame the transport has already reassembled."""
    out: list[bytes] = []
    while True:
        try:
            out.append(transport._inbox.get_nowait())
        except asyncio.QueueEmpty:
            return out


def test_agps_capture_and_download_stream_parse_as_frames() -> None:
    """The vectors below are real wire data, so the framing layer accepts them."""
    assert framing.parse_frame(_AGPS_REQUEST).type == framing.TYPE_REQUEST
    stream = build_activity_stream(_FIT_BYTES)
    frame = framing.parse_frame(stream)
    assert frame.file_tag == framing.FILE_TAG_TRANSMIT_COMPLETE
    assert _FIT_BYTES in frame.payload


def test_interleaved_frame_on_other_channel_stays_out_of_download() -> None:
    stream = build_activity_stream(_FIT_BYTES)
    chunks = split_frames(stream, _NOTIFY_SIZE)
    assert len(chunks) > _INJECT_AFTER_CHUNK, "injection must land mid-stream"
    reassembler = FrameReassembler()
    out: list[bytes] = []
    for i, chunk in enumerate(chunks):
        out += reassembler.feed("third", chunk)
        if i == _INJECT_AFTER_CHUNK:
            out += reassembler.feed("control", _AGPS_REQUEST)
    assert out == [_AGPS_REQUEST, stream]


def test_channels_reassemble_independently() -> None:
    a = _frame(b"a" * 300)
    b = _frame(b"b" * 300)
    reassembler = FrameReassembler()
    out: list[bytes] = []
    for chunk_a, chunk_b in zip(split_frames(a, 100), split_frames(b, 100), strict=True):
        out += reassembler.feed("data", chunk_a)
        out += reassembler.feed("fourth", chunk_b)
    assert sorted(out) == sorted([a, b])


def test_malformed_header_only_drops_its_own_channel() -> None:
    stream = build_activity_stream(b"\x01" * 1000)
    good = _frame(b"recovered")
    reassembler = FrameReassembler()
    chunks = split_frames(stream, _NOTIFY_SIZE)
    assert reassembler.feed("third", chunks[0]) == []
    # Unknown type byte at offset 0 → the control buffer must be dropped,
    # not merged into the in-flight third-channel download.
    assert reassembler.feed("control", b"\x7f" * framing.HEADER_SIZE) == []
    out: list[bytes] = []
    for chunk in chunks[1:]:
        out += reassembler.feed("third", chunk)
    assert out == [stream]
    # The dropped channel is usable again: the junk is gone, not queued
    # in front of the next frame.
    assert reassembler.feed("control", good) == [good]


def test_reset_clears_stranded_bytes() -> None:
    """Reconnecting must not carry a half-frame into the next session."""
    reassembler = FrameReassembler()
    good = _frame(b"after reconnect")
    assert reassembler.feed("third", good[: len(good) // 2]) == []
    reassembler.reset()
    assert reassembler.feed("third", good) == [good]


def test_bleak_binds_each_notify_callback_to_its_channel() -> None:
    """Guards the closure in ``_notify_callback``.

    Every channel is handed exactly half of its own frame, then the
    matching halves arrive. With per-channel buffers only the complete
    frames are emitted; if the callback fed a fixed channel, the heads
    would concatenate and the first emitted frame would be garbage.
    """
    transport = BleakTransport(address="00:11:22:33:44:55")
    channels = list(TX_UUIDS)
    frames = [_frame(bytes([i]) * 200) for i in range(len(channels))]
    callbacks = [transport._notify_callback(channel) for channel in channels]
    halves = [split_frames(wire, len(wire) // 2) for wire in frames]
    assert all(len(parts) == 2 for parts in halves)
    for i, callback in enumerate(callbacks):
        callback(None, bytearray(halves[i][0]))
    for i, callback in enumerate(callbacks):
        callback(None, bytearray(halves[i][1]))
    assert _drain(transport) == frames


async def test_bluez_readers_keep_channels_apart() -> None:
    """Guards the ``channel`` binding in ``_register_reader``.

    Real FDs on the event loop, so a late-bound or hard-coded channel
    would land the halves in the wrong buffer.
    """
    transport = BluezTransport(address="00:11:22:33:44:55")
    channels = list(TX_UUIDS)
    frames = [_frame(bytes([i]) * 200) for i in range(len(channels))]
    loop = asyncio.get_running_loop()
    pipes = [os.pipe() for _ in channels]
    for (read_fd, _write_fd), channel in zip(pipes, channels, strict=True):
        transport._register_reader(read_fd, channel)
    try:
        halves = [split_frames(wire, len(wire) // 2) for wire in frames]

        async def _await_frames(count: int) -> None:
            for _ in range(400):
                if transport._inbox.qsize() >= count:
                    return
                await asyncio.sleep(0.005)
            pytest.fail(f"only {transport._inbox.qsize()} of {count} frames reassembled")

        for (_, write_fd), parts in zip(pipes, halves, strict=True):
            os.write(write_fd, parts[0])
        for (_, write_fd), parts in zip(pipes, halves, strict=True):
            os.write(write_fd, parts[1])
        await _await_frames(len(frames))
        assert sorted(_drain(transport)) == sorted(frames)
    finally:
        for read_fd, write_fd in pipes:
            loop.remove_reader(read_fd)
            with contextlib.suppress(OSError):
                os.close(read_fd)
            with contextlib.suppress(OSError):
                os.close(write_fd)


Feed = Callable[[Channel, bytes], None]


def _bleak() -> tuple[Transport, Feed]:
    transport = BleakTransport(address="00:11:22:33:44:55")
    return transport, transport._on_notify


def _bluez() -> tuple[Transport, Feed]:
    transport = BluezTransport(address="00:11:22:33:44:55")
    return transport, transport._on_chunk


class _NotifyBridge(Transport):
    """Run simulator replies through a real BLE transport's notify path.

    Writes go to the simulator over loopback. Each frame the simulator
    sends back is split into notification-sized chunks and fed into
    *ble*'s notification handler on the channel it was sent on, the
    way bleak / BlueZ would deliver it. Partway through every
    third-channel stream, the AGPS request is fed in on the control
    channel, which is what the BSC200 does.
    """

    def __init__(self, link: LoopbackTransport, ble: Transport, feed: Feed) -> None:
        self._link = link
        self._ble = ble
        self._feed = feed
        self._pump: asyncio.Task[None] | None = None
        self.injected = 0

    async def __aenter__(self) -> _NotifyBridge:
        self._pump = asyncio.create_task(self._run())
        return self

    async def _run(self) -> None:
        try:
            while True:
                channel, wire = await self._link.receive_with_channel()
                for i, chunk in enumerate(split_frames(wire, _NOTIFY_SIZE)):
                    self._feed(channel, chunk)
                    if channel == "third" and i == _INJECT_AFTER_CHUNK:
                        self._feed("control", _AGPS_REQUEST)
                        self.injected += 1
        except TransportClosed:
            pass

    async def send(self, frame: bytes, *, channel: Channel = "control") -> None:
        await self._link.send(frame, channel=channel)

    async def receive(self) -> bytes:
        return await self._ble.receive()

    async def close(self) -> None:
        await self._link.close()
        if self._pump is not None:
            self._pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump
        await self._ble.close()


@pytest.mark.parametrize("make_ble", [_bleak, _bluez], ids=["bleak", "bluez"])
async def test_download_survives_agps_request_mid_stream(
    make_ble: Callable[[], tuple[Transport, Feed]],
) -> None:
    state = SimulatorState(
        activity_files=[
            SimulatedActivityFile(
                timestamp=_FIT_TIMESTAMP,
                file_size=len(_FIT_BYTES),
                user_id="user-42",
                device_id="BSC200-test",
                content=_FIT_BYTES,
            )
        ]
    )
    client_end, peer_end = make_loopback_pair()
    ble, feed = make_ble()
    async with (
        Simulator(peer_end, state),
        _NotifyBridge(client_end, ble, feed) as bridge,
        IgpsportClient(bridge) as client,
    ):
        result = await file_transfer.download_activity(client, timestamp=_FIT_TIMESTAMP)
    assert bridge.injected == 1
    assert result.content == _FIT_BYTES
