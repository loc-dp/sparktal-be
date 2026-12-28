"""Record in recorded.json the request an evaluation was run on. Nothing is sent.

uv run python -m evals.record cv --evaluated-on 2027-01-05 --note "smoke 20 CV/10 JD"
uv run python -m evals.record cv --baseline   # a feature's first entry: never evaluated
"""

import argparse
import json
import os
from datetime import date
from pathlib import Path

import django

RECORDED = Path(__file__).with_name("recorded.json")
BASELINE_NOTE = "baseline: this request has never been evaluated"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Record the request an evaluation was run on.")
    parser.add_argument("feature", choices=("cv", "jd"))
    when = parser.add_mutually_exclusive_group(required=True)
    when.add_argument("--evaluated-on", type=date.fromisoformat, metavar="YYYY-MM-DD")
    when.add_argument("--baseline", action="store_true", help="the first entry only: no date")
    parser.add_argument("--note", help="what was run; needed with --evaluated-on")
    args = parser.parse_args(argv)
    if args.evaluated_on and not args.note:
        parser.error("--evaluated-on needs --note")
    if args.baseline and args.note:
        parser.error("--baseline takes no --note")
    entries = json.loads(RECORDED.read_text(encoding="utf-8")) if RECORDED.exists() else {}
    if args.baseline and args.feature in entries:
        # Or a change could be recorded as if it needed no evaluation.
        parser.error(f"{args.feature} has an entry already: record with --evaluated-on and --note")

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.test")
    django.setup()
    from evals.fingerprint import fingerprint

    entries[args.feature] = {
        "fingerprint": fingerprint(args.feature),
        "evaluated_on": args.evaluated_on.isoformat() if args.evaluated_on else None,
        "note": args.note or BASELINE_NOTE,
    }
    RECORDED.write_text(json.dumps(entries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{args.feature}: {entries[args.feature]['fingerprint']}")


if __name__ == "__main__":
    main()
