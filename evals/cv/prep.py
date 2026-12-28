"""Extract each test CV's text layer once and draw the fixed train/test split.

usage (from sparktal-be; see evals/README.md): uv run python evals/cv/prep.py
Writes texts.json (file -> text, scanned flag, kind) and _state.json (split ids) to EVAL_CV_RUNS.
The split is random, stratified by kind, seed fixed; never re-drawn after the baseline.
"""

import json
import os
import random
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from evals import config  # noqa: E402
from evals.console import hide_error_messages  # noqa: E402

hide_error_messages()
ROOT = config.data_dir("EVAL_CV_RUNS")
FOLDER = config.data_dir("EVAL_CV_FILES")
os.chdir(BACKEND)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

import django  # noqa: E402

django.setup()

from django.core.files import File  # noqa: E402

from apps.candidates.parsing import extract_text, is_scanned  # noqa: E402

VIETNAMESE = set("ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ")

texts = {}
for path in sorted(p for p in FOLDER.iterdir() if p.suffix.lower() in {".pdf", ".docx", ".doc"}):
    with path.open("rb") as handle:
        text = extract_text(File(handle, name=path.name))
    scanned = is_scanned(path.name, text)
    kind = "scanned" if scanned else path.suffix.lower().lstrip(".")
    lowered = text.lower()
    vi = sum(lowered.count(c) for c in VIETNAMESE) > 30
    texts[path.name] = {"text": text, "scanned": scanned, "kind": kind, "lang": "vi" if vi else "en"}

(ROOT / "texts.json").write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")

state_path = ROOT / "_state.json"
if state_path.exists():
    print("split already drawn; leaving _state.json alone")
else:
    rng = random.Random(20261031)
    train, test = [], []
    by_kind: dict[str, list[str]] = {}
    for name, info in texts.items():
        by_kind.setdefault(f"{info['kind']}-{info['lang']}", []).append(name)
    for group in sorted(by_kind):
        names = sorted(by_kind[group])
        rng.shuffle(names)
        half = (len(names) + rng.randint(0, 1)) // 2
        train += names[:half]
        test += names[half:]
    state = {
        "reps": 2,
        "goal": {"target": "field_acc", "direction": "higher", "hold": ["cost_usd"]},
        "approve_each_round": False,
        "train_ids": sorted(train),
        "test_ids": sorted(test),
    }
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
counts: dict[str, int] = {}
for info in texts.values():
    key = f"{info['kind']}-{info['lang']}"
    counts[key] = counts.get(key, 0) + 1
print(len(texts), "files", counts)
state = json.loads(state_path.read_text(encoding="utf-8"))
print("train", len(state["train_ids"]), "test", len(state["test_ids"]))
