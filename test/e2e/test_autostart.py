"""Send the client packet and verify that the monitor starts PalServer."""

import socket
import time

import pytest

from src.settings import settings
from .helpers import kill_existing_palworld, is_palworld_running

pytestmark = pytest.mark.e2e


def test_autostart(app_process):
    """Send the autostart packet and verify the server starts."""
    kill_existing_palworld()
    time.sleep(2)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.sendto(
            b"\x09\x08\x00",
            (settings.palworldServerHost, settings.palworldServerPort),
        )
    finally:
        sock.close()

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if is_palworld_running():
            return
        time.sleep(1)

    pytest.fail("Palworld server did not start after sending autostart packet")
