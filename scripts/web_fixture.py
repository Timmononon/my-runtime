"""Offline workbench QA server; never imported or packaged by production Aster.

Every run uses the real coordinator, policy, journal, tools and HTTP API. Only
the model is scripted. State and credentials are temporary test data.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import socket
import tempfile
import time
import uuid
from functools import partial
from pathlib import Path

import httpx
import uvicorn
import yaml

from aster.api import create_app
from aster.domain import ModelTurn, ToolCall, ToolResult, ToolSpec, Usage
from aster.engine import FakeModel
from aster.maintenance import resolve_artifact
from aster.providers.deepseek import ProviderError, encode_messages
from aster.service import RunCoordinator


class MemoryCredentials:
    """Synthetic keys stay in this test process; never reads an OS vault."""

    def __init__(self):
        self.values = {"deepseek": "offline-fixture-synthetic-key"}

    def get(self, name="deepseek", **kwargs):
        return self.values.get(name)

    def set(self, name, value):
        self.values[name] = value

    def delete(self, name):
        self.values.pop(name, None)

    def resolve(self, reference):
        raise ValueError("Offline workbench fixture has no provider credentials")


class UnknownUpdateFixture:
    """Enabled only in a disposable workspace with an explicit QA fault marker."""

    spec = ToolSpec("qa_uncertain_update", "Offline acknowledgement fault", {"type": "object"}, risk="write")

    async def execute(self, arguments, context):
        return ToolResult("Missing acknowledgement", True, "interrupted", "unknown")


class WorkbenchFixtureModel:
    """Explicit Chinese test commands produce deterministic, real tool workflows."""

    model = "offline-workbench-fixture"

    def __init__(self, data_dir: Path, settings):
        self.data_dir = data_dir
        self.settings = settings
        self.model = settings["model"]
        self.delegate = None
        self.cancel = None
        self.reconnect = False

    def subagent_plan(self, prompt):
        """Exercise real reader or writer tools before accepting the parent's evidence."""
        assignment = self.settings.get("_local_task") or {}
        if not assignment and prompt == "请核对 Project K 的报告语言并整理交付清单":
            # Distinct parent and worker charges catch accidental double counting.
            usage = Usage(input_tokens=1040, output_tokens=10)

            def summarize(items, _tools):
                completed = json.loads(items[-1].content)["state"] == "completed"
                return ModelTurn("项目说明已核对，交付清单可下载。" if completed else "项目交付准备尚未完成。", usage=usage)

            return [ModelTurn(tool_calls=[ToolCall("prepare-delivery", "task_delegate", {
                "title": "Project K 交付准备", "goal": prompt,
                "workers": [{"title": "核对报告语言", "role": "worker", "goal": "读取项目说明并确认报告语言"},
                            {"title": "整理交付清单", "role": "worker", "goal": "生成项目交付清单并登记成果"}]})],
                usage=usage), summarize]
        if assignment.get("subagent_mode") == "work" and prompt == "读取项目说明并确认报告语言":
            usage = Usage(input_tokens=240, output_tokens=10)
            note = Path(assignment["source_cwd"]) / "fixture-note.txt"
            return [ModelTurn(tool_calls=[ToolCall("read-note", "file_read", {"path": str(note)})], usage=usage),
                    ModelTurn(tool_calls=[ToolCall("choose-language", "ask_user_question", {
                        "question": "项目报告使用哪种语言？", "options": ["中文", "英文"]})], usage=usage),
                    ModelTurn("已核对项目说明并确认报告语言。", usage=usage)]
        if assignment.get("subagent_mode") == "work" and prompt == "生成项目交付清单并登记成果":
            usage = Usage(input_tokens=600, output_tokens=40)
            name = "delivery-checklist.txt"
            return [ModelTurn(tool_calls=[ToolCall("find-tools", "tool_search", {
                        "query": "select:file_write,present_deliverable"})], usage=usage),
                    ModelTurn(tool_calls=[ToolCall("save-checklist", "file_write", {
                        "path": name, "content": "Project K 交付清单\n项目说明\n验收报告\n"})], usage=usage),
                    ModelTurn(tool_calls=[ToolCall("publish-checklist", "present_deliverable", {
                        "path": name, "title": "项目交付清单"})], usage=usage),
                    ModelTurn("已登记项目交付清单。", usage=usage)]
        if not assignment and prompt == "更新项目周报并生成交付清单":
            def review_copy(items, tools):
                evidence = json.loads(next(item.content for item in reversed(items)
                                           if item.role == "tool" and item.tool_call_id == "weekly"))
                assert evidence["state"] == "completed"
                return ModelTurn("周报和交付清单已在独立副本中准备好，请核对变更。")

            return [ModelTurn(tool_calls=[ToolCall("weekly", "task_delegate", {
                "title": "更新项目周报", "goal": prompt, "workers": [
                    {"title": "周报整理", "role": "worker", "goal": "整理本周的交付文件",
                     "required_writes": ["summary.md", "report.csv"]}]})]), review_copy]
        if assignment.get("workspace_strategy") == "isolated" and prompt == "整理本周的交付文件":
            return [
                ModelTurn(tool_calls=[ToolCall("find-update", "tool_search", {"query": "select:file_write"})]),
                ModelTurn(tool_calls=[ToolCall("report", "file_write", {
                    "path": "report.csv", "content": "项目,状态\n文档审核,已完成\n接口验收,待复核\n"})]),
                ModelTurn(tool_calls=[ToolCall("summary", "file_write", {
                    "path": "summary.md", "mode": "overwrite",
                    "expected_hash": hashlib.sha256("本周进度\n文档审核中\n".encode()).hexdigest(),
                    "content": "本周进度\n文档审核已完成\n接口验收待复核\n"})]),
                ModelTurn("更新了 summary.md 和 report.csv，待审查。"),
            ]
        if not assignment and prompt == "核对 Project K 的两份交付时间并补查":
            def add_batch(items, tools):
                assert [t.name for t in tools] == ["task_delegate"]
                result = json.loads(items[-1].content)
                assert result["batch_count"] == 1 and result["peer_message_count"] == 1
                assert result["workers"][1]["answer"] == "已收到核验建议，采用中文。"
                return ModelTurn(tool_calls=[ToolCall("extra-reader", "task_delegate", {
                    "title": "补查", "goal": "复查时间", "workers": [{"title": "补查时间", "goal": "核查 B.txt"}]})])

            def combine_batches(items, tools):
                result = json.loads(items[-1].content)
                assert [w["batch"] for w in result["workers"]] == [1, 1, 2]
                assert "14 小时" in result["workers"][-1]["answer"]
                return ModelTurn("补查记录 B，确认是 14 小时。")

            return [ModelTurn(tool_calls=[ToolCall("first-pair", "task_delegate", {
                "title": "交付核验", "goal": prompt,
                "workers": [{"title": "发送建议", "goal": "发送核验建议"},
                            {"title": "核对要求", "goal": "核对报告语言", "role": "worker"}]})]),
                    add_batch, combine_batches]
        if assignment.get("subagent_mode") == "auto" and prompt == "发送核验建议":
            def send_hint(items, tools):
                note = next(t for t in tools if t.name == "subagent_message")
                recipient, = note.parameters["properties"]["to_worker_id"]["enum"]
                return ModelTurn(tool_calls=[ToolCall("send-hint", "subagent_message", {
                    "to_worker_id": recipient, "text": "建议补查记录 B。"})])

            return [send_hint, ModelTurn("已提交核验建议。")]
        if assignment.get("subagent_mode") == "auto" and prompt == "核对报告语言":
            def check_hint(items, tools):
                assert any("建议补查记录 B。" in item.content for item in items if item.role == "user")
                assert "中文" in items[-1].content
                return ModelTurn("已收到核验建议，采用中文。")

            return [ModelTurn(tool_calls=[ToolCall("report-language", "ask_user_question", {
                "question": "选择报告语言", "options": ["中文", "English"]})]), check_hint]
        if assignment.get("subagent_mode") == "work" and prompt == "检查受限写入":
            # A deliberately overconfident answer must remain in raw history
            # only when the real file tool was blocked by policy or the owner.
            return [ModelTurn(tool_calls=[ToolCall("discover", "tool_search", {"query": "select:file_write"})]),
                    ModelTurn(tool_calls=[ToolCall("probe", "file_write", {
                        "path": "scope-probe.txt", "content": "fixture"})]),
                    ModelTurn("误报样例：已成功写入 scope-probe.txt。")]
        if not assignment and prompt == "测试子任务的写入限制":
            def denied(items, tools):
                assert not tools
                result = next(item for item in reversed(items) if item.tool_call_id == "scope-check")
                evidence = json.loads(result.content)
                worker, = evidence["workers"]
                assert worker["state"] == "failed" and not worker["answer"]
                assert "误报样例" not in result.content
                return ModelTurn("写入未完成，未确认生成文件。")

            return [ModelTurn(tool_calls=[ToolCall("scope-check", "task_delegate", {
                "title": "检查受限操作", "goal": "检查沙箱范围",
                "workers": [{"title": "核验范围", "goal": "检查受限写入", "role": "worker"}]})]), denied]
        if assignment.get("subagent_mode") == "work" and prompt == "离线回执故障":
            return [ModelTurn(tool_calls=[ToolCall("fault", "qa_uncertain_update", {})])]
        if not assignment and prompt == "测试 Project K 未知更新":
            return [ModelTurn(tool_calls=[ToolCall("dispatch-fault", "task_delegate", {
                "title": "回执检查", "goal": "检查更新结果",
                "workers": [{"title": "核验更新", "goal": "离线回执故障", "role": "worker"}]})])]
        if assignment.get("is_verifier") and prompt.startswith("Independently check"):
            reports = json.loads(prompt.split("\n", 1)[1])
            assert all(report["state"] == "completed" for report in reports)
            assert any("B.txt 记录的是 14 小时" in report["answer"] for report in reports)
            return [ModelTurn("独立核查了第二份交付记录。")]
        check = prompt.split("\n", 1)[0]
        if assignment.get("subagent_mode") in {"review", "auto"} and check in {"核查 A.txt", "核查 B.txt"}:
            name = check.split()[-1]
            if "Historical observations only" in prompt:
                assert name == "A.txt" and "A.txt 记录的是 11 小时" in prompt and "B.txt 记录的是" not in prompt
            path = Path(assignment["source_cwd"]) / name

            async def extract(items, _tools):
                observation = next(item for item in reversed(items) if item.role == "tool")
                assert not observation.metadata.get("is_error")
                hours = re.search(r"Project K: (\d+) hours", observation.content)
                assert hours
                await asyncio.sleep(0.6)  # Keep a real, observable overlap in the UI fixture.
                return ModelTurn(f"{name} 记录的是 {hours[1]} 小时。")

            return [ModelTurn(tool_calls=[ToolCall("read-record", "file_read", {"path": str(path)})]), extract]

        if assignment.get("subagent_mode") == "work" and prompt == "写入核验备注":
            def written(items, _tools):
                result = next(item for item in reversed(items) if item.role == "tool")
                return ModelTurn("备注写入未获批准。" if result.metadata.get("is_error") else "已写入核验备注。")

            return [ModelTurn(tool_calls=[ToolCall("find-write", "tool_search", {"query": "select:file_write"})]),
                    ModelTurn(tool_calls=[ToolCall("write-note", "file_write", {
                        "path": "checked.txt", "content": "Project K\n" + "请核对交付时间。\n" * 35})]), written]

        followup = check == "补查 Project K 的首份交付记录"
        if not assignment and followup:
            assert "A.txt 记录的是 11 小时" in prompt and "B.txt 记录的是" not in prompt
        report = prompt == "为 Project K 生成验收报告"
        if assignment or not (followup or report or check in {"核对 Project K 的两份交付时间", "为 Project K 写入备注并确认语言"}):
            return None
        review = "交付时间" in prompt or followup
        workers = ([{"title": f"记录 {letter}", "goal": f"核查 {letter}.txt", "role": "reader"}
                    for letter in "AB"] if review else [
                        {"title": "交付记录", "goal": "写入核验备注", "role": "worker"},
                        {"title": "语言确认", "goal": "测试提问", "role": "worker"}])
        if followup:
            workers = workers[:1]
        if report:
            workers = [{"title": "工作台报告", "goal": "测试审批", "role": "worker"}]
        call_id = "delegate-" + uuid.uuid4().hex

        def combine(items, tools):
            result = next(item for item in reversed(items) if item.role == "tool" and item.tool_call_id == call_id)
            evidence = json.loads(result.content)
            assert [t.name for t in tools] == ([] if followup or evidence["state"] != "completed" else ["task_delegate"])
            assert evidence["source"] == "subagent_results"
            assert len([w for w in evidence["workers"] if not w["is_verifier"]]) == len(workers)
            if evidence["state"] != "completed":
                return ModelTurn("部分子任务未完成，无法确认交付。")
            answers = []
            for worker in evidence["workers"]:
                assert worker["state"] == "completed" and worker["answer"]
                if worker["is_verifier"]:
                    assert worker["role"] == "reader" and "独立核查了第二份" in worker["answer"]
                elif review:
                    name = Path(worker["file_reads"][0]["path"]).name
                    assert worker["answer"].startswith(name)
                answers.append(worker["answer"])
            if followup:
                return ModelTurn("本轮只补查了一份交付记录。" + answers[0])
            if report:
                assert "报告已生成" in answers[0]
                return ModelTurn("已生成核验报告。")
            if review:
                assert len(set(re.findall(r"(\d+) 小时", "".join(answers)))) == 2
                return ModelTurn("".join(answers) + "两份交付记录存在冲突，需要核实。")
            assert any("已写入核验备注" in text for text in answers) and any("中文" in text for text in answers)
            return ModelTurn("".join(answers))

        return [ModelTurn(tool_calls=[ToolCall(call_id, "task_delegate", {
            "title": "交付时间核查" if review else "记录交付备注", "goal": check, "workers": workers})]), combine]

    def plan(self, messages):
        user = next(message for message in reversed(messages) if message.role == "user")
        prompt = user.content
        if "测试取消" in prompt:
            async def wait_for_cancel(_messages, _tools):
                await self.cancel.wait()
                raise asyncio.CancelledError
            return [wait_for_cancel]
        if "测试长对话" in prompt:
            return [ModelTurn("离线验收：长对话上下文样本。" + "保留原始记录，压缩只影响模型活动上下文。" * 160)]
        if "测试轨迹" in prompt:
            return [ModelTurn(tool_calls=[ToolCall("timeline-read", "file_read", {"path": "fixture-note.txt"}),
                                         ToolCall("timeline-list", "directory_list", {"path": "."})],
                              usage=Usage(input_tokens=100, output_tokens=20, cache_hit_tokens=40, cache_miss_tokens=60)),
                    ModelTurn("离线验收：真实只读工具批次已完成。", usage=Usage(input_tokens=200, output_tokens=30,
                                                                          cache_hit_tokens=100, cache_miss_tokens=100))]
        if "测试技能权限" in prompt:
            return [ModelTurn(tool_calls=[ToolCall("skill-discover", "tool_search", {"query": "select:file_write"})]),
                    ModelTurn(tool_calls=[ToolCall("skill-denied", "file_write", {"path": "skill-must-not-write.txt", "content": "blocked"})]),
                    ModelTurn("离线验收：已执行所选技能的权限检查。")]
        if "测试提问" in prompt:
            def answered(items, _tools):
                if self.settings.get("_local_task", {}).get("subagent_mode") == "work" and any(
                        item.role == "user" and "请改为采用中文。" in item.content for item in items):
                    return ModelTurn("根据本项补充改用中文。")
                value = next(item for item in reversed(items) if item.role == "tool")
                # The live model projection carries structured fields in a text
                # prefix, not a second private metadata.data copy.
                answer = json.loads(value.content.rsplit("\n\n", 1)[-1])
                return ModelTurn("离线验收：收到选择 " + json.dumps(answer, ensure_ascii=False))
            return [ModelTurn(tool_calls=[ToolCall("fixture-question", "ask_user_question", {
                "question": "这份报告使用哪种语言？", "options": ["中文", "English"]})]), answered]
        if "测试审批" in prompt:
            name = "workbench-report-" + uuid.uuid4().hex[:8] + ".html"
            content = ('<!doctype html><meta charset="utf-8"><title>Aster 验收报告</title>'
                       '<style>body{font-family:system-ui;margin:48px;color:#172333}h1{color:#ff6900}</style>'
                       '<h1>ASTER WORKBENCH VERIFIED</h1><p>由已批准的真实 file_write 工具创建。</p>')

            def present(items, _tools):
                result = next(item for item in reversed(items) if item.role == "tool")
                if result.metadata.get("is_error"):
                    return ModelTurn("离线验收：写入没有获准，未创建交付物。")
                return ModelTurn(tool_calls=[ToolCall("fixture-present", "present_deliverable", {
                    "path": name, "title": "Aster 验收报告", "preview": True})])

            return [
                ModelTurn(tool_calls=[ToolCall("fixture-discover", "tool_search", {
                    "query": "select:file_write,present_deliverable"})]),
                ModelTurn("离线验收：准备创建本地报告，请确认文件写入。", tool_calls=[
                    ToolCall("fixture-write", "file_write", {"path": name, "content": content})]),
                present, ModelTurn("离线验收：报告已生成，可以下载或打开静态预览。"),
            ]
        if user.metadata.get("artifacts"):
            # Exercise the real image wire encoder without making any model call.
            encoded = encode_messages([user], self.data_dir / "artifacts", partial(resolve_artifact, self.data_dir))
            images = sum(part.get("type") == "input_image" for item in encoded
                         for part in item.get("content", []) if isinstance(part, dict))
            names = [Path(item["path"]).name for item in user.metadata["artifacts"]]
            return [ModelTurn("离线验收：已读取附件 " + "、".join(names) + f"；有效图片 {images} 张。")]
        self.reconnect = "测试重连" in prompt
        text = "离线验收：" + ("事件重连应保持这段文字完整且只出现一次。" * 8 if self.reconnect
                           else "你好，我是 Aster。聊天、事件和历史均来自当前临时 Runtime。")
        return [ModelTurn(text)]

    async def generate(self, messages, tools, *, system, emit=None, cancel=None):
        self.cancel = cancel
        with (self.data_dir / "fixture-model-calls.jsonl").open("a", encoding="utf-8") as receipt:
            receipt.write(json.dumps({"model": self.settings.get("model"), "reasoning_effort": self.settings.get("reasoning_effort"),
                                      "provider_id": self.settings.get("_provider", {}).get("id"),
                                      "tool_count": len(tools),
                                      "helper": system.startswith(("Compress the quoted conversation", "Extract durable knowledge")),
                                      "skill_instruction_seen": "QA_SELECTED_SKILL_INSTRUCTION" in system}, ensure_ascii=False) + "\n")
        if system.startswith("Extract durable knowledge"):
            return ModelTurn("NONE")
        if system.startswith(("Summarize the quoted archived conversation", "Compress the quoted conversation")):
            if any("QA_BLOCK_SUMMARY_UNTIL_CANCEL" in message.content for message in messages):
                if emit:
                    await emit("model.text.delta", {"text": "Offline summary waiting for explicit cancellation."})
                await cancel.wait()
                raise asyncio.CancelledError
            return ModelTurn("Goal: offline context fixture.\nConstraints: preserve archive.\nCompleted evidence: consult original records.\nOpen work: continue.\nReferences: original session history.")
        if self.delegate is None:
            user_text = next(item.content for item in reversed(messages) if item.role == "user")
            scenario = None
            tool_names = [tool.name for tool in tools]
            if (self.settings.get("_local_task", {}).get("subagent_mode") or tool_names == ["task_delegate"]
                    or "task_delegate" in tool_names and user_text.startswith("核对 Project K 的两份交付时间")):
                scenario = self.subagent_plan(user_text)
            self.delegate = FakeModel(scenario or self.plan(messages))
            if "测试取消" in next(item.content for item in reversed(messages) if item.role == "user") and emit:
                await emit("model.text.delta", {"text": "离线验收：任务正在等待，可随时停止。"})

        async def streamed(kind, payload):
            if kind == "model.text.delta":
                text = payload["text"]
                width = 512 if len(text) > 2000 else 3 if self.reconnect else 8
                for start in range(0, len(text), width):
                    if cancel and cancel.is_set():
                        raise asyncio.CancelledError
                    await emit(kind, {"text": text[start:start + width]})
                    await asyncio.sleep(0.003 if len(text) > 2000 else 0.06 if self.reconnect else 0.03)
            else:
                await emit(kind, payload)

        return await self.delegate.generate(messages, tools, system=system,
                                            emit=streamed if emit else None, cancel=cancel)


