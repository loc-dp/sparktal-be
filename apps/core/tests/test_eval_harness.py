"""The guards of the eval scripts (evals/): data stays outside the repository and its file names off
the terminal, the images are built without the folder, a change is not recorded without a date, and
a paid run needs approval and stops at its cap.

No test sends anything: the scripts are given a fake client, and building a real one fails.
"""

import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
import tarfile
from datetime import date
from pathlib import Path
from typing import Any

import anthropic
import pytest
from django.utils import timezone

from apps.candidates import llm_parsing
from apps.core import documents
from apps.core.testing.claude import FakeClaude, api_error, reply
from apps.jobs import jd_parsing
from evals import config, make_smoke_set, record

PARSING = {"cv": llm_parsing, "jd": jd_parsing}
# Stands for the person's name that the file name of a real CV carries.
NAME = "Sentinel-Person"


@pytest.fixture(autouse=True)
def _nothing_can_be_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(**_: Any) -> None:
        raise AssertionError("a real client was built")

    monkeypatch.setattr(anthropic, "Anthropic", refuse)
    for name in [name for name in os.environ if name.startswith("EVAL_")]:
        monkeypatch.delenv(name)


def test_data_dir_is_the_folder_with_links_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "data")
    monkeypatch.setenv("EVAL_CV_FILES", str(tmp_path / "link"))

    assert config.data_dir("EVAL_CV_FILES") == (tmp_path / "data").resolve()


@pytest.mark.parametrize(
    "value",
    [None, "", str(config.REPO), str(config.REPO / "evals" / "data")],
    ids=["unset", "empty", "the-repository", "inside-it"],
)
def test_data_dir_refuses_no_folder_and_the_repository(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv("EVAL_CV_RUNS", value)

    with pytest.raises(SystemExit, match="EVAL_CV_RUNS"):
        config.data_dir("EVAL_CV_RUNS")


def test_data_dir_refuses_a_link_into_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "link").symlink_to(config.REPO / "evals")
    monkeypatch.setenv("EVAL_JD_RUNS", str(tmp_path / "link" / "new"))

    with pytest.raises(SystemExit, match="inside the repository"):
        config.data_dir("EVAL_JD_RUNS")


def test_data_dir_refuses_the_repository_in_another_case(monkeypatch: pytest.MonkeyPatch) -> None:
    other = config.REPO.parent / config.REPO.name.swapcase()
    if not other.exists():
        pytest.skip("this disk tells the cases apart")
    monkeypatch.setenv("EVAL_JD_FILES", str(other))

    with pytest.raises(SystemExit, match="inside the repository"):
        config.data_dir("EVAL_JD_FILES")


def test_a_baseline_is_a_first_entry_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = tmp_path / "recorded.json"
    monkeypatch.setattr(record, "RECORDED", recorded)

    record.main(["cv", "--baseline"])
    record.main(["jd", "--baseline"])

    first = json.loads(recorded.read_text())
    assert first["cv"]["evaluated_on"] is None
    with pytest.raises(SystemExit):
        record.main(["cv", "--baseline"])
    assert json.loads(recorded.read_text()) == first

    record.main(["cv", "--evaluated-on", "2027-01-05", "--note", "smoke 20 CV/10 JD"])

    after = json.loads(recorded.read_text())
    assert after["jd"] == first["jd"]
    assert after["cv"] == {
        "fingerprint": first["cv"]["fingerprint"],
        "evaluated_on": "2027-01-05",
        "note": "smoke 20 CV/10 JD",
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["cv"],
        ["cv", "--evaluated-on", "2027-01-05"],
        ["cv", "--evaluated-on", "soon", "--note", "x"],
        ["cv", "--baseline", "--note", "x"],
        ["cv", "--baseline", "--evaluated-on", "2027-01-05"],
    ],
)
def test_an_evaluation_needs_a_date_and_a_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    monkeypatch.setattr(record, "RECORDED", tmp_path / "recorded.json")

    with pytest.raises(SystemExit):
        record.main(argv)

    assert not (tmp_path / "recorded.json").exists()


def test_git_archive_leaves_evals_and_ops_out() -> None:
    """Both deploy scripts build the image from `git archive`, which does not read .dockerignore."""
    if not (config.REPO / ".git").exists():
        pytest.skip("not a git checkout")

    def git(*arguments: str) -> bytes:
        command = ["git", "-C", str(config.REPO), *arguments]
        return subprocess.run(command, capture_output=True, check=True).stdout

    tracked = set(git("ls-tree", "-r", "-z", "--name-only", "HEAD").decode().split("\0")) - {""}
    with tarfile.open(fileobj=io.BytesIO(git("archive", "HEAD"))) as tar:
        sent = set(tar.getnames())

    left_out = {path for path in tracked if path.startswith(("evals/", "ops/"))}
    assert {path.split("/")[0] for path in left_out} == {"evals", "ops"}
    assert tracked - sent == left_out  # these two folders, and nothing else


