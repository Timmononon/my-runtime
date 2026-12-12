"""Read-only accounting for explicitly requested, disjoint follow-on batches.

The next directory is a sibling of the previous one. A durable exclusive
claim beside both directories prevents concurrent or repeated successors.
The source campaign itself is never opened writable.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
from collections import Counter
from decimal import Decimal
from pathlib import Path

from subagent_eval_budget import (
    INPUT_RATE,
    MAX_CNY,
    MAX_REQUESTS,
    MICRO,
    MODEL,
    OUTPUT,
    OUTPUT_RATE,
    Campaign,
)

COVERAGE = ("C requires two completed readers, each covering exactly one distinct source. "
            "Inline coverage requires verbatim material in its assignment ignoring whitespace. "
            "File coverage checks actual successful read receipts and SHA-256 for both files.")
COST_BASIS = "CNY estimate, not a bill. All input misses for conservative totals. Unsettled holds retained."
PROTOCOL = f"abc-v1:{MODEL}:none:{OUTPUT}:{INPUT_RATE}:{OUTPUT_RATE}:2048:96"


def _require(condition):
    if not condition:
        raise ValueError("Inconsistent or ineligible predecessor campaign")


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _claim(path, parent):
    return path.parent / (".aster-next-" + parent + ".json")


def _signature(path, chain):
    return _canonical({"target": _sha(os.path.normcase(str(path)).encode()), "history": _sha(_canonical(chain))})


def _read_previous(previous, target, *, live, suite, plan):
    previous, target = previous.resolve(strict=True), target.resolve()
    _require(previous.parent == target.parent and previous != target and not target.exists())
    database, report = previous / "receipts.sqlite3", previous / "report.json"
    for path in (database, report):
        _require(path.is_file() and not path.is_symlink() and path.resolve().parent == previous)
    _require(not any(Path(str(database) + ending).exists() for ending in ("-journal", "-wal", "-shm")))
    report_bytes = report.read_bytes()
    info = json.loads(report_bytes)
    _require(info["mode"] == ("live" if live else "simulated_plumbing_only"))
    # The first-generation frozen report stores its protocol fields individually.
    _require(info["model"] == MODEL and info["effort"] == "none" and info["suite_sha256"] == suite
             and info["planned_requests"] == 96 and info["planned_trials"] == 36
             and info["coverage"] == COVERAGE and info["cost_basis"] == COST_BASIS
             and info.get("protocol", PROTOCOL) == PROTOCOL)
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.row_factory = sqlite3.Row
        settings, = db.execute("SELECT * FROM settings").fetchall()
        receipts = db.execute("SELECT * FROM receipts ORDER BY id").fetchall()
        linked = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lineage'").fetchone()
        _require(bool(linked) == ("chain" in info))
        if linked:
            row, = db.execute("SELECT manifest FROM lineage").fetchall()
            chain = json.loads(row[0])
            _require(chain["protocol"] == PROTOCOL and chain["suite"] == suite)
            _require(len(chain["previous"]) == 64 and all(c in "0123456789abcdef" for c in chain["previous"]))
            proof = _claim(previous, chain["previous"])
            _require(not proof.is_symlink() and proof.read_bytes() == _signature(previous, chain))
        else:
            chain = {"requests": 0, "spent": 0, "attempted": 0, "pending": 0, "depth": 0}
    _require(settings["live"] == int(live) and settings["stopped"] and settings["stopped"] == info["stop_reason"])
    _require(settings["request_cap"] == info["max_requests"] and settings["micro_cap"] == Decimal(info["max_cny"]) * MICRO)
    _require(len(receipts) == info["totals"]["requests"] and len(receipts) <= settings["request_cap"])
    consumed, pending, counts, order = 0, 0, Counter(), []
    for index, row in enumerate(receipts, start=1):
        pair = (row["case_id"], row["arm"])
        _require(row["id"] == index and pair in plan)
        if not order or order[-1] != pair:
            _require(pair not in counts)
            order.append(pair)
        counts[pair] += 1
        _require(counts[pair] <= plan[pair])
        charged, held = row["charged_micro"], row["reserved_micro"]
        _require(type(charged) is int and type(held) is int and 0 <= charged <= held
                 and held >= 2048 * INPUT_RATE + OUTPUT * OUTPUT_RATE and consumed + held <= settings["micro_cap"])
        if row["status"] == "pending":
            _require(charged == held and row["input_tokens"] is None and row["output_tokens"] is None)
            pending += 1
        else:
            source, output = row["input_tokens"], row["output_tokens"]
            _require(row["status"] == "settled" and type(source) is int and source >= 0
                     and type(output) is int and 0 <= output <= OUTPUT and charged == source * INPUT_RATE + output * OUTPUT_RATE)
        consumed += charged
    _require(consumed == Decimal(info["totals"]["conservative_cny"]) * MICRO and pending == info["totals"]["pending"])
    sequence = list(plan)[chain["attempted"]:]
    attempts = [(item["case_id"], item["arm"]) for item in info["trials"]]
    _require(len(attempts) == info["completed_trials"] and sequence[:len(attempts)] == attempts)
    for row, pair in zip(info["trials"], attempts, strict=True):
        _require(row["requests"] == counts[pair])
    # Never reissue a call interrupted before its trial could be appended.
    if len(attempts) < len(sequence) and sequence[len(attempts)] in counts:
        attempts.append(sequence[len(attempts)])
    _require(order == [p for p in attempts if p in counts] and 0 < len(attempts) < len(sequence))
    parent = _sha(database.read_bytes() + report_bytes)
    _require(not _claim(target, parent).exists())
    prior = {"previous": parent, "depth": chain["depth"] + 1, "protocol": PROTOCOL, "suite": suite,
             "requests": chain["requests"] + len(receipts), "spent": chain["spent"] + consumed,
             "pending": chain["pending"] + pending, "attempted": chain["attempted"] + len(attempts)}
    return prior, settings["request_cap"] - len(receipts), settings["micro_cap"] - consumed


def remaining_campaign(previous, target, *, requests, money, live, suite, schedule):
    plan = {(case["id"], arm): {"A": 1, "B": 2, "C": 4}[arm] + (2 if arm == "C" else 1) * int(case["files"])
            for case, arm in schedule}
    _require(len(plan) == 36 and sum(plan.values()) == 96)
    _require(type(requests) is int and 1 <= requests <= MAX_REQUESTS and money.is_finite() and 0 < money <= MAX_CNY)
    target = target.resolve()
    prior, available, funds = _read_previous(previous, target, live=live, suite=suite, plan=plan)
    available = min(available, requests - prior["requests"])
    funds = min(funds, int(money * MICRO) - prior["spent"])
    _require(available > 0 and funds > 0)
    book = Campaign(target, available, Decimal(funds) / MICRO, live=live)
    try:
        # Exclusive creation is the single successor decision. A failed/crashed
        # claim is never reclaimed automatically, even before a first request.
        with _claim(target, prior["previous"]).open("xb") as claim:
            claim.write(_signature(target, prior))
            claim.flush()
            os.fsync(claim.fileno())
        book.db.execute("CREATE TABLE lineage(manifest TEXT NOT NULL)")
        book.db.execute("INSERT INTO lineage VALUES(?)", (_canonical(prior).decode("ascii"),))
        book.prior = prior
        book.excluded = frozenset(list(plan)[:prior["attempted"]])
        return book
    except BaseException:
        book.db.close()
        raise
