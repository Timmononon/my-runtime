"""Bounded observations from the current supervised run, never model-granted authority."""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
from pathlib import Path

from aster.memory.auto_capture import contains_sensitive_text
from aster.sandbox.policy import cap_sandbox
from aster.state.store import TERMINAL, dumps
from aster.tasks.workspaces import copy_relative

_DOCS = {"document_extract", "pdf_to_text", "docx_to_text", "xlsx_to_text", "pptx_to_text"}
_IMAGES = {"image_read", "pdf_read_pages"}
_READS = _DOCS | _IMAGES | {"file_read", "text_search", "directory_list", "glob"}
_WRITES = {"file_write", "file_edit"}
_COMMANDS = {"shell_exec", "process_exec"}
_FILES = _DOCS | _IMAGES | {"file_read"}
_LINES = re.compile(r"(?<![\w./\\-])(att_[a-f0-9]{32}|(?:[A-Za-z]:)?[\w./\\-]{1,1024}\.[A-Za-z0-9_]{1,12})"
                    r"(?::\s*L?|#L|\s+L)(\d{1,9})(?:-L?(\d{1,9}))?", re.IGNORECASE)
_CALLS = re.compile(r"(?<!\w)(?:(?:tool_call_id|call_id|execution_id|receipt_id|call)\s*[:=#]\s*[\"'\x60]?([A-Za-z0-9_.-]{1,120})|(exe_[a-f0-9]{32}))\b")
_HASH = re.compile(r"[0-9a-f]{64}")
_PRIVATE = re.compile(r"(?i)(?:^|[/\\])(?:\.env(?:\.[^/\\]*)?|credentials\.ya?ml|\.api-token|id_rsa)$")
_FAILURE = {
    "permission_denied": "子任务有未获授权的操作。请打开工作对话核验，必要时回到原对话说明后续要求。",
    "read_failed": "未取得必查资料，请核对缺失的文件和读取记录。",
    "write_failed": "未确认目标文件写入成功，请核对文件及执行记录。",
    "check_failed": "执行或检查未通过，请核对工具回执。",
    "needs_reconciliation": "存在结果未知的操作，请核验后再继续。",
    "timed_out": "子任务超过时限。",
    "budget_exhausted": "子任务的执行预算已用尽。",
    "cancelled": "子任务已取消。",
    "failed": "子任务未完成，请查看工作对话。",
}
_REASONS = {"permission", "validation", "io", "document", "image", "process", "timeout", "budget",
            "cancelled", "steered", "sandbox", "infrastructure", "interrupted", "not_executed"}


def safe_text(text, limit):
    if not isinstance(text, str) or contains_sensitive_text(text):
        return ""
    return "".join(c for c in text[:limit] if c in "\n\t" or c.isprintable())


def _safe_path(value):
    if not isinstance(value, str) or _PRIVATE.search(value):
        return ""
    return safe_text(value, 1024)


def _key(raw, cwd):
    # A management read must not resolve symlinks, query the network or
    # reopen a file whose contents may have changed since the recorded call.
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        return ""
    return os.path.normcase(os.path.normpath(os.path.join(cwd, raw)))


def validate_write_targets(workers, source_cwd, *, sandbox=None):
    """Check declared Windows targets lexically, without opening an unapproved path."""
    owners = {}
    read_only = sandbox is not None and cap_sandbox(sandbox, role="worker")["mode"] == "read-only"
    for position, worker in enumerate(workers):
        if read_only and worker.get("required_writes"):
            raise ValueError("本轮沙箱为只读，不能声明交付文件。请移除写入要求或改为只读核查。")
        for name in worker.get("required_writes", []):
            if not isinstance(name, str) or not name.strip() or not name.isprintable():
                raise ValueError("Invalid required output path")
            key = ntpath.normcase(ntpath.normpath(ntpath.join(str(source_cwd), name.strip())))
            if owners.setdefault(key, position) != position:
                raise ValueError("多个子智能体声明写入同一个文件。请为各项指定不同的目标文件。")