def run_script(
    monkeypatch: pytest.MonkeyPatch, feature: str, *argv: str, name: str = "run.py"
) -> None:
    script = config.REPO / "evals" / feature / name
    monkeypatch.setattr(sys, "argv", [str(script), *argv])
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # the scripts set their own
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        sys.modules.pop("grade", None)  # gold.py imports the grade.py next to it


def short_id(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:8]


def eval_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature: str, names: list[str]
) -> tuple[Path, Path]:
    """The two data folders of one feature; each file's bytes are its name."""
    files, runs = tmp_path / "files", tmp_path / "runs"
    files.mkdir()
    runs.mkdir()
    for name in names:
        (files / name).write_bytes(name.encode())
    texts = {
        name: {"text": f"Document {n}", "kind": "docx", "lang": "en"}
        for n, name in enumerate(names)
    }
    (runs / "texts.json").write_text(json.dumps(texts))
    (runs / "_state.json").write_text(json.dumps({"train_ids": [], "test_ids": names}))
    monkeypatch.setenv(f"EVAL_{feature.upper()}_FILES", str(files))
    monkeypatch.setenv(f"EVAL_{feature.upper()}_RUNS", str(runs))
    monkeypatch.chdir(tmp_path)  # the scripts move to the repository; this moves back
    return files, runs


def fake_run(
    monkeypatch: pytest.MonkeyPatch, settings: Any, feature: str, *steps: Any
) -> "OptionClaude":
    """Approve runs and give `run.py` this client; call again before a second run."""
    monkeypatch.setenv("EVAL_OWNER_APPROVED", "yes")
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_MODEL = settings.JD_PARSE_MODEL = ""  # the script sets one
    claude = OptionClaude(*steps)
    monkeypatch.setattr(PARSING[feature], "_client", lambda: claude)
    return claude


def rows_of(runs: Path, variant: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (runs / variant / "runs.jsonl").read_text().splitlines()]


RUN = ("--model", "claude-haiku-5-5", "--reps", "1", "--workers", "1")
# A million input tokens of Haiku: US$0.10 a call.
DEAR = reply(input_tokens=1_000_000, output_tokens=0)


@pytest.mark.parametrize("feature", sorted(PARSING))
@pytest.mark.parametrize("approval", [None, "", "no", "YES"])
def test_a_run_without_approval_stops_before_the_data_and_the_client(
    monkeypatch: pytest.MonkeyPatch, feature: str, approval: str | None
) -> None:
    if approval is not None:
        monkeypatch.setenv("EVAL_OWNER_APPROVED", approval)
    monkeypatch.setattr(PARSING[feature], "_client", lambda: pytest.fail("a client was built"))

    # No data folder is set: a script that looked for one first would say so instead.
    with pytest.raises(SystemExit, match="EVAL_OWNER_APPROVED"):
        run_script(monkeypatch, feature, "smoke", "--model", "claude-haiku-5-5", "--smoke")


class OptionClaude(FakeClaude):
    """The harness asks the SDK client for retries of its own."""

    options: dict[str, Any]

    def with_options(self, **options: Any) -> "OptionClaude":
        self.options = options
        return self


def smoke_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature: str, names: list[str]
) -> None:
    listed = [hashlib.sha256(name.encode()).hexdigest() for name in names]
    (tmp_path / "smoke_set.json").write_text(json.dumps({feature: listed}))
    monkeypatch.setattr(make_smoke_set, "SMOKE_SET", tmp_path / "smoke_set.json")


@pytest.mark.parametrize("feature", sorted(PARSING))
def test_a_smoke_run_records_every_call_and_stops_at_its_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Any, feature: str
) -> None:
    names = [f"{number}.docx" for number in range(4)]
    _, runs = eval_data(tmp_path, monkeypatch, feature, names)
    smoke_set(tmp_path, monkeypatch, feature, names[1:])
    claude = fake_run(monkeypatch, settings, feature, DEAR)

    # Six workers would launch all three files at once; a smoke run takes one at a time.
    options = ("--model", "claude-haiku-5-5", "--smoke", "--workers", "6")
    with pytest.raises(SystemExit, match="1 of 3 calls were not made"):
        run_script(monkeypatch, feature, "smoke", *options)

    rows = rows_of(runs, "smoke")
    # Three files are listed, one rep each; the second call passes the default cap of US$0.15.
    assert [(row["file"], row["rep"]) for row in rows] == [("1.docx", 0), ("2.docx", 0)]
    assert len(claude.calls) == 2
    for row in rows:
        assert (row["stop_reason"], row["harness_error"]) == ("end_turn", None)
        assert (row["usage"]["input_tokens"], row["cost_usd"]) == (1_000_000, 0.1)
    assert claude.options == {"max_retries": 2}


