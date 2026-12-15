"""End this test worker itself, including when launched through a Windows venv shim."""
import os
from pathlib import Path
import threading
import time

from aamio_files.transfer import main


def interrupt(trigger):
    while not trigger.exists():
        time.sleep(0.01)
    os._exit(87)


if __name__ == "__main__":
    threading.Thread(target=interrupt, args=(Path(os.environ["TEST_STOP_FILE"]),), daemon=True).start()
    raise SystemExit(main())