def _withdrawn_question(store, entry):
    """Only an explicitly withdrawn question is superseded. A timeout still matters."""
    category = entry["result"].get("error_category")
    if category not in {"question_unanswered", "cancelled"} or not entry["id"]:
        return False
    with store._lock:
        return store.connection.execute(
            "SELECT 1 FROM pending_requests WHERE run_id=? AND kind='question' AND state='cancelled' "
            "AND created_at BETWEEN ? AND ? AND json_extract(payload_json,'$.question')=?",
            (entry["run_id"], entry["created_at"], entry["updated_at"], entry["arguments"].get("question"))
        ).fetchone() is not None


def _admission(store, worker, call, row):
    """Recover the actual pre-dispatch decision even if a hook amended the proposal."""
    if row["detail"] not in {"permission", "steered"}:
        return call["arguments"], False
    with store._lock:
        approval = store.connection.execute(
            "SELECT payload_json,state,decision_json FROM pending_requests WHERE session_id=? AND run_id=? "
            "AND kind='approval' AND json_extract(payload_json,'$.tool_call_id')=? "
            "AND json_extract(payload_json,'$.tool_name')=?",
            (worker["session_id"], worker["run_id"], call["id"], call["name"])).fetchone()
        args = json.loads(approval["payload_json"]).get("arguments", call["arguments"]) if approval else call["arguments"]
        if row["detail"] != "steered" or row["outcome"] != "not_executed":
            return args, False
        # Siblings in the same proposed batch might not have reached approval.
        # A direct denial, expiry or a stop is never a withdrawn approval.
        if approval:
            decision = json.loads(approval["decision_json"] or "null")
            withdrawn = approval["state"] == "cancelled" and decision == {"reason": "steered"}
            # The decision can win the race but not yet have reached dispatch.
            approved = approval["state"] == "resolved" and (
                decision is True or isinstance(decision, dict) and decision.get("approved") is True)
            if not (withdrawn or approved):
                return args, False
        delivered = store.connection.execute(
            "SELECT 1 FROM mailbox m JOIN mailbox_lifecycle l ON l.message_id=m.id "
            "WHERE m.session_id=? AND m.consumed_run_id=? AND m.request_id LIKE 'subagent-steer:%' "
            "AND l.steering=1 AND l.state='consumed' LIMIT 1", (worker["session_id"], worker["run_id"])).fetchone()
    return args, delivered is not None


def document_locations(units):
    """Use native parser coordinates instead of interpreting document text as metadata."""
    locations = []
    for unit in units[:24]:
        location = {k: v for k, v in unit["location"].items()
                    if k in {"page", "paragraph", "table", "row", "slide", "shape"} and type(v) is int}
        for key in ("sheet", "cell"):
            if value := safe_text(unit["location"].get(key), 64):
                location[key] = value
        locations.append({**location, "excerpt": safe_text(unit["text"], 180)})
    return {"source_locations": locations, "locations_truncated": len(units) > len(locations),
            "source_has_text": any(unit["text"].strip() for unit in units)}


def _calls(store, worker):
    """Include admission failures. Only actual ledger rows can attest to a success."""
    rid = worker["run_id"]
    entries = {e["tool_call_id"]: e for e in store.tool_executions(rid)
               if e["session_id"] == worker["session_id"]}
    with store._lock:
        rows = store.connection.execute(
            "SELECT role,tool_call_id,CASE WHEN role='assistant' THEN json_extract(message_json,'$.tool_calls') "
            "ELSE json_extract(message_json,'$.metadata.error_category') END detail, "
            "json_extract(message_json,'$.metadata.outcome') AS outcome "
            "FROM messages WHERE run_id=? AND role IN ('assistant','tool') ORDER BY seq", (rid,)).fetchall()
    calls = {}
    for row in rows:
        if row["role"] == "assistant":
            calls.update({item["id"]: item for item in json.loads(row["detail"] or "[]")})
            continue
        cid = row["tool_call_id"]
        if cid in entries:
            yield entries.pop(cid)
        elif cid in calls and row["detail"]:
            call = calls[cid]
            arguments, withdrawn = _admission(store, worker, call, row)
            if withdrawn:
                continue
            yield {"tool_name": call["name"], "tool_call_id": cid, "arguments": arguments,
                   "id": None, "state": "failed_no_effect", "risk": None,
                   "result": {"is_error": True, "error_category": row["detail"]}}
    yield from entries.values()


