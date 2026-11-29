"""Run the benchmark and write one result file.

Dry run (no network, scripted fake for A/C, zero-key mock for B)::

    uv run python -m bench.run --system all --provider mock

Real run (only after the budget is approved; refuses to start without ``--confirm``)::

    TWOTRACK_LLM_BASE_URL=... TWOTRACK_LLM_API_KEY=... \\
        uv run python -m bench.run --system all --provider openai_compat \\
        --model <model id> --repeats 3 --confirm

The API key is read from ``TWOTRACK_LLM_API_KEY`` only (never a flag, so it stays out of shell
history), is never written to disk or printed, and the result file is scrubbed for it before
it is written. Result files record the endpoint host, never the full URL.

Temperature: every call at 0 by default. ``--no-temperature-pin`` keeps each system's own
(twotrack's per-call values, the endpoint's default for the baseline); ``--omit-temperature``
sends none at all, for models that reject a non-default temperature. twotrack gets either
through its provider's ``temperature`` setting, the one ``TWOTRACK_LLM_TEMPERATURE`` sets in a
deployment.

Timeouts: ``--timeout`` (every call but twotrack's routing opinion: the baseline's turns,
twotrack's narration) and ``--route-timeout`` default to ``TWOTRACK_LLM_TIMEOUT_SECONDS`` and
``TWOTRACK_LLM_ROUTE_TIMEOUT_SECONDS``, checked as the server checks them; unset, 60 s and the
product's 10 s.

A model call that fails (an HTTP error, a timeout, an unparseable reply) degrades the run: the
answers that needed it fell back, so its numbers are not a clean result. The result file says
so (``meta.degraded``, ``meta.failed_calls``), the report opens with a banner, and the exit code
is 3.

Each question run (one system, one question, one repeat) is appended to a journal next to the
result file as soon as it finishes (``run.json`` -> ``run.records.jsonl``). A run that stopped
is finished by the same command with ``--resume``: the journal's identity (``run_identity``)
must match this run's, the question runs it holds are skipped, and the result file is built
from it the way an uninterrupted run's is.

A call that fails with a 429, a 5xx, a timeout or a connection error is retried (``--max-retries``,
default 3; ``bench/metering.py``). One that then succeeds did not make its answer fall back, so
it does not degrade the run; every retry is on its call's record and counted in
``meta.retries``. A call that still fails degrades the run as above.

``--max-cost-usd`` caps the spend: after each question run, the tokens every reply reported
are priced at the model id's entry in the price table, and once the total is over the cap the
run stops (exit code 4) with everything it finished in the journal; ``--resume`` with a higher
cap goes on. With a cap, a model id that has no price does not start.

Exit codes: 0 a clean run; 1 a setting is missing or malformed, or a resume is refused; 2 bad
arguments, or a real run without ``--confirm`` (nothing was called); 3 a degraded run; 4
stopped by the cost cap.
"""

import argparse
import dataclasses
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from twotrack.providers import LLM_ROUTE_TIMEOUT_ENV, LLM_TIMEOUT_ENV, MIN_TIMEOUT_SECONDS
from twotrack.providers.mock import MockProvider
from twotrack.providers.openai_compat import OpenAICompatProvider
from twotrack.settings import OMIT_TEMPERATURE, SettingsError, _number

from . import HARNESS_VERSION
from .baseline import run_baseline
from .config import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_MAX_TURNS,
    DEFAULT_ROUTE_TIMEOUT,
    DEFAULT_TIMEOUT,
    RNG_SEED,
    SCALE,
    TODAY,
    estimated_cost,
    load_prices,
)
from .evidence import (
    baseline_evidence,
    digest,
    evidence_of,
    stored,
    twotrack_evidence,
    view_of,
)
from .fake_llm import MODES, ScriptedLLM
from .metering import MeteredClient
from .questions import CATEGORIES, Item, build_questions, composition, question_digest
from .score import SCORER_VERSION, View, score, summarize
from .systems import (
    ablate,
    baseline_detail,
    make_engine,
    model_errors_of,
    routed_ok,
    run_twotrack,
    tool_hit,
    twotrack_detail,
)
from .world import World, build_world, data_digest

RESULTS_DIR = Path(__file__).resolve().parent / "results"
REPO_ROOT = Path(__file__).resolve().parents[1]
KEY_ENV = "TWOTRACK_LLM_API_KEY"
MODEL_ENV = "TWOTRACK_LLM_MODEL"
BASE_URL_ENV = "TWOTRACK_LLM_BASE_URL"
OFFLINE_MODEL = "offline"
SYSTEMS = ("A", "B", "C")
REFUSED = 2  # exit code when a real run is requested without --confirm
DEGRADED = 3  # exit code when a model call failed: the run finished but is not a clean result
COST_CAP = 4  # exit code when the run stopped at --max-cost-usd: finished work is in the journal


