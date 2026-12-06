"""pytest helpers shared across the test suite.

``split_frames`` reproduces what the BLE stack does to a frame on the
wire: chop it into notification-sized chunks. The reassembly tests feed
those chunks into the transports' notify entry points one at a time, so
the chunk boundaries land where a real device's would.
"""

from __future__ import annotations


def split_frames(data: bytes, chunk: int) -> list[bytes]:
    """Split *data* into consecutive pieces of at most *chunk* bytes."""
    return [data[i : i + chunk] for i in range(0, len(data), chunk)]