def _registered_product(store, worker, result):
    candidates = [a for a in result.get("artifacts", []) if isinstance(a, dict) and a.get("kind") == "deliverable"
                  and a.get("run_id") == worker["run_id"] and a.get("session_id") == worker["session_id"]]
    if len(candidates) != 1:
        return None
    record = candidates[0]
    aid = record.get("artifact_id")
    if (not isinstance(aid, str) or not re.fullmatch(r"[a-f0-9]{32}", aid)
            or not _HASH.fullmatch(str(record.get("sha256"))) or type(record.get("size")) is not int
            or not isinstance(record.get("path"), str) or not _safe_path(record["path"])):
        return None
    with store._lock:
        events = store.connection.execute(
            "SELECT payload_json FROM events WHERE type='artifact.registered' AND run_id=? AND session_id=?",
            (worker["run_id"], worker["session_id"])).fetchall()
    if not any(record in json.loads(row[0]).get("artifacts", []) for row in events):
        return None
    return {"artifact_id": aid, "filename": Path(record["path"]).name, "size": record["size"],
            "sha256": record["sha256"], "mime_type": safe_text(record.get("mime_type"), 100),
            "download_path": "/artifacts/" + aid}


def _matches_source(source, path):
    """Keep an explicit directory in a citation. A basename alone cannot prove which copy was read."""
    expected = ntpath.normcase(ntpath.normpath(source))
    actual = ntpath.normcase(ntpath.normpath(path))
    return actual == expected or (not ntpath.isabs(expected) and actual.endswith("\\" + expected))


def _matches_read(source, record):
    return source == record.get("attachment_id") or _matches_source(source, record.get("path", ""))


def _search_matches(content, answer):
    try:
        matches = json.loads(content)
    except (ValueError, TypeError, RecursionError):
        return []
    if not isinstance(matches, list):
        return []
    found = []
    for match in matches:
        if (not isinstance(match, dict) or type(match.get("line")) is not int
                or not (path := _safe_path(match.get("path")))):
            continue
        found.append({"path": path, "line": match["line"], "excerpt": safe_text(match.get("text"), 200)})
    found.sort(key=lambda m: (f"{Path(m['path']).name}:{m['line']}" in answer, Path(m["path"]).name in answer),
               reverse=True)
    return found


def _read_details(record, result, answer):
    data, tool = result.get("data", {}), record["tool"]
    content = result.get("content", "")
    if _HASH.fullmatch(str(data.get("sha256"))):
        record["sha256"] = data["sha256"]
    record["truncated"] = data.get("truncated") is True or data.get("limit_reached") is True
    if tool == "file_read":
        for k in ("start_line", "start_column", "lines", "next_start_line", "next_start_column"):
            if type(data.get(k)) is int:
                record[k] = data[k]
        record["range_complete"] = data.get("range_complete") is True
        if data.get("deduplicated"):
            record["cached"] = True
            return
        if record.get("path") and "sha256" in record:
            name = ntpath.basename(record["path"])
            claims = [(source, int(line)) for source, line, _ in _LINES.findall(answer)
                      if ntpath.basename(source).casefold() == name.casefold() or source == record.get("attachment_id")]
            lines = content.split("\n")
            start = record.get("start_line", 1)
            offset = next((n - start for source, n in claims if _matches_read(source, record)
                           and start <= n < start + record.get("lines", 0)), None)
            if claims and offset is None:
                record["omitted_lines"] = record.get("lines", 0)
                return
            offset = offset or 0
            if not _PRIVATE.search(name) and not contains_sensitive_text(content):
                excerpt = safe_text("\n".join(lines[offset:min(offset + 3, record.get("lines", 0))]), 320)
                record.update(excerpt=excerpt, excerpt_start_line=start + offset,
                              omitted_lines=max(0, record.get("lines", 0) - len(excerpt.splitlines())))
            if not record.get("excerpt") and record.get("lines"):
                record["withheld"] = True
    elif tool == "text_search":
        matches = _search_matches(content, answer)
        record.update(matches=matches[:3], truncated=record["truncated"] or len(matches) > 3 or
                      (data.get("count") or 0) > len(matches))
        if matches:
            record.update(line=matches[0]["line"], excerpt=matches[0]["excerpt"])
    elif tool in _DOCS:
        if not record.get("path"):
            record["withheld"] = True
            return
        locations = []
        for entry in data.get("source_locations", [])[:24]:
            if not isinstance(entry, dict):
                continue
            item = {k: v for k, v in entry.items()
                    if k in {"page", "paragraph", "table", "row", "slide", "shape"} and type(v) is int}
            for key in ("sheet", "cell", "excerpt"):
                if value := safe_text(entry.get(key), 180):
                    item[key] = value
            locations.append(item)
        locations.sort(key=lambda x: bool((x.get("cell") and x["cell"] in answer)
                       or (x.get("page") and re.search(fr"(?:第|p\.?|page)\s*{x['page']}(?!\d)", answer, re.IGNORECASE))), reverse=True)
        record.update(locations=locations[:3], truncated=record["truncated"] or bool(data.get("locations_truncated"))
                      or len(locations) > 3 or "Extraction budget reached" in data.get("warnings", []))
        if locations:
            record["excerpt"] = locations[0].get("excerpt", "")
    elif tool in _IMAGES:
        record["pages"] = [n for n in data.get("pages", []) if type(n) is int][:10]
        image = next((a for a in result.get("artifacts", []) if isinstance(a, dict) and
                      a.get("kind") == "rendered-image"), {})
        if _HASH.fullmatch(str(image.get("source_sha256"))):
            record["sha256"] = image["source_sha256"]