@dataclass
class RunConfig:
    systems: tuple[str, ...] = SYSTEMS
    provider: str = "mock"
    model: str = OFFLINE_MODEL
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)  # never serialized
    limit: int | None = None
    ids: tuple[str, ...] = ()
    category: str | None = None
    lang: str | None = None
    repeats: int = 1
    max_turns: int = DEFAULT_MAX_TURNS
    max_retries: int = DEFAULT_MAX_RETRIES  # per model call; see bench/metering.py
    max_cost_usd: float | None = None  # stop once the calls cost more (needs a price entry)
    timeout: float = DEFAULT_TIMEOUT  # every call but twotrack's routing opinion
    route_timeout: float = DEFAULT_ROUTE_TIMEOUT  # twotrack's routing opinion
    pin_temperature: float | None = 0.0  # None: each system's own
    omit_temperature: bool = False  # no temperature in any request (wins over the pin)
    route_json_mode: bool = True
    allow_open_task: bool = False
    fake_rate: float = 0.25
    fake_mode: str = "append"
    fake_seed: int = 7
    mock_hallucinated_number: float | None = None
    prices: dict[str, dict[str, float | None]] = field(default_factory=dict)
    # tests inject offline clients for the openai_compat path: system name -> client
    client_factory: Callable[[str], Any] | None = field(default=None, repr=False)
    # and a sleep and a clock, so a retry's wait is measured without waiting
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)
    clock: Callable[[], float] = field(default=time.perf_counter, repr=False)


# ---------------------------------------------------------------- helpers


def endpoint_host(base_url: str | None, provider: str) -> str:
    if provider == "mock":
        return "offline"
    if not base_url:
        return "(sdk default)"
    return urlsplit(base_url).hostname or "(unparsed)"


def git_info() -> dict[str, Any]:
    def git(*args: str) -> str | None:
        try:
            out = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True,
                                 text=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout.strip() if out.returncode == 0 else None

    commit = git("rev-parse", "HEAD")
    status = git("status", "--porcelain")
    return {"commit": commit or "unknown", "dirty": bool(status) if status is not None else None}


def select_items(items: list[Item], config: RunConfig) -> list[Item]:
    chosen = [i for i in items
              if (not config.ids or i.id in config.ids)
              and (config.category is None or i.category == config.category)
              and (config.lang is None or i.lang == config.lang)]
    return chosen[:config.limit] if config.limit else chosen


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def baseline_temperature(config: RunConfig) -> float | None:
    """What the baseline sends: a number, or None for no temperature (the endpoint's default)."""
    return None if config.omit_temperature else config.pin_temperature


def twotrack_temperature(config: RunConfig) -> float | str | None:
    """twotrack's provider setting: one number for every call, None for each call's own,
    ``"omit"`` for none at all (``OpenAICompatProvider(temperature=...)``)."""
    return OMIT_TEMPERATURE if config.omit_temperature else config.pin_temperature


def temperature_label(config: RunConfig) -> float | str:
    if config.omit_temperature:
        return "omitted"
    return config.pin_temperature if config.pin_temperature is not None else "provider defaults"


