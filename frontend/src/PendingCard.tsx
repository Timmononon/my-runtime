import { useState } from "react";
import { redact } from "./api";
import { Icon } from "./icons";
import { sandboxSummary } from "./SandboxSettings";
import type { AssignmentChoices, AssignmentPlan, CommandSandbox, Pending, SubagentMode } from "./types";
import { AssignmentCapacity, AssignmentEditor, AssignmentLimit, AssignmentList, validateAssignments } from "./AssignmentEditor";
import { canAssignWorker } from "./SubagentOptions";

function riskLabel(risk?: string) {
  switch (risk) {
    case "read":
      return "只读操作";
    case "write":
      return "写入操作";
    case "execute":
      return "运行程序";
    case "external":
      return "外部操作";
    default:
      return "工具调用";
  }
}

function isBatch(value: unknown): value is AssignmentPlan {
  if (!value || typeof value !== "object") return false;
  const batch = value as Partial<AssignmentPlan>;
  const text = (item: unknown) => typeof item === "string" && item.trim().length > 0;
  const items = (list:unknown) => list===undefined || (Array.isArray(list) && list.every(text));
  return (
    Object.keys(batch).every((key) => ["title", "goal", "workers"].includes(key)) &&
    text(batch.title) &&
    text(batch.goal) &&
    Array.isArray(batch.workers) &&
    batch.workers.length > 0 &&
    batch.workers.length <= 4 &&
    batch.workers.every((worker) =>
      worker &&
      Object.keys(worker).every((key) => ["title", "goal", "role", "profile", "weight",
        "required_reads","required_writes","attachments"].includes(key)) &&
      items(worker.required_reads) && items(worker.required_writes) && items(worker.attachments) &&
      (worker.profile===undefined || text(worker.profile)) &&
      (worker.weight===undefined || Number.isInteger(worker.weight) && worker.weight>=1 && worker.weight<=100) &&
      text(worker.title) &&
      text(worker.goal) &&
      (worker.role === undefined || worker.role === "reader" || worker.role === "worker"),
    )
  );
}