def bounded_evidence(evidence, max_chars):
    """Prefer the ranked facts. Never truncate through an identifier or a JSON structure."""
    output = {"records": [], "gaps": [], "file_reads": [], "file_read_count": evidence.get("file_read_count", 0),
              "truncated": bool(evidence.get("truncated"))}
    used = len(dumps(output))
    if used > max_chars:
        return {"truncated": True} if max_chars >= 18 else {}
    # Many short, intentionally partial probes must not displace the cited
    # record. Keep required failures and invalid references first.
    gaps = evidence.get("gaps", [])
    priority = [g for g in gaps if g.get("required") or g.get("reason") == "unverified_reference"]
    rest = [g for g in gaps if not g.get("required") and g.get("reason") != "unverified_reference"]
    for key, items in (("gaps", priority), ("records", evidence.get("records", [])[:1]), ("gaps", rest),
                       ("records", evidence.get("records", [])[1:]), ("file_reads", evidence.get("file_reads", []))):
        for item in items:
            size = len(dumps(item)) + 1
            if size + used > max_chars:
                output["truncated"] = True
                continue
            output[key].append(item)
            used += size
    return output


def _attachment(binding, path):
    return next((grant for grant in binding.get("attachment_grants", [])
                 if path in (grant["attachment_id"], grant["path"])), None)


def _resource(entry, binding, worker):
    args, result = entry["arguments"], entry.get("result") or {}
    data = result.get("data") or {}
    tool = entry["tool_name"]
    path = args.get("path") if isinstance(args, dict) else None
    if tool == "file_read" or tool in _WRITES:
        path = data.get("path", path)
    elif tool in _DOCS:
        path = data.get("source", path)
    if (tool in _FILES and isinstance(args, dict)
            and (grant := _attachment(binding, path) or _attachment(binding, args.get("path")))):
        return ("attachment", grant["attachment_id"]), _safe_path(grant["filename"])
    return _key(path, worker["cwd"]), _safe_path(path)


