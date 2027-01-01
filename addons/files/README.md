# aamio-files 0.6.0

Send a file to one verified aamio partner, and get a signed word back once it is saved and checked at the other end. Files up to 16 KiB go directly, sealed in a message. Larger files, up to 16 MiB, go through encrypted storage that both partners approve. The editions for Python, Node and PHP send each other both. This Python edition can also resume an interrupted transfer of up to 1 MiB over a sealed local transport, when both ends choose `--v2`.

**Files over 16 KiB.** A file of up to 16 MiB can go to an inbox partner through encrypted storage. Both partners must approve before upload, and the sender deletes the encrypted copy when the partner has answered. The default is AiSense. Choose `--big-files-storage custom|webdav|folder|off` to change it or turn it off. The partner needs 0.5.0a5 or later in Python or PHP, or 0.5.0-alpha.5 or later in Node. A partner with 0.4.x takes files up to 16 KiB. [Setup, permissions, deletion and limits](python/README.md#larger-files).

**Either end can start first.** With `--ready` at both ends the sender asks whether the partner is receiving before it offers anything, so the two commands can be started in either order, within about 25 seconds of each other. Without a ready answer nothing is offered or uploaded, and the same command can be run again. New in 0.6.0, for inbox transfers.

**Terminal consent.** Check the partner's key, file and destination. At `Accept and save this file? [y/N]`, type `y`, `yes` or `ja` and press Enter. Case and surrounding spaces or tabs do not matter. An empty line, any other answer or EOF declines. Versions before 0.5.1 ask in Norwegian and say `Skriv ja`: answer `ja` there. External storage requires separate permission on both sides. Piping a reply cannot grant that permission. [Unattended use](python/README.md#without-a-terminal-the-owners-rules).

**The guide** is [the package's README](python/README.md): sending over the inbox, a channel of its own or a local transport, larger files, exit codes and the log. What each version changed is in [the changelog](CHANGELOG.md).

## Resume a transfer: format 2, Python only

Use Python 3.10 or later in a new virtual environment. This release requires aamio 0.7.16 or later in the 0.7 series. The example uses the LAN transport.

```sh
python -m pip install aamio-files "aamio-lan==0.2.0"
python -m pip check
python -m aamio_files --help
```

Choose a separate home on each side. Verify both public keys, add the other party under a name and bind a single sealed route. Use dedicated test directories. A receiver's allow rule grants permission to store matching files. Choose a narrow rule and maximum size. Start one receiver per network operation.

```sh
# On Bob's machine, with Alice saved as alice
aamio-files receive alice incoming --v2 --allow report.txt --max-bytes 1048576
# On Alice's machine, with Bob saved as bob
aamio-files send bob report.txt --v2 --single-attempt
aamio-files list bob
```

A pause with `--pause-after`, and a status that says the transfer can go on, leave the receiver waiting for `status` and `resume` until its own `--timeout`, as a sender that stops without a word does. After an interruption, use `aamio-files status bob ID` with the original transfer ID. An unknown outcome can mean the file was already stored. If the journal shows missing blocks, use `aamio-files resume bob report.txt ID --single-attempt` with the unchanged source. Only `saved` confirms a matching file at the time of the check. A transport receipt confirms less. Single attempt limits each outgoing message locally and cannot retract frames already handed off.

[The commands that set up the two homes, the limits and `sync`](python/README.md#resume-a-transfer-format-2-python-only) are in the guide.

## Evidence and field limits

Before 0.5.0 the three editions were sent to each other in every direction, locally and over the internet with aamio.at and AiSense Storage: with a lost receipt, a download cut off or slowed down, the time limit, a name in use and partners with older releases. Two physical machines, a Windows PC and a Surface on ARM64, passed seven steps between them, two of them through a synced Dropbox folder. The format 2 pilot passed 126 tests in 0.5.0a3 over loopback LAN and a simulated radio, with process termination, a missing final acknowledgement and recovery with the same ID. Physical power loss, a full disk on target hardware and interrupted transfers over real BLE or acoustic links are not tested. Keep backups of both endpoints.

## Local tests

Install the package and what the tests need in an environment of its own first, and run them from this folder. Point `AAMIO_JS_CHECKOUT` at a local copy of aamio-js with its Node dependencies to include the two HTTP tests against a local test server. Look at any skipped tests, LAN and the simulated radio in particular.

```sh
python -B check.py
python -B -m unittest discover -s tests -v
```

An optional test of older clients needs the original package from the field round, and the core 0.7.15 with Files 0.4.4. Run it in the same virtual environment. The script checks two fixed SHA-256 before it reads the older modules from the wheels. It downloads nothing and does not change the installed package.

```sh
python -B tests/check_compat.py BUNDLE_DIRECTORY AAMIO_PYTHON_0.7.15_CHECKOUT
```
