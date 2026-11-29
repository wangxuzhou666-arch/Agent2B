"""A run journals each question run as it finishes; ``--resume`` finishes a stopped run with the
same result an uninterrupted run gives, and refuses a journal from any other configuration.

Every run here is a dry run (``--provider mock``): no client leaves the process."""

import json

import pytest
from bench.run import Journal, journal_path, main, run_baseline
from bench.score import SCORER_VERSION

LIMIT, REPEATS = 6, 2
UNITS = LIMIT * REPEATS * 2  # question runs: the baseline (A and C) and twotrack (B) each
CLEAN = {"commit": "0123456789abcdef0123456789abcdef01234567", "dirty": False}
# Fields that differ between any two runs, so they are left out of the comparison: wall-clock
# times (meta) and measured latencies (every record and call, the summary's averages).
TIMING = {"started_at", "finished_at", "latency_ms", "latency_ms_avg", "latency_ms_p95"}


class Killed(BaseException):
    """What stops the process: not an Exception, so nothing on the way catches it."""


def dry_run(out, *extra):
    return ["--provider", "mock", "--limit", str(LIMIT), "--repeats", str(REPEATS), "--quiet",
            "--out", str(out), *extra]


def without_timing(value):
    if isinstance(value, dict):
        return {k: without_timing(v) for k, v in value.items() if k not in TIMING}
    if isinstance(value, list):
        return [without_timing(v) for v in value]
    return value


def journal_lines(out):
    return journal_path(out).read_text(encoding="utf-8").splitlines()


def kill_after(monkeypatch, units):
    """Stop the run right after the journal took ``units`` question runs (its header aside)."""
    append = Journal.append
    written = []

    def append_then_stop(self, entry):
        append(self, entry)
        written.append(entry)
        if len(written) == 1 + units:
            raise Killed

    monkeypatch.setattr(Journal, "append", append_then_stop)


@pytest.fixture(autouse=True)
def committed_tree(monkeypatch):
    """The tests run in whatever state the checkout is in; a resume needs a clean commit."""
    monkeypatch.setattr("bench.run.git_info", lambda: dict(CLEAN))


@pytest.fixture(scope="module")
def uninterrupted(tmp_path_factory):
    out = tmp_path_factory.mktemp("whole") / "result.json"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("bench.run.git_info", lambda: dict(CLEAN))
        assert main(dry_run(out)) == 0
    return out


