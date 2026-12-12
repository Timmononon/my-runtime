import { useEffect, useId, useRef, useState } from "react";
import { ApiError, download, post, readableError, request } from "./api";
import { Icon } from "./icons";
import { Modal, activeStatus } from "./ui";
import { sandboxSummary } from "./SandboxSettings";
import { WorkerActivity, type ActivityEvent } from "./SubagentActivity";
import type { Artifact, CommandSandbox, SubagentTicket } from "./types";

export const SUBAGENT_DETAILS = "subagent_details_v1";

export type SupervisionLinks = {
  source: string;
  openWorker: (id: string) => void;
  openTask: (id: string) => void;
  refresh: () => Promise<void>;
  readOnly: boolean;
  followup?: (
    run: string,
    worker: WorkerDetail,
    mode: "review" | "work",
  ) => void;
};

type Receipt = {
  id: string | null;
  call_id: string;
  tool: string;
  status: "ok" | "error" | "unknown";
  path?: string;
  filename?: string;
  attachment_id?: string;
  sha256?: string;
  start_line?: number;
  excerpt_start_line?: number;
  omitted_lines?: number;
  withheld?: boolean;
  cached?: boolean;
  lines?: number;
  truncated?: boolean;
  excerpt?: string;
  locations?: Record<string, string | number>[];
  matches?: { path: string; line: number; excerpt: string }[];
  pages?: number[];
  exit_code?: number;
  outputs?: { path: string; sha256: string }[];
};

type UnknownExecution = { id: string; tool_name: string; tool_call_id: string };
export type WorkerUsage = {
  model_requests?: number | null;
  tool_calls?: number | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cost_estimate?: {
    status?: string;
    amount?: string | null;
    currency?: string | null;
  };
};
export type WorkerDetail = Omit<
  SubagentTicket["workers"][number],
  "pending_requests"
> & WorkerUsage & {
  profile?: string;
  profile_name?: string;
  sandbox?: CommandSandbox;
  goal?: string;
  required_reads?: string[];
  required_writes?: string[];
  shared_files?: string[];
  model?: string;
  reasoning_effort?: string;
  is_verifier?: boolean;
  weight?: number;
  answer?: string | null;
  error?: string | null;
  removed?: boolean;
  can_cancel: boolean;
  can_steer?: boolean;
  can_followup?: boolean;
  elapsed_seconds?: number | null;
  execution_seconds?: number | null;
  waiting_seconds?: number | null;
  activity?: ActivityEvent[];
  activity_truncated?: boolean;
  gaps: string[];
  evidence: { records: Receipt[]; truncated: boolean };
  artifacts: Artifact[];
  unknown_executions: UnknownExecution[];
};
export type TurnDetail = Omit<SubagentTicket, "workers"> & {
  parent_run_id: string;
  parent_status: string;
  revision: number;
  wall_seconds?: number | null;
  worker_usage?: WorkerUsage;
  workers: WorkerDetail[];
};
const enc = encodeURIComponent;
const detailPath = (runId: string) => `/runs/${enc(runId)}/subagents`;

export async function readTurn(
  source: string,
  runId: string,
  ticket: string,
  signal?: AbortSignal,
) {
  const view = await request<TurnDetail>(detailPath(runId), { signal });
  if (
    view.id !== ticket ||
    view.parent_run_id !== runId ||
    view.source_session_id !== source
  )
    throw new Error("分工记录与当前对话不匹配。");
  return view;
}

// Only an active, visible turn polls. Previous turns are read on demand.
export function useTurnDetails(
  source: string | undefined,
  runId: string | null,
  id: string,
  live: boolean,
  state: string,
) {
  const [value, setValue] = useState<TurnDetail | null>(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!source || !runId) return;
    const control = new AbortController();
    let timer: number | undefined;
    let reading = false;
    const read = async () => {
      if (reading || control.signal.aborted || document.hidden) return;
      window.clearTimeout(timer);
      reading = true;
      try {
        const next = await readTurn(source, runId, id, control.signal);
        if (control.signal.aborted) return;
        setValue(next);
        setError("");
      } catch (err) {
        if (!control.signal.aborted) {
          setValue(null);
          setError(readableError(err));
        }
      } finally {
        reading = false;
        if (live && !control.signal.aborted && !document.hidden)
          timer = window.setTimeout(read, 2000);
      }
    };
    void read();
    document.addEventListener("visibilitychange", read);
    return () => {
      control.abort();
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", read);
    };
  }, [source, runId, id, live, state, revision]);
  return {
    detail:
      value?.id === id &&
      value.parent_run_id === runId &&
      value.source_session_id === source
        ? value
        : null,
    reload: () => setRevision((n) => n + 1),
    error,
  };
}

