"""Several result files side by side: one column per model, and runs that did not measure the
same thing are flagged, never silently lined up."""

import copy
import json

import pytest
from bench.report import main, render, render_comparison
from bench.run import RunConfig, run_benchmark


@pytest.fixture(scope="module")
def base():
    return run_benchmark(RunConfig(limit=10, repeats=2))


def as_model(results, model, **meta):
    other = copy.deepcopy(results)
    other["meta"]["model"] = model
    other["meta"]["server_models"] = {f"{model}-2026": 40}
    other["meta"].update(meta)
    return other


def test_runs_of_the_same_set_and_commit_line_up(base):
    text = render_comparison([("one.json", as_model(base, "model-one")),
                              ("two.json", as_model(base, "model-two"))])
    assert "NOT LIKE FOR LIKE" not in text
    assert "| System | Rate | model-one | model-two |" in text
    assert "| Comparison | Rate | model-one | model-two |" in text
    assert "| B seen − A | Correct |" in text
    git = base["meta"]["git"]
    commit = f"`{git['commit'][:12]}`" + (" (uncommitted changes)" if git["dirty"] else "")
    digest = base["meta"]["question_set"]["digest"]
    assert (f"| 1 | `one.json` | `model-one` | `model-one-2026` (40) | "
            f"{base['meta']['started_at'][:10]} | {commit} | `{digest}` | 10 of 85 (limit 10) "
            "| 2 | 0 | no |") in text
    assert "DRY RUN** in runs 1 and 2" in text


def test_a_different_question_set_is_flagged_above_the_tables(base):
    other = as_model(base, "model-two")
    other["meta"]["question_set"]["digest"] = "0123456789abcdef"
    text = render_comparison([("one.json", as_model(base, "model-one")),
                              ("two.json", other)])
    banner, tables = text.split("## Runs")
    assert "NOT LIKE FOR LIKE" in banner
    digest = base["meta"]["question_set"]["digest"]
    assert (f"question-set digest: `{digest}` in run 1 (`model-one`); `0123456789abcdef` in "
            "run 2 (`model-two`)") in banner
    assert "commit:" not in banner
    assert "| model-one | model-two |" in tables  # still shown side by side


def test_a_different_commit_or_question_selection_is_flagged(base):
    dirty = as_model(base, "model-two")
    dirty["meta"]["git"] = {"commit": "f" * 40, "dirty": True}
    fewer = as_model(run_benchmark(RunConfig(limit=4)), "model-three")
    text = render_comparison([("one.json", as_model(base, "model-one")),
                              ("two.json", dirty), ("three.json", fewer)])
    banner = text.split("## Runs")[0]
    assert "commit: " in banner
    assert "`ffffffffffff` (uncommitted changes) in run 2 (`model-two`)" in banner
    assert "questions run: 10 of 85 (limit 10) in runs 1 and 2" in banner
    assert "4 of 85 (limit 4) in run 3 (`model-three`)" in banner


def test_a_degraded_run_is_named(base):
    broken = as_model(base, "model-two", degraded=True, failed_calls=2)
    text = render_comparison([("one.json", as_model(base, "model-one")),
                              ("two.json", broken)])
    assert "> **DEGRADED** run 2 (`model-two`)" in text
    assert "| yes (2 failed calls) |" in text


def test_the_same_model_twice_gets_numbered_columns(base):
    text = render_comparison([("a.json", base), ("b.json", base)])
    assert "| offline (run 1) | offline (run 2) |" in text


def test_the_command_line_takes_one_file_or_several(base, tmp_path):
    one, two = tmp_path / "one.json", tmp_path / "two.json"
    one.write_text(json.dumps(as_model(base, "model-one")), encoding="utf-8")
    two.write_text(json.dumps(as_model(base, "model-two")), encoding="utf-8")
    single, both = tmp_path / "single.md", tmp_path / "both.md"
    assert main([str(one), "--out", str(single)]) == 0
    assert single.read_text(encoding="utf-8") == render(as_model(base, "model-one")) + "\n"
    assert main([str(one), str(two), "--out", str(both)]) == 0
    text = both.read_text(encoding="utf-8")
    assert text.startswith("# Wrong-number benchmark: model comparison")
    assert str(tmp_path) not in text  # file names only, never a path
