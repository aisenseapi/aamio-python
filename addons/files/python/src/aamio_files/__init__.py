"""An add-on to aamio, made from https://github.com/aisenseapi/aamio-addon-template.

aamio-addon.json beside this file says what the add-on offers, and the core
reads it without running anything. process.py is what the core runs, in a
process of its own, for each call.
"""

__version__ = "0.5.0a6"

# The short name: the command is aamio addon files, and the tools aamio_addon_files_*.
NAME = "files"
