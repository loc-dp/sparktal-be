# Parse evals

How the CV and JD parsers are measured, and the check that stops a prompt or schema from changing
without a measurement. Nothing here runs in the product.

## The rule: ask before every paid run

`run.py` calls the Anthropic API and costs money. Run it only after the owner has said yes to that
run, then put `EVAL_OWNER_APPROVED=yes` in front of that one command. Never export it and never
write it to `.env`. A yes covers one run: do not tune and run again without a new one. Every other
command here is local and free.

## Data stays outside the repository

The files are real people's CVs and real companies' job descriptions. They, their text, the model's
replies and the gold answers live in folders outside the repository, named by four variables. A
script refuses a folder inside the repository.

| Variable | Folder |
| --- | --- |
| `EVAL_CV_FILES` | the CV files |
| `EVAL_CV_RUNS` | `texts.json`, `_state.json` (train and test split), `gold.json`, one folder per variant |
| `EVAL_JD_FILES` | the JD files |
| `EVAL_JD_RUNS` | the same for JDs |

Only `smoke_set.json` (hashes of file bytes) and `recorded.json` (hashes of requests) are kept here.
Both deploy scripts build the image from `git archive`, which leaves `evals/` out
(`.gitattributes`).

All commands run from `sparktal-be`. `run.py` uses the dev settings, so the key comes from there.
The prices its cap counts with are written in each `run.py` (`PRICES`), not read from settings:
change them there when a price changes.

## No file name on the terminal

The file name of a CV carries a person's name, and what is printed ends up in transcripts and logs.
So the scripts print an id instead: the first 8 hex of the SHA-256 of the file's bytes, which is the
start of its hash in `smoke_set.json`. For a file that cannot be read it is `name-` and the first 8
hex of the SHA-256 of its name. `--only` takes these ids as well as names. A failed call shows the
type of its error only; the message is in `runs.jsonl`. An uncaught error prints its traceback
without the message. The files in the data folders keep the names.

## After a prompt or schema change

`apps/core/tests/test_eval_fingerprint.py` fails when the request to Claude changes, for a document
that goes as text or as a PDF: the prompt, the schema and the order of its keys, the effort,
`max_tokens`, the document limits or the way the PDF is attached. It does not watch how text is
taken out of a file or how a long PDF is cut: `apps/core/tests/test_documents.py` covers those.
Then:

1. Get the owner's approval.
2. Run the smoke set: 20 CVs and 10 JDs, one rep each, one call at a time, about US$0.06 in all,
   with a cap of US$0.15 per feature (see "The cap"). After a second change on one day, use a new
   name, such as `smoke-<YYYYMMDD>-2`.

   ```
   EVAL_OWNER_APPROVED=yes uv run python evals/cv/run.py smoke-<YYYYMMDD> --model claude-haiku-5-5 --smoke
   uv run python evals/cv/grade.py --vs baseline smoke-<YYYYMMDD>
   EVAL_OWNER_APPROVED=yes uv run python evals/jd/run.py smoke-<YYYYMMDD> --model claude-haiku-5-5 --smoke
   uv run python evals/jd/grade.py score haiku-low smoke-<YYYYMMDD> --vs haiku-low
   ```

3. It passes when both runs exited 0, their `runs.jsonl` hold 20 (CV) and 10 (JD) rows, every row
   ended with `end_turn` and no harness error, and these paired figures hold:
   - CV: "strict full_name/email/phone: test cases worse than ref" are all 0.0, and `field_acc` in
     the `test vs ref` column is not below -0.030.
   - JD: under `== test`, the `smoke-<YYYYMMDD> - haiku-low` lines for `unit_acc` and `scalar_acc`
     are not below -0.0300.

   The other columns and lines set the 20 or 10 smoke files against every test file: they do not
   decide.
4. On a pass, record it and commit `recorded.json`. On a fail, stop and report the numbers.

   ```
   uv run python -m evals.record cv --evaluated-on <YYYY-MM-DD> --note "smoke 20 CV/10 JD"
   uv run python -m evals.record jd --evaluated-on <YYYY-MM-DD> --note "smoke 20 CV/10 JD"
   ```

`uv run python -m evals.record <cv|jd> --baseline` writes a feature's first entry, with no date. It
is refused once the feature has one.

## The cap

`--max-usd` (US$0.15 with `--smoke`, else 1.5 for CVs and 2.0 for JDs) stops new calls only, so a
run can end over it by the calls already in flight: one with `--smoke` (less than US$0.01 on Haiku),
otherwise up to `--workers` (6). A call that came back without its usage is counted at the dearest
call of the run so far, or at a high guess before there is one (`assumed_usd` in its row). The SDK
tries a call up to three times; it is counted once. A run that the cap stopped exits with a failing
status and says how many calls were not made.

## A full evaluation

Only for a model or prompt decision, and it costs much more than the smoke set.

```
# Text layer of every file, and the split (drawn once).
uv run python evals/cv/prep.py
uv run python evals/jd/prep.py

# Paid. Re-running a command resumes it, unless the request, the model or a setting has changed:
# then use a new variant name. --only "<id>|<id>" reads just those files.
EVAL_OWNER_APPROVED=yes uv run python evals/cv/run.py <variant> --model <model> [--reps 2] [--max-usd 1.5]
EVAL_OWNER_APPROVED=yes uv run python evals/jd/run.py <variant> --model <model> [--reps 3] [--max-usd 2.0]

# CV gold: the reference's answers, every disagreement adjudicated blind.
uv run python evals/cv/gold.py disputes <reference> <variant>
uv run python evals/cv/gold.py merge <reference>
uv run python evals/cv/grade.py --vs <reference> <variant>

# JD gold: what the variants agree on, plus the adjudicated rest.
uv run python evals/jd/grade.py disputes <reference> <variant>
uv run python evals/jd/grade.py merge <reference> <variant>
uv run python evals/jd/grade.py score <reference> <variant> --vs <reference>
```

`REGRADE=1` in front of a JD `grade.py` command grades the stored replies with today's gate (the CV
`grade.py` always does).

## The smoke set

`uv run python -m evals.make_smoke_set` (local, free) takes the test split of each `_state.json`,
hashes the files and keeps the 20 smallest CV hashes and 10 JD hashes. Draw it again only when the
data changes: results compare only on the same files. A smoke run stops if a listed file is missing.

## Older copies outside git

`test-cvs-runs/scripts/run_cv_batch.py` and the `scripts/` folders these files were copied from wrap
`messages.parse`, which the product no longer calls. A run of one now fails on every file before
anything is sent, so it spends nothing and measures nothing: use the scripts here.
