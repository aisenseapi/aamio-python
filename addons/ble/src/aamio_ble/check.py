"""Inspect configuration locally, or explicitly connect once without sending a frame."""
import argparse
import asyncio
import json
import os
import sys

from . import transport


def _load_winrt():
    # Load the native extensions without constructing a scanner or client.
    from bleak.backends.winrt.client import BleakClientWinRT
    from bleak.backends.winrt.scanner import BleakScannerWinRT
    return BleakClientWinRT, BleakScannerWinRT


def backend():
    if sys.platform != "win32":
        return {"state": "unsupported_platform", "reason": "This pilot requires Windows"}
    try:
        _load_winrt()
    except Exception as exc:
        return {"state": "unavailable", "error": type(exc).__name__,
                "reason": "Check Bleak, WinRT, Python architecture and Windows application control logs"}
    return {"state": "backend_ready", "scope": "imports_only"}


async def inspect(device, limit):
    client = None
    lost = asyncio.Event()
    result = {"max_frame": limit, "required_mtu": limit + 3}
    try:
        client = await transport.find(device, lambda _: lost.set())
        await asyncio.wait_for(client.connect(), 10)
        issue = transport.incompatibility(client, limit)
        result["available_frame"] = transport.available_frame(client)
        issue = issue or transport.mtu_issue(result["available_frame"], limit)
        if not transport.connected(client) or lost.is_set():
            issue = "Connection lost. Check the modem and retry"
        if issue:
            result.update(state="incompatible", reason=issue)
        else:
            result.update(state="compatible")
    except Exception as exc:
        result.update(state="unavailable", error=type(exc).__name__,
                      reason="Check Bluetooth, permissions, modem address and range")
    finally:
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 2)
            except Exception:
                result.update(state="disconnect_failed", reason="Check that the modem disconnected")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--connect", action="store_true", help="scan for the configured modem and check GATT and MTU")
    modes.add_argument("--backend", action="store_true", help="load Bleak and WinRT only, without scanning")
    args = parser.parse_args(argv)
    if args.backend:
        result = backend()
        print(json.dumps(result, separators=(",", ":")))
        return 0 if result["state"] == "backend_ready" else 2
    try:
        device, limit = transport.settings(os.environ)
    except ValueError as exc:
        result = {"state": "configuration_error", "reason": str(exc)}
    else:
        if args.connect:
            result = asyncio.run(inspect(device, limit))
        else:
            result = {"state": "configured", "max_frame": limit, "required_mtu": limit + 3,
                      "next": "Run aamio-ble-check --connect for an active device check"}
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["state"] in ("configured", "compatible") else 2


if __name__ == "__main__":
    raise SystemExit(main())