def _citation_gaps(answer, records, known_calls, grants):
    """Check references against the captured ranges. A full file hash is not a read receipt for every line."""
    gaps = []
    for source, line, last in _LINES.findall(answer)[:48]:
        start, end = int(line), int(last or line)
        ranges = []
        sources = {g["attachment_id"] for g in grants if source.casefold() == g["filename"].casefold()}
        for _, record in records:
            if record["status"] != "ok":
                continue
            if (record["tool"] == "file_read" and not record.get("cached") and record.get("range_complete")
                    and _matches_read(source, record)):
                first = record.get("start_line", 1)
                sources.add(record.get("attachment_id") or ntpath.normcase(record["path"]))
                ranges.append((first, first + record.get("lines", 0) - 1))
            for match in record.get("matches", []):
                origin = ntpath.normpath(ntpath.join(record.get("path", ""), match["path"]))
                if _matches_source(source, origin):
                    sources.add(ntpath.normcase(origin))
                    ranges.append((match["line"], match["line"]))
        cursor = start
        for left, right in sorted(ranges):
            if left <= cursor <= right:
                cursor = right + 1
        if start < 1 or end < start or cursor <= end or len(sources) != 1:
            gaps.append({"tool": "file_read", "reason": "unverified_reference", "required": False,
                         "path": _safe_path(source), "line": start})
    for call, eid in _CALLS.findall(answer)[:32]:
        if (call or eid) not in known_calls:
            gaps.append({"tool": "receipt", "reason": "unverified_reference", "required": False,
                         "call_id": safe_text(call or eid, 120)})
    return gaps


def handoff(worker):
    """No file grants, artifact handles or attachment-derived text in secondary handoffs."""
    scope = ({"workspace_strategy": "isolated", "original_project_modified": False}
             if worker.get("workspace_strategy") == "isolated" else {})
    if worker.get("attachments") or any(r.get("attachment_id") for r in worker["evidence"].get("records", [])):
        return {**scope, "state": worker["state"], "untrusted": True, "answer": "",
                "evidence": {"truncated": True, "attachment_content_withheld": True}}
    proof = bounded_evidence(worker["evidence"], 3000)
    proof["records"] = [{k: v for k, v in item.items() if k not in {"artifact_id", "download_path"}}
                        for item in proof.get("records", [])]
    return {**scope, "state": worker["state"], "untrusted": True, "answer": safe_text(worker["answer"], 1200),
            "evidence": proof}


def _operations(family, key, entry):
    """A new hash may fix a failed write. It cannot authorize a different edit."""
    name, arguments = entry["tool_name"], entry["arguments"]
    exact = hashlib.sha256(dumps([name, arguments]).encode()).digest()
    denied = (family, key, "denied", exact)
    if key and family == "read":
        return (family, key), denied
    if key and name in _WRITES and isinstance(arguments, dict):
        intent = {k: v for k, v in arguments.items() if k not in {"path", "expected_hash"}}
        intent.setdefault("encoding", "utf-8")
        if name == "file_write":
            intent.setdefault("mode", "create")
        else:
            intent.setdefault("replace_all", False)
        return (family, key, hashlib.sha256(dumps([name, intent]).encode()).digest()), denied
    return (family, key, exact), denied


def _command_outputs(entry, binding, worker, writes):
    """Only successful isolated MXC commands can attest to changed, declared outputs."""
    result = entry["result"]
    data = result.get("data") or {}
    outputs = data.get("declared_outputs")
    if (binding.get("workspace_strategy") != "isolated" or result.get("outcome") != "known"
            or entry["state"] not in {"committed", "checkpointed"} or entry["risk"] != "execute"
            or type(data.get("pid")) is not int or data["pid"] <= 0 or data.get("exit_code") != 0
            or not isinstance(data.get("sandbox"), dict) or data["sandbox"].get("backend") != "mxc"
            or not isinstance(outputs, list) or len(outputs) > 24):
        return
    for output in outputs:
        if not isinstance(output, dict):
            continue
        name, digest = output.get("path"), output.get("sha256")
        old = output.get("before_sha256")
        if (not name or _safe_path(name) != name or Path(name).is_absolute() or ".." in Path(name).parts
                or not isinstance(digest, str) or not _HASH.fullmatch(digest)
                or old == digest or "before_sha256" not in output
                or old is not None and (not isinstance(old, str) or not _HASH.fullmatch(old))):
            continue
        key = _key(name, worker["cwd"])
        if key in writes:
            yield key, {"path": name, "sha256": digest}


