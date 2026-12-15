# aamio-ble 0.1.0a6

**Alpha prerelease for Windows, Python 3.10 or later.** This Aamio transport lets a Windows PC act as a Bluetooth LE central for one explicitly selected ADV running the field team's `AdvBleModem` firmware. A second Aamio client connects to the modem through its serial port. The Windows adapter does not advertise. It needs Bluetooth permission to scan and connect. Use a dedicated pair of test homes and a sealed transport profile.

## Install and check the local environment

Use a new virtual environment. From a checkout, run `python -m pip install ./addons/ble`. Once published, use the exact prerelease to reproduce the test.

```powershell
python -m pip install "aamio-ble==0.1.0a6"
python -m pip check
aamio-ble-check --backend
```

The adapter needs `aamio>=0.7.15,<0.8` and Bleak 3.1 or later within the 3.x series on Windows. It does not depend on the local send deadline added after 0.7.15. The backend check imports Bleak and the native WinRT modules without scanning or opening a device. A result of `backend_ready` verifies imports only. For `unavailable`, check Python architecture, dependencies and Windows application control logs. Keep security settings enabled. The BLE central is currently unsupported on Linux.

## Check a modem

Use the local address of one approved test device. Both ends must use the same frame limit. A negotiated ATT MTU of 23 allows 20 bytes per frame, and 243 allows 240. Usable payload after the frame header is 11 or 231 bytes respectively. Message and envelope overhead also apply.

```powershell
$env:AAMIO_BLE_DEVICE = $advAddress
$env:AAMIO_BLE_MAX_FRAME = '240'
aamio-ble-check
```

The default check only reads the configuration. It does not scan or print the device address. When ready for a physical test, stop any other owner of the modem and run `aamio-ble-check --connect` separately. This scans, connects once, checks the service, properties and reported MTU, then disconnects without subscribing or sending an Aamio frame. Use `python -m aamio_ble.check` as an alternative entry point.

| Result | Next step |
|---|---|
| `configured` | The settings have the expected format. Check the device separately. |
| `compatible` | Check the peer key and frame limit before binding. |
| `configuration_error` | Set one address and an integer frame limit between 20 and 512. |
| `unavailable` | Check permissions, power, range and other active centrals. |
| `incompatible` | Inspect the reason and available frame size. Unknown MTU gives zero capacity. |
| `disconnect_failed` | Verify the old connection has closed before retrying. |

Successful checks exit with 0. Failures exit with 2. After verifying the peer's full public key independently, use the same shell and substitute the dedicated test home.

```powershell
aamio --home $testHome addon enable ble
aamio --home $testHome partner add adv $verifiedKey
aamio --home $testHome transport bind adv ble
aamio --home $testHome transport list
```

At the other end use `aamio-serial` in modem mode with the verified port and baud rate, the same `AAMIO_SERIAL_MAX_FRAME`, `AAMIO_SERIAL_LINK_ACK=0` and a sealed binding. The BLE address selects a radio. The partner key authenticates the peer. Nearby devices may observe timing and size. Do not assume radio encryption or pairing.

## What delivery means

The adapter uses Aamio transport contract 3. It carries one AF frame per GATT value, writes with response one at a time and requires incoming indications without notify. Up to eight indications arriving during subscription may be buffered. Failed setup or overflow discards the provisional buffer. A successful write produces `sent` with `link_ack=false`. Only a valid receipt from the Aamio peer confirms delivery. Keep the receiver running for the return trip and check the modem's USB `dropped` counter before and after each run.

The new adapter rechecks connection ownership, deadlines and MTU around synchronous driver calls. It refuses an expired write before I/O. An interrupted or late write after I/O may have reached the modem. Inspect the sender's outbox before attempting another action. The local deadline is the shorter of eight seconds and the host's remaining budget. Old callbacks cannot confirm a new attempt. The central retries the same device after disconnection. If the address changes, verify the device again. For a reduced MTU, stop the connection and reconfigure both ends. The 5000 bytes/second rate is a scheduling estimate.

## Test record and field limits

The Windows pilot passed 47 of 47 tests on Python 3.14.7 with Aamio 0.7.15 and again with the private 0.7.16rc1 wheel. These used real host processes, framing, signatures and a simulated GATT peripheral. Six regression cases reproduced failures in a5. Coverage includes MTU changes, stale callbacks, USB queue loss, deadlines and reconnects. WinRT imports succeeded on the development PC. Windows application control blocked the earlier Surface trial. The working field path used a separate serial bridge.

A direct hardware trial of this Windows central is still due. Verify both directions, Bluetooth with Wi-Fi on and off, short and long outages, MTU reduction, power loss during a write, reconnection and duplicate handling. Keep the existing serial path until those results are available.

With pytest and the required dependencies, run from the repository root.

```powershell
python -B -m pytest -p no:cacheprovider -q -rsf addons/ble/tests
```

To check installed wheels independently, run from outside the checkout with an absolute path to the tests and `--noconftest`. The suite does not scan for devices.
