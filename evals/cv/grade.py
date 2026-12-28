"""Grade a variant's runs against gold.json, recomputing final fields with today's backend code.

usage (from sparktal-be; see evals/README.md):
  uv run python evals/cv/grade.py <variant> [<variant> ...]
  uv run python evals/cv/grade.py --vs sonnet-current <variant>

Each stored raw reply is passed through the production read_fields() again (the Claude call is
replaced by the stored reply), so an edit to the gate or the regex reader is graded without a
new paid call. Writes <variant>/results.jsonl, summary.json and traces/, and prints per-field
accuracy on train and test. --vs adds the paired difference against a reference variant.
"""

import json
import math
import os
import re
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

from apps.candidates import tasks  # noqa: E402
from apps.core.documents import ClaudeRead  # noqa: E402

FIELDS = (
    "full_name",
    "current_title",
    "email",
    "phone",
    "dob",
    "location",
    "is_expat",
    "languages",
    "years_experience",
    "current_salary",
    "expected_salary",
)
# The go-live bar: Haiku may not lose a single case on these against Sonnet.
STRICT = ("full_name", "email", "phone")

texts = json.loads((ROOT / "texts.json").read_text(encoding="utf-8"))
state = json.loads((ROOT / "_state.json").read_text(encoding="utf-8"))
split = {name: "train" for name in state["train_ids"]} | {name: "test" for name in state["test_ids"]}


def norm(field: str, value):
    if value in (None, "", [], False) and field != "is_expat":
        return None
    if field == "is_expat":
        return bool(value)
    if field == "languages":
        return tuple(sorted({" ".join(str(v).split()).casefold() for v in value}))
    if field == "current_title" and isinstance(value, str):
        # Separators are spelling, not meaning: "A/ B", "A / B" and "A, B" are one title.
        value = re.sub(r"[,/\-–|]", " ", value)
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    return value


def matches(field: str, value, gold) -> bool:
    options = gold["any"] if isinstance(gold, dict) and "any" in gold else [gold]
    return any(norm(field, value) == norm(field, option) for option in options)


def final_fields(row: dict) -> tuple[str, dict | None]:
    """Production read_fields() on the stored reply: ('ok'|'not_cv'|'unreadable', fields)."""
    name = row["file"]
    raw = row["raw"]
    stored = ClaudeRead(fields=raw, model=row["model"], input_tokens=0, output_tokens=0)
    original = tasks.llm_extract
    tasks.llm_extract = lambda data, filename, text: stored if raw is not None else None
    try:
        fields, _ = tasks.read_fields(b"", name, texts[name]["text"])
        return "ok", fields
    except tasks.UnreadableCvError as error:
        return ("not_cv" if error.message == tasks.NOT_A_CV else "unreadable"), None
    finally:
        tasks.llm_extract = original


def skills_f1(found, gold) -> float | None:
    a = {" ".join(s.split()).casefold() for s in found or []}
    b = {" ".join(s.split()).casefold() for s in gold or []}
    if not b:
        return None
    if not a:
        return 0.0
    hit = len(a & b)
    return 0.0 if hit == 0 else 2 * hit / (len(a) + len(b))


def grade_row(row: dict, gold: dict) -> dict:
    outcome, fields = final_fields(row)
    entry = gold[row["file"]]
    grades: dict[str, float] = {"outcome": float(outcome == entry["outcome"])}
    if entry["outcome"] != "ok":
        grades["field_acc"] = grades["outcome"]
        return {"grade": grades, "outcome": outcome, "fields": fields}
    fields = fields or {}
    hits = []
    for field in FIELDS:
        ok = matches(field, fields.get(field), entry["fields"].get(field))
        grades[field] = float(ok)
        hits.append(ok)
    grades["field_acc"] = sum(hits) / len(hits)
    f1 = skills_f1(fields.get("skills"), entry["fields"].get("skills"))
    if f1 is not None:
        grades["skills_f1"] = round(f1, 3)
    return {"grade": grades, "outcome": outcome, "fields": fields}


def mean_ci(values: list[float]) -> tuple[float, float]:
    n = len(values)
    if n == 0:
        return float("nan"), float("nan")
    m = sum(values) / n
    if n < 2:
        return m, float("nan")
    var = sum((v - m) ** 2 for v in values) / (n - 1)
    return m, 1.96 * math.sqrt(var / n)


