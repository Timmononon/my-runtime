"""Dedicated, non-resumable accounting and transport for the synthetic Aster comparison."""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import re
import sqlite3
import threading
from decimal import Decimal
from pathlib import Path

import httpx

from aster.customization.credentials import CredentialStore

MODEL = "deepseek-flash"
ORIGIN = "https://api.deepseek.com"
OUTPUT = 1024
MAX_REQUESTS = 100
MAX_CNY = Decimal(5)
MICRO = 1_000_000
VIRTUAL_ROOT = "/aster-synthetic"
# CNY per million tokens. Every preauthorization assumes all input misses cache.
INPUT_RATE, OUTPUT_RATE, HIT_RATE = 2, 8, Decimal("0.04")
ACTIVE_REQUEST = contextvars.ContextVar("subagent_trial_request")


class Stopped(RuntimeError):
    """An exhausted limit or ambiguous request closes the entire campaign."""


class OfficialIdentity:
    """Read only the built-in provider row and its exact credential slot."""

    def __init__(self, root: Path):
        self.root = root
        self.identity = None
        self.key()  # Pin once before the first arm.

    def key(self):
        try:
            uri = (self.root / "runtime.db").as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
                db.execute("PRAGMA query_only=ON")
                doc, ref = db.execute("SELECT document,credential_ref FROM provider_profiles "
                                      "WHERE id='deepseek' AND deleted=0").fetchone()
            profile = json.loads(doc)
            revision = profile.get("identity_revision", 1)
            model = next(m for m in profile["models"] if m["id"] == MODEL)
            if (profile.get("builtin") is not True or profile["base_url"] != ORIGIN
                    or profile["protocol"] != "deepseek_responses"
                    or "none" not in model.get("effort_levels", ())
                    or (model.get("max_output_tokens") is not None and model["max_output_tokens"] < OUTPUT)
                    or type(revision) is not int or revision < 1
                    or not re.fullmatch(r"legacy:deepseek|provider-[0-9a-f]{32}", ref)):
                raise Stopped()
            key = CredentialStore(data_dir=self.root).get(
                "deepseek" if ref == "legacy:deepseek" else ref, use_environment=False)
            if not key or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
                raise Stopped()
            current = (revision, ref, hashlib.sha256(key.encode()).digest())
            if self.identity is None:
                self.identity = current
            if self.identity != current:
                raise Stopped()
            return key
        except Exception:  # noqa: BLE001 - Never disclose a credential/configuration exception.
            raise Stopped("credential_identity") from None


def cny(micro):
    return format(Decimal(micro) / MICRO, "f")


