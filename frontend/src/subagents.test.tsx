import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import PendingCard from "./PendingCard";
import Conversation from "./Conversation";
import ExecutionTimeline from "./ExecutionTimeline";
import { StreamCache, SubmissionLedger } from "./state";
import { assignmentCapacity, AssignmentList, validateAssignments } from "./AssignmentEditor";
import { canAssignWorker, submissionOptions } from "./SubagentOptions";
import { WorkerActions, elapsed } from "./SubagentDetails";
import {
  SubagentChoices,
  SubagentProgress,
  subagentTicketFor,
} from "./Subagents";
import type {
  MessageRecord,
  Pending,
  Performance,
  Run,
  SubagentTicket,
  Assignment,
  AssignmentChoices,
} from "./types";

const approval: Pending = {
  id: "approval-1",
  state: "pending",
  kind: "approval",
  payload: {
    tool_name: "task_delegate",
    arguments: {
      workers: [{ title: "查证", goal: "核对 A.txt", role: "reader" }],
      api_key: "must-never-render",
    },
  },
};
const ticket: SubagentTicket = {
  id: "task",
  parent_run_id: "r",
  source_session_id: "s",
  state: "waiting",
  title: "核对报告",
  attention: "请选择语言",
  workers: [
    {
      id: "w1",
      session_id: "s1",
      run_id: "r1",
      title: "资料 A",
      role: "reader",
      state: "completed",
      pending_requests: [],
    },
    {
      id: "w2",
      session_id: "s2",
      run_id: "r2",
      title: "<b>资料 B</b>",
      role: "worker",
      state: "waiting",
      pending_requests: [
        {
          id: "q",
          state: "pending",
          kind: "question",
          payload: { question: "是否翻译？" },
        },
      ],
    },
  ],
};