def grade_variant(variant: str, gold: dict) -> dict:
    vdir = ROOT / variant
    rows = [json.loads(line) for line in (vdir / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
    traces = vdir / "traces"
    traces.mkdir(exist_ok=True)
    per_case: dict[str, list[dict]] = {}
    harness = 0
    out = []
    for row in rows:
        if row["file"] not in gold:
            continue
        if row.get("harness_error"):
            harness += 1
            continue
        graded = grade_row(row, gold)
        per_case.setdefault(row["file"], []).append(graded["grade"])
        trace = [
            {"role": "user", "content": f"CV file: {FOLDER / row['file']}\n(instructions: {variant}/prompt.txt)"},
            {
                "role": "assistant",
                "content": json.dumps(row["raw"], ensure_ascii=False, indent=1),
                "thinking": row.get("thinking") or "",
            },
            {"role": "tool_result", "name": "gate", "content": json.dumps(graded["fields"], ensure_ascii=False, indent=1)},
        ]
        (traces / f"{row['file']}_rep{row['rep']}.json").write_text(
            json.dumps(trace, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        out.append(
            {
                "prompt_id": row["file"],
                "rep": row["rep"],
                "prompt": f"CV {row['file']}",
                "tags": [texts[row["file"]]["kind"], texts[row["file"]]["lang"], split.get(row["file"], "?")],
                "grade": graded["grade"],
                "model": row["model"],
                "latency_s": row["latency_s"],
                "usage": row["usage"],
                "cost_usd": row["cost_usd"],
                "outcome": graded["outcome"],
            }
        )
    with (vdir / "results.jsonl").open("w", encoding="utf-8") as sink:
        for item in out:
            sink.write(json.dumps(item, ensure_ascii=False) + "\n")
    cost = sum(r["cost_usd"] for r in rows)
    reps = max((r["rep"] for r in rows), default=0) + 1
    summary = {
        "variant": variant,
        "rows": len(rows),
        "harness_errors": harness,
        "reps": reps,
        "cost_usd_total": round(cost, 4),
        "cost_usd_per_cv": round(cost / max(1, len(rows)), 5),
        "latency_p50": sorted(r["latency_s"] for r in rows)[len(rows) // 2] if rows else None,
        "out_tokens_mean": round(sum(r["usage"]["output_tokens"] for r in rows) / max(1, len(rows))),
    }
    (vdir / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return {"summary": summary, "per_case": per_case}


def case_mean(grades: list[dict], key: str) -> float | None:
    values = [g[key] for g in grades if key in g]
    return sum(values) / len(values) if values else None


def report(name: str, graded: dict, ref: dict | None) -> None:
    s = graded["summary"]
    print(
        f"\n== {name}: rows {s['rows']} (harness errors {s['harness_errors']}), reps {s['reps']}, "
        f"${s['cost_usd_per_cv']}/CV, p50 {s['latency_p50']}s, out {s['out_tokens_mean']} tok"
    )
    keys = ("field_acc", "outcome", *FIELDS, "skills_f1")
    header = f"{'metric':<17}" + "".join(f"{part:>16}" for part in ("train", "test")) + (
        f"{'test vs ref':>20}" if ref else ""
    )
    print(header)
    for key in keys:
        line = f"{key:<17}"
        for part in ("train", "test"):
            vals = [
                m for case, grades in graded["per_case"].items()
                if split.get(case) == part and (m := case_mean(grades, key)) is not None
            ]
            m, ci = mean_ci(vals)
            line += f"{m:>9.3f} ±{ci:5.3f}"
        if ref:
            diffs = []
            for case, grades in graded["per_case"].items():
                if split.get(case) != "test" or case not in ref["per_case"]:
                    continue
                a, b = case_mean(grades, key), case_mean(ref["per_case"][case], key)
                if a is not None and b is not None:
                    diffs.append(a - b)
            m, ci = mean_ci(diffs)
            line += f"{m:>+12.3f} ±{ci:5.3f}"
        print(line)
    if ref:
        for key in STRICT:
            lost = sum(
                max(0.0, (case_mean(ref["per_case"][c], key) or 0) - (case_mean(g, key) or 0))
                for c, g in graded["per_case"].items()
                if split.get(c) == "test" and c in ref["per_case"]
            )
            print(f"strict {key}: test cases worse than ref = {lost:.1f}")


def main(argv: list[str]) -> None:
    gold_path = ROOT / "gold.json"
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    ref_name = None
    if argv[:1] == ["--vs"]:
        ref_name, argv = argv[1], argv[2:]
    ref = grade_variant(ref_name, gold) if ref_name else None
    if ref:
        report(ref_name, ref, None)
    for variant in argv:
        report(variant, grade_variant(variant, gold), ref)


if __name__ == "__main__":
    main(sys.argv[1:])