class Campaign:
    """Integer micro-CNY reservations, serialized before a socket can be opened."""

    def __init__(self, path: Path, requests: int, money: Decimal, *, live: bool):
        if (type(requests) is not int or not 1 <= requests <= MAX_REQUESTS or not money.is_finite()
                or not Decimal("0.000001") <= money <= MAX_CNY):
            raise ValueError("Invalid campaign limits")
        self.live = live
        self.cap = int(money * MICRO)
        self.requests = requests
        self.prior = None
        self.excluded = frozenset()
        self.failure_kind = None
        self.path = path
        self.lock = threading.RLock()
        path.mkdir(parents=True, exist_ok=False)
        self.db = sqlite3.connect(path / "receipts.sqlite3", isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA synchronous=FULL;
            CREATE TABLE settings(live INTEGER,request_cap INTEGER,micro_cap INTEGER,stopped TEXT);
            CREATE TABLE receipts(id INTEGER PRIMARY KEY,case_id TEXT,arm TEXT,status TEXT,
                reserved_micro INTEGER,charged_micro INTEGER,input_tokens INTEGER,output_tokens INTEGER,
                cache_hit_tokens INTEGER);
        """)
        self.db.execute("INSERT INTO settings VALUES(?,?,?,NULL)", (int(live), requests, self.cap))

    @property
    def stopped(self):
        return self.db.execute("SELECT stopped FROM settings").fetchone()[0]

    def stop(self, reason):
        with self.lock:
            self.db.execute("UPDATE settings SET stopped=COALESCE(stopped,?)", (reason,))

    def reserve(self, case_id, arm, size):
        proposed = (size + 2048) * INPUT_RATE + OUTPUT * OUTPUT_RATE
        with self.lock:
            if (case_id, arm) in self.excluded:
                self.stop("attempted_trial")
                raise Stopped("attempted_trial")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                count, held = self.db.execute("SELECT count(*),coalesce(sum(charged_micro),0) FROM receipts").fetchone()
                if self.stopped or count >= self.requests or held + proposed > self.cap:
                    self.stop("budget")
                    self.db.commit()
                    raise Stopped("budget")
                rid = self.db.execute("INSERT INTO receipts(case_id,arm,status,reserved_micro,charged_micro) "
                                      "VALUES(?,?,'pending',?,?)", (case_id, arm, proposed, proposed)).lastrowid
                self.db.commit()
                return rid
            except BaseException:
                self.db.rollback()
                raise

    def settle(self, rid, usage):
        tokens_in, tokens_out, hits = usage.input_tokens, usage.output_tokens, usage.cache_hit_tokens
        if (type(tokens_in) is not int or tokens_in < 0 or type(tokens_out) is not int
                or not 0 <= tokens_out <= OUTPUT):
            self.stop("unknown_usage")
            raise Stopped("unknown_usage")
        if type(hits) is not int or not 0 <= hits <= tokens_in:
            hits = None
        amount = tokens_in * INPUT_RATE + tokens_out * OUTPUT_RATE
        with self.lock:
            row = self.db.execute("UPDATE receipts SET status='settled',charged_micro=?,input_tokens=?,"
                                  "output_tokens=?,cache_hit_tokens=? WHERE id=? AND status='pending' "
                                  "AND reserved_micro>=?", (amount, tokens_in, tokens_out, hits, rid, amount))
            if row.rowcount != 1:
                self.stop("unexpected_usage")
                raise Stopped("unexpected_usage")

    def totals(self, case_id=None, arm=None):
        rows = self.db.execute("SELECT * FROM receipts WHERE (? IS NULL OR case_id=?) AND (? IS NULL OR arm=?)",
                               (case_id, case_id, arm, arm)).fetchall()

        def measured(key):
            if not rows or any(r[key] is None for r in rows):
                return None
            return sum(r[key] for r in rows)

        hits, inputs, outputs = [measured(k) for k in ("cache_hit_tokens", "input_tokens", "output_tokens")]
        reported = None
        if None not in (hits, inputs, outputs):
            reported = cny(hits * HIT_RATE + (inputs - hits) * INPUT_RATE + outputs * OUTPUT_RATE)
        return {"requests": len(rows), "pending": sum(r["status"] != "settled" for r in rows),
                "input_tokens": inputs, "output_tokens": outputs, "cache_hit_tokens": hits,
                "cache_miss_tokens": None if hits is None or inputs is None else inputs - hits,
                "conservative_cny": cny(sum(r["charged_micro"] for r in rows)),
                "estimated_cny": reported}


class GuardedTransport(httpx.AsyncBaseTransport):
    """Exactly one non-redirected Responses POST per generated model call."""

    def __init__(self, campaign, identity, transport):
        self.campaign, self.identity, self.transport = campaign, identity, transport

    @staticmethod
    def _private(content, root):
        text = re.sub(r"[\\/]+", "/", content.decode("utf-8")).casefold()
        masked = text.replace("x:" + VIRTUAL_ROOT + "/", VIRTUAL_ROOT + "/")
        return (root.casefold() in text or Path.home().as_posix().casefold() in text
                or Path(__file__).resolve().parents[1].as_posix().casefold() in text
                or re.search(r"(?<![a-z0-9])[a-z]:/|/(?:users|home|documents and settings)/", masked))

    async def handle_async_request(self, request):
        info = ACTIVE_REQUEST.get(None)
        try:
            body = json.loads(request.content)
            if (not info or "receipt" in info or request.method != "POST"
                    or str(request.url) != ORIGIN + "/responses" or request.headers["host"] != "api.deepseek.com"
                    or body.get("model") != MODEL or body.get("stream") is not True
                    or body.get("reasoning") != {"effort": "none"} or body.get("max_output_tokens") != OUTPUT
                    or any(t.get("type") != "function" or t.get("name") not in {"task_delegate", "file_read"}
                           for t in body.get("tools", ()))
                    or "input_image" in request.content.decode("utf-8")
                    or self._private(request.content, info["private_root"])):
                raise Stopped("request_scope")
            key = self.identity.key()
            if key.encode() in request.content:
                raise Stopped("request_scope")
            info["receipt"] = self.campaign.reserve(info["case_id"], info["arm"], len(request.content))
            request.headers["Authorization"] = "Bearer " + key
            response = await self.transport.handle_async_request(request)
            if response.status_code != 200:
                await response.aclose()
                raise Stopped("authentication" if response.status_code in (401, 403) else "http")
            return response
        except Stopped as exc:
            self.campaign.stop(str(exc))
            raise
        except BaseException:  # noqa: BLE001 - Abort on any interruption or unclassified transport failure.
            self.campaign.stop("transport_or_interruption")
            raise Stopped("transport_or_interruption") from None
        finally:
            request.headers.pop("Authorization", None)

    async def aclose(self):
        await self.transport.aclose()
