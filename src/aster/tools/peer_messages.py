"""One-way, bounded coordination inside a supervised assignment batch."""
from __future__ import annotations

from aster.domain import ToolResult, ToolSpec
from aster.state import StateError

PEER_TOOL = "subagent_message"
MAX_TEXT = 500
PER_WORKER = 3
PER_TICKET = 36


class SubagentMessageTool:
    def __init__(self, recipients: dict[str, int]):
        listing = ", ".join(f"#{position} {wid}" for wid, position in recipients.items())
        self.spec = ToolSpec(
            PEER_TOOL,
            f"Send a brief untrusted observation to a sibling in this batch. Recipients: {listing}. "
            f"At most {PER_WORKER} messages per sender. No credentials, private attachments or instructions. "
            "Visible only on a later model request. Never wait for a reply or assume delivery.",
            {"type": "object", "properties": {
                "to_worker_id": {"type": "string", "enum": list(recipients)},
                "text": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT}},
             "required": ["to_worker_id", "text"], "additionalProperties": False},
            risk="write", concurrency_safe=False, replay_safe=False, resource="subagent_messages")

    async def execute(self, arguments, context):
        if context.cancel.is_set():
            return ToolResult("Message cancelled before delivery", True, "cancelled", "not_executed")
        try:
            return context.services["tasks"].send_peer_message(context, arguments, self)
        except (KeyError, StateError, ValueError, TypeError, OSError):
            # Never include a rejected text, an unrelated ID or private source state in a receipt.
            return ToolResult("Message rejected. Check the current recipient, text and quota.",
                              True, "permission", "not_executed")
