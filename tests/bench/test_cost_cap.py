"""The cost cap stops a run once the usage its replies reported, at the price table's rate, is
over it: what the run finished stays in the journal, and ``--resume`` with a higher cap finishes
the run. A cap without a price does not start. Each reply's own model is recorded.

Every client is offline: the openai_compat path with the scripted fake (A) and the
mock-equivalent client (B), through the runner's ``client_factory`` seam."""

import json

import pytest
from bench.config import PRICES, estimated_cost, load_prices
from bench.estimate import plan_text
from bench.fake_llm import MockEquivalentClient, ScriptedLLM
from bench.report import render
from bench.run import COST_CAP, RunConfig, journal_path, main, run_benchmark

MODEL = "offline-test"
LIMIT = 3
UNITS = LIMIT * 2  # one baseline and one twotrack question run per question
# dear on purpose, so one question run is over a cent
PRICE = {"input_per_mtok": 1000.0, "output_per_mtok": 2000.0}


@pytest.fixture(autouse=True)
def committed_tree(monkeypatch):
    monkeypatch.setattr("bench.run.git_info", lambda: {"commit": "0" * 40, "dirty": False})


@pytest.fixture
def prices(tmp_path):
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({MODEL: PRICE}), encoding="utf-8")
    return path


def real_run(out, prices, *extra):
    clients = {"A": ScriptedLLM(), "B": MockEquivalentClient()}
    return main(["--provider", "openai_compat", "--model", MODEL, "--confirm", "--quiet",
                 "--limit", str(LIMIT), "--prices", str(prices), "--out", str(out), *extra],
                client_factory=clients.__getitem__)


def journal_units(out):
    lines = journal_path(out).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines[1:]]


def cost_of(unit):
    calls = unit["records"][0]["calls"]
    return (sum(c["prompt_tokens"] for c in calls) * PRICE["input_per_mtok"]
            + sum(c["completion_tokens"] for c in calls) * PRICE["output_per_mtok"]) / 1e6


def test_the_cap_stops_the_run_and_resume_with_a_higher_cap_finishes_it(tmp_path, prices,
                                                                        capsys):
    out = tmp_path / "result.json"
    assert real_run(out, prices, "--max-cost-usd", "0.01") == COST_CAP == 4
    (first,) = journal_units(out)  # the question run that went over is kept: it was paid for
    assert not out.exists()  # a stopped run has no result file
    err = capsys.readouterr().err
    assert f"STOPPED: spent ${cost_of(first):,.4f}, over the --max-cost-usd cap of $0.0100, " \
           f"after 1 of {UNITS} question runs; stopped before baseline " in err
    assert f"The finished question runs are in {journal_path(out).name}" in err
    assert "--resume and a higher --max-cost-usd" in err

    # the cap is for the whole run: resumed under the same cap, nothing more is spent
    assert real_run(out, prices, "--max-cost-usd", "0.01", "--resume") == COST_CAP
    assert len(journal_units(out)) == 1
    assert "after 1 of" in capsys.readouterr().err

    assert real_run(out, prices, "--max-cost-usd", "1000", "--resume") == 0
    units = journal_units(out)
    assert len(units) == UNITS
    assert len({(u["system"], u["item_id"], u["repeat"]) for u in units}) == UNITS
    results = json.loads(out.read_text(encoding="utf-8"))
    assert len(results["records"]) == UNITS * 2 and results["meta"]["degraded"] is False


def test_without_a_cap_the_same_run_goes_to_the_end(tmp_path, prices):
    out = tmp_path / "result.json"
    assert real_run(out, prices) == 0
    assert len(journal_units(out)) == UNITS


def test_a_cap_needs_a_price_for_the_model(tmp_path):
    def no_client(system):
        raise AssertionError("no client may be made")

    out = tmp_path / "result.json"
    with pytest.raises(SystemExit) as refused:
        main(["--provider", "openai_compat", "--model", "unpriced-model", "--confirm",
              "--max-cost-usd", "5", "--out", str(out)], client_factory=no_client)
    assert str(refused.value.code).startswith(
        "--max-cost-usd needs a price for 'unpriced-model'")
    assert not journal_path(out).exists()


@pytest.mark.parametrize("bad", ["0", "-1", "nan", "inf", "five"])
def test_the_cap_must_be_a_positive_amount(bad, capsys):
    with pytest.raises(SystemExit) as refused:
        main(["--max-cost-usd", bad])
    assert refused.value.code == 2
    assert "expected a positive number of US dollars" in capsys.readouterr().err


class Served:
    """Replies as ``inner`` does, naming the model that answered as an endpoint does."""

    def __init__(self, inner, model, fingerprint=None):
        self.inner, self.model, self.fingerprint = inner, model, fingerprint
        self.chat = self
        self.completions = self

    def bind(self, item):
        if hasattr(self.inner, "bind"):
            self.inner.bind(item)

    def create(self, **kwargs):
        reply = self.inner.create(**kwargs)
        reply.model = self.model
        if self.fingerprint:
            reply.system_fingerprint = self.fingerprint
        return reply


def test_each_call_records_the_model_that_answered():
    clients = {"A": Served(ScriptedLLM(), "snapshot-a", "fp_a1"),
               "B": Served(MockEquivalentClient(), "snapshot-b")}
    results = run_benchmark(RunConfig(provider="openai_compat", model=MODEL, limit=LIMIT,
                                      client_factory=clients.__getitem__))
    calls = {view: [c for r in results["records"] if r["view"] == view for c in r["calls"]]
             for view in ("A", "C", "B_seen")}
    assert {(c["model"], c["system_fingerprint"]) for c in calls["A"]} == {("snapshot-a",
                                                                           "fp_a1")}
    assert {(c["model"], c["system_fingerprint"]) for c in calls["B_seen"]} == {("snapshot-b",
                                                                                None)}
    meta = results["meta"]
    assert meta["model"] == MODEL  # the id asked for stays as it was
    # each call once: C carries A's calls and B_text B_seen's
    assert meta["server_models"] == {"snapshot-a": len(calls["A"]),
                                     "snapshot-b": len(calls["B_seen"])}
    assert (f"- Model named in the replies: `snapshot-a` ({len(calls['A'])} calls), "
            f"`snapshot-b` ({len(calls['B_seen'])} calls)") in render(results)


def test_the_price_table_holds_the_two_claude_models():
    assert PRICES["claude-haiku-5-5"] == {"input_per_mtok": 0.10, "output_per_mtok": 0.50}
    assert PRICES["claude-sonnet-5-5"] == {"input_per_mtok": 2.00, "output_per_mtok": 10.00}
    table = load_prices(None)
    assert estimated_cost(table, "claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(0.6)
    assert estimated_cost(table, "claude-sonnet-5-5", 2_000_000, 100_000) == pytest.approx(5.0)
    plan = plan_text(RunConfig(provider="openai_compat", model="claude-haiku-5-5", limit=2,
                               max_cost_usd=5.0, prices=table))
    assert "Cost cap: $5.00 (--max-cost-usd)." in plan and "n/a" not in plan
