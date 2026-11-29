"""What the scorer needs from one question run, stored on its records (``evidence``) so a result
file can be scored again without running any system.

* A and C (``"system": "baseline"``): every tool message the baseline model read, exactly as it
  read it (``calls``: the tool, the status and the payload text). The scorer's pools are built
  from those texts.
* B (``"system": "twotrack"``): the target the answer came from (``tool``, also set for a
  question asked back about one target) and the result it ran, if any (``result``: rows,
  aggregates, row count). ``B_seen`` shows that result's aggregates and table.

C's records carry ``{"shared_with": "A"}`` when the run has A (C scores A's tool outputs), and
``B_text``'s ``{"shared_with": "B_seen"}``, as their token counts do.

A run scores every record from its evidence after a JSON round trip (``stored``), the same
function a re-score uses, so re-scoring a file with the scorer that wrote it gives back its
scores exactly. Each record's ``detail`` also holds a digest of what was stored (per baseline
call ``payload_digest``, for twotrack ``result_digest``), so an edited payload is caught.
"""

import json
from collections.abc import Mapping
from typing import Any

from twotrack.core.graph import QueryResponse

from .baseline import BaselineRun
from .score import Evidence, Pool, View, is_number, result_numbers, text_numbers
from .systems import literal_numbers, payload_digest, result_tool


def digest(value: Any) -> str:
    """16 hex characters of SHA-256: of a text as it is (``payload_digest``), of anything else as
    canonical JSON."""
    if isinstance(value, str):
        return payload_digest(value)
    return payload_digest(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str))


def stored(value: Any) -> Any:
    """``value`` as a result file holds it (a JSON round trip)."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def baseline_evidence(run: BaselineRun) -> dict[str, Any]:
    return {"system": "baseline",
            "calls": [{"tool": call.name, "status": call.status, "payload": payload}
                      for call, payload in zip(run.calls, run.payloads, strict=True)]}


def twotrack_evidence(response: QueryResponse | None) -> dict[str, Any]:
    if response is None:
        return {"system": "twotrack", "tool": None, "result": None}
    has_result = (response.provenance is not None or bool(response.rows)
                  or bool(response.aggregates))
    result = None
    if has_result:
        result = {"rows": list(response.rows), "aggregates": dict(response.aggregates),
                  "row_count": (response.provenance.row_count if response.provenance
                                else len(response.rows))}
    return {"system": "twotrack", "tool": result_tool(response), "result": result}


def _literal(rows: list[Mapping[str, Any]], aggregates: Mapping[str, Any],
             row_count: int | None) -> list[float]:
    values = [float(v) for v in aggregates.values() if is_number(v)]
    values += [float(v) for row in rows for v in row.values() if is_number(v)]
    return [*values, float(len(rows)), *([float(row_count)] if row_count is not None else [])]


def evidence_of(evidence: Mapping[str, Any]) -> Evidence:
    """The scorer's ``Evidence`` from stored evidence (not a ``shared_with`` reference)."""
    if evidence["system"] == "baseline":
        outputs, literal, empty = [], [], []
        payloads = [call["payload"] for call in evidence["calls"]]
        for call in evidence["calls"]:
            data = json.loads(call["payload"]) if call["status"] == "ok" else {}
            if "rows" not in data:
                continue  # not a result: a problem, a confirmation request, bad arguments
            rows, aggregates = data.get("rows") or [], data.get("aggregates") or {}
            count = data.get("row_count")
            outputs.append((call["tool"], Pool(result_numbers(rows, aggregates, count))))
            literal += _literal(rows, aggregates, count)
            empty.append(count == 0 and not rows)
        literal += literal_numbers(payloads)
        return Evidence(outputs, Pool(text_numbers(payloads)), literal=Pool(literal),
                        empty=bool(empty) and all(empty))
    result = evidence.get("result")
    if result is None:
        return Evidence()
    rows, aggregates, count = result["rows"], result["aggregates"], result["row_count"]
    return Evidence([(evidence.get("tool") or "unknown",
                      Pool(result_numbers(rows, aggregates, count)))],
                    literal=Pool(_literal(rows, aggregates, count)),
                    empty=count == 0 and not rows)


def view_of(view: str, answer: str, evidence: Mapping[str, Any]) -> View:
    """What one view showed: ``B_seen`` the answer with the result's aggregates and table, every
    other view the answer alone."""
    if view != "B_seen":
        return View(text=answer)
    result = evidence.get("result") or {}
    aggregates = {k: float(v) for k, v in (result.get("aggregates") or {}).items()
                  if is_number(v)}
    return View(text=answer, aggregates=aggregates, rows=list(result.get("rows") or []),
                use_locators=True, tool=evidence.get("tool"))


def resolve(record: Mapping[str, Any],
            records: Mapping[tuple[str, str, int], Mapping[str, Any]]) -> dict[str, Any] | None:
    """A record's stored evidence, following ``shared_with`` to the record of the same question
    run that holds it; None when the record has none (a file written before evidence was
    stored)."""
    evidence = record.get("evidence")
    if evidence and "shared_with" in evidence:
        other = records.get((evidence["shared_with"], record["item_id"], record["repeat"]))
        evidence = other.get("evidence") if other else None
    return dict(evidence) if evidence else None


def record_key(record: Mapping[str, Any]) -> tuple[str, str, int]:
    return record["view"], record["item_id"], record["repeat"]