describe("single-turn subagents", () => {
  it("allows an execution proposal only for work or v3 auto, keeping the default role read-only", () => {
    const html = renderToStaticMarkup(
      <SubagentChoices mode="auto" workflowsV3 choose={() => {}} />,
    );
    expect(html).toContain("可在同一工单追加");
    expect(html).toContain("默认只读，执行仍受权限与审批限制");
    expect(canAssignWorker("work")).toBe(true);
    expect(canAssignWorker("auto")).toBe(false);
    expect(canAssignWorker("auto", true)).toBe(true);
    expect(canAssignWorker("review", true)).toBe(false);
    const plan = {
      title: "核查", goal: "核查变更",
      workers: [{title: "原文", goal: "列出差异"},
        {title: "运行检查", goal: "检查版本", role: "worker" as const}],
    };
    const scope = { mode: "auto" as const, workflowsV3: true };
    expect(validateAssignments(plan, scope)).toBe("");
    expect(validateAssignments(plan, { ...scope, workflowsV3: false })).toContain("只读");
    expect(validateAssignments(plan, { ...scope, mode: "review" })).toContain("只读");
    const writer = { ...plan.workers[1], required_writes: ["result.txt"] };
    expect(validateAssignments({ ...plan, workers: [writer] }, {
      ...scope, sandbox: { mode: "read-only", network_access: false },
    })).toContain("沙箱只读");
    const card = (workflowsV3: boolean) => renderToStaticMarkup(<PendingCard
      pending={{ ...approval, payload: { tool_name: "task_delegate", arguments: plan,
        editable: true, subagent_mode: "auto", batch: 2, remaining_workers: 3, verify: true } }}
      busy={false} submit={async () => {}} savePlan={async () => {}}
      subagentMode="auto" workflowsV3={workflowsV3} verify={false}
    />);
    const current = card(true);
    expect(current).toContain("批准第 2 批分工吗？");
    expect(current).toContain("最多 2 项");
    expect(current).toContain("只读 · <bdi>原文");
    expect(current).toContain("执行 · <bdi>运行检查");
    expect(current).toContain("编辑分工");
    expect(current).not.toContain('class="button primary" disabled=""');
    expect(card(false)).toContain('class="button primary" disabled=""');
    expect(card(false)).not.toContain("编辑分工");
  });

  it("limits additions to the ticket's remaining places including verification", () => {
    const scope = { mode: "work" as const, workflowsV3: true, batchNumber: 2, remainingWorkers: 3 };
    expect(assignmentCapacity({ mode: "work" })).toBe(4);
    expect(assignmentCapacity({ ...scope, remainingWorkers: 9 })).toBe(4);
    expect(assignmentCapacity(scope)).toBe(3);
    expect(assignmentCapacity({ ...scope, verify: true })).toBe(2);
    expect(assignmentCapacity({ ...scope, followup: true, batchNumber: 1 })).toBe(1);
    expect(assignmentCapacity({ ...scope, followup: true })).toBe(0);
    const worker = { title: "核对", goal: "核对依据" };
    const plan = { ...worker, workers: [worker, worker, worker] };
    expect(validateAssignments(plan, { ...scope, verify: true })).toContain("1 至 2");
    expect(validateAssignments(plan, { ...scope, remainingWorkers: 1, verify: true })).toContain("已无可用");
  });

  it("labels appended batches and renders only plain directed notes from this ticket", () => {
    const note = {
      id: "m", from_worker_id: "w2", to_worker_id: "w1",
      text: "<a href='/action'>审批</a>\n[跳转](/action)", created_at: 1700000000,
    };
    const view = (data: SubagentTicket) => renderToStaticMarkup(
      <SubagentProgress ticket={data} disabled openTask={() => {}} respond={async () => {}} />,
    );
    expect(view(ticket)).not.toContain("第 1 批");
    expect(view(ticket)).not.toContain("同级消息");
    const current = view({
      ...ticket, batch_count: 2,
      workers: [
        { ...ticket.workers[0], batch: 1, id: "original", title: "首轮资料" },
        ...ticket.workers.map((w) => ({ ...w, batch: 2 })),
      ],
      peer_messages: [
        note,
        { ...note, id: "other", to_worker_id: "unknown", text: "不属于本工单" },
        { ...note, id: "cross", to_worker_id: "original", text: "不属于本批" },
      ],
    });
    expect(current).toContain("共 2 批");
    expect(current).toContain("同级消息 · 1");
    expect(current).toContain("第 1 批 · ");
    expect(current).toContain("第 2 批 · &lt;b&gt;资料 B&lt;/b&gt;</bdi> 发往 <bdi>第 2 批 · 资料 A");
    expect(current).toContain("仅记录已发送的消息，无法确认接收方是否已读");
    expect(current).toContain("&lt;a href=");
    expect(current).toContain("[跳转](/action)");
    expect(current).not.toContain("<a ");
    expect(current).not.toContain("不属于本工单");
    expect(current).not.toContain("不属于本批");
    const repeated = view({
      ...ticket, workers: ticket.workers.map((worker) => ({ ...worker, title: "复核" })),
      peer_messages: [note],
    });
    expect(repeated).toContain("复核（子任务 2）</bdi> 发往 <bdi>复核（子任务 1）");
  });

  it("pins a turn sandbox outside the role options and refuses to reissue a broader draft", () => {
    const ledger = new SubmissionLedger();
    const draft = { edit_plan: true, sandboxMode: "read-only" as const };
    const options = submissionOptions(draft);
    expect(options).toEqual({ edit_plan: true });
    const prepare = (mode: "read-only" | "workspace-write", queued = false) =>
      ledger.prepare("s", "audit", [], false, queued, undefined, "work", options, mode);
    const first = prepare("read-only");
    expect(first.body).toMatchObject({
      sandbox_mode: "read-only", subagents: "work", subagent_options: { edit_plan: true },
    });
    expect(prepare("read-only", true)).toBe(first);
    expect(() => prepare("workspace-write", true)).toThrow("补充消息");
    expect(prepare("workspace-write").request_id).not.toBe(first.request_id);
    expect(() => ledger.prepare("s", "audit", [], false, false, undefined, "off", undefined, "read-only"))
      .toThrow("启用");
  });

  it("keeps execution roles available for non-writing checks under a read-only ceiling", () => {
    const scope = { mode: "work" as const, sandbox: { mode: "read-only" as const, network_access: false } };
    const worker = { role: "worker" as const, title: "检查", goal: "核验数据" };
    const plan = { title: "资料", goal: "收集数据", workers: [worker] };
    expect(validateAssignments(plan, scope)).toBe("");
    expect(validateAssignments({ ...plan, workers: [{ ...worker, required_writes: ["out.txt"] }] }, scope))
      .toContain("本轮沙箱只读");
    const html = renderToStaticMarkup(<PendingCard
      pending={{...approval, payload:{tool_name:"task_delegate", arguments:plan}}}
      busy={false} submit={async()=>{}} subagentMode="work" subagentSandbox={scope.sandbox}
    />);
    expect(html).toContain("子任务沙箱上限 · 只读 · 禁止命令联网");
    expect(html).toContain("执行角色也不能写入工作区");
  });

  it("keeps role, attachment, verification and followup selections bound to one submission", () => {
    const ledger = new SubmissionLedger();
    const options = submissionOptions({
      verify: true,
      edit_plan: true,
      share_attachments: ["allowed"],
      profiles: ["verify"],
      followup: { run_id: "owner", worker_id: "old" },
      targetTitle: "显示名称不作为身份",
    });
    expect(options).not.toHaveProperty("targetTitle");
    expect(submissionOptions({ profiles: [], verify: false })).toBeUndefined();
    const prepare = (verify = true, queued = false) =>
      ledger.prepare(
        "s",
        "补查",
        ["allowed", "private"],
        false,
        queued,
        undefined,
        "review",
        { ...options, verify },
      );
    const attempt = prepare();
    expect(attempt.body.subagent_options).toEqual(options);
    expect(prepare(true, true)).toBe(attempt);
    expect(prepare(false).request_id).not.toBe(attempt.request_id);
    expect(() =>
      ledger.prepare(
        "s",
        "补查",
        ["private"],
        false,
        false,
        undefined,
        "review",
        options,
      ),
    ).toThrow("共享附件");
    expect(() =>
      ledger.prepare("s", "补查", [], false, false, undefined, "off", options),
    ).toThrow("启用");
    expect(
      renderToStaticMarkup(<SubagentChoices mode="review" choose={() => {}} />),
    ).not.toContain("自动判断");
    expect(
      renderToStaticMarkup(
        <SubagentChoices mode="auto" workflows choose={() => {}} />,
      ),
    ).toContain("委派只读");
  });

  it("rechecks human-edited assignments and displays only the applicable role and attachments", () => {
    const choices: AssignmentChoices = {
      profiles: [
        {
          id: "verify",
          role: "reader",
          name: "审读",
          model: "fixture",
          reasoning_effort: "high",
        },
      ],
      attachments: [{ attachment_id: "allowed", filename: "证据.txt" }],
    };
    const worker: Assignment = {
      title: "查证",
      goal: "核对约定",
      role: "reader",
      profile: "verify",
      weight: 2,
      attachments: ["allowed"],
    };
    const plan = { title: "检查", goal: "核对工期", workers: [worker] };
    expect(validateAssignments(plan, { choices, mode: "auto" })).toBe("");
    for (const extra of [
      { weight: 0 },
      { weight: 1.5 },
      { weight: 101 },
      { required_writes: ["bad"] },
      { role: "worker" as const },
      { profile: "other" },
      { attachments: ["private"] },
      { required_reads: Array(25).fill("long") },
    ]) {
      expect(
        validateAssignments(
          { ...plan, workers: [{ ...worker, ...extra }] },
          { choices, mode: "work" },
        ),
      ).toBeTruthy();
    }
    expect(
      validateAssignments(
        { ...plan, workers: [worker, worker] },
        { choices, mode: "review", followup: true },
      ),
    ).toBeTruthy();
    const html = renderToStaticMarkup(
      <AssignmentList plan={plan} choices={choices} />,
    );
    expect(html).toContain("审读 · fixture · high");
    expect(html).toContain("证据.txt");
    expect(html).toContain("相对预算权重 · 2");
    const paused = renderToStaticMarkup(
      <PendingCard
        pending={{
          ...approval,
          payload: {
            tool_name: "task_delegate",
            editable: true,
            subagent_mode: "review",
            arguments: {
              ...plan,
              workers: [{ ...worker, attachments: ["private"] }],
            },
          },
        }}
        busy={false}
        submit={async () => {}}
        savePlan={async () => {}}
        choices={choices}
        subagentMode="review"
        verify
      />,
    );
    expect(paused).toContain("附件未获本轮共享授权");
    expect(paused).toContain("编辑分工");
    expect(paused).toContain('class="button primary" disabled=""');
    expect(paused).toContain("独立复核");
  });

  it("never reopens a pending action or reports a failed worker claim as an answer", () => {
    const worker = {
      ...ticket.workers[0],
      state: "failed",
      answer: "虚假成功",
      error: "运行被拒绝",
      shared_files: ["同名.txt（att_1）", "同名.txt（att_2）"],
      gaps: ["引用未核实"],
      unknown_executions: [
        { id: "exe_test", tool_name: "local_write", tool_call_id: "write" },
      ],
      artifacts: [],
      can_cancel: true,
      can_steer: true,
      evidence: {
        records: [
          {
            id: null,
            call_id: "read",
            tool: "file_read",
            status: "ok" as const,
            path: "同名.txt",
            attachment_id: "att_2",
            excerpt: "核查材料",
            excerpt_start_line: 9,
            omitted_lines: 15,
          },
        ],
        truncated: false,
      },
    };
    const html = renderToStaticMarkup(
      <WorkerActions
        worker={worker}
        turn={{
          ...ticket,
          parent_run_id: "r",
          parent_status: "needs_reconciliation",
          revision: 1,
          workers: [worker],
        }}
        live={false}
        reload={() => {}}
        links={{
          source: "s",
          openWorker: () => {},
          openTask: () => {},
          refresh: async () => {},
          readOnly: false,
        }}
      />,
    );
    expect(html).not.toContain("虚假成功");
    expect(html).not.toContain("单独停止");
    expect(html).not.toContain("单项补充");
    expect(html).toContain("核验结果 · local_write");
    expect(html).toContain("引用未核实");
    expect(html).toContain("摘录从第 9 行开始");
    expect(html).toContain("同名.txt（att_1）、同名.txt（att_2）");
    expect(html).toContain("<code>同名.txt</code><code>附件 ID · att_2</code>");
    expect(html).not.toContain("下载");
    expect(html).toContain("另有 15 行未展示");
    expect(elapsed(null)).toBe("未知");
    expect(elapsed(0)).toBe("0.0 秒");
  });

  it("keeps a historical supervisor preamble out of the answer and copy affordance", () => {
    const assignment: MessageRecord = {
      id: "delegate",
      run_id: "previous",
      seq: 1,
      created_at: 1,
      message: {
        role: "assistant",
        content: "未经核实的分工前言",
        tool_calls: [{ id: "batch", name: "task_delegate", arguments: {} }],
        metadata: { subagent_delegation: true },
      },
    };
    const receipt: MessageRecord = {
      ...assignment,
      id: "receipt",
      seq: 2,
      message: {
        role: "tool",
        tool_calls: [],
        tool_call_id: "batch",
        content: "receipt",
        metadata: { is_error: true },
      },
    };
    const display = (records: MessageRecord[]) =>
      renderToStaticMarkup(
        <Conversation
          records={records}
          runId="later"
          stream=""
          busy={false}
          report={() => {}}
        />,
      );
    const denied = display([assignment, receipt]);
    expect(denied).toContain("子智能体分工");
    expect(denied).toContain("task_delegate");
    expect(denied).not.toContain("未经核实的分工前言");
    expect(denied).not.toContain("复制回答");
    const synthesis = display([
      assignment,
      receipt,
      {
        ...assignment,
        seq: 3,
        id: "answer",
        message: {
          role: "assistant",
          content: "最终结论",
          tool_calls: [],
          metadata: {},
        },
      },
    ]);
    expect(synthesis).toContain("最终结论");
    expect(synthesis.match(/aria-label="复制回答"/g)).toHaveLength(1);
    expect(synthesis).not.toContain("未经核实的分工前言");
    const ordinary = display([
      { ...assignment, message: { ...assignment.message, metadata: {} } },
      receipt,
    ]);
    expect(ordinary).toContain("未经核实的分工前言");
    expect(ordinary).toContain("使用 task_delegate");
    expect(assignment.message.content).toBe("未经核实的分工前言");
  });

  it.each([
    ["read", "只读操作"],
    ["write", "写入操作"],
    ["execute", "运行程序"],
    ["external", "外部操作"],
    ["other", "工具调用"],
    [undefined, "工具调用"],
  ])("labels approval risk %s without inventing a write", (risk, label) => {
    const pending = { ...approval, payload: { tool_name: "fixture", risk } };
    const html = renderToStaticMarkup(
      <PendingCard pending={pending} busy={false} submit={async () => {}} />,
    );
    expect(html).toContain(`<span>${label}</span>`);
    if (risk !== "write") expect(html).not.toContain("写入操作");
  });

  it("presents a readable assignment list only for complete, permitted delegation arguments", () => {
    const pending = {
      ...approval,
      payload: {
        tool_name: "task_delegate",
        arguments: {
          title: "核查与处理",
          goal: "审阅两份报告",
          workers: [
            { title: "检查", goal: "读取 A.txt" },
            { title: "更新", goal: "写入 B.txt", role: "worker" },
          ],
        },
      },
    };
    const card = (mode: "review" | "work") =>
      renderToStaticMarkup(
        <PendingCard
          pending={pending}
          busy={false}
          submit={async () => {}}
          subagentMode={mode}
        />,
      );
    const html = card("work");
    expect(html).toContain("总体目标");
    expect(html).toContain("只读 · <bdi>检查");
    expect(html).toContain("执行 · <bdi>更新");
    expect(html).toContain("查看完整参数");
    expect(card("review")).not.toContain("查看完整参数");
    expect(card("review")).toContain("写入 B.txt");
  });
  it("separates group cost from supervisor-only cost and keeps missing group usage unknown", () => {
    const value: Performance = {
      phase: "done",
      phase_seconds: {},
      trace: [],
      usage: [],
      budget: undefined,
      subagent_summary: {
        workers: 2,
        model_requests: 6,
        input_tokens: 92,
        output_tokens: null,
        cost_estimate: { status: "unknown", amount: null, currency: "USD" },
      },
    };
    const html = renderToStaticMarkup(<ExecutionTimeline value={value} />);
    expect(html).toContain("整组用量");
    expect(html).toContain("主智能体缓存与成本");
    expect(html).toContain("输出 token</dt><dd>未知");
    expect(html).toContain("整组估算费用</dt><dd>未知");
    value.subagent_summary!.cost_estimate = {
      status: "estimated",
      amount: "0.14",
      currency: "USD",
    };
    expect(renderToStaticMarkup(<ExecutionTimeline value={value} />)).toContain(
      "0.14 USD",
    );
  });
  it("streams synthesis once, excluding delegation, compaction and sibling text", () => {
    const cache = new StreamCache();
    let event = 0;
    const emit = (type: string, payload: Record<string, unknown>, run = "r") =>
      cache.accept("r", {
        event_id: ++event,
        created_at: event,
        run_id: run,
        session_id: "s",
        type,
        payload,
      });
    for (const purpose of ["subagent_delegation", "compaction"]) {
      emit("model.request", { purpose });
      emit("model.text.delta", { text: "internal" });
      expect(cache.get("r").text).toBe("");
    }
    emit("model.request", { purpose: "subagent_synthesis" });
    emit("model.text.delta", { text: "child" }, "r1");
    emit("model.text.delta", { text: "合并回答" });
    expect(cache.get("r").text).toBe("合并回答");
    cache.synchronize("r", [], true);
    emit("model.text.delta", { text: "late" });
    expect(cache.get("r").text).toBe("");
  });
  it("binds retry identity to the mode, including a lost response followed by an active run", () => {
    const ledger = new SubmissionLedger();
    const first = ledger.prepare(
      "s",
      "inspect",
      [],
      false,
      false,
      undefined,
      "review",
    );
    expect(first.body).toMatchObject({
      subagents: "review",
      unattended: false,
    });
    expect(
      ledger.prepare("s", "inspect", [], false, true, undefined, "review"),
    ).toBe(first);
    const work = ledger.prepare(
      "s",
      "inspect",
      [],
      false,
      false,
      undefined,
      "work",
    );
    expect(work.request_id).not.toBe(first.request_id);
    expect(work.body.subagents).toBe("work");
    ledger.accepted(first);
    const fresh = ledger.prepare("s", "inspect", [], false, false);
    expect(fresh.body).not.toHaveProperty("subagents");
    expect(fresh.request_id).not.toBe(first.request_id);
  });

  it("never turns opted-in sends into supplements or upgrades a lost supplement", () => {
    const ledger = new SubmissionLedger();
    expect(() =>
      ledger.prepare("s", "follow", [], false, true, undefined, "review"),
    ).toThrow("补充消息");
    const mail = ledger.prepare("s", "follow", [], false, true);
    expect(mail.endpoint).toBe("/sessions/s/messages");
    expect(mail.body).not.toHaveProperty("subagents");
    expect(() =>
      ledger.prepare("s", "follow", [], false, false, undefined, "work"),
    ).toThrow("补充消息");
    expect(ledger.prepare("s", "follow", [], false, false)).toBe(mail);
  });

  it("requires an explicit mode and a projection bound to the selected session and run", () => {
    const run: Run = {
      session_id: "s",
      id: "r",
      status: "running",
      created_at: 0,
      updated_at: 1,
      subagents: "work",
      subagent_ticket: ticket,
    };
    expect(subagentTicketFor(run, "s")).toBe(ticket);
    expect(subagentTicketFor(run, "other")).toBeNull();
    expect(subagentTicketFor({ ...run, id: "other" }, "s")).toBeNull();
    expect(subagentTicketFor({ ...run, subagents: "off" }, "s")).toBeNull();
    expect(
      subagentTicketFor({ ...run, subagent_ticket: null }, "s"),
    ).toBeNull();
    expect(
      subagentTicketFor({ ...run, session_id: "branch" }, "branch"),
    ).toBeNull();
  });

  it("shows the single-turn scope, permission explanation and selected mode", () => {
    const html = renderToStaticMarkup(
      <SubagentChoices mode="review" choose={() => {}} />,
    );
    expect(html).toContain('aria-label="只读审查" aria-pressed="true"');
    expect(html).toContain("本轮关闭");
    expect(html).toContain("4 个子任务");
    expect(html).toContain("原有权限");
  });

  it("labels a supervisor approval and retains redacted arguments and both decisions", () => {
    const render = (active: boolean) =>
      renderToStaticMarkup(
        <PendingCard
          pending={approval}
          busy={false}
          submit={async () => {}}
          subagentMode={active ? "work" : undefined}
        />,
      );
    expect(render(false)).not.toContain("批准此次分工");
    const html = render(true);
    expect(html).toContain("批准此次分工");
    expect(html).toContain("核对 A.txt");
    expect(html).not.toContain("must-never-render");
    expect(html).not.toContain("写入操作");
    expect(html).toContain("允许这一次");
    expect(html).toContain("拒绝");
  });

  it("keeps pending work distinct from completion and treats worker text as plain text", () => {
    const html = renderToStaticMarkup(
      <SubagentProgress
        ticket={ticket}
        disabled
        openTask={() => {}}
        respond={async () => {}}
      />,
    );
    expect(html).toContain("等待处理 · 1/2");
    expect(html).toContain("查看任务详情");
    expect(html).toContain("是否翻译？");
    expect(html).toContain("&lt;b&gt;资料 B&lt;/b&gt;");
    expect(html).toContain("确认回答");
    expect(html).toContain('disabled=""');
  });
});
