import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { eventLabel, WorkerActivity, type ActivityEvent } from "./SubagentActivity";
import { costLabel, tokenLabel, type TurnDetail, type WorkerDetail } from "./SubagentDetails";
import { SubagentProgress } from "./Subagents";
import type { SubagentTicket } from "./types";

const member: WorkerDetail = {
  id: "worker", title: "核对资料", role: "reader", state: "completed",
  session_id: "child", run_id: "child-run", can_cancel: false,
  input_tokens: 1200, output_tokens: 34, elapsed_seconds: 73,
  gaps: [], evidence: { records: [], truncated: false }, artifacts: [],
  unknown_executions: [], activity: [],
};
const ticket: SubagentTicket = {
  id: "ticket", source_session_id: "source", parent_run_id: "parent",
  title: "核对项目", state: "completed", attention: null,
  workers: [{ ...member, pending_requests: [] }],
};
const turn: TurnDetail = {
  ...ticket, parent_run_id: "parent", parent_status: "completed",
  revision: 1, workers: [member], wall_seconds: 80,
  worker_usage: {
    input_tokens: 1200, output_tokens: 34, tool_calls: 1,
    cost_estimate: { status: "estimated", currency: "CNY", amount: "0.0041" },
  },
};

const panel = (detail: TurnDetail, roster = ticket) =>
  renderToStaticMarkup(
    <SubagentProgress
      ticket={roster}
      disabled
      openTask={() => {}}
      respond={async () => {}}
      links={{
        source: "source", openTask: () => {}, openWorker: () => {},
        readOnly: true, refresh: async () => {},
      }}
      history={{ detail, reload: () => {} }}
    />,
  );

describe("subagent panel", () => {
  it("shows the same measured units in the roster and summary, keeping unavailable fields unknown", () => {
    expect(tokenLabel(member)).toBe("1,234 Token");
    expect(tokenLabel({ input_tokens: 0, output_tokens: 0 })).toBe("0 Token");
    for (const missing of [null, undefined, -1, Infinity, NaN, Number.MAX_SAFE_INTEGER])
      expect(tokenLabel({ input_tokens: missing, output_tokens: 27 })).toBe("Token 未知");
    expect(costLabel({ status: "unknown", amount: "0", currency: "CNY" })).toBe("未知");
    const html = panel(turn);
    expect(html.match(/1,234 Token/g)).toHaveLength(2);
    expect(html).toContain("1 分 13 秒");
    expect(html).toContain("估算费用 0.0041 CNY");
    expect(html).toContain('aria-label="收起子智能体面板"');
    expect(html).toContain("查看过程 · 核对资料");
    expect(html).not.toContain("查看成果");
    expect(html).not.toContain("单独停止");
  });

  it("keeps the original evidence controls with an older service", () => {
    const html = panel({ ...turn, worker_usage: undefined, workers: [{ ...member, activity: undefined }] });
    expect(html).not.toContain("查看过程");
    expect(html).toContain("结果与用量");
    expect(html).toContain("工作对话");
    expect(html).toContain("本轮用时 1 分 20 秒");
  });

  it("never combines different rosters or binds results to a reused worker label", () => {
    const another = { ...ticket.workers[0], id: "worker-2", run_id: "next", session_id: "new" };
    expect(panel(turn, { ...ticket, workers: [...ticket.workers, another] })).not.toContain("0.0041 CNY");
    const previous = panel({ ...turn, workers: [{ ...member, run_id: "unrelated", answer: "wrong turn" }] });
    expect(previous).not.toContain("wrong turn");
    expect(previous).not.toContain("1,234 Token");
    expect(previous).not.toContain("查看过程");
  });

  it("renders the newest event first, with no tool arguments or inferred completion", () => {
    const action: ActivityEvent = { event_id: 1, at: 1740000000, type: "tool.finished", name: "file_read" };
    const events = [
      { ...action, is_error: true, outcome: "known", arguments: "private" },
      { ...action, event_id: 2, name: "<img>", outcome: "unknown" },
      { ...action, event_id: 3, type: "run.finished" as const, status: "completed" },
    ];
    const html = renderToStaticMarkup(
      <WorkerActivity worker={{ ...member, state: "failed", activity: events, activity_truncated: true }} />,
    );
    expect(html).toContain("最近 3 条");
    expect(html.indexOf("运行结束")).toBeLessThan(html.indexOf("工具结果待核验"));
    expect(html).toContain("工具调用失败");
    expect(html).toContain("file_read");
    expect(html).toContain("&lt;img&gt;");
    expect(html).not.toContain("private");
    expect(html).not.toContain("已完成");
    expect(events[0].event_id).toBe(1);
    expect(eventLabel({ ...action, outcome: "not_executed" })).toBe("工具未执行");
    expect(eventLabel({ ...action, type: "model.finished", outcome: "interrupted" })).toBe("模型请求中断");
  });
});
