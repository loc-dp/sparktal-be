"""The smoke set: a few files of each test split, known by the SHA-256 of their bytes only, so that
no file name enters the repository.

uv run python -m evals.make_smoke_set   # with the four EVAL_ variables set; local and free
"""

import hashlib
import json
import sys
from pathlib import Path

from evals.config import data_dir
from evals.console import hide_error_messages

SMOKE_SET = Path(__file__).with_name("smoke_set.json")
SIZES = {"cv": 20, "jd": 10}


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def draw(feature: str, size: int) -> list[str]:
    """The `size` smallest hashes of the test files: a draw nobody picks."""
    runs = data_dir(f"EVAL_{feature.upper()}_RUNS")
    files = data_dir(f"EVAL_{feature.upper()}_FILES")
    test_ids = json.loads((runs / "_state.json").read_text(encoding="utf-8"))["test_ids"]
    missing = sum(not (files / name).is_file() for name in test_ids)
    if missing:
        sys.exit(f"{missing} of the {feature} test files are not in the data folder")
    return sorted({file_hash(files / name) for name in test_ids})[:size]


def smoke_names(feature: str, folder: Path, names: list[str]) -> list[str]:
    """Those of `names` whose file in `folder` is in the smoke set. Exits unless all of the set is
    there: a run of fewer files would pass for more than it read."""
    listed = set(json.loads(SMOKE_SET.read_text(encoding="utf-8"))[feature])
    hashes = {name: file_hash(folder / name) for name in names}
    missing = len(listed - set(hashes.values()))
    if missing:
        sys.exit(f"smoke set: {missing} of {len(listed)} {feature} files are not in the data")
    return [name for name in names if hashes[name] in listed]


def main() -> None:
    hide_error_messages()
    smoke = {feature: draw(feature, size) for feature, size in SIZES.items()}
    SMOKE_SET.write_text(json.dumps(smoke, indent=1) + "\n", encoding="utf-8")
    print(", ".join(f"{len(hashes)} {feature}" for feature, hashes in smoke.items()))


if __name__ == "__main__":
    main()
