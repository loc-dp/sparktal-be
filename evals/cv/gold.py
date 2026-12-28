"""Build the frozen gold set: Sonnet's answers as the draft, every disagreement adjudicated blind.

usage (from sparktal-be; see evals/README.md):
  uv run python evals/cv/gold.py disputes sonnet-current baseline   # writes adjudication/batch_*.json
  uv run python evals/cv/gold.py merge sonnet-current               # writes gold.json

A dispute is a (CV, field) where any Haiku rep's final value differs from Sonnet's. The
candidates are shown under shuffled letters, so the adjudicator cannot tell which model gave
which. Answers come back as adjudication/answer_*.json:
  {"<file>": {"<field>": {"ok": ["B"], "value": null, "note": "..."}}}
`ok` lists every letter that is correct; when none is, `value` holds the right final value.
"""

import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import grade  # noqa: E402  (sets up Django, and puts the repository on the path)

from evals.console import file_id  # noqa: E402

ROOT = grade.ROOT
ADJ = ROOT / "adjudication"
BATCH_SIZE = 12


def load_rows(variant: str) -> list[dict]:
    return [json.loads(line) for line in (ROOT / variant / "runs.jsonl").read_text(encoding="utf-8").splitlines()]


def view(field: str, fields: dict | None, raw: dict | None):
    """The value as stored, plus the job dates behind a computed years_experience."""
    value = (fields or {}).get(field)
    if field == "years_experience":
        jobs = [(j.get("title"), j.get("start"), j.get("end")) for j in (raw or {}).get("jobs") or []]
        stated = (raw or {}).get("years_experience")
        return {"years": value, "jobs_read": jobs, "total_the_cv_states": stated}
    return value


def disputes(ref_name: str, variant: str) -> None:
    ref = {r["file"]: r for r in load_rows(ref_name) if not r.get("harness_error")}
    rows: dict[str, list[dict]] = {}
    for r in load_rows(variant):
        if not r.get("harness_error"):
            rows.setdefault(r["file"], []).append(r)
    rng = random.Random(7)
    items = []
    for name in sorted(ref):
        base = ref[name]
        b_out, b_fields = grade.final_fields(base)
        cands = [("ref", b_out, b_fields, base["raw"])]
        for r in rows.get(name, []):
            out, fields = grade.final_fields(r)
            cands.append((f"rep{r['rep']}", out, fields, r["raw"]))
        fields_in_dispute = {}
        outcomes: dict[str, tuple[str, str]] = {}
        for source, out, _, _ in cands:
            outcomes.setdefault(out, (source, out))
        if len(outcomes) > 1:
            fields_in_dispute["outcome"] = list(outcomes.values())
        for field in grade.FIELDS:
            shown = {}
            for source, out, fields, raw in cands:
                key = json.dumps(grade.norm(field, (fields or {}).get(field)), ensure_ascii=False, default=str)
                if field == "years_experience":
                    key = json.dumps((fields or {}).get(field))
                shown.setdefault(key, (source, view(field, fields, raw)))
            if len(shown) > 1:
                fields_in_dispute[field] = list(shown.values())
        if not fields_in_dispute:
            continue
        text_path = ADJ / "texts" / f"{name}.txt"
        text_path.parent.mkdir(parents=True, exist_ok=True)
        text_path.write_text(grade.texts[name]["text"], encoding="utf-8")
        item = {
            "file": name,
            "path": str(grade.FOLDER / name),
            "text_layer": str(text_path),
            "kind": grade.texts[name]["kind"],
            "fields": {},
        }
        key_map = {}
        for field, options in fields_in_dispute.items():
            options = list(options)
            rng.shuffle(options)
            letters = "ABCDE"[: len(options)]
            item["fields"][field] = {letter: value for letter, (_, value) in zip(letters, options)}
            key_map[field] = {letter: source for letter, (source, _) in zip(letters, options)}
        item["_key"] = key_map  # stripped from what adjudicators see
        items.append(item)
    ADJ.mkdir(exist_ok=True)
    (ADJ / "key.json").write_text(
        json.dumps({i["file"]: i["_key"] for i in items}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    for old in ADJ.glob("batch_*.json"):
        old.unlink()
    for start in range(0, len(items), BATCH_SIZE):
        batch = [{k: v for k, v in i.items() if k != "_key"} for i in items[start : start + BATCH_SIZE]]
        (ADJ / f"batch_{start // BATCH_SIZE:02d}.json").write_text(
            json.dumps(batch, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    count = sum(len(i["fields"]) for i in items)
    per_field: dict[str, int] = {}
    for i in items:
        for f in i["fields"]:
            per_field[f] = per_field.get(f, 0) + 1
    print(f"{len(items)} CVs, {count} disputed fields, {len(range(0, len(items), BATCH_SIZE))} batches")
    print(per_field)


def merge(ref_name: str) -> None:
    ref = {r["file"]: r for r in load_rows(ref_name) if not r.get("harness_error")}
    batches = {}
    for path in ADJ.glob("batch_*.json"):
        for item in json.loads(path.read_text(encoding="utf-8")):
            batches[item["file"]] = item
    answers = {}
    for path in sorted(ADJ.glob("answer_*.json")):
        answers |= json.loads(path.read_text(encoding="utf-8"))
    gold = {}
    unanswered = []
    for name in sorted(grade.texts):
        if name not in ref:
            unanswered.append((name, "no ref row"))
            continue
        outcome, fields = grade.final_fields(ref[name])
        entry = {"outcome": outcome, "fields": {f: (fields or {}).get(f) for f in (*grade.FIELDS, "skills")}}
        for field, options in (batches.get(name) or {}).get("fields", {}).items():
            answer = (answers.get(name) or {}).get(field)
            if answer is None:
                unanswered.append((name, field))
                continue
            values = [options[letter] for letter in answer.get("ok") or []]
            if answer.get("value") is not None or not values:
                values.append(answer.get("value"))
            if field == "years_experience":
                values = [v["years"] if isinstance(v, dict) else v for v in values]
            if field == "outcome":
                entry["outcome"] = values[0]
                continue
            entry["fields"][field] = values[0] if len(values) == 1 else {"any": values}
        gold[name] = entry
    (ROOT / "gold.json").write_text(json.dumps(gold, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"gold for {len(gold)} CVs; unanswered: {len(unanswered)}")
    for name, what in unanswered[:20]:
        print("  ", file_id(grade.FOLDER / name), what)


if __name__ == "__main__":
    command, *rest = sys.argv[1:]
    {"disputes": disputes, "merge": merge}[command](*rest)