export function elapsed(value?: number | null) {
  if (value == null || !Number.isFinite(value) || value < 0) return "未知";
  return value < 60
    ? `${value.toFixed(1)} 秒`
    : `${Math.floor(value / 60)} 分 ${Math.floor(value % 60)} 秒`;
}
const validCount = (n?: number | null): n is number =>
  n != null && Number.isSafeInteger(n) && n >= 0;
export const count = (n?: number | null) => (validCount(n) ? n.toLocaleString("zh-CN") : "未知");

export function tokenLabel(usage: WorkerUsage) {
  const { input_tokens: input, output_tokens: output } = usage;
  return validCount(input) && validCount(output) && validCount(input + output)
    ? `${count(input + output)} Token` : "Token 未知";
}

export function costLabel(price: WorkerUsage["cost_estimate"]) {
  return price?.status === "estimated" && price.amount != null && price.currency
    ? `${price.amount} ${price.currency}` : "未知";
}

function Deliverables({ artifacts }: { artifacts: Artifact[] }) {
  const [error, setError] = useState("");
  return (
    <div className="subagent-deliverables">
      {artifacts.map((artifact) => (
        <button
          className="text-button"
          type="button"
          key={artifact.artifact_id}
          onClick={() => {
            setError("");
            void download(artifact.artifact_id, artifact.filename || "artifact")
              .catch((err) => setError(readableError(err)));
          }}
        >
          <Icon name="download" size={14} /> 下载{" "}
          {artifact.filename || "已登记成果"}
        </button>
      ))}
      {error && <p role="alert">{error}</p>}
    </div>
  );
}