def failure_kinds(failures: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Failed calls grouped by system, call, error class and HTTP status, most frequent first."""
    counts = Counter((f["system"], f["call"], f["error"], f.get("http_status")) for f in failures)
    ordered = sorted(counts.items(), key=lambda kv: (kv[0][0], -kv[1], kv[0][1], kv[0][2],
                                                     str(kv[0][3])))
    return [{"system": system, "call": call, "error": error, "http_status": status, "count": n}
            for (system, call, error, status), n in ordered]


def _tokens(calls: list[dict[str, Any]], shared_with: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "prompt": sum(c["prompt_tokens"] or 0 for c in calls),
        "completion": sum(c["completion_tokens"] or 0 for c in calls),
        "estimated": any(c["estimated"] for c in calls)}
    if shared_with:
        out["shared_with"] = shared_with
    return out


def _record(view: str, item: Item, repeat: int, shown: View, result: Any, *,
            latency_ms: float | None, calls: list[dict[str, Any]], error: str | None,
            detail: dict[str, Any], evidence: dict[str, Any], routed: bool | None = None,
            hit: bool | None = None, shared_with: str | None = None,
            model_errors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One view's answer to one question in one repeat. ``evidence`` is what it was scored
    from (``bench.evidence``), or ``{"shared_with": <view>}`` when another record of the same
    question run holds it."""
    record = {"view": view, "system": view[0], "item_id": item.id, "repeat": repeat,
              "category": item.category, "lang": item.lang, "answerable": item.answerable,
              "tags": list(item.tags), "question": item.text, "answer": shown.text,
              "score": result.model_dump(mode="json"), "latency_ms": latency_ms,
              "tokens": _tokens(calls, shared_with), "calls": calls, "error": error,
              "routed_ok": routed, "tool_hit": hit, "detail": detail, "evidence": evidence}
    if model_errors:  # only when a call failed, as twotrack's trace lists them
        record["model_errors"] = model_errors
    return record


def _real_client(config: RunConfig) -> Any:
    from openai import OpenAI

    # the SDK retries nothing: MeteredClient does, so that every retry is on the record
    return OpenAI(base_url=config.base_url, api_key=config.api_key or "unused",
                  timeout=config.timeout, max_retries=0)


def _metered(config: RunConfig, client: Any) -> MeteredClient:
    # pin_temperature=None: each system sends its own temperature
    return MeteredClient(client, pin_temperature=None, max_retries=config.max_retries,
                         sleep=config.sleep, clock=config.clock)


def _latency(wall_ms: float, calls: list[dict[str, Any]]) -> float:
    """A question's wall time without its calls' retries (the failed attempts and the waits
    between them): the time it took with each call's last attempt alone."""
    return round(wall_ms - sum(call["retry_ms"] for call in calls), 1)


def _client(config: RunConfig, system: str) -> Any:
    if config.client_factory is not None:
        return config.client_factory(system)
    if config.provider == "mock":
        return ScriptedLLM(hallucination_rate=config.fake_rate, mode=config.fake_mode,
                           seed=config.fake_seed)
    return _real_client(config)


# ---------------------------------------------------------------- systems


# A question run: one system ("baseline" for A and C, "twotrack" for B) on one question in one
# repeat. ``finish`` gets each as a dict: the records it scored, its failed model calls (each
# once, though C's records carry A's calls and B_text's B_seen's) and the data digests of its
# world before the repeat and after this question.
Finish = Callable[[dict[str, Any]], None]


def _unit(system: str, item: Item, repeat: int, records: list[dict[str, Any]],
          failures: list[dict[str, Any]], before: str, world: World) -> dict[str, Any]:
    return {"system": system, "item_id": item.id, "repeat": repeat, "records": records,
            "failures": failures, "data": {"before": before, "after": data_digest(world)}}


def _key(unit: Mapping[str, Any]) -> tuple[str, str, int]:
    return unit["system"], unit["item_id"], unit["repeat"]


def run_baseline_system(config: RunConfig, items: list[Item], repeat: int,
                        finish: Finish) -> None:
    """A and C over one repeat's items."""
    world = build_world()
    before = data_digest(world)
    raw = _client(config, "A")
    metered = _metered(config, raw)
    try:
        for item in items:
            if hasattr(raw, "bind"):
                raw.bind(item)  # the scripted fake is told which item it is playing
            run = run_baseline(metered, config.model, item.text, world,
                               max_turns=config.max_turns, timeout=config.timeout,
                               temperature=baseline_temperature(config), clock=config.clock)
            calls = [c.as_dict() for c in metered.take()]
            latency = _latency(run.latency_ms, calls)
            # scored from the evidence as the record stores it, as a re-score reads it
            stored_evidence = stored(baseline_evidence(run))
            evidence = evidence_of(stored_evidence)
            hit = tool_hit(item, run)
            records = []
            if "A" in config.systems:
                shown = view_of("A", run.answer, stored_evidence)
                records.append(_record("A", item, repeat, shown, score(item, shown, evidence),
                                       latency_ms=latency, calls=calls, error=run.error,
                                       detail=baseline_detail(run),
                                       evidence=stored_evidence, hit=hit,
                                       model_errors=run.failures))
            if "C" in config.systems:
                ablation = ablate(run)
                shown = view_of("C", ablation.answer, stored_evidence)
                shared = "A" if "A" in config.systems else None
                records.append(_record(
                    "C", item, repeat, shown, score(item, shown, evidence),
                    latency_ms=latency, calls=calls, error=run.error,
                    detail={"stripped": ablation.stripped,
                            "allowed_numbers": ablation.allowed_count},
                    evidence={"shared_with": shared} if shared else stored_evidence,
                    hit=hit, shared_with=shared, model_errors=run.failures))
            finish(_unit("baseline", item, repeat, records,
                         [{"system": "A", **f} for f in run.failures], before, world))
    finally:
        world.close()


def run_twotrack_system(config: RunConfig, items: list[Item], repeat: int,
                        finish: Finish) -> None:
    """B over one repeat's items, scored twice (B_seen, B_text)."""
    world = build_world()
    before = data_digest(world)
    metered = None
    if config.provider == "mock":  # the product's own zero-key provider, never a fake client
        provider: Any = MockProvider(hallucinated_number=config.mock_hallucinated_number)
    else:
        # temperature and timeouts through the provider's own settings, as a deployment sets them
        metered = _metered(config, _client(config, "B"))
        provider = OpenAICompatProvider(model=config.model, client=metered,
                                        timeout=config.timeout,
                                        route_timeout=config.route_timeout,
                                        temperature=twotrack_temperature(config),
                                        json_mode=config.route_json_mode)
    engine = make_engine(world, provider, allow_open_task=config.allow_open_task)
    try:
        for item in items:
            run = run_twotrack(engine, world, item.text, clock=config.clock)
            calls = [c.as_dict() for c in metered.take()] if metered else []
            errors = model_errors_of(run.response)
            stored_evidence = stored(twotrack_evidence(run.response))
            evidence = evidence_of(stored_evidence)
            answer = run.response.answer if run.response is not None else ""
            detail = {**twotrack_detail(run.response),
                      "routed_strict": routed_ok(item, run.response, strict=True),
                      "result_digest": digest(stored_evidence["result"])}
            routed = routed_ok(item, run.response)
            records = []
            for name in ("B_seen", "B_text"):
                shown = view_of(name, answer, stored_evidence)
                records.append(_record(
                    name, item, repeat, shown, score(item, shown, evidence),
                    latency_ms=_latency(run.latency_ms, calls), calls=calls, error=run.error,
                    detail=detail, routed=routed, model_errors=errors,
                    evidence=(stored_evidence if name == "B_seen"
                              else {"shared_with": "B_seen"})))
            finish(_unit("twotrack", item, repeat, records,
                         [{"system": "B", **e} for e in errors], before, world))
    finally:
        world.close()


RUNNERS: dict[str, Callable[[RunConfig, list[Item], int, Finish], None]] = {
    "baseline": run_baseline_system, "twotrack": run_twotrack_system}


def run_order(config: RunConfig) -> list[str]:
    """The systems of one repeat, in the order they run: the baseline (A, and C from its
    answers), then twotrack (B)."""
    wanted = set(config.systems)
    return [system for system, views in (("baseline", {"A", "C"}), ("twotrack", {"B"}))
            if views & wanted]


def settings_of(config: RunConfig) -> dict[str, Any]:
    return {"max_turns": config.max_turns,
            "max_retries": config.max_retries,
            # every call but twotrack's routing opinion: the baseline's turns and twotrack's
            # narration (and chat and agent steps)
            "timeout_s": config.timeout,
            "narration_timeout_s": config.timeout,
            "route_timeout_s": config.route_timeout,
            "temperature": temperature_label(config),
            "omit_temperature": config.omit_temperature,
            "route_json_mode": config.route_json_mode,
            "allow_open_task": config.allow_open_task,
            "baseline_tool_output": "full JSON result including every row",
            "principal_roles": ["operator"]}


def fake_llm_of(config: RunConfig) -> dict[str, Any] | None:
    if config.provider != "mock":
        return None
    return {"hallucination_rate": config.fake_rate, "mode": config.fake_mode,
            "seed": config.fake_seed, "mock_hallucinated_number": config.mock_hallucinated_number}


def run_identity(config: RunConfig, all_items: list[Item], items: list[Item]) -> dict[str, Any]:
    """Everything a record depends on, flat so a mismatch can be named. A journal is resumed
    only by a run with exactly this identity (as JSON reads it back, so tuples are lists)."""
    identity = {
        "harness_version": HARNESS_VERSION,
        "scorer_version": SCORER_VERSION,
        "provider": config.provider,
        "model": config.model,
        "endpoint_host": endpoint_host(config.base_url, config.provider),
        "systems": sorted(config.systems),
        "repeats": config.repeats,
        "question_set.digest": question_digest(all_items),
        "question_set.items": [item.id for item in items],
        **{f"settings.{k}": v for k, v in settings_of(config).items()},
        **{f"fake_llm.{k}": v for k, v in (fake_llm_of(config) or {}).items()},
        **{f"git.{k}": v for k, v in git_info().items()},
        "python": sys.version.split()[0],
    }
    return json.loads(json.dumps(identity))


def resume_problems(saved: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """Why a journal's records must not be mixed with this run's: each identity entry that
    differs, and a commit that does not pin the code (uncommitted changes, or no git)."""
    problems = [f"{key} is {saved.get(key)!r} in the journal and {value!r} now"
                for key, value in current.items() if saved.get(key) != value]
    if current["git.dirty"] is not False:
        problems.append("the working tree has uncommitted changes (or is not a git checkout), "
                        "so the commit does not pin the code")
    return problems


class CostCapReached(Exception):
    """The run spent more than ``--max-cost-usd``; what it finished is in the journal."""


def unit_cost(config: RunConfig, unit: Mapping[str, Any]) -> float | None:
    """USD of a question run's calls at the price of the model id asked for, from the tokens
    each reply reported (estimated where it reported none). A failed call reports no usage and
    adds nothing."""
    calls = unit_calls(unit)
    return estimated_cost(config.prices, config.model,
                          sum(c["prompt_tokens"] or 0 for c in calls),
                          sum(c["completion_tokens"] or 0 for c in calls))


class Journal:
    """The run's records as they finish: a JSONL file next to the result file.

    The first line holds the run's identity (``run_identity``) and start time; every further
    line is one finished question run (see ``Finish``). Each line is scrubbed like the result
    file and flushed as it is written, so a run that stops loses at most the question it was
    running, and ``--resume`` finishes it.
    """

    def __init__(self, path: Path, secrets: Sequence[str] = ()) -> None:
        self.path = path
        self.secrets = tuple(secrets)

    def open(self, identity: dict[str, Any], started: str
             ) -> tuple[str, dict[tuple[str, str, int], dict[str, Any]]]:
        """(the run's start time, the question runs it finished, by key). An empty journal is
        started with ``identity``; one that holds records must hold this identity, or the run
        stops and the file is left as it was.

        A last line without its newline is what a stop in the middle of a write leaves: it is
        cut off the file, so the next line starts clean, and its question runs again. Any
        other line that is not JSON means the file was damaged some other way; nothing is
        guessed."""
        raw = self.path.read_bytes() if self.path.exists() else b""
        *lines, tail = raw.split(b"\n")
        entries = [self._entry(number, line) for number, line in enumerate(lines, 1)]
        if entries:
            problems = resume_problems(entries[0]["identity"], identity)
            if problems:
                raise SystemExit(f"refusing to resume {self.path.name}: {'; '.join(problems)}."
                                 " Its records belong to another run; use another --out.")
        if tail:
            os.truncate(self.path, len(raw) - len(tail))
            print(f"{self.path.name}: dropped an unfinished last line; that question runs "
                  "again", file=sys.stderr)
        if not entries:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.append({"identity": identity, "started_at": started})
            return started, {}
        return entries[0]["started_at"], {_key(unit): unit for unit in entries[1:]}

    def append(self, entry: Mapping[str, Any]) -> None:
        line = scrubbed(json.dumps(entry, ensure_ascii=False, default=str), self.secrets)
        with self.path.open("a", encoding="utf-8") as journal:  # closing flushes the line
            journal.write(line + "\n")

    def _entry(self, number: int, line: bytes) -> dict[str, Any]:
        try:
            return json.loads(line)
        except ValueError:
            raise SystemExit(f"{self.path.name} line {number} is not JSON: the journal is "
                             "damaged, so it cannot be resumed") from None


def run_benchmark(config: RunConfig, journal: Journal | None = None) -> dict[str, Any]:
    """Every question run the config asks for, then the result. With a journal, each one is
    appended as it finishes, and the ones it already holds are not run again."""
    started = _now()
    world = build_world()
    try:
        all_items = build_questions(world)
    finally:
        world.close()
    items = select_items(all_items, config)
    if not items:
        raise ValueError("no question matches the filters")
    done: dict[tuple[str, str, int], dict[str, Any]] = {}
    if journal is not None:
        started, done = journal.open(run_identity(config, all_items, items), started)
    order = run_order(config)
    plan = [(system, item.id, repeat)
            for repeat in range(config.repeats) for system in order for item in items]
    cap = config.max_cost_usd
    # the cap is for the whole run: what earlier sessions spent counts
    spent = sum(unit_cost(config, unit) for unit in done.values()) if cap is not None else 0.0

    def stop_over_cap() -> None:
        if cap is None or spent <= cap:
            return
        left = [key for key in plan if key not in done]
        if left:
            system, item_id, repeat = left[0]
            raise CostCapReached(
                f"spent ${spent:,.4f}, over the --max-cost-usd cap of ${cap:,.4f}, after "
                f"{len(plan) - len(left)} of {len(plan)} question runs; stopped before "
                f"{system} {item_id} (repeat {repeat})")

    def finish(unit: dict[str, Any]) -> None:
        nonlocal spent
        if journal is not None:
            journal.append(unit)
        done[_key(unit)] = unit
        if cap is not None:
            spent += unit_cost(config, unit)
        stop_over_cap()

    stop_over_cap()
    for repeat in range(config.repeats):
        for system in order:
            todo = [item for item in items if (system, item.id, repeat) not in done]
            if todo:
                RUNNERS[system](config, todo, repeat, finish)
    return results_of(config, all_items, items, [done[key] for key in plan], started)


def unit_calls(unit: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A question run's model calls, once: its records all carry the same ones (C's are A's,
    B_text's are B_seen's)."""
    return unit["records"][0]["calls"]


def retry_counts(units: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """How much retrying the run took, each call counted once: the retries, the calls that
    needed them, how many of those then succeeded, and the question runs they were in."""
    retried = [[c for c in unit_calls(u) if c["attempts"] > 1] for u in units]
    calls = [c for in_unit in retried for c in in_unit]
    return {"retries": sum(c["attempts"] - 1 for c in calls), "retried_calls": len(calls),
            "recovered_calls": sum(1 for c in calls if c["ok"]),
            "question_runs": sum(1 for in_unit in retried if in_unit)}


def server_models(units: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The ``model`` the successful replies named, with their number of calls (each counted
    once): the model that answered, whatever id was asked for."""
    named = Counter(call["model"] or "(not named)"
                    for unit in units for call in unit_calls(unit) if call["ok"])
    return dict(sorted(named.items()))


def results_of(config: RunConfig, all_items: list[Item], items: list[Item],
               units: list[dict[str, Any]], started: str) -> dict[str, Any]:
    """The result file from every question run in run order, however many sessions ran them."""
    records = [record for unit in units for record in unit["records"]]
    failures = [failure for unit in units for failure in unit["failures"]]
    summary = summarize(records)
    for view, block in summary.items():
        block["cost_usd"] = estimated_cost(config.prices, config.model, block["prompt_tokens"],
                                           block["completion_tokens"])
        block["cost_shared_with_A"] = view == "C" and "A" in config.systems
    # per system and repeat: a freshly seeded world, and the data after its last question;
    # "unchanged" checks every question, since a resumed repeat ran in more than one world
    digests: dict[str, list[dict[str, str]]] = {}
    for system in run_order(config):
        for repeat in range(config.repeats):
            mine = [u for u in units if (u["system"], u["repeat"]) == (system, repeat)]
            digests.setdefault(system, []).append(
                {"before": mine[0]["data"]["before"], "after": mine[-1]["data"]["after"]})
    unchanged = all(unit["data"]["before"] == unit["data"]["after"] for unit in units)
    meta = {
        "harness_version": HARNESS_VERSION,
        # the scorer rules that scored the records (bench.score.SCORER_VERSION)
        "scorer_version": SCORER_VERSION,
        "started_at": started,
        "finished_at": _now(),
        "provider": config.provider,
        "model": config.model,
        "server_models": server_models(units),
        "endpoint_host": endpoint_host(config.base_url, config.provider),
        "systems": sorted(config.systems),
        "repeats": config.repeats,
        # A model call that failed (an HTTP error, a timeout, an unparseable reply) degrades the
        # run: the answers that needed it fell back. Each call counts once: C reuses A's calls
        # and B_text B_seen's.
        "degraded": bool(failures),
        "failed_calls": len(failures),
        "failed_call_kinds": failure_kinds(failures),
        # A call that succeeded after a retry fell back on nothing, so it does not degrade the
        # run; it is counted here and on its record (attempts, retry_ms).
        "retries": retry_counts(units),
        "data": {"rng_seed": RNG_SEED, "scale": SCALE, "today": TODAY.isoformat(),
                 "digests": digests, "unchanged": unchanged},
        "question_set": {"digest": question_digest(all_items), "total": len(all_items),
                         "run": len(items), "composition": composition(items),
                         "filters": {"limit": config.limit, "ids": list(config.ids),
                                     "category": config.category, "lang": config.lang}},
        "settings": settings_of(config),
        "fake_llm": fake_llm_of(config),
        "git": git_info(),
        "python": sys.version.split()[0],
    }
    return {"meta": meta, "summary": summary, "records": records}


# ---------------------------------------------------------------- output


def secrets_in_env() -> list[str]:
    value = (os.environ.get(KEY_ENV) or "").strip()
    return [value] if len(value) >= 4 else []


def scrubbed(text: str, secrets: Sequence[str]) -> str:
    """``text`` with every secret value replaced (defense in depth: no field is ever meant to
    hold one)."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def dump_results(results: dict[str, Any], secrets: Sequence[str] = ()) -> str:
    """JSON text of a result, scrubbed."""
    return scrubbed(json.dumps(results, ensure_ascii=False, indent=1, default=str), secrets)


def default_out(config: RunConfig) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    model = re.sub(r"[^A-Za-z0-9._-]+", "_", config.model)[:60]
    return RESULTS_DIR / f"{stamp}-{config.provider}-{model}.json"


def journal_path(out: Path) -> Path:
    """The journal of a result file: ``run.json`` -> ``run.records.jsonl``."""
    return out.with_suffix(".records.jsonl")


def _shown(path: Path) -> Path | str:
    return path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path.name


def write_results(results: dict[str, Any], path: Path, secrets: Sequence[str] = ()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_results(results, secrets) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- CLI


def _seconds(raw: str) -> float:
    """A timeout flag, held to the rule the server holds the timeout variables to."""
    if not raw.strip():
        raise argparse.ArgumentTypeError("expected a number of seconds")
    try:
        return _number({"the value": raw}, "the value", 0.0, minimum=MIN_TIMEOUT_SECONDS)
    except SettingsError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _usd(raw: str) -> float:
    expected = "expected a positive number of US dollars"
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(expected) from None
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError(expected)
    return value


def _timeouts(args: argparse.Namespace) -> tuple[float, float]:
    """(per call, routing): the flags, else the product's variables, else the defaults. A
    malformed variable stops the run as it stops the server (``SettingsError``)."""
    env = os.environ
    timeout = args.timeout if args.timeout is not None else _number(
        env, LLM_TIMEOUT_ENV, DEFAULT_TIMEOUT, minimum=MIN_TIMEOUT_SECONDS)
    route_timeout = args.route_timeout if args.route_timeout is not None else _number(
        env, LLM_ROUTE_TIMEOUT_ENV, DEFAULT_ROUTE_TIMEOUT, minimum=MIN_TIMEOUT_SECONDS)
    return timeout, route_timeout


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m bench.run",
                                     description="Run the wrong-number benchmark.")
    parser.add_argument("--system", choices=["A", "B", "C", "all"], default="all")
    parser.add_argument("--provider", choices=["mock", "openai_compat"], default="mock")
    parser.add_argument("--model", default=None,
                        help=f"model id (default ${MODEL_ENV}; 'offline' for mock)")
    parser.add_argument("--base-url", default=None, help=f"endpoint (default ${BASE_URL_ENV})")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--ids", default="", help="comma-separated item ids")
    parser.add_argument("--category", choices=CATEGORIES, default=None)
    parser.add_argument("--lang", choices=["en", "zh"], default=None)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    parser.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES,
                        help="retries per model call after a 429, a 5xx, a timeout or a "
                             f"connection error (default {DEFAULT_MAX_RETRIES}; 0 for none)")
    parser.add_argument("--timeout", type=_seconds, default=None,
                        help="seconds per model call: the baseline's turns and twotrack's "
                             f"narration (default ${LLM_TIMEOUT_ENV}, else {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--route-timeout", type=_seconds, default=None,
                        help="seconds for twotrack's routing opinion (default "
                             f"${LLM_ROUTE_TIMEOUT_ENV}, else {DEFAULT_ROUTE_TIMEOUT:g})")
    temperature = parser.add_mutually_exclusive_group()
    temperature.add_argument("--no-temperature-pin", action="store_true",
                             help="keep each system's own temperature instead of 0")
    temperature.add_argument("--omit-temperature", action="store_true",
                             help="send no temperature at all, for models that reject a "
                                  "non-default temperature")
    parser.add_argument("--no-route-json-mode", action="store_true",
                        help="for endpoints that reject response_format=json_object")
    parser.add_argument("--open-task", action="store_true",
                        help="let twotrack fall back to its agent loop (off in the product)")
    parser.add_argument("--fake-hallucination-rate", type=float, default=0.25)
    parser.add_argument("--fake-mode", choices=MODES, default="append")
    parser.add_argument("--fake-seed", type=int, default=7)
    parser.add_argument("--prices", default=None, help="JSON price table overriding config")
    parser.add_argument("--max-cost-usd", type=_usd, default=None,
                        help="stop once the calls cost more than this (USD, the reported "
                             "tokens at the model id's price entry, which it requires); "
                             "default: no cap")
    parser.add_argument("--out", default=None, help="result file (default bench/results/...); "
                        "its journal is written next to it (run.json -> run.records.jsonl)")
    parser.add_argument("--resume", action="store_true",
                        help="finish the run whose journal is next to --out: same identity "
                             "required, its question runs are skipped")
    parser.add_argument("--confirm", action="store_true",
                        help="required for --provider openai_compat: real calls cost money")
    parser.add_argument("--quiet", action="store_true", help="do not print the report")
    args = parser.parse_args(argv)
    if args.resume and not args.out:
        parser.error("--resume needs --out: the result file of the run to finish")
    return args


def config_from_args(args: argparse.Namespace) -> RunConfig:
    systems = SYSTEMS if args.system == "all" else (args.system,)
    real = args.provider == "openai_compat"
    model = args.model or (os.environ.get(MODEL_ENV, "").strip() if real else OFFLINE_MODEL)
    if real and not model:
        raise SystemExit(f"--provider openai_compat needs --model or ${MODEL_ENV}")
    try:
        timeout, route_timeout = _timeouts(args)
    except SettingsError as exc:
        raise SystemExit(str(exc)) from None
    prices = load_prices(args.prices)
    if args.max_cost_usd is not None and estimated_cost(prices, model, 0, 0) is None:
        raise SystemExit(f"--max-cost-usd needs a price for {model!r}: add one to PRICES in "
                         "bench/config.py or pass --prices FILE")
    return RunConfig(
        systems=systems, provider=args.provider, model=model,
        base_url=(args.base_url or os.environ.get(BASE_URL_ENV, "").strip() or None)
        if real else None,
        api_key=(os.environ.get(KEY_ENV, "").strip() or None) if real else None,
        limit=args.limit, ids=tuple(i for i in args.ids.split(",") if i),
        category=args.category, lang=args.lang, repeats=max(1, args.repeats),
        max_turns=args.max_turns, max_retries=max(0, args.max_retries), timeout=timeout,
        route_timeout=route_timeout,
        pin_temperature=None if args.no_temperature_pin or args.omit_temperature else 0.0,
        omit_temperature=args.omit_temperature,
        route_json_mode=not args.no_route_json_mode, allow_open_task=args.open_task,
        fake_rate=args.fake_hallucination_rate, fake_mode=args.fake_mode,
        fake_seed=args.fake_seed, prices=prices, max_cost_usd=args.max_cost_usd)


def main(argv: Sequence[str] | None = None, *,
         client_factory: Callable[[str], Any] | None = None) -> int:
    """``client_factory`` is the offline seam ``RunConfig`` has (system name -> client)."""
    args = parse_args(argv)
    config = config_from_args(args)
    if client_factory is not None:
        config = dataclasses.replace(config, client_factory=client_factory)
    if config.provider == "openai_compat" and not args.confirm:
        from .estimate import plan_text

        print(plan_text(config))
        print("\nNot started: real model calls cost money. Re-run with --confirm once the "
              "budget is approved.")
        return REFUSED
    path = Path(args.out) if args.out else default_out(config)
    journal = Journal(journal_path(path), secrets_in_env())
    if journal.path.exists() and not args.resume:
        raise SystemExit(f"{_shown(journal.path)} holds the records of an earlier run: add "
                         "--resume to finish it, or choose another --out")
    if args.resume and not journal.path.exists():
        raise SystemExit(f"--resume: there is no {_shown(journal.path)} to finish")
    print(f"journal: {_shown(journal.path)} (if the run stops, the same command with --resume "
          "finishes it)")
    try:
        results = run_benchmark(config, journal)
    except CostCapReached as stop:
        print(f"STOPPED: {stop}. The finished question runs are in {_shown(journal.path)}; to go "
              "on, run the same command with --resume and a higher --max-cost-usd.",
              file=sys.stderr)
        return COST_CAP
    write_results(results, path, secrets_in_env())
    from .report import degraded_warning, render

    if not args.quiet:
        print(render(results))
    print(f"\nresults written to {_shown(path)}")
    if results["meta"]["degraded"]:
        # last, and on stderr: still seen when the report is piped away or --quiet is on
        print(degraded_warning(results["meta"]), file=sys.stderr)
        return DEGRADED
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
