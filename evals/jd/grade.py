"""Grade JD runs against the frozen gold, and build the blind adjudication batches for it.

usage (from sparktal-be; see evals/README.md):
  uv run python evals/jd/grade.py disputes sonnet-current haiku-low [more variants]
  uv run python evals/jd/grade.py merge sonnet-current haiku-low [...]   # writes gold.json
  uv run python evals/jd/grade.py score sonnet-current haiku-low [--vs sonnet-current]

Scalar fields are compared as the form stores them (after normalize_jd), case and spacing aside.
List fields are graded per source unit: each sentence of the JD's text (split at line breaks,
'|', '.', '!', '?', ';') is assigned the set of list fields whose items contain it, letters and
digits only, so splitting or joining items does not matter. Where runs disagree on a unit's
set or a scalar's value, the disagreement goes to blind adjudication; gold is what everyone
agreed on plus those answers.
"""

import json
import os
import random
import re
import sys
import unicodedata
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from evals import config  # noqa: E402
from evals.console import file_id, hide_error_messages  # noqa: E402

hide_error_messages()
ROOT = config.data_dir("EVAL_JD_RUNS")
FOLDER = config.data_dir("EVAL_JD_FILES")
ADJ = ROOT / "adjudication"
texts = json.loads((ROOT / "texts.json").read_text(encoding="utf-8"))
state = json.loads((ROOT / "_state.json").read_text(encoding="utf-8"))

SCALARS = (
    "outcome", "title", "function", "salary_min", "salary_max", "pay_basis", "work_model",
    "unmatched_city", "working_hours", "role_type", "languages", "salary_negotiable",
    "interview_rounds_count", "target_start_date", "why_we_need_you",
)
LISTS = (
    "roles", "qualifications", "nice_to_have", "core_competencies", "benefits", "allowances",
    "reporting_line", "probation_expectations", "interview_process_details", "why_we_need_you",
)
UNIT_SPLIT = re.compile(r"[\n|.!?;]+")
MIN_UNIT_LETTERS = 12
BATCH_SIZE = 3