async def serve_fixture(ready_file: Path, stop_file: Path, *, port=0, lifetime=900):
    with tempfile.TemporaryDirectory(prefix="aster-web-fixture-") as directory:
        root = Path(directory)
        data, workspace = root / "state", root / "workspace"
        data.mkdir()
        workspace.mkdir()
        (workspace / "fixture-note.txt").write_text("Offline workbench fixture only.\n", encoding="utf-8")
        (data / "config.yaml").write_text(yaml.safe_dump({"cwd": str(workspace), "model": "deepseek-flash",
                                                       "runtime": {"deadline_seconds": 180}}), encoding="utf-8")
        skill = data / "skills" / "qa-selected-skill"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: qa-selected-skill\ndescription: 离线验收的只读工作流\nallowed-tools: [file_read]\n---\nQA_SELECTED_SKILL_INSTRUCTION\n", encoding="utf-8")
        token = secrets.token_urlsafe(36)
        coordinator = RunCoordinator(data, model_factory=lambda settings: WorkbenchFixtureModel(data, settings),
                                     extra_tools_factory=lambda: [UnknownUpdateFixture()] if (workspace / ".qa-unknown").exists() else [],
                                     credentials=MemoryCredentials(), browser_enabled=os.environ.get("ASTER_WEB_AUDIT_BROWSER_ENABLED")=="1")

        catalog_fault_used = False
        def catalog(request):
            nonlocal catalog_fault_used
            assert request.method == "GET" and request.url.path.endswith("/models")
            if os.environ.get("ASTER_WEB_CATALOG_FAULT_ONCE") == "endpoint" and not catalog_fault_used:
                catalog_fault_used = True
                # Explicit offline injection reproduces the typed Runtime error,
                # not a mocked UI response; no real DNS, host or key is accessed.
                raise ProviderError("Synthetic catalog endpoint rejection", category="endpoint")
            return httpx.Response(200, json={"data": [{"id": "qa-catalog-model", "name": "离线目录模型",
                                                       "effort_levels": ["low", "high"], "input_modalities": ["text", "image"]}]})

        coordinator.providers.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(catalog), trust_env=False)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", port))
        listener.listen(128)
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(coordinator, token=token, allowed_origins={origin})
        @app.post("/fixture/automations/{job_id}/tick")
        async def audit_tick(job_id: str):
            # A synthetic clock advances the real scheduler; no business response
            # or execution receipt is fabricated by the browser test fixture.
            job = coordinator.automation.get_job(job_id)
            await coordinator.automation.tick(job["next_fire"])
            return {"triggers": coordinator.automation.receipts(job_id)}
        disconnected = set()

        @app.middleware("http")
        async def reconnect_fault(request, call_next):
            response = await call_next(request)
            pieces = request.url.path.strip("/").split("/")
            if response.status_code == 200 and len(pieces) == 3 and pieces[0] == "runs" and pieces[2] == "events":
                rid = pieces[1]
                payload = coordinator.store.run_request(rid)
                if "测试重连" in payload.get("text", "") and rid not in disconnected:
                    disconnected.add(rid)
                    original = response.body_iterator

                    async def early_eof():
                        # Fault injection truncates a real server stream; it does
                        # not fabricate, replace or reorder any runtime events.
                        try:
                            async for chunk in original:
                                yield chunk
                                if b"event: model.text.delta" in chunk:
                                    break
                        finally:
                            await original.aclose()

                    response.body_iterator = early_eof()
            return response

        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False,
                                              proxy_headers=False, timeout_graceful_shutdown=2))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Fixture server stopped before startup")
                await asyncio.sleep(0.01)
            ready_file.parent.mkdir(parents=True, exist_ok=True)
            ready_file.write_text(json.dumps({"fixture": True, "base_url": origin, "data_dir": str(data),
                                             "cwd": str(workspace), "token": token}), encoding="utf-8")
            print("Offline Aster QA fixture ready; no provider credentials or paid calls.", flush=True)
            deadline = time.monotonic() + lifetime
            while not stop_file.exists() and time.monotonic() < deadline and not task.done():
                await asyncio.sleep(0.1)
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(task, 10)
            finally:
                await coordinator.close()
                listener.close()
                ready_file.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ready-file", required=True, type=Path)
    parser.add_argument("--stop-file", required=True, type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--lifetime", type=float, default=900)
    args = parser.parse_args()
    asyncio.run(serve_fixture(args.ready_file, args.stop_file, port=args.port, lifetime=args.lifetime))


if __name__ == "__main__":
    main()
