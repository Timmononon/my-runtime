"""Exercise actual provider codecs and SSE parsing using only an in-process HTTP transport."""
import json

import httpx
import pytest
from test_provider_recovery import model, success

from aster.domain import Message
from aster.providers.compatible import ScopedModel
from aster.service import RunCoordinator


@pytest.mark.parametrize("protocol", ["deepseek", "openai_responses", "openai_chat"])
async def test_join_uses_original_tool_exchange_without_copying_parent_history(tmp_path, protocol):
    requests = []
    private = "private prior conversation"
    evidence = {"read alpha": "alpha found 11", "read beta": "beta found 14"}
    workers = [{"title": goal, "goal": goal, "role": "reader"} for goal in evidence]
    function = {"type": "function_call", "call_id": "batch", "name": "task_delegate",
                "arguments": json.dumps({"title": "Compare", "goal": "Check totals", "workers": workers})}
    chat = protocol == "openai_chat"
    field = "messages" if chat else "input"

    def handler(request):
        data = json.loads(request.content)
        requests.append(data)
        if len(requests) == 1:
            return success(protocol, function=function)
        if len(requests) < 4:
            return success(protocol, text=evidence[data[field][-1]["content"]])
        return success(protocol, text="11 versus 14")

    (tmp_path / "config.yaml").write_text("permissions:\n  auto_approve_tools: [task_delegate]\n")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        def factory(_):
            return ScopedModel(model(protocol, client), {"protocol": protocol}, lambda: None)

        c = RunCoordinator(tmp_path, tools=[], model_factory=factory)
        try:
            sid = c.create_session(tmp_path / "work")["id"]
            prior, _ = c.store.create_run(sid)
            c.store.append_message(sid, prior["id"], Message("user", private))
            c.store.append_message(sid, prior["id"], Message("assistant", "Understood"))
            c.store.finish_run(prior["id"], "completed")
            run = await c.submit(sid, "Check the totals", subagents="review")
            result = await c.wait(run["id"], timeout=10)
            assert result.status == "completed" and result.text == "11 versus 14", result
            first, left, right, final = requests
            tool, = first["tools"]
            assert (tool["function"] if chat else tool)["name"] == "task_delegate"
            assert private in json.dumps(first) and private not in json.dumps([left, right])
            assert {body[field][-1]["content"] for body in (left, right)} == set(evidence)
            assert all("task_delegate" not in json.dumps(body.get("tools", [])) for body in (left, right))
            allowed, = final["tools"]
            assert (allowed["function"] if chat else allowed)["name"] == "task_delegate"
            assert "_aster_provider" not in json.dumps(final)
            call, output = final[field][-2:]
            if chat:
                assert call["tool_calls"][0]["id"] == output["tool_call_id"] == "batch" and output["role"] == "tool"
            else:
                assert call["call_id"] == output["call_id"] == "batch" and output["type"] == "function_call_output"
            joined = json.loads(output["content" if chat else "output"])
            assert [w["answer"] for w in joined["workers"]] == list(evidence.values())
            receipt, = [message for message in c.store.history(sid) if message.role == "tool"]
            assert json.loads(receipt.content) == {"ticket_id": joined["ticket_id"]}
        finally:
            await c.close()
