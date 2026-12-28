"""What the eval scripts may put on the terminal. The file name of a CV carries a person's name, and
an error's message can quote one, so neither is printed: terminals end up in transcripts and logs.
The data folders, outside the repository, keep both.
"""

import hashlib
import sys
import traceback
from pathlib import Path
from types import TracebackType


def file_id(path: Path) -> str:
    """What stands for a data file: the first 8 hex of the SHA-256 of its bytes, as in
    smoke_set.json, or "name-" and that of its name when the file cannot be read."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:8]
    except OSError:
        return "name-" + hashlib.sha256(path.name.encode()).hexdigest()[:8]


def _without_the_message(
    kind: type[BaseException], error: BaseException, trace: TracebackType | None
) -> None:
    traceback.print_tb(trace)  # the code's own lines, no values
    print(f"{kind.__name__} (message withheld: it may name a file)", file=sys.stderr)


def hide_error_messages() -> None:
    """From here on an uncaught error prints where it was raised and its type."""
    sys.excepthook = _without_the_message
