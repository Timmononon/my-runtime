"""Offline transport, real Runtime and cost-guard checks. Never execute the paid command."""
import asyncio
import json
import sqlite3
from decimal import Decimal

import evaluate_subagents as benchmark
import httpx
import pytest
from subagent_eval_budget import (
    ACTIVE_REQUEST,
    MAX_CNY,
    MODEL,
    ORIGIN,
    OUTPUT,
    Campaign,
    GuardedTransport,
    OfficialIdentity,
    Stopped,
)
from subagent_eval_chain import remaining_campaign

from aster.customization.credentials import CredentialStore
from aster.domain import Usage


def new(tmp_path, requests=100, money=MAX_CNY):
    return Campaign(tmp_path / "campaign", requests, money, live=False)


def body():
    return {"model": MODEL, "stream": True, "reasoning": {"effort": "none"},
            "max_output_tokens": OUTPUT, "tools": [], "instructions": "Test", "input": []}


async def attempt(transport, *, url=ORIGIN + "/responses", method="POST", payload=None):
    info = {"case_id": "C01", "arm": "A", "private_root": "private-synthetic-workspace"}
    token = ACTIVE_REQUEST.set(info)
    try:
        return await transport.handle_async_request(httpx.Request(method, url, json=payload or body()))
    finally:
        ACTIVE_REQUEST.reset(token)


async def test_complete_offline_schedule_uses_real_authorized_reads_and_two_reader_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmark, "resolve_data_dir", lambda: pytest.fail("Unexpected user Runtime access"))
    book = new(tmp_path)
    try:
        report = await benchmark.run_campaign(book, benchmark.NoSecrets(), benchmark.simulated_transport())
        assert report["mode"] == "simulated_plumbing_only" and report["stop_reason"] is None
        assert report["completed_trials"] == 36 and report["totals"]["requests"] == 96
        assert report["totals"]["pending"] == 0 and report["totals"]["cache_hit_tokens"] == 960
        assert [report["arms"][key]["requests"] for key in "ABC"] == [15, 27, 54]
        assert "".join(t["arm"] for t in report["trials"]) == "ABCB CACAB".replace(" ", "") * 4
        for trial in report["trials"]:
            assert trial["passed"] and trial["evidence_ok"] and trial["answer_ok"]
            if trial["arm"] == "B":
                assert trial["initial_answer_ok"] is True
        assert json.loads((book.path / "report.json").read_text()) == report
        for path in book.path.iterdir():
            raw = path.read_bytes()
            assert b"Authorization" not in raw and benchmark.NoSecrets().key().encode() not in raw
            assert benchmark.cases()[0]["question"].encode() not in raw
            assert str(tmp_path).encode() not in raw
    finally:
        book.db.close()


@pytest.mark.parametrize(("method", "url", "extra"), [
    ("GET", ORIGIN + "/responses", {}), ("POST", ORIGIN + "/models", {}),
    ("POST", "https://example.invalid/responses", {}),
    ("POST", ORIGIN + "/responses", {"max_output_tokens": 1025}),
    ("POST", ORIGIN + "/responses", {"tools": [{"type": "function", "name": "web_search"}]}),
    ("POST", ORIGIN + "/responses", {"instructions": "D:/Private/notes.pdf"}),
    ("POST", ORIGIN + "/responses", {"instructions": "private-synthetic-workspace"}),
    ("POST", ORIGIN + "/responses", {"instructions": benchmark.NoSecrets().key()}),
])
async def test_out_of_scope_requests_never_reach_transport(tmp_path, method, url, extra):
    book = new(tmp_path)
    try:
        sent = []
        transport = GuardedTransport(book, benchmark.NoSecrets(), httpx.MockTransport(lambda req: sent.append(req)))
        with pytest.raises(Stopped):
            await attempt(transport, method=method, url=url, payload={**body(), **extra})
        assert not sent and book.stopped and not book.totals()["requests"]
    finally:
        book.db.close()


@pytest.mark.parametrize(("requests", "money"), [(2, MAX_CNY), (100, Decimal("0.026"))])
async def test_pending_reservations_never_exceed_either_ceiling(tmp_path, requests, money):
    book = new(tmp_path, requests, money)
    seen = []

    async def respond(request):
        seen.append(request.url)
        assert book.totals()["pending"] == len(seen)
        await asyncio.sleep(0.02)
        return httpx.Response(200, content=b"")

    try:
        transport = GuardedTransport(book, benchmark.NoSecrets(), httpx.MockTransport(respond))
        results = await asyncio.gather(*(attempt(transport) for _ in range(8)), return_exceptions=True)
        assert sum(isinstance(result, Stopped) for result in results) == 6
        assert len(seen) == book.totals()["requests"] == 2
        assert Decimal(book.totals()["conservative_cny"]) <= money
        assert book.stopped == "budget"
    finally:
        book.db.close()
    with pytest.raises(FileExistsError):
        new(tmp_path)


