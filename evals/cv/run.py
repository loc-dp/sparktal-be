"""Run every test CV through the production read_fields() path on one model, R reps each.

usage (from sparktal-be; see evals/README.md, paid: needs the owner's approval):
  EVAL_OWNER_APPROVED=yes uv run python evals/cv/run.py <variant> \
      --model claude-haiku-5-5 [--reps 2] [--workers 6] [--effort medium] [--only "<id>|<id>"]
      [--smoke] [--max-usd 1.5]

Appends one row per (file, rep) to <variant>/runs.jsonl as each call finishes, and re-running the
same command resumes: pairs already in runs.jsonl are skipped. The prompt in force is snapshotted
to <variant>/prompt.txt, both under EVAL_CV_RUNS. Grading is separate (grade.py), so a gate
change never needs a new call.
"""

import argparse
import hashlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from evals import config  # noqa: E402
from evals.console import file_id, hide_error_messages  # noqa: E402
from evals.make_smoke_set import smoke_names  # noqa: E402

PRICES = {"claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
# A high guess at one call's input, for a failed call before any call has been priced.
UNPRICED_INPUT_TOKENS = 50_000
hide_error_messages()

parser = argparse.ArgumentParser()
parser.add_argument("variant")
parser.add_argument("--model", required=True)
parser.add_argument("--reps", type=int, default=2)
parser.add_argument("--workers", type=int, default=6)
parser.add_argument("--effort")
parser.add_argument("--thinking", choices=["disabled"])
parser.add_argument("--only")
parser.add_argument("--smoke", action="store_true", help="smoke set only, 1 rep, 1 worker, cap $0.15")
parser.add_argument("--max-usd", type=float, help="launch no call past this; calls in flight finish")
args = parser.parse_args()
# Every call is paid for: without approval nothing is read and no client is built.
config.require_approval()
if args.smoke:
    args.reps = args.workers = 1
if args.max_usd is None:
    args.max_usd = 0.15 if args.smoke else 1.5

ROOT = config.data_dir("EVAL_CV_RUNS")
FOLDER = config.data_dir("EVAL_CV_FILES")
os.chdir(BACKEND)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402

from apps.candidates import llm_parsing  # noqa: E402
from apps.candidates.tasks import UnreadableCvError, read_fields  # noqa: E402

from evals.fingerprint import TODAY  # noqa: E402
from evals.fingerprint import fingerprint as request_fingerprint  # noqa: E402

settings.CV_PARSE_MODEL = args.model
if args.effort:
    llm_parsing.OUTPUT_CONFIG = {"effort": args.effort}

variant = ROOT / args.variant
variant.mkdir(parents=True, exist_ok=True)
prompt = llm_parsing.instructions()
schema = json.dumps(llm_parsing.ParsedCv.model_json_schema(), sort_keys=True)
fingerprint = {
    "model": args.model,
    "effort": llm_parsing.OUTPUT_CONFIG.get("effort"),
    "max_tokens": llm_parsing.MAX_OUTPUT_TOKENS,
    **({"thinking": args.thinking} if args.thinking else {}),
    # The date in the prompt changes daily; everything else must match to resume.
    "prompt_sha": hashlib.sha256(TODAY.sub("Today is <date>", prompt).encode()).hexdigest()[:12],
    "schema_sha": hashlib.sha256(schema.encode()).hexdigest()[:12],
    # The whole request: the order of the schema's keys and the PDF branch too.
    "request": request_fingerprint("cv"),
}
fp_path = variant / "fingerprint.json"
if fp_path.exists() and json.loads(fp_path.read_text()) != fingerprint:
    sys.exit(f"fingerprint changed: {fp_path.read_text()} -> {fingerprint}; use a new variant dir")
fp_path.write_text(json.dumps(fingerprint, indent=1))
(variant / "prompt.txt").write_text(prompt, encoding="utf-8")
(variant / "schema.json").write_text(schema, encoding="utf-8")

texts = json.loads((ROOT / "texts.json").read_text(encoding="utf-8"))
runs_path = variant / "runs.jsonl"
done = set()
spent = highest = 0.0
if runs_path.exists():
    for line in runs_path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        done.add((row["file"], row["rep"]))
        spent += (row.get("cost_usd") or 0.0) + (row.get("assumed_usd") or 0.0)
        highest = max(highest, row.get("cost_usd") or 0.0)

local = threading.local()
real_client = llm_parsing._client
lock = threading.Lock()


class Messages:
    def __init__(self, inner):
        self.inner = inner

    def create(self, **kwargs):
        local.sent = True
        if args.thinking:
            kwargs["thinking"] = {"type": args.thinking}
        try:
            response = self.inner.create(**kwargs)
        except Exception as error:  # recorded, then read_with_claude handles it as production does
            local.error = f"{type(error).__name__}: {str(error)[:300]}"
            raise
        usage = response.usage
        local.response = {
            "model": response.model,
            "stop_reason": response.stop_reason,
            "blocks": [block.type for block in response.content],
            "thinking": "".join(
                getattr(block, "thinking", "") or "" for block in response.content
                if block.type == "thinking"
            ),
            "request_id": response._request_id,
            "usage": {
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_creation_input_tokens": usage.cache_creation_input_tokens or 0,
                "cache_read_input_tokens": usage.cache_read_input_tokens or 0,
            },
        }
        return response


class Client:
    def __init__(self, inner):
        self.messages = Messages(inner.messages)


# Production has no SDK retries, as Celery retries a parse; the harness has no Celery.
llm_parsing._client = lambda: Client(real_client().with_options(max_retries=2))


def cost(model: str, usage: dict) -> float:
    price_in, price_out = PRICES.get(model, PRICES["claude-sonnet-5-5"])
    return (usage["input_tokens"] * price_in + usage["output_tokens"] * price_out) / 1e6


def run(name: str, rep: int) -> dict:
    local.response = local.error = None
    local.sent = False
    path = FOLDER / name
    data = path.read_bytes()
    text = texts[name]["text"]
    started = time.monotonic()
    raw = fields = None
    try:
        fields, claude = read_fields(data, name, text)
        raw = claude.fields if claude else None
        outcome = "claude" if raw else "rules"
    except UnreadableCvError as error:
        raw = error.claude.fields if error.claude else None
        outcome = "not_cv" if raw is not None and raw.get("is_cv") is False else "unreadable"
    except Exception as error:  # noqa: BLE001
        outcome = f"crash {type(error).__name__}: {error}"
    api = local.response or {}
    usage = api.get("usage") or {"input_tokens": 0, "output_tokens": 0}
    served = api.get("model") or args.model
    return {
        "file": name,
        "rep": rep,
        "requested_model": args.model,
        "model": served,
        "effort": fingerprint["effort"],
        "outcome": outcome,
        "harness_error": local.error,
        "stop_reason": api.get("stop_reason"),
        "blocks": api.get("blocks"),
        "thinking": api.get("thinking"),
        "request_id": api.get("request_id"),
        "usage": usage,
        "cost_usd": round(cost(served, usage), 6),
        "unpriced": local.sent and not api,
        "latency_s": round(time.monotonic() - started, 2),
        "raw": raw,
        "fields": fields,
    }


names = sorted(texts)
if args.smoke:
    names = smoke_names("cv", FOLDER, names)
ids = {name: file_id(FOLDER / name) for name in names}
if args.only:
    wanted = set(args.only.split("|"))
    names = [n for n in names if n in wanted or ids[n] in wanted]
todo = [(n, r) for r in range(args.reps) for n in names if (n, r) not in done]
print(
    f"variant={args.variant} {fingerprint} files={len(names)} reps={args.reps} "
    f"todo={len(todo)} already_spent=${spent:.3f} cap=${args.max_usd}",
    flush=True,
)
guess = cost(
    args.model, {"input_tokens": UNPRICED_INPUT_TOKENS, "output_tokens": llm_parsing.MAX_OUTPUT_TOKENS}
)
finished = 0
stopped = False
with runs_path.open("a", encoding="utf-8") as sink, ThreadPoolExecutor(args.workers) as pool:
    futures = {}
    queue = iter(todo)

    def submit_next() -> None:
        global stopped
        if stopped:
            return
        item = next(queue, None)
        if item is None:
            return
        if spent >= args.max_usd:
            stopped = True
            print(f"cap reached at ${spent:.3f}; stopping", flush=True)
            return
        futures[pool.submit(run, *item)] = item

    for _ in range(args.workers):
        submit_next()
    while futures:
        for future in as_completed(list(futures)):
            futures.pop(future)
            row = future.result()
            # A call that came back without its usage may still be billed.
            if row.pop("unpriced"):
                row["assumed_usd"] = round(highest or guess, 6)
            highest = max(highest, row["cost_usd"])
            with lock:
                sink.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                sink.flush()
                spent += row["cost_usd"] + row.get("assumed_usd", 0.0)
                finished += 1
            print(
                f"[{finished}/{len(todo)}] {row['outcome'].split(':')[0]:<10} {row['latency_s']:>5}s "
                f"model={row['model']} stop={row['stop_reason']} "
                f"in={row['usage']['input_tokens']} out={row['usage']['output_tokens']} "
                f"${spent:.3f} err={(row['harness_error'] or '').split(':')[0]} {ids[row['file']]}",
                flush=True,
            )
            submit_next()
            break
print(f"done: {finished} rows this run, total spent in {args.variant} ${spent:.3f}", flush=True)
if finished < len(todo):
    sys.exit(f"stopped by the cap: {len(todo) - finished} of {len(todo)} calls were not made")