function Evidence({ worker }: { worker: WorkerDetail }) {
  const sandbox = sandboxSummary(worker.sandbox);
  return (
    <div className="supervision-evidence">
      {worker.goal && <p className="supervision-goal">目标 · {worker.goal}</p>}
      <dl>
        {worker.workspace_strategy && (
          <>
            <dt>工作区</dt>
            <dd>{worker.workspace_strategy === "read-only"
              ? "只读 · 独立目录"
              : worker.workspace_strategy === "shared"
                ? "共享工作区"
                : "独立副本 · " + (worker.workspace_state === "sealed"
                  ? "请在原对话的「本轮文件变更」中核对应用状态"
                  : worker.workspace_state === "failed" || worker.workspace_state === "aborted"
                    ? "未生成可应用的变更" : "不会自动写回项目")}</dd>
          </>
        )}
        {sandbox && (
          <>
            <dt>执行沙箱</dt>
            <dd>{sandbox}</dd>
          </>
        )}
        {!!worker.required_reads?.length && (
          <>
            <dt>必查文件</dt>
            <dd>{worker.required_reads.join("、")}</dd>
          </>
        )}
        {!!worker.required_writes?.length && (
          <>
            <dt>交付文件</dt>
            <dd>{worker.required_writes.join("、")}</dd>
          </>
        )}
        {!!worker.shared_files?.length && (
          <>
            <dt>共享附件</dt>
            <dd>{worker.shared_files.join("、")}</dd>
          </>
        )}
        {worker.model && (
          <>
            <dt>模型</dt>
            <dd>
              {worker.model}
              {worker.reasoning_effort && ` · ${worker.reasoning_effort}`}
            </dd>
          </>
        )}
        {worker.weight != null && (
          <>
            <dt>预算权重</dt>
            <dd>{worker.weight}</dd>
          </>
        )}
        <dt>执行 / 等待</dt>
        <dd>
          {elapsed(worker.execution_seconds)} /{" "}
          {elapsed(worker.waiting_seconds)}
        </dd>
        <dt>模型 / 工具调用</dt>
        <dd>
          {count(worker.model_requests)} / {count(worker.tool_calls)}
        </dd>
        <dt>输入 / 输出 Token</dt>
        <dd>
          {count(worker.input_tokens)} / {count(worker.output_tokens)}
        </dd>
        <dt>估算费用</dt>
        <dd>{costLabel(worker.cost_estimate)}</dd>
      </dl>
      {worker.state === "completed" && worker.answer && (
        <p className="supervision-answer">{worker.answer}</p>
      )}
      {worker.state !== "completed" && worker.error && (
        <p className="subagent-notice">{worker.error}</p>
      )}
      {worker.gaps.map((gap, index) => (
        <p key={index} className="subagent-notice">
          {gap}
        </p>
      ))}
      {!!worker.evidence.records.length && (
        <details>
          <summary>
            执行证据 · {worker.evidence.records.length}
            {worker.evidence.truncated ? "（部分）" : ""}
          </summary>
          {worker.evidence.records.map((row) => (
            <div className="supervision-receipt" key={row.id || row.call_id}>
              <bdi>
                {row.tool} ·{" "}
                {row.status === "ok"
                  ? "已返回"
                  : row.status === "error"
                    ? "失败"
                    : "待核验"}
              </bdi>
              {row.call_id && <code>调用 · {row.call_id}</code>}
              {(row.path || row.filename) && (
                <code>{row.path || row.filename}</code>
              )}
              {row.attachment_id && <code>附件 ID · {row.attachment_id}</code>}
              {row.start_line != null && row.lines != null && (
                <span>
                  {row.cached ? "使用缓存" : "读取范围"} · 第 {row.start_line}{" "}
                  行起共 {row.lines} 行{row.truncated && " · 内容已截断"}
                </span>
              )}
              {row.sha256 && <code>SHA-256 {row.sha256}</code>}
              {row.excerpt && row.excerpt_start_line != null && (
                <span>摘录从第 {row.excerpt_start_line} 行开始</span>
              )}
              {row.withheld && <span>原文已隐藏</span>}
              {!!row.omitted_lines && (
                <span>另有 {row.omitted_lines} 行未展示</span>
              )}
              {row.exit_code != null && <span>退出码 {row.exit_code}</span>}
              {row.outputs?.map((output) => (
                <code key={output.path}>副本产物 · <bdi>{output.path}</bdi> · SHA-256 {output.sha256}</code>
              ))}
              {row.pages?.length ? (
                <span>页码 {row.pages.join("、")}</span>
              ) : null}
              {row.locations?.map(({ excerpt, ...where }, index) => (
                <p key={index}>
                  {Object.entries(where)
                    .map(([key, value]) => `${key} ${value}`)
                    .join(" · ")}{" "}
                  {excerpt}
                </p>
              ))}
              {row.matches?.map((match, index) => (
                <p key={index}>
                  {match.path} 第 {match.line} 行 · {match.excerpt}
                </p>
              ))}
              {!row.matches?.length &&
                !row.locations?.length &&
                row.excerpt && <blockquote>{row.excerpt}</blockquote>}
            </div>
          ))}
        </details>
      )}
      {!!worker.artifacts.length && <Deliverables artifacts={worker.artifacts} />}
    </div>
  );
}

type Action =
  | { kind: "stop"; revision: number }
  | { kind: "verify"; execution: UnknownExecution }
  | { kind: "steer"; revision: number; requestId: string };