# 3: stopped inside the baseline's first repeat; 9: inside twotrack's, so its repeat is split
# across two worlds
@pytest.mark.parametrize("k", [3, 9])
def test_a_resumed_run_equals_an_uninterrupted_one(k, uninterrupted, tmp_path, monkeypatch,
                                                   capsys):
    out = tmp_path / "result.json"
    with monkeypatch.context() as patch:
        kill_after(patch, k)
        with pytest.raises(Killed):
            main(dry_run(out))
    assert len(journal_lines(out)) == 1 + k and not out.exists()
    # the stop also cut the next line short, as a kill in the middle of a write does
    unfinished = journal_lines(uninterrupted)[1 + k]
    with journal_path(out).open("a", encoding="utf-8") as journal:
        journal.write(unfinished[: len(unfinished) // 2])
    capsys.readouterr()

    assert main(dry_run(out, "--resume")) == 0
    assert "dropped an unfinished last line" in capsys.readouterr().err
    lines = journal_lines(out)
    keys = [(u["system"], u["item_id"], u["repeat"]) for u in map(json.loads, lines[1:])]
    # the second session ran only what the first had not finished
    assert len(lines) == 1 + UNITS and len(set(keys)) == UNITS
    whole = json.loads(uninterrupted.read_text(encoding="utf-8"))
    resumed = json.loads(out.read_text(encoding="utf-8"))
    assert len(resumed["records"]) == len(whole["records"]) == UNITS * 2
    assert without_timing(resumed) == without_timing(whole)


@pytest.mark.parametrize(("change", "named"), [
    (["--model", "another-model"], "model"),
    (["--max-turns", "3"], "settings.max_turns"),
    (["--max-retries", "1"], "settings.max_retries"),
    (["--omit-temperature"], "settings.temperature"),
    (["--fake-seed", "8"], "fake_llm.seed"),
    (["--system", "B"], "systems"),
])
def test_a_journal_is_not_resumed_under_another_configuration(change, named, tmp_path):
    out = tmp_path / "result.json"
    assert main(dry_run(out)) == 0
    with journal_path(out).open("a", encoding="utf-8") as journal:
        journal.write('{"system": "base')  # cut short: a refused resume leaves it too
    before = journal_path(out).read_bytes()
    with pytest.raises(SystemExit) as refused:
        main(dry_run(out, "--resume", *change))
    message = str(refused.value.code)
    assert message.startswith("refusing to resume result.records.jsonl: ")
    assert f"{named} is " in message
    assert journal_path(out).read_bytes() == before  # nothing was added to it


def test_a_journal_scored_by_another_scorer_version_is_not_resumed(tmp_path, monkeypatch):
    out = tmp_path / "result.json"
    assert main(dry_run(out)) == 0
    monkeypatch.setattr("bench.run.SCORER_VERSION", "next")
    with pytest.raises(SystemExit) as refused:
        main(dry_run(out, "--resume"))
    assert (f"scorer_version is {SCORER_VERSION!r} in the journal and 'next' now"
            in str(refused.value.code))


def test_the_journal_holds_the_evidence_the_result_file_holds(uninterrupted):
    def key(record):
        return record["view"], record["item_id"], record["repeat"]

    whole = json.loads(uninterrupted.read_text(encoding="utf-8"))
    journaled = {key(r): r for line in journal_lines(uninterrupted)[1:]
                 for r in json.loads(line)["records"]}
    assert len(journaled) == len(whole["records"])
    for record in whole["records"]:
        assert record["evidence"] and journaled[key(record)]["evidence"] == record["evidence"]


def test_a_journal_is_not_resumed_on_another_question_set(tmp_path):
    out = tmp_path / "result.json"
    assert main(dry_run(out)) == 0
    with pytest.raises(SystemExit) as refused:
        main([*dry_run(out, "--resume"), "--limit", str(LIMIT - 1)])
    assert "question_set.items is " in str(refused.value.code)


def test_a_journal_is_not_resumed_on_another_commit_or_an_unpinned_tree(tmp_path, monkeypatch):
    out = tmp_path / "result.json"
    assert main(dry_run(out)) == 0
    monkeypatch.setattr("bench.run.git_info", lambda: {**CLEAN, "commit": "f" * 40})
    with pytest.raises(SystemExit) as refused:
        main(dry_run(out, "--resume"))
    assert "git.commit is " in str(refused.value.code)
    dirty = tmp_path / "dirty.json"
    monkeypatch.setattr("bench.run.git_info", lambda: {**CLEAN, "dirty": True})
    assert main(dry_run(dirty)) == 0  # a run may start on a dirty tree, as before
    with pytest.raises(SystemExit) as refused:
        main(dry_run(dirty, "--resume"))
    assert "uncommitted changes" in str(refused.value.code)
    assert "git.dirty" not in str(refused.value.code)  # same flag on both sides


def test_resume_and_an_existing_journal_go_together(tmp_path, capsys):
    out = tmp_path / "result.json"
    with pytest.raises(SystemExit) as refused:
        main(dry_run(out, "--resume"))
    assert "there is no result.records.jsonl to finish" in str(refused.value.code)
    assert main(dry_run(out)) == 0
    with pytest.raises(SystemExit) as refused:
        main(dry_run(out))  # a second fresh run must not add to the first one's records
    assert "add --resume to finish it" in str(refused.value.code)
    with pytest.raises(SystemExit) as refused:
        main(["--provider", "mock", "--resume"])
    assert refused.value.code == 2 and "--resume needs --out" in capsys.readouterr().err


def test_a_damaged_line_stops_the_resume(tmp_path):
    out = tmp_path / "result.json"
    assert main(dry_run(out)) == 0
    lines = journal_lines(out)
    lines[3] = lines[3][:-10]  # a complete line (it has its newline) that is not JSON
    journal_path(out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit) as refused:
        main(dry_run(out, "--resume"))
    assert "line 4 is not JSON" in str(refused.value.code)


def test_the_journal_is_scrubbed_like_the_result_file(tmp_path, monkeypatch):
    secret = "bench_sentinel_value_7f3a9c51d2"  # shaped unlike a real key, as test_dry_run's
    monkeypatch.setattr("bench.run.secrets_in_env", lambda: [secret])
    original = run_baseline

    def leaky(*args, **kwargs):
        run = original(*args, **kwargs)
        run.answer += f" key={secret}"
        return run

    monkeypatch.setattr("bench.run.run_baseline", leaky)
    out = tmp_path / "result.json"
    assert main(["--provider", "mock", "--limit", "2", "--system", "A", "--quiet",
                 "--out", str(out)]) == 0
    text = journal_path(out).read_text(encoding="utf-8")
    assert secret not in text and "[REDACTED]" in text