def worker_evidence(store, worker, binding, answer):
    """Derive evidence and unresolved obligations from this run in transcript order."""
    def target(raw):
        if binding.get("workspace_strategy") == "isolated":
            return _key(copy_relative(raw, binding), worker["cwd"])
        return _key(raw, binding["source_cwd"])

    # A workspace file and an attachment can have exactly the same basename.
    # Match only explicit grants, never names or containing directories.
    reads = {}
    for path in binding.get("required_reads", []):
        grant = _attachment(binding, path)
        key = ("attachment", grant["attachment_id"]) if grant else target(path)
        reads[key] = path
    writes = {target(p): p for p in binding.get("required_writes", [])}
    seen_reads, seen_writes, pending, records, gaps, artifacts = set(), set(), {}, [], [], []
    known_calls = set()
    for index, entry in enumerate(_calls(store, worker)):
        if not (result := entry.get("result")):
            continue
        name, cid = entry["tool_name"], entry["tool_call_id"]
        if name == "ask_user_question" and entry["state"] != "outcome_unknown" and _withdrawn_question(store, entry):
            continue
        key, path = _resource(entry, binding, worker)
        tool = safe_text(name, 100)
        status = "unknown" if entry["state"] == "outcome_unknown" else "error" if result["is_error"] else "ok"
        rec = {"id": entry["id"], "call_id": safe_text(cid, 120), "tool": tool, "status": status}
        if path and name in _READS | _WRITES | {"present_deliverable"}:
            rec["path"] = path
        family = ("read" if name in _FILES else "write" if name in _WRITES else name)
        operation, denied = _operations(family, key, entry)
        required = (family == "read" and key in reads) or (family == "write" and key in writes)
        if status == "ok":
            data = result.get("data") or {}
            if name in _READS:
                grant = _attachment(binding, key[1]) if isinstance(key, tuple) and key[0] == "attachment" else None
                if grant:
                    rec["attachment_id"] = grant["attachment_id"]
                _read_details(rec, result, answer)
                if name in _FILES and key:
                    cached = rec.get("cached") and key in seen_reads and data.get("original_tool_call_id") in known_calls
                    if grant and rec.get("sha256") != grant["sha256"]:
                        rec = {**{k: rec[k] for k in ("id", "call_id", "tool")}, "status": "error", "reason": "validation"}
                    elif ((name == "file_read" and ("sha256" not in rec or
                            not cached and not rec.get("lines") and rec.get("start_line") != 1))
                            or (name in _DOCS and data.get("source_has_text") is False)):
                        rec.update(status="error", reason="empty_read")
                    else:
                        seen_reads.add(key)
                if rec.get("truncated") or rec.get("withheld"):
                    gaps.append({**{k: rec[k] for k in ("id", "tool", "path") if k in rec},
                                 "reason": "withheld" if rec.get("withheld") else "truncated", "required": False})
            elif name in _WRITES:
                if key and _HASH.fullmatch(str(data.get("sha256"))) and data.get("path"):
                    rec.update(sha256=data["sha256"], bytes=data["bytes"] if type(data.get("bytes")) is int else None)
                    seen_writes.add(key)
                else:
                    rec["status"] = "error"
            elif name == "present_deliverable":
                if product := _registered_product(store, worker, result):
                    rec.update(product)
                    artifacts.append(product)
                else:
                    rec["status"] = "error"
        if name in _COMMANDS:
            code = (result.get("data") or {}).get("exit_code")
            rec["exit_code"] = code if type(code) is int else None
            if rec["exit_code"] not in (None, 0):
                rec["status"] = "error" if status != "unknown" else status
            if rec["status"] == "ok":
                for target_key, output in _command_outputs(entry, binding, worker, writes):
                    seen_writes.add(target_key)
                    rec.setdefault("outputs", []).append(output)
                    required = True
        if rec["status"] == "ok":
            if entry["id"]:
                known_calls.update((cid, entry["id"]))
            if family != "read" or key in seen_reads:
                pending.pop(operation, None)
                pending.pop(denied, None)
        if rec["status"] != "ok":
            reason = result.get("error_category")
            rec.setdefault("reason", reason if reason in _REASONS else "failed")
            fatal = ("permission_denied" if reason == "permission" else "write_failed" if name in _WRITES
                     else "read_failed" if required and family == "read" else "check_failed"
                     if name in _COMMANDS | {"present_deliverable"} or entry["risk"] in {"write", "external", "execute"} else None)
            gap = {k: rec[k] for k in ("id", "call_id", "tool", "path", "reason") if k in rec}
            pending[denied if reason == "permission" else operation] = (fatal, {**gap, "required": bool(fatal)})
        if name in _READS | _WRITES | _COMMANDS | {"present_deliverable"} or rec["status"] != "ok":
            cited = bool((path and Path(path).name in answer) or (entry["id"] and entry["id"] in answer)
                         or (rec.get("attachment_id") and rec["attachment_id"] in answer)
                         or (len(cid) >= 4 and cid in answer))
            priority = (cited, required, name in _WRITES | _COMMANDS | {"present_deliverable"}, index)
            records.append((priority, rec))
    for family, targets, seen in (("read", reads, seen_reads), ("write", writes, seen_writes)):
        for key, path in targets.items():
            if key not in seen and not any(op[:2] == (family, key) for op in pending):
                pending.setdefault((family, key), (family + "_failed", {
                    "tool": "file_" + family, "path": _safe_path(path), "reason": "missing", "required": True}))
    # A failed optional probe is a gap, not a failed assignment. If every
    # attempted source read failed there is no evidence for an all-clear.
    for operation, (failure, gap) in list(pending.items()):
        if operation[0] == "read" and not failure and not seen_reads and not any(
                item["tool"] in _READS and item["status"] == "ok" for _, item in records):
            pending[operation] = ("read_failed", {**gap, "required": True})
    failures = {f for f, _ in pending.values() if f}
    failure = next((key for key in _FAILURE if key in failures), None)
    citations = _citation_gaps(answer, records, known_calls, binding.get("attachment_grants", []))
    gaps = [gap for _, gap in pending.values()] + citations + gaps
    ranked = [r for _, r in sorted(records, key=lambda row: row[0], reverse=True)]
    file_reads = [{k: v for k, v in r.items() if k not in {"tool", "status", "excerpt"}} for r in ranked
                  if r["tool"] == "file_read" and r["status"] == "ok" and r.get("sha256") and not r.get("cached")]
    value = {"records": ranked[:48], "gaps": gaps[:32], "file_read_count": len(file_reads),
             "file_reads": file_reads[:24], "truncated": len(ranked) > 48 or len(gaps) > 32 or len(file_reads) > 24}
    return bounded_evidence(value, 32000), failure, artifacts[:16]


