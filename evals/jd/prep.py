"""Extract each test JD's text layer once and draw the fixed train/test split.

usage (from sparktal-be; see evals/README.md): uv run python evals/jd/prep.py
Writes texts.json (file -> text, kind, lang) and _state.json (split ids, drawn once) to EVAL_JD_RUNS.
"""

import json
import os
import random
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from evals import config  # noqa: E402
from evals.console import file_id, hide_error_messages  # noqa: E402

hide_error_messages()
ROOT = config.data_dir("EVAL_JD_RUNS")
FOLDER = config.data_dir("EVAL_JD_FILES")
os.chdir(BACKEND)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

import django  # noqa: E402

django.setup()

from django.core.files import File  # noqa: E402

from apps.core.documents import extract_text, is_scanned  # noqa: E402

VIETNAMESE = set("ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ")

texts = {}
for path in sorted(p for p in FOLDER.iterdir() if p.suffix.lower() in {".pdf", ".docx", ".doc"}):
    with path.open("rb") as handle:
        text = extract_text(File(handle, name=path.name))
    kind = "scanned" if is_scanned(path.name, text) else path.suffix.lower().lstrip(".")
    vi = sum(text.lower().count(c) for c in VIETNAMESE) > 30
    texts[path.name] = {"text": text, "kind": kind, "lang": "vi" if vi else "en"}
(ROOT / "texts.json").write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")

state_path = ROOT / "_state.json"
if not state_path.exists():
    rng = random.Random(20261031)
    train, test = [], []
    groups: dict[str, list[str]] = {}
    for name, info in texts.items():
        groups.setdefault(f"{info['kind']}-{info['lang']}", []).append(name)
    for group in sorted(groups):
        names = sorted(groups[group])
        rng.shuffle(names)
        half = (len(names) + rng.randint(0, 1)) // 2
        train += names[:half]
        test += names[half:]
    state_path.write_text(
        json.dumps({"train_ids": sorted(train), "test_ids": sorted(test)}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
counts: dict[str, int] = {}
for info in texts.values():
    counts[f"{info['kind']}-{info['lang']}"] = counts.get(f"{info['kind']}-{info['lang']}", 0) + 1
state = json.loads(state_path.read_text(encoding="utf-8"))
print(len(texts), "files", counts, "train", len(state["train_ids"]), "test", len(state["test_ids"]))
for name, info in texts.items():
    print(f"  {info['kind']:<7} {info['lang']} {len(info['text']):>6} {file_id(FOLDER / name)}")