export default function PendingCard({
  pending,
  busy,
  submit,
  subagentMode = "off",
  workflowsV3,
  subagentSandbox,
  isolatedWorkspace,
  choices,
  followup,
  verify,
  savePlan,
}: {
  pending: Pending;
  busy: boolean;
  submit: (answer: string | boolean) => Promise<void>;
  subagentMode?: SubagentMode;
  workflowsV3?: boolean;
  subagentSandbox?: CommandSandbox;
  isolatedWorkspace?: boolean;
  choices?: AssignmentChoices;
  followup?: boolean;
  verify?: boolean;
  savePlan?: (plan: AssignmentPlan) => Promise<void>;
}) {
  const [answer, setAnswer] = useState("");
  const [editing, setEditing] = useState(false);
  const approval = pending.kind === "approval";
  const delegation =
    approval &&
    subagentMode !== "off" &&
    pending.payload.tool_name === "task_delegate";
  const args = redact(pending.payload.arguments || {});
  const sandbox = sandboxSummary(pending.payload.sandbox);
  const scope = {
    mode: subagentMode, choices, followup, sandbox: subagentSandbox, workflowsV3,
    verify: workflowsV3 ? pending.payload.verify ?? verify : verify,
    batchNumber: workflowsV3 ? pending.payload.batch : undefined,
    remainingWorkers: workflowsV3 ? pending.payload.remaining_workers : undefined,
  };
  const append = (scope.batchNumber ?? 1) > 1;
  const proposal = delegation && isBatch(args) ? args : null;
  const batch = proposal && !canAssignWorker(subagentMode, workflowsV3) &&
    proposal.workers.some((worker) => worker.role === "worker") ? null : proposal;
  const editable = batch && savePlan && pending.payload.editable &&
    pending.payload.subagent_mode===subagentMode && JSON.stringify(args)===JSON.stringify(pending.payload.arguments);
  const scopeProblem = proposal ? validateAssignments(proposal, scope) : "";
  const parameters = approval && (
    <pre className="approval-arguments" tabIndex={0} aria-label="操作参数">
      {JSON.stringify(args, null, 2)}
    </pre>
  );
  return (
    <div
      className={`pending-card ${approval ? "approval" : "question"}`}
      data-delegation={delegation || undefined}
    >
      <div className="pending-heading">
        <span>
          <Icon name={approval ? "shield" : "chat"} size={19} />
        </span>
        <div>
          <span className="eyebrow">
            {approval ? "由你决定" : "需要你确认"}
          </span>
          <h3>
            {delegation
              ? append ? `批准第 ${scope.batchNumber} 批分工吗？` : "批准此次分工吗？"
              : approval
                ? "允许这次操作吗？"
                : pending.payload.question || "请补充信息"}
          </h3>
        </div>
      </div>
      {approval ? (
        <>
          <p>
            {delegation
              ? append
                ? "本次批准只在原工单追加这一批。权限与沙箱限制不变，后续操作仍按需审批。"
                : "本次批准仅用于启动分工。子智能体沿用当前权限，后续操作仍按需审批。"
              : pending.payload.description ||
                `Aster 希望调用 ${pending.payload.tool_name}。这次授权仅用于当前操作。`}
          </p>
          {delegation && <AssignmentLimit sandbox={subagentSandbox} />}
          {delegation && isolatedWorkspace && subagentSandbox?.mode !== "read-only" && (
            <p className="fine-print">执行型子任务使用独立副本。批准分工不会将副本中的修改写入原项目。</p>
          )}
          {batch ? (
            <>
              <AssignmentCapacity {...scope} />
              {scope.verify && <p>分工结束后将增加一名只读审核员，独立复核会消耗本轮预算。</p>}
              <AssignmentList plan={batch} choices={choices}/>
              {editable && editing && savePlan && (
                <AssignmentEditor plan={batch} {...scope}
                  close={()=>setEditing(false)} save={savePlan}/>
              )}
              <details className="subagent-parameters">
                <summary>查看完整参数 <code>{pending.payload.tool_name}</code></summary>
                {parameters}
              </details>
            </>
          ) : (
            <>
              <div className="approval-tool">
                <code>{pending.payload.tool_name}</code>
                <span>{delegation ? "子智能体分工" : riskLabel(pending.payload.risk)}</span>
              </div>
              {sandbox && (
                <p
                  className="sandbox-approval"
                  data-full={pending.payload.sandbox?.mode === "danger-full-access"}
                >
                  本次沙箱范围 · {sandbox}
                </p>
              )}
              {parameters}
            </>
          )}
          {scopeProblem && <p role="alert">{scopeProblem} {editable ? "请编辑分工或拒绝。" : "请拒绝此次分工。"}</p>}
          <div className="pending-actions">
            {editable && <button type="button" className="button secondary" disabled={busy}
              onClick={()=>setEditing(true)}>编辑分工</button>}
            <button
              className="button secondary"
              disabled={busy}
              onClick={() => void submit(false)}
            >
              拒绝
            </button>
            <button
              className="button primary"
              disabled={busy || !!scopeProblem}
              onClick={() => void submit(true)}
            >
              <Icon name="check" size={15} />
              允许这一次
            </button>
          </div>
        </>
      ) : (
        <>
          <div className="question-options">
            {pending.payload.options?.map((option, i) => {
              const text =
                typeof option === "string" ? option : JSON.stringify(option);
              return (
                <button
                  key={i}
                  onClick={() => setAnswer(text)}
                  className={answer === text ? "selected" : ""}
                >
                  {text}
                  <span>
                    {answer === text ? <Icon name="check" size={14} /> : i + 1}
                  </span>
                </button>
              );
            })}
          </div>
          <label className="field">
            <span className="sr-only">补充回答</span>
            <input
              placeholder="也可以输入自己的回答…"
              value={answer}
              onChange={(e) => setAnswer(e.target.value)}
            />
          </label>
          <div className="pending-actions">
            <button
              className="button primary"
              disabled={!answer.trim() || busy}
              onClick={() => void submit(answer)}
            >
              确认回答
              <Icon name="arrow" size={14} />
            </button>
          </div>
        </>
      )}
    </div>
  );
}