@pytest.mark.parametrize("fault", ["redirect", "auth", "network", "missing_usage", "interrupted"])
async def test_interrupted_requests_stay_reserved_and_never_replay(tmp_path, fault):
    book = new(tmp_path)
    seen = []

    def respond(request):
        seen.append(request.url)
        if fault == "redirect":
            return httpx.Response(302, headers={"Location": "https://example.invalid/"})
        if fault == "auth":
            return httpx.Response(401, text="private diagnostic")
        if fault == "network":
            raise httpx.ReadTimeout("private diagnostic")
        if fault == "interrupted":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="data: {}\n\n")
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content='data: {"type":"response.completed","response":{"output":[]}}\n\n')

    try:
        result = await benchmark.run_campaign(book, benchmark.NoSecrets(), httpx.MockTransport(respond))
        assert len(seen) == 1 and book.stopped and result["totals"]["pending"] == 1
        assert result["totals"]["estimated_cny"] is None
        assert Decimal(result["totals"]["conservative_cny"]) > 0
        assert "private diagnostic" not in json.dumps(result)
    finally:
        book.db.close()


def test_strict_json_and_known_usage_costs(tmp_path):
    assert benchmark.correct('```json\n{"n":1}\n```', {"n": 1})
    for text in ('{"n":true}', '{"n":1,"n":1}', '{"n":1,"extra":null}', 'Answer: {"n":1}'):
        assert not benchmark.correct(text, {"n": 1})
    book = new(tmp_path)
    try:
        rid = book.reserve("D01", "A", 1000)
        book.settle(rid, Usage(input_tokens=1000, output_tokens=100, cache_hit_tokens=100))
        assert Decimal(book.totals()["conservative_cny"]) == Decimal("0.0028")
        assert Decimal(book.totals()["estimated_cny"]) == Decimal("0.002604")
    finally:
        book.db.close()


@pytest.mark.parametrize(("requests", "money"), [(101, 1), (0, 5), (1, 6), (1, 0)])
def test_absolute_limits_reject_oversized_campaigns(tmp_path, requests, money):
    with pytest.raises(ValueError):
        new(tmp_path, requests, Decimal(money))


@pytest.mark.parametrize("change", ["model", "builtin", "revision", "credential", "endpoint"])
def test_pinned_identity_rechecks_the_actual_slot_and_endpoint(tmp_path, change):
    db = sqlite3.connect(tmp_path / "runtime.db")
    profile = {"builtin": True, "protocol": "deepseek_responses", "base_url": ORIGIN,
               "models": [{"id": MODEL, "effort_levels": ["none"]}], "identity_revision": 3}
    try:
        db.execute("CREATE TABLE provider_profiles(id TEXT,document TEXT,credential_ref TEXT,deleted INTEGER)")
        db.execute("INSERT INTO provider_profiles VALUES('deepseek',?,'legacy:deepseek',0)", (json.dumps(profile),))
        db.commit()
        vault = CredentialStore(data_dir=tmp_path)
        vault.set("deepseek", "offline-test-key")
        identity = OfficialIdentity(tmp_path)
        assert identity.key() == "offline-test-key"
        if change == "credential":
            vault.set("deepseek", "replacement")
        else:
            profile.update({"model": {"models": []}, "builtin": {"builtin": False},
                            "revision": {"identity_revision": 4}, "endpoint": {"base_url": "https://example.invalid"}}[change])
            db.execute("UPDATE provider_profiles SET document=?", (json.dumps(profile),))
            db.commit()
        with pytest.raises(Stopped, match="credential_identity"):
            identity.key()
    finally:
        db.close()


