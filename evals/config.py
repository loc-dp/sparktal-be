"""Where the parse evals keep their data, and who may spend money on them.

The data is real people's CVs and real companies' job descriptions, with what was read from them:
all of it stays outside the repository.
"""

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def data_dir(var: str) -> Path:
    """The folder the environment variable `var` names, symlinks resolved. Exits when it is unset
    or inside the repository."""
    value = os.environ.get(var, "")
    if not value.strip():
        sys.exit(f"Set {var} to a folder outside the repository: see evals/README.md")
    path = Path(value).expanduser().resolve()
    # samefile, not a comparison of names: a Mac's disk also opens the repository in another case.
    if any(folder.exists() and folder.samefile(REPO) for folder in (path, *path.parents)):
        sys.exit(f"{var} is inside the repository: eval data must stay outside it")
    return path


def require_approval() -> None:
    """Exit unless this command has EVAL_OWNER_APPROVED=yes: every run is paid for."""
    if os.environ.get("EVAL_OWNER_APPROVED") != "yes":
        sys.exit(
            "Not run: this makes paid API calls. After the owner has approved this run, set "
            "EVAL_OWNER_APPROVED=yes on its command: see evals/README.md"
        )
