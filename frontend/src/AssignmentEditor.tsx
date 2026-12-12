import { useState } from "react";
import { readableError, redact } from "./api";
import { Modal } from "./ui";
import { canAssignWorker, toggleItem } from "./SubagentOptions";
import { sandboxSummary } from "./SandboxSettings";
import type {
  Assignment,
  AssignmentChoices,
  AssignmentPlan,
  CommandSandbox,
  SubagentMode,
} from "./types";

type Scope = {
  choices?: AssignmentChoices;
  sandbox?: CommandSandbox;
  followup?: boolean;
  verify?: boolean;
  mode: SubagentMode;
  workflowsV3?: boolean;
  batchNumber?: number;
  remainingWorkers?: number;
};

export function assignmentCapacity({ followup, verify, batchNumber, remainingWorkers }: Scope) {
  if (followup && batchNumber && batchNumber > 1) return 0;
  const limit = followup ? 1 : 4;
  if (remainingWorkers === undefined) return limit;
  if (!Number.isSafeInteger(remainingWorkers)) return 0;
  return Math.max(0, Math.min(limit, remainingWorkers - Number(!!verify)));
}

export function AssignmentCapacity(scope: Scope) {
  if (scope.remainingWorkers === undefined) return null;
  return (
    <p className="fine-print">
      第 {scope.batchNumber || 1} 批 · 最多 {assignmentCapacity(scope)} 项
      {scope.verify && "，另为只读复核员预留 1 个名额"}
    </p>
  );
}

export function AssignmentLimit({ sandbox }: { sandbox?: CommandSandbox }) {
  const summary = sandboxSummary(sandbox);
  if (!summary) return null;
  return (
    <p className="sandbox-approval" role="note">
      子任务沙箱上限 · {summary}。
      {sandbox?.mode === "read-only"
        ? "执行角色也不能写入工作区。"
        : "只读角色不能写入工作区。"}
    </p>
  );
}

export function AssignmentList({
  plan,
  choices,
}: {
  plan: AssignmentPlan;
  choices?: AssignmentChoices;
}) {
  return (
    <div
      className="subagent-assignments"
      tabIndex={0}
      role="region"
      aria-label="本轮分工"
    >
      <strong>
        总体目标 · <bdi>{plan.title}</bdi>
      </strong>
      <p dir="auto">{plan.goal}</p>
      <ol>
        {plan.workers.map((worker, index) => {
          const profile = choices?.profiles.find(
            (p) => p.id === worker.profile,
          );
          return (
            <li key={index}>
              <strong>
                {worker.role === "worker" ? "执行" : "只读"} ·{" "}
                <bdi>{worker.title}</bdi>
              </strong>
              <p dir="auto">{worker.goal}</p>
              {worker.profile && (
                <p>
                  角色 · {profile?.name || worker.profile}
                  {profile?.model && ` · ${profile.model}`}
                  {profile?.reasoning_effort &&
                    ` · ${profile.reasoning_effort}`}
                </p>
              )}
              {worker.weight != null && <p>相对预算权重 · {worker.weight}</p>}
              {!!worker.required_reads?.length && (
                <p>必查文件 · {worker.required_reads.join("、")}</p>
              )}
              {!!worker.required_writes?.length && (
                <p>交付文件 · {worker.required_writes.join("、")}</p>
              )}
              {!!worker.attachments?.length && (
                <p>
                  共享附件 ·{" "}
                  {worker.attachments
                    .map((id) => {
                      const file = choices?.attachments.find(
                        (a) => a.attachment_id === id,
                      );
                      return file ? `${file.filename}（${id}）` : id;
                    })
                    .join("、")}
                </p>
              )}
            </li>
          );
        })}
      </ol>
    </div>
  );
}

export function validateAssignments(
  plan: AssignmentPlan,
  scope: Scope,
) {
  const { choices, mode, sandbox, workflowsV3 } = scope;
  const limit = assignmentCapacity(scope);
  if (!plan.title.trim() || !plan.goal.trim()) return "请填写总体名称和目标。";
  if (!limit) return "本工单已无可用的分工名额。";
  if (plan.workers.length < 1 || plan.workers.length > limit)
    return `本批可分配 1 至 ${limit} 个子任务。`;
  for (const worker of plan.workers) {
    if (!worker.title.trim() || !worker.goal.trim())
      return "请填写每项工作的名称和目标。";
    if (worker.role === "worker" && !canAssignWorker(mode, workflowsV3))
      return "本轮只允许只读审查。";
    if (sandbox?.mode === "read-only" && worker.required_writes?.length)
      return "本轮沙箱只读，请移除交付文件并将目标改为只读检查。";
    if (worker.role !== "worker" && worker.required_writes?.length)
      return "只读子任务不能写入文件。";
    const weight = worker.weight ?? 1;
    if (!Number.isInteger(weight) || weight < 1 || weight > 100)
      return "预算权重须为 1 至 100 的整数。";
    if (
      worker.profile &&
      !choices?.profiles.some(
        (p) =>
          p.id === worker.profile &&
          (p.role === "worker" || worker.role !== "worker"),
      )
    )
      return "角色与当前授权不匹配。";
    if (
      worker.attachments?.some(
        (id) => !choices?.attachments.some((a) => a.attachment_id === id),
      )
    )
      return "附件未获本轮共享授权。";
    if (
      [worker.required_reads, worker.required_writes].some(
        (paths) =>
          paths &&
          (paths.length > 24 ||
            paths.some((path) => !path.trim() || path.length > 1024)),
      )
    )
      return "每组文件最多 24 条，每个路径最多 1024 字符。";
    if (
      [worker.required_reads, worker.required_writes, worker.attachments].some(
        (items) => items && new Set(items).size !== items.length,
      )
    )
      return "文件和附件不能重复。";
  }
  return "";
}