def letters(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFC", text or "").casefold() if ch.isalnum())


def units_of(name: str) -> list[str]:
    """The JD's sentences, in order, each once."""
    seen, out = set(), []
    for part in UNIT_SPLIT.split(texts[name]["text"]):
        part = " ".join(part.split())
        key = letters(part)
        if len(key) >= MIN_UNIT_LETTERS and key not in seen:
            seen.add(key)
            out.append(part)
    return out


def covered(unit: str, field_letters: str) -> bool:
    if letters(unit) in field_letters:
        return True
    # "Duties: draw up the plan" read as just the duty still counts.
    if ":" in unit:
        rest = letters(unit.split(":", 1)[1])
        return len(rest) >= MIN_UNIT_LETTERS and rest in field_letters
    return False


_normalize = None


def regrade(row: dict) -> dict:
    """The row's fields as the current gate would store them (REGRADE=1), from Claude's raw reply."""
    global _normalize
    if not os.environ.get("REGRADE") or row.get("raw") is None:
        return row
    if _normalize is None:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")
        import django

        django.setup()
        from apps.jobs.jd_fields import has_content, normalize_jd

        _normalize = (normalize_jd, has_content)
    normalize_jd, has_content = _normalize
    fields = normalize_jd(row["raw"], [], texts[row["file"]]["text"])
    return {**row, "fields": fields, "outcome": "ok" if has_content(fields) else "not_jd"}


def load(variant: str) -> list[dict]:
    rows = [json.loads(l) for l in (ROOT / variant / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
    return [regrade(r) for r in rows if not r.get("harness_error")]


def scalar(field: str, row: dict):
    if field == "outcome":
        return row["outcome"]
    value = (row.get("fields") or {}).get(field)
    if field == "languages":
        return sorted(value or [])
    if isinstance(value, str):
        value = " ".join(value.split())
        return value.casefold() if field in ("title", "unmatched_city") else value
    return value


def scalar_key(field: str, value) -> str:
    if field == "why_we_need_you":
        return letters(value or "")
    return json.dumps(value, ensure_ascii=False)


def assignment(row: dict, units: list[str]) -> list[list[str]]:
    fields = row.get("fields") or {}
    joined = {f: letters(fields.get(f) or "") for f in LISTS}
    return [sorted(f for f in LISTS if joined[f] and covered(u, joined[f])) for u in units]


def all_rows(variants: list[str]) -> dict[str, list[tuple[str, dict]]]:
    by_file: dict[str, list[tuple[str, dict]]] = {}
    for variant in variants:
        for r in load(variant):
            by_file.setdefault(r["file"], []).append((f"{variant}#{r['rep']}", r))
    return by_file


def context(units: list[str], index: int) -> str:
    return " … ".join(units[max(0, index - 2): index + 3])


def disputes(variants: list[str]) -> None:
    rng = random.Random(11)
    by_file = all_rows(variants)
    items, key_map = [], {}
    for name in sorted(texts):
        rows = by_file.get(name, [])
        units = units_of(name)
        item = {"file": name, "path": str(FOLDER / name), "text_layer": str(ADJ / "texts" / f"{name}.txt"),
                "kind": texts[name]["kind"], "scalars": {}, "units": []}
        keys = {"scalars": {}, "units": {}}
        for field in SCALARS:
            shown = {}
            for source, r in rows:
                value = scalar(field, r)
                shown.setdefault(scalar_key(field, value), (source, value))
            if len(shown) > 1:
                options = list(shown.values())
                rng.shuffle(options)
                letters_ = "ABCDEFGH"[: len(options)]
                item["scalars"][field] = {l: v for l, (_, v) in zip(letters_, options)}
                keys["scalars"][field] = {l: s for l, (s, _) in zip(letters_, options)}
        assigned = [(source, assignment(r, units)) for source, r in rows]
        for index, unit in enumerate(units):
            shown = {}
            for source, sets in assigned:
                shown.setdefault(json.dumps(sets[index]), (source, sets[index]))
            if len(shown) > 1:
                options = list(shown.values())
                rng.shuffle(options)
                letters_ = "ABCDEFGH"[: len(options)]
                item["units"].append({"id": index, "unit": unit, "context": context(units, index),
                                      "options": {l: v for l, (_, v) in zip(letters_, options)}})
                keys["units"][str(index)] = {l: s for l, (s, _) in zip(letters_, options)}
        if item["scalars"] or item["units"]:
            (ADJ / "texts").mkdir(parents=True, exist_ok=True)
            (ADJ / "texts" / f"{name}.txt").write_text(texts[name]["text"], encoding="utf-8")
            items.append(item)
            key_map[name] = keys
    ADJ.mkdir(exist_ok=True)
    (ADJ / "key.json").write_text(json.dumps(key_map, ensure_ascii=False, indent=1), encoding="utf-8")
    for old in ADJ.glob("batch_*.json"):
        old.unlink()
    for start in range(0, len(items), BATCH_SIZE):
        (ADJ / f"batch_{start // BATCH_SIZE:02d}.json").write_text(
            json.dumps(items[start: start + BATCH_SIZE], ensure_ascii=False, indent=1), encoding="utf-8")
    per_field: dict[str, int] = {}
    for i in items:
        for f in i["scalars"]:
            per_field[f] = per_field.get(f, 0) + 1
    print(f"{len(items)} JDs, {sum(len(i['scalars']) for i in items)} scalar and "
          f"{sum(len(i['units']) for i in items)} unit disputes, "
          f"{len(range(0, len(items), BATCH_SIZE))} batches")
    print(per_field)


def merge(variants: list[str]) -> None:
    by_file = all_rows(variants)
    batches = {}
    for path in ADJ.glob("batch_*.json"):
        for item in json.loads(path.read_text(encoding="utf-8")):
            batches[item["file"]] = item
    answers = {}
    for path in sorted(ADJ.glob("answer_*.json")):
        answers |= json.loads(path.read_text(encoding="utf-8"))
    gold, missing = {}, []
    for name in sorted(texts):
        rows = by_file[name]
        units = units_of(name)
        first = rows[0][1]
        entry = {"scalars": {f: [scalar_key(f, scalar(f, first))] for f in SCALARS},
                 "units": [[json.dumps(s)] for s in assignment(first, units)]}
        batch = batches.get(name) or {"scalars": {}, "units": []}
        answer = answers.get(name) or {}
        for field, options in batch["scalars"].items():
            a = (answer.get("scalars") or {}).get(field)
            if a is None:
                missing.append((name, field))
                continue
            ok = [scalar_key(field, options[l]) for l in a.get("ok") or []]
            if "value" in a and (a.get("value") is not None or not ok):
                ok.append(scalar_key(field, a["value"]))
            entry["scalars"][field] = ok
        for unit in batch["units"]:
            a = (answer.get("units") or {}).get(str(unit["id"]))
            if a is None:
                missing.append((name, f"unit {unit['id']}"))
                continue
            ok = [json.dumps(unit["options"][l]) for l in a.get("ok") or []]
            if a.get("value") is not None or not ok:
                ok.append(json.dumps(sorted(a.get("value") or [])))
            entry["units"][unit["id"]] = ok
        gold[name] = entry
    (ROOT / "gold.json").write_text(json.dumps(gold, ensure_ascii=False, indent=1), encoding="utf-8")
    shown = [(file_id(FOLDER / name), what) for name, what in missing[:10]]
    print(f"gold for {len(gold)} JDs; unanswered {len(missing)}", shown)


def score_row(row: dict, entry: dict, units: list[str]) -> dict:
    s_ok = {f: scalar_key(f, scalar(f, row)) in entry["scalars"][f] for f in SCALARS}
    sets = assignment(row, units)
    relevant = [i for i, g in enumerate(entry["units"]) if g != ["[]"] or sets[i]]
    u_ok = [json.dumps(sets[i]) in entry["units"][i] for i in relevant]
    per_list = {}
    for f in LISTS:
        gold_has = [i for i in range(len(units)) if any(f in json.loads(g) for g in entry["units"][i][:1])]
        run_has = [i for i in range(len(units)) if f in sets[i]]
        hit = len(set(gold_has) & set(run_has))
        per_list[f] = (hit, len(gold_has), len(run_has))
    return {"scalars": s_ok, "unit_acc": sum(u_ok) / len(u_ok) if u_ok else 1.0,
            "units": (sum(u_ok), len(u_ok)), "per_list": per_list}


def score(variants: list[str], vs: str | None) -> None:
    gold = json.loads((ROOT / "gold.json").read_text(encoding="utf-8"))
    per_variant = {}
    for variant in variants:
        rows = load(variant)
        result = {}
        for r in rows:
            units = units_of(r["file"])
            result.setdefault(r["file"], []).append((r, score_row(r, gold[r["file"]], units)))
        per_variant[variant] = result
    for split_name, ids in (("all", sorted(texts)), ("train", state["train_ids"]), ("test", state["test_ids"])):
        print(f"\n== {split_name} ({len(ids)} JDs)")
        for variant, result in per_variant.items():
            graded = [g for n in ids for _, g in result.get(n, [])]
            raws = [r for n in ids for r, _ in result.get(n, [])]
            if not graded:
                continue
            scal = sum(sum(g["scalars"].values()) for g in graded) / (len(graded) * len(SCALARS))
            ua = sum(g["unit_acc"] for g in graded) / len(graded)
            hits = sum(g["units"][0] for g in graded); tot = sum(g["units"][1] for g in graded)
            cost = sum(r["cost_usd"] for r in raws) / len(raws)
            lat = sorted(r["latency_s"] for r in raws)
            print(f"{variant:<22} reps={len(graded)/len(ids):.1f} scalar_acc={scal:.3f} unit_acc={ua:.3f} "
                  f"units={hits}/{tot} cost/JD=${cost:.5f} p50={lat[len(lat)//2]}s max={lat[-1]}s "
                  f"out={sum(r['usage']['output_tokens'] for r in raws)/len(raws):.0f}")
            wrong = {f: sum(not g["scalars"][f] for g in graded) / (len(graded) / len(ids)) for f in SCALARS}
            print("   scalar misses per JD-rep set:", {f: round(v, 1) for f, v in wrong.items() if v})
            lists = {}
            for f in LISTS:
                h = sum(g["per_list"][f][0] for g in graded); gt = sum(g["per_list"][f][1] for g in graded)
                rt = sum(g["per_list"][f][2] for g in graded)
                lists[f] = f"R{h / gt:.2f}/P{h / rt:.2f}" if gt and rt else "-"
            print("   lists:", lists)
        if vs and vs in per_variant:
            base = per_variant[vs]
            for variant, result in per_variant.items():
                if variant == vs:
                    continue
                diffs = []
                for n in ids:
                    if n in result and n in base:
                        a = [g["unit_acc"] for _, g in result[n]]; b = [g["unit_acc"] for _, g in base[n]]
                        sa = [sum(g["scalars"].values()) / len(SCALARS) for _, g in result[n]]
                        sb = [sum(g["scalars"].values()) / len(SCALARS) for _, g in base[n]]
                        diffs.append((n, sum(a) / len(a) - sum(b) / len(b), sum(sa) / len(sa) - sum(sb) / len(sb)))
                if not diffs:  # a smoke run has no train case
                    continue
                rng = random.Random(5)
                for idx, label in ((1, "unit_acc"), (2, "scalar_acc")):
                    values = [d[idx] for d in diffs]
                    mean = sum(values) / len(values)
                    boots = sorted(sum(rng.choice(values) for _ in values) / len(values) for _ in range(4000))
                    print(f"   {variant} - {vs} {label}: {mean:+.4f} (95% CI {boots[100]:+.4f} .. {boots[3899]:+.4f})")
                worst = sorted(diffs, key=lambda d: d[1])[:4]
                print("   worst unit deltas:", [(file_id(FOLDER / n), round(d, 3)) for n, d, _ in worst])


if __name__ == "__main__":
    command, *rest = sys.argv[1:]
    vs = None
    if "--vs" in rest:
        i = rest.index("--vs"); vs = rest[i + 1]; rest = rest[:i] + rest[i + 2:]
    {"disputes": lambda: disputes(rest), "merge": lambda: merge(rest),
     "score": lambda: score(rest, vs)}[command]()