export function WorkerActions({
  turn,
  worker,
  links,
  live,
  reload,
}: {
  turn: TurnDetail;
  worker: WorkerDetail;
  links: SupervisionLinks;
  live: boolean;
  reload: () => void;
}) {
  const [action, setAction] = useState<Action | null>(null);
  const panelId = useId();
  const [view, setView] = useState<"activity" | "results" | "artifacts" | null>(null);
  const [content, setContent] = useState("");
  const [evidence, setEvidence] = useState("");
  const [decision, setDecision] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submitted = useRef(false);
  const [notice, setNotice] = useState("");
  useEffect(() => {
    if (!live) setNotice("");
  }, [live]);
  const stop = live && worker.can_cancel && activeStatus(turn.parent_status);
  const steer = live && worker.can_steer && activeStatus(turn.parent_status);
  const showActivity = !!worker.run_id && !worker.removed && Array.isArray(worker.activity);
  const showArtifacts = !worker.removed && worker.artifacts.length > 0;
  const expanded = (view === "activity" && !showActivity) || (view === "artifacts" && !showArtifacts)
    ? null : view;
  const toggle = (name: NonNullable<typeof view>, text: string) => (
    <button
      type="button"
      className="text-button subagent-disclosure"
      aria-label={`${text} · ${worker.title}`}
      aria-controls={panelId}
      aria-expanded={expanded === name}
      onClick={() => setView(expanded === name ? null : name)}
    >
      {name === "artifacts" && <Icon name="file" size={13} />}
      {text}{name === "artifacts" && ` (${worker.artifacts.length})`}
      <Icon name="down" size={12} />
    </button>
  );
  const open = (next: Action) => {
    setError("");
    setContent("");
    setEvidence("");
    setDecision("");
    setNotice("");
    setAction(next);
  };
  const prepare = async (kind: "steer" | "stop") => {
    if (busy || links.readOnly) return;
    setBusy(true);
    setNotice("");
    try {
      // Sibling progress can change the ticket revision between poll ticks.
      // Bind confirmation to a fresh view of the same running assignment.
      const latest = await readTurn(links.source, turn.parent_run_id, turn.id);
      const item = latest.workers.find(
        (w) =>
          w.id === worker.id &&
          w.session_id === worker.session_id &&
          w.run_id === worker.run_id,
      );
      if (
        !activeStatus(latest.parent_status) ||
        !(kind === "steer" ? item?.can_steer : item?.can_cancel)
      ) {
        reload();
        throw new Error("该子任务状态已变更，请查看最新进度。");
      }
      open(
        kind === "steer"
          ? { kind, revision: latest.revision, requestId: crypto.randomUUID() }
          : { kind, revision: latest.revision },
      );
    } catch (err) {
      setNotice(readableError(err));
    } finally {
      setBusy(false);
    }
  };
  const submit = async () => {
    if (!action || submitted.current || links.readOnly) return;
    submitted.current = true;
    setBusy(true);
    setError("");
    try {
      if (action.kind === "stop") {
        if (!stop) throw new Error("该子任务已结束。");
        await post(
          `${detailPath(turn.parent_run_id)}/${enc(worker.id)}/cancel`,
          { expected_revision: action.revision },
        );
        setNotice("已请求停止，等待操作结束。");
      } else if (action.kind === "steer") {
        if (!steer || !content.trim())
          throw new Error("当前子任务不能接收补充。");
        await post(
          `${detailPath(turn.parent_run_id)}/${enc(worker.id)}/steer`,
          {
            expected_revision: action.revision,
            text: content.trim(),
            request_id: action.requestId,
          },
        );
        setNotice("补充已发送到这个子任务。");
      } else {
        if (!decision || !content.trim() || !evidence.trim() || !worker.run_id)
          return;
        await post(`/executions/${enc(action.execution.id)}/reconcile`, {
          content: content.trim(),
          evidence: evidence.trim(),
          is_error: decision === "failed",
          supervision: {
            parent_run_id: turn.parent_run_id,
            worker_id: worker.id,
            run_id: worker.run_id,
          },
        });
        setNotice("核验结果已登记，未重新执行。");
      }
      setAction(null);
    } catch (err) {
      setError(
        err instanceof ApiError && err.status === 409
          ? "当前操作已失效。请关闭窗口，核对最新进度后重新选择。"
          : readableError(err),
      );
    } finally {
      submitted.current = false;
      setBusy(false);
      reload();
      void links.refresh();
    }
  };
  return (
    <>
      <div className="supervision-links">
        {showActivity && toggle("activity", "查看过程")}
        {!worker.removed && toggle("results", "结果与用量")}
        {showArtifacts && toggle("artifacts", "查看成果")}
        {worker.session_id && !worker.removed && (
          <button
            className="text-button subagent-open-worker"
            type="button"
            onClick={() => links.openWorker(worker.session_id!)}
          >
            工作对话 <Icon name="chevron" size={12} />
          </button>
        )}
        {steer && !links.readOnly && (
          <button
            type="button"
            className="text-button"
            aria-label={`补充子任务 ${worker.title}`}
            disabled={busy}
            onClick={() => void prepare("steer")}
          >
            单项补充
          </button>
        )}
        {worker.can_followup && links.followup && !links.readOnly && (
          <>
            <button
              type="button"
              className="text-button"
              onClick={() =>
                links.followup?.(turn.parent_run_id, worker, "review")
              }
            >
              只补查这项
            </button>
            {worker.role === "worker" && (
              <button
                type="button"
                className="text-button"
                onClick={() =>
                  links.followup?.(turn.parent_run_id, worker, "work")
                }
              >
                继续执行
              </button>
            )}
          </>
        )}
        {stop && !links.readOnly && (
          <button
            type="button"
            className="text-button danger-text"
            aria-label={`停止子任务 ${worker.title}`}
            disabled={busy}
            onClick={() => void prepare("stop")}
          >
            单独停止
          </button>
        )}
      </div>
      {!worker.removed && (
        <div id={panelId} className="subagent-inspect" hidden={!expanded}>
          {expanded === "activity" ? (
            <WorkerActivity worker={worker} />
          ) : expanded === "artifacts" ? (
            <Deliverables artifacts={worker.artifacts} />
          ) : (
            <Evidence worker={worker} />
          )}
        </div>
      )}
      {!links.readOnly &&
        !activeStatus(turn.parent_status) &&
        worker.unknown_executions.map((execution) => (
          <button
            className="text-button"
            key={execution.id}
            type="button"
            onClick={() => open({ kind: "verify", execution })}
          >
            核验结果 · {execution.tool_name}
          </button>
        ))}
      {notice && <p className="fine-print">{notice}</p>}
      {action && (
        <Modal
          title={
            action.kind === "stop"
              ? "停止这个子任务"
              : action.kind === "steer"
                ? "单项补充"
                : "登记操作核验结果"
          }
          className="supervision-dialog"
          onClose={() => {
            if (!busy) setAction(null);
          }}
        >
          <p>
            <bdi>{worker.title}</bdi>
          </p>
          {action.kind === "stop" ? (
            <p>其余子任务会继续执行。已经完成的操作不会撤销。</p>
          ) : action.kind === "steer" ? (
            <label className="field">
              仅发送给当前子智能体
              <small>
                补充会中断这一项的当前提问或审批，已执行的操作不会撤销。
              </small>
              <textarea
                value={content}
                rows={5}
                maxLength={8000}
                disabled={busy}
                onChange={(e) => {
                  setContent(e.target.value);
                  if (error)
                    setAction({ ...action, requestId: crypto.randomUUID() });
                }}
              />
            </label>
          ) : (
            <>
              <p>请先检查实际影响。登记后保留原始记录，不会自动重试。</p>
              <code>
                {action.execution.tool_name} · {action.execution.id}
              </code>
              <label className="field">
                核验结论
                <select
                  disabled={busy}
                  value={decision}
                  onChange={(e) => setDecision(e.target.value)}
                >
                  <option value="">请选择实际结果</option>
                  <option value="completed">确认操作成功</option>
                  <option value="failed">确认操作失败或未发生</option>
                </select>
              </label>
              <label className="field">
                实际结果
                <textarea
                  disabled={busy}
                  value={content}
                  onChange={(e) => setContent(e.target.value)}
                  maxLength={4000}
                />
              </label>
              <label className="field">
                核验证据
                <textarea
                  disabled={busy}
                  value={evidence}
                  onChange={(e) => setEvidence(e.target.value)}
                  maxLength={4000}
                />
              </label>
            </>
          )}
          {error && <p role="alert">{error}</p>}
          <div className="modal-actions">
            <button
              className="button secondary"
              type="button"
              disabled={busy}
              onClick={() => setAction(null)}
            >
              取消
            </button>
            <button
              className="button primary"
              type="button"
              onClick={() => void submit()}
              disabled={
                busy ||
                links.readOnly ||
                (action.kind === "stop"
                  ? !stop
                  : action.kind === "steer"
                    ? !steer || !content.trim()
                    : !decision ||
                      !content.trim() ||
                      !evidence.trim() ||
                      !worker.unknown_executions.some(
                        (row) => row.id === action.execution.id,
                      ))
              }
            >
              {action.kind === "stop"
                ? "确认停止"
                : action.kind === "steer"
                  ? "发送补充"
                  : "确认登记"}
            </button>
          </div>
        </Modal>
      )}
    </>
  );
}
