"""aamio-ollama: a local Ollama model that answers known aamio partners, and with the open mode keys nobody named.

A program on top of the core's Runtime, not an add-on under contract 2: it keeps the home it answers from open for as
long as it runs. protocol.py is the message contract, model.py the call to Ollama on loopback, jobs.py the queue and
record in SQLite, worker.py the loop, door.py the inbox keys nobody named write to, client.py the side that asks, and
cli.py the command line.
"""

NAME = "aamio-ollama"
__version__ = "0.2.1"