def apply_worker_evidence(store, worker, binding, value):
    """The public answer and state must agree with the trusted evidence. Raw runs remain intact."""
    value.update(weight=binding.get("budget_weight", 1), budget_weight=binding.get("budget_weight", 1),
                 is_verifier=binding.get("is_verifier", False), profile=binding.get("profile"),
                 required_reads=binding.get("required_reads", []), required_writes=binding.get("required_writes", []),
                 attachments=[a["attachment_id"] for a in binding.get("attachment_grants", [])],
                 evidence={"records": [], "gaps": [], "file_reads": [], "file_read_count": 0, "truncated": False},
                 artifacts=[], failure_reason=None)
    if value.get("run_status") in TERMINAL:
        proof, failure, products = worker_evidence(store, worker, binding, value["answer"] or "")
        value.update(evidence=proof, artifacts=products)
        if value["state"] == "completed" and failure:
            value.update(state="failed", failure_reason=failure)
    if value["state"] != "completed":
        value["answer"] = ""
        if value["state"] in {"failed", "cancelled", "needs_reconciliation"}:
            reason = value.get("failure_reason") or value.get("run_status") or value["state"]
            if reason == "needs_reconciliation" and value["state"] == "failed":
                value.update(error="操作结果已核验，子任务未完成。", failure_reason="failed")
            else:
                value.update(error=_FAILURE.get(reason, _FAILURE["failed"]), failure_reason=reason)
    elif value["answer"] and contains_sensitive_text(value["answer"]):
        value["answer"] = "回答包含敏感信息，已隐藏。"
        value["evidence"]["gaps"].append({"tool": "answer", "reason": "withheld", "required": False})
    elif len(value["answer"] or "") > 16000:
        value["answer"] = value["answer"][:16000] + "\n…"
        value["evidence"]["truncated"] = True
    return value