def _stopped_fixture(tmp_path):
    """Legacy-format synthetic run with one unknown charge in its 16th trial."""
    book = new(tmp_path)
    rows = []
    try:
        for case, arm in list(benchmark.schedule())[:16]:
            count = {"A": 1, "B": 2, "C": 4}[arm] + (2 if arm == "C" else 1) * int(case["files"])
            short = arm == "C" and case["id"] in {"C01", "C02"}
            pending = arm == "C" and case["id"] == "C02"
            for _ in range(1 if short else count):
                rid = book.reserve(case["id"], arm, 1200)
                if not pending:
                    book.settle(rid, Usage(input_tokens=600, output_tokens=200))
            rows.append({"case_id": case["id"], "arm": arm, "passed": not short, "elapsed_ms": 1,
                         "category": case["category"], **book.totals(case["id"], arm)})
        book.stop("incomplete_request")
        value = benchmark.report(book, rows)
        assert value["totals"]["requests"] == 37
        del value["protocol"], value["failure_kind"]
        (book.path / "report.json").write_text(json.dumps(value), encoding="utf-8")
        return book.path
    finally:
        book.db.close()


def _successor(old, name="next"):
    return remaining_campaign(old, old.parent / name, requests=100, money=MAX_CNY, live=False,
                              suite=benchmark.SUITE_HASH, schedule=benchmark.schedule())


async def test_follow_on_executes_only_unattempted_combinations_and_retains_pending_cost(tmp_path):
    old = _stopped_fixture(tmp_path)
    frozen = {path.name: path.read_bytes() for path in old.iterdir()}
    follow = _successor(old)
    try:
        assert len(follow.excluded) == 16 and ("C02", "C") in follow.excluded
        assert follow.requests == 63 and follow.cap == 5_000_000 - 36 * 2800 - ((1200 + 2048) * 2 + 1024 * 8)
        report = await benchmark.run_campaign(follow, benchmark.NoSecrets(), benchmark.simulated_transport())
        assert not report["stop_reason"]
        assert report["completed_trials"] == 20 and report["chain"]["cumulative_pending"] == 1
        assert report["chain"]["cumulative_requests"] == 37 + report["totals"]["requests"] <= 100
        assert Decimal(report["chain"]["cumulative_conservative_cny"]) <= MAX_CNY
        assert [(r["case_id"], r["arm"]) for r in report["trials"]] == [
            (c["id"], arm) for c, arm in list(benchmark.schedule())[16:]]
        assert frozen == {path.name: path.read_bytes() for path in old.iterdir()}
        with pytest.raises(ValueError):
            _successor(old, "duplicate")
        with pytest.raises(Stopped):
            follow.reserve("C02", "C", 1)
    finally:
        follow.db.close()


async def test_new_failure_stops_immediately_and_next_manual_batch_keeps_both_holds(tmp_path):
    old = _stopped_fixture(tmp_path)
    next_batch = _successor(old)
    try:
        reply = httpx.MockTransport(lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content="data: {}\n\n"))
        report = await benchmark.run_campaign(next_batch, benchmark.NoSecrets(), reply)
        assert report["stop_reason"] and report["failure_kind"] == "incomplete"
        assert report["totals"]["requests"] == 1 and report["chain"]["cumulative_pending"] == 2
        assert report["chain"]["cumulative_requests"] == 38 and report["chain"]["unattempted"] == 19
    finally:
        next_batch.db.close()
    another = _successor(next_batch.path, "following")
    try:
        assert len(another.excluded) == 17 and another.requests == 62
        assert another.cap == 5_000_000 - int(Decimal(report["chain"]["cumulative_conservative_cny"]) * 1_000_000)
    finally:
        another.db.close()


@pytest.mark.parametrize("wrong", ["suite", "model", "protocol", "hold", "mixed_mode", "still_running", "count", "order"])
def test_chain_rejects_inconsistent_or_unfinished_sources(tmp_path, wrong):
    previous = _stopped_fixture(tmp_path)
    report = previous / "report.json"
    document = json.loads(report.read_text())
    if wrong == "suite":
        document["suite_sha256"] = "0" * 64
    elif wrong == "model":
        document["model"] = "other"
    elif wrong == "protocol":
        document["protocol"] = "different"
    elif wrong == "count":
        document["totals"]["requests"] -= 1
    elif wrong == "order":
        document["trials"].reverse()
    elif wrong == "mixed_mode":
        document["mode"] = "live"
    else:
        db = sqlite3.connect(previous / "receipts.sqlite3")
        try:
            if wrong == "hold":
                db.execute("UPDATE receipts SET charged_micro=0 WHERE status='pending'")
            else:
                db.execute("UPDATE settings SET stopped=NULL")
            db.commit()
        finally:
            db.close()
    report.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        _successor(previous)