@pytest.mark.parametrize("feature", sorted(PARSING))
def test_a_failed_call_counts_as_much_as_the_dearest_one_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Any, feature: str
) -> None:
    _, runs = eval_data(tmp_path, monkeypatch, feature, ["1.docx", "2.docx", "3.docx"])
    claude = fake_run(monkeypatch, settings, feature, DEAR, api_error(500))

    with pytest.raises(SystemExit, match="1 of 3 calls were not made"):
        run_script(monkeypatch, feature, "full", *RUN, "--max-usd", "0.15")

    failed = rows_of(runs, "full")[1]
    assert (failed["cost_usd"], failed["assumed_usd"]) == (0, 0.1)
    assert len(claude.calls) == 2


@pytest.mark.parametrize("feature", sorted(PARSING))
def test_a_run_of_failures_reaches_the_cap_and_stays_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Any, feature: str
) -> None:
    _, runs = eval_data(tmp_path, monkeypatch, feature, ["1.docx", "2.docx", "3.docx"])
    claude = fake_run(monkeypatch, settings, feature, api_error(None))

    with pytest.raises(SystemExit, match="2 of 3 calls were not made"):
        run_script(monkeypatch, feature, "full", *RUN, "--max-usd", "0.001")

    [row] = rows_of(runs, "full")
    assert row["cost_usd"] == 0
    assert row["assumed_usd"] >= 0.001
    assert len(claude.calls) == 1

    claude = fake_run(monkeypatch, settings, feature, api_error(None))
    with pytest.raises(SystemExit, match="2 of 2 calls were not made"):
        run_script(monkeypatch, feature, "full", *RUN, "--max-usd", "0.001")

    assert claude.calls == []


def change_prompt(monkeypatch: pytest.MonkeyPatch, feature: str) -> None:
    prompt = PARSING[feature].instructions()
    monkeypatch.setattr(PARSING[feature], "instructions", lambda: f"{prompt} Be brief.")


def change_key_order(monkeypatch: pytest.MonkeyPatch, feature: str) -> None:
    transform = anthropic.transform_schema

    def reordered(source: Any) -> dict[str, Any]:
        out = transform(source)
        return {**out, "properties": dict(reversed(out["properties"].items()))}

    monkeypatch.setattr(documents.anthropic, "transform_schema", reordered)


@pytest.mark.parametrize("change", [change_prompt, change_key_order])
@pytest.mark.parametrize("feature", sorted(PARSING))
def test_a_run_is_resumed_on_another_day_but_not_on_another_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Any, feature: str, change: Any
) -> None:
    _, runs = eval_data(tmp_path, monkeypatch, feature, ["1.docx"])
    monkeypatch.setattr(timezone, "localdate", lambda: date(2027, 1, 4))
    fake_run(monkeypatch, settings, feature, reply())
    run_script(monkeypatch, feature, "full", *RUN)
    monkeypatch.setattr(timezone, "localdate", lambda: date(2027, 1, 5))

    claude = fake_run(monkeypatch, settings, feature, reply())
    run_script(monkeypatch, feature, "full", *RUN)

    assert claude.calls == []  # resumed: nothing left to do

    snapshot = {path.name: path.read_text() for path in (runs / "full").glob("*.*")}
    change(monkeypatch, feature)
    claude = fake_run(monkeypatch, settings, feature, reply())
    with pytest.raises(SystemExit, match="fingerprint changed"):
        run_script(monkeypatch, feature, "full", *RUN)

    assert claude.calls == []
    assert {path.name: path.read_text() for path in (runs / "full").glob("*.*")} == snapshot


@pytest.mark.parametrize("feature", sorted(PARSING))
def test_a_run_prints_ids_and_error_types_and_no_file_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    feature: str,
) -> None:
    names = [f"{NAME}-1.docx", f"{NAME}-2.docx"]
    _, runs = eval_data(tmp_path, monkeypatch, feature, names)
    # An error that quotes the file, as one from the file system does.
    fake_run(monkeypatch, settings, feature, reply(), RuntimeError(f"cannot read {NAME}-2.docx"))

    run_script(monkeypatch, feature, "full", *RUN)

    printed = "".join(capsys.readouterr()) + caplog.text
    assert NAME not in printed
    assert all(short_id(name.encode()) in printed for name in names)
    assert "crash RuntimeError" in printed
    assert "err=RuntimeError" in printed
    failed = rows_of(runs, "full")[1]
    assert failed["file"] == f"{NAME}-2.docx"  # the data folder keeps both
    assert failed["harness_error"] == f"RuntimeError: cannot read {NAME}-2.docx"