export function AssignmentEditor({
  plan,
  save,
  close,
  ...scope
}: Scope & {
  plan: AssignmentPlan;
  save: (plan: AssignmentPlan) => Promise<void>;
  close: () => void;
}) {
  const { choices, sandbox, mode, verify, workflowsV3 } = scope;
  const execution = canAssignWorker(mode, workflowsV3);
  const [draft, setDraft] = useState(plan);
  const [review, setReview] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const edit = (index: number, next: Partial<Assignment>) => {
    const workers = draft.workers.map((old, i) =>
      i === index ? { ...old, ...next } : old,
    );
    setDraft({ ...draft, workers });
    setError("");
  };
  const advance = async () => {
    if (busy) return;
    const clean = {
      ...draft,
      workers: draft.workers.map((worker) => {
        const copy = { ...worker };
        for (const field of ["required_reads", "required_writes"] as const) {
          if (copy[field])
            copy[field] = copy[field]!.map((s) => s.trim()).filter(Boolean);
          if (!copy[field]?.length) delete copy[field];
        }
        if (!copy.profile) delete copy.profile;
        if (!copy.attachments?.length) delete copy.attachments;
        return copy;
      }),
    };
    const reason = validateAssignments(clean, scope);
    if (reason) {
      setError(reason);
      return;
    }
    if (!review) {
      setDraft(clean);
      setError("");
      setReview(true);
      return;
    }
    setBusy(true);
    try {
      await save(clean);
      close();
    } catch (err) {
      setError(readableError(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal
      title={review ? "核对修改后的分工" : "编辑分工"}
      wide
      className="supervision-dialog supervision-edit"
      onClose={() => {
        if (!busy) close();
      }}
    >
      <AssignmentLimit sandbox={sandbox} />
      <div
        className="supervision-edit-fields"
        key={review ? "confirm" : "edit"}
      >
        <AssignmentCapacity {...scope} />
        {review ? (
          <>
            <p>请核对每个子任务。批准只对下列版本生效，工具仍按原权限执行。</p>
            {verify && (
              <p>分工结束后将增加一名只读审核员，独立复核会消耗本轮预算。</p>
            )}
            <AssignmentList plan={draft} choices={choices} />
            <details className="subagent-parameters">
              <summary>查看完整参数</summary>
              <pre className="approval-arguments">
                {JSON.stringify(redact(draft), null, 2)}
              </pre>
            </details>
          </>
        ) : (
          <>
            <label className="field">
              总体名称
              <input
                maxLength={200}
                value={draft.title}
                onChange={(e) => setDraft({ ...draft, title: e.target.value })}
              />
            </label>
            <label className="field">
              总体目标
              <textarea
                rows={2}
                maxLength={8000}
                value={draft.goal}
                onChange={(e) => setDraft({ ...draft, goal: e.target.value })}
              />
            </label>
            <p className="fine-print">
              按相对权重分配可用预算。文件路径每行一条，相对路径从来源工作区计算。
            </p>
            {draft.workers.map((worker, index) => (
              <fieldset key={index} className="supervision-assignment-form">
                <legend>子任务 {index + 1}</legend>
                {((worker.profile &&
                  !choices?.profiles.some(
                    (p) =>
                      p.id === worker.profile &&
                      (p.role === "worker" || worker.role !== "worker"),
                  )) ||
                  worker.attachments?.some(
                    (id) =>
                      !choices?.attachments.some((a) => a.attachment_id === id),
                  )) && (
                  <p role="alert">
                    此项包含本轮未授权的角色或附件。
                    <button
                      type="button"
                      className="text-button"
                      onClick={() =>
                        edit(index, { profile: undefined, attachments: [] })
                      }
                    >
                      清空此项角色与附件
                    </button>
                  </p>
                )}
                <label className="field">
                  任务名称
                  <input
                    value={worker.title}
                    maxLength={200}
                    onChange={(e) => edit(index, { title: e.target.value })}
                  />
                </label>
                <label className="field">
                  任务目标
                  <textarea
                    value={worker.goal}
                    rows={2}
                    maxLength={8000}
                    onChange={(e) => edit(index, { goal: e.target.value })}
                  />
                </label>
                <div className="form-row">
                  <label className="field">
                    权限范围
                    <select
                      disabled={!execution}
                      value={worker.role || "reader"}
                      onChange={(e) =>
                        edit(index, {
                          role:
                            e.target.value === "worker" ? "worker" : "reader",
                          profile: undefined,
                          required_writes: undefined,
                        })
                      }
                    >
                      <option value="reader">只读审查</option>
                      {execution && (
                        <option value="worker">分工执行</option>
                      )}
                    </select>
                  </label>
                  <label className="field">
                    预算权重
                    <input
                      type="number"
                      min={1}
                      max={100}
                      step={1}
                      value={worker.weight ?? 1}
                      onChange={(e) =>
                        edit(index, { weight: Number(e.target.value) })
                      }
                    />
                  </label>
                </div>
                {!!choices?.profiles.length && (
                  <label className="field">
                    已授权角色
                    <select
                      value={worker.profile || ""}
                      onChange={(e) =>
                        edit(index, { profile: e.target.value || undefined })
                      }
                    >
                      <option value="">默认</option>
                      {choices.profiles
                        .filter(
                          (p) =>
                            p.role === "worker" || worker.role !== "worker",
                        )
                        .map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                          </option>
                        ))}
                    </select>
                  </label>
                )}
                <details
                  open={
                    !!worker.required_reads?.length ||
                    !!worker.required_writes?.length ||
                    !!worker.attachments?.length
                  }
                >
                  <summary>文件要求与附件</summary>
                  <label className="field">
                    必查文件
                    <textarea
                      value={(worker.required_reads || []).join("\n")}
                      onChange={(e) =>
                        edit(index, {
                          required_reads: e.target.value.split("\n"),
                        })
                      }
                    />
                  </label>
                  {worker.role === "worker" && (
                    <label className="field">
                      交付文件
                      <textarea
                        value={(worker.required_writes || []).join("\n")}
                        onChange={(e) =>
                          edit(index, {
                            required_writes: e.target.value.split("\n"),
                          })
                        }
                      />
                    </label>
                  )}
                  {choices?.attachments.map(
                    ({ attachment_id: id, filename }) => {
                      const checked = !!worker.attachments?.includes(id);
                      const required = !!worker.required_reads?.includes(id);
                      return (
                        <div key={id} className="supervision-share">
                          <label className="supervision-file">
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={() =>
                                edit(index, {
                                  attachments: toggleItem(
                                    worker.attachments,
                                    id,
                                  ),
                                  required_reads: checked
                                    ? worker.required_reads?.filter(
                                        (path) => path.trim() !== id,
                                      )
                                    : worker.required_reads,
                                })
                              }
                            />{" "}
                            <span>
                              {filename}
                              <code>{id}</code>
                            </span>
                          </label>
                          {checked && (
                            <button
                              type="button"
                              className="text-button"
                              aria-pressed={required}
                              onClick={() =>
                                edit(index, {
                                  required_reads: toggleItem(
                                    worker.required_reads,
                                    id,
                                  ),
                                })
                              }
                            >
                              {required ? "取消必查" : "列为必查"}
                            </button>
                          )}
                        </div>
                      );
                    },
                  )}
                </details>
                {draft.workers.length > 1 && (
                  <button
                    type="button"
                    className="text-button danger-text"
                    onClick={() =>
                      setDraft({
                        ...draft,
                        workers: draft.workers.filter((_, i) => i !== index),
                      })
                    }
                  >
                    移除子任务 {index + 1}
                  </button>
                )}
              </fieldset>
            ))}
            {draft.workers.length < assignmentCapacity(scope) && (
              <button
                className="text-button"
                type="button"
                onClick={() =>
                  setDraft({
                    ...draft,
                    workers: [
                      ...draft.workers,
                      { title: "", goal: "", role: "reader", weight: 1 },
                    ],
                  })
                }
              >
                增加子任务
              </button>
            )}
          </>
        )}
      </div>
      {error && <p role="alert">{error}</p>}
      <div className="modal-actions">
        <button
          type="button"
          className="button secondary"
          disabled={busy}
          onClick={review ? () => setReview(false) : close}
        >
          {review ? "返回编辑" : "取消"}
        </button>
        <button
          type="button"
          className="button primary"
          disabled={busy}
          onClick={() => void advance()}
        >
          {review ? "批准修改后的分工" : "核对分工"}
        </button>
      </div>
    </Modal>
  );
}