@pytest.mark.parametrize("feature", sorted(PARSING))
def test_only_takes_ids_and_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Any, feature: str
) -> None:
    _, runs = eval_data(tmp_path, monkeypatch, feature, ["1.docx", "2.docx", "3.docx"])
    fake_run(monkeypatch, settings, feature, reply())

    run_script(monkeypatch, feature, "full", *RUN, "--only", f"{short_id(b'2.docx')}|3.docx")

    assert [row["file"] for row in rows_of(runs, "full")] == ["2.docx", "3.docx"]


def test_preparing_the_jds_prints_no_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = f"{NAME}.docx"
    eval_data(tmp_path, monkeypatch, "jd", [name])

    run_script(monkeypatch, "jd", name="prep.py")

    printed = "".join(capsys.readouterr())
    assert NAME not in printed
    assert short_id(name.encode()) in printed


def test_merging_the_cv_gold_prints_no_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = f"{NAME}.docx"
    _, runs = eval_data(tmp_path, monkeypatch, "cv", [name])
    (runs / "reference").mkdir()
    (runs / "reference" / "runs.jsonl").write_text("")

    run_script(monkeypatch, "cv", "merge", "reference", name="gold.py")

    printed = "".join(capsys.readouterr())
    assert NAME not in printed
    assert short_id(name.encode()) in printed


def jd_variants(runs: Path, names: list[str]) -> None:
    """Two variants with one read of each file, and a disputed title nobody has answered."""
    for variant in ("a", "b"):
        (runs / variant).mkdir()
        rows = [
            {
                "file": name,
                "rep": 0,
                "outcome": "ok",
                "fields": {"title": variant},
                "raw": None,
                "cost_usd": 0.001,
                "latency_s": 1.0,
                "usage": {"output_tokens": 1},
            }
            for name in names
        ]
        (runs / variant / "runs.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    (runs / "adjudication").mkdir()
    disputed = [{"file": name, "scalars": {"title": {"A": "a"}}, "units": []} for name in names]
    (runs / "adjudication" / "batch_00.json").write_text(json.dumps(disputed))


def test_grading_the_jds_prints_no_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = f"{NAME}.docx"
    _, runs = eval_data(tmp_path, monkeypatch, "jd", [name])
    jd_variants(runs, [name])

    run_script(monkeypatch, "jd", "merge", "a", "b", name="grade.py")
    run_script(monkeypatch, "jd", "score", "a", "b", "--vs", "a", name="grade.py")

    printed = "".join(capsys.readouterr())
    assert NAME not in printed
    assert "unanswered 1" in printed
    assert "worst unit deltas" in printed
    assert printed.count(short_id(name.encode())) >= 2  # the unanswered one, and the worst


def test_an_uncaught_error_shows_its_type_and_no_message(tmp_path: Path) -> None:
    name = f"{NAME}.docx"
    files, runs = tmp_path / "files", tmp_path / "runs"
    files.mkdir()
    runs.mkdir()
    (runs / "texts.json").write_text(json.dumps({name: {"text": "x", "kind": "docx"}}))
    (runs / "_state.json").write_text(json.dumps({"train_ids": [], "test_ids": [name]}))
    (runs / "a").mkdir()
    (runs / "a" / "runs.jsonl").write_text("")  # no read of the file: merge raises KeyError(name)
    env = {key: value for key, value in os.environ.items() if key != "ANTHROPIC_API_KEY"}
    env |= {"EVAL_JD_FILES": str(files), "EVAL_JD_RUNS": str(runs)}

    done = subprocess.run(
        [sys.executable, str(config.REPO / "evals" / "jd" / "grade.py"), "merge", "a"],
        env=env,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 1
    assert "KeyError" in done.stderr
    assert "in merge" in done.stderr
    assert NAME not in done.stdout + done.stderr


def test_a_smoke_set_that_is_not_all_there_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").write_bytes(b"a")
    (tmp_path / "smoke_set.json").write_text(json.dumps({"cv": ["0" * 64]}))
    monkeypatch.setattr(make_smoke_set, "SMOKE_SET", tmp_path / "smoke_set.json")

    with pytest.raises(SystemExit, match="1 of 1"):
        make_smoke_set.smoke_names("cv", tmp_path, ["a"])
