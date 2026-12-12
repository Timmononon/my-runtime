import { useId, useState } from "react";
import { Icon } from "./icons";
import PendingCard from "./PendingCard";
import PeerMessages, { batchCount } from "./PeerMessages";
import { taskLabel } from "./taskTypes";
import type {
  Pending,
  Run,
  SubagentMode,
  SubagentTicket,
  SubagentTurn,
} from "./types";
import {
  WorkerActions,
  costLabel,
  count,
  elapsed,
  tokenLabel,
  useTurnDetails,
  type SupervisionLinks,
  type TurnDetail,
  type WorkerDetail,
} from "./SubagentDetails";
import "./subagents.css";

export const SUBAGENTS = "subagents_v1";
export const subagentLabels = {
  auto: "自动判断",
  review: "只读审查",
  work: "分工执行",
  off: "本轮关闭",
};

export function SubagentChoices({
  mode,
  choose,
  workflows = false,
  workflowsV3 = false,
}: {
  mode: SubagentMode;
  choose: (mode: SubagentMode) => void;
  workflows?: boolean;
  workflowsV3?: boolean;
}) {
  return (
    <>
      <div className="popup-heading">
        子智能体 · 仅本轮
        <span>
          {workflowsV3 ? "每批 1–4 项，可在同一工单追加。" : "最多分配 4 个子任务。"}
          分工会额外消耗模型用量。
        </span>
      </div>
      {(["review", "work", "auto", "off"] as const)
        .filter((v) => workflowsV3 || workflows || v !== "auto")
        .map((value) => (
          <button
            type="button"
            key={value}
            aria-label={subagentLabels[value]}
            aria-pressed={mode === value}
            onClick={() => choose(value)}
          >
            <Icon
              name={
                value === "review"
                  ? "shield"
                  : value === "work"
                    ? "branch"
                    : "chat"
              }
              size={16}
            />
            <span>
              {subagentLabels[value]}
              {value === "auto" && (
                <small>
                  {workflowsV3
                    ? "直接完成或提议分工，默认只读，执行仍受权限与审批限制"
                    : "由主智能体决定直接完成或委派只读审查"}
                </small>
              )}
              {value === "review" && <small>子智能体仅可读取和核对资料</small>}
              {value === "work" && (
                <small>按对话原有权限执行，仍需相应审批</small>
              )}
            </span>
            {value === mode && <Icon name="check" size={15} />}
          </button>
        ))}
    </>
  );
}

// Only the Runtime's run projection may provide interactive controls. Tool
// output and inherited transcript records are never a source of ticket IDs.
export function subagentTicketFor(run: Run | null, session: string | null) {
  const ticket = run?.subagent_ticket;
  if (
    !session ||
    !run ||
    !["review", "work", "auto"].includes(run.subagents || "") ||
    run.session_id !== session ||
    !ticket?.id ||
    ticket.source_session_id !== session ||
    ticket.parent_run_id !== run.id ||
    !Array.isArray(ticket.workers)
  )
    return null;
  return ticket;
}

export function HistoricalTurn({
  turn,
  links,
}: {
  turn: SubagentTurn;
  links: SupervisionLinks;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <details
      className="subagent-history"
      data-subagent-turn={turn.run_id}
      onToggle={(e) => setExpanded(e.currentTarget.open)}
    >
      <summary>查看本轮分工与结果</summary>
      {expanded && <LoadedTurn turn={turn} links={links} />}
    </details>
  );
}

function LoadedTurn({
  turn,
  links,
}: {
  turn: SubagentTurn;
  links: SupervisionLinks;
}) {
  const { detail, error, reload } = useTurnDetails(
    links.source,
    turn.run_id,
    turn.ticket_id,
    false,
    "",
  );
  if (error)
    return (
      <p role="alert">
        {error}{" "}
        <button className="text-button" onClick={reload}>
          重新读取
        </button>
      </p>
    );
  if (!detail) return <p className="fine-print">正在读取本轮结果…</p>;
  return (
    <SubagentProgress
      ticket={{
        ...detail,
        workers: detail.workers.map((w) => ({ ...w, pending_requests: [] })),
      }}
      disabled
      openTask={links.openTask}
      respond={async () => {}}
      links={links}
      history={{ detail, reload }}
    />
  );
}

type Member = SubagentTicket["workers"][number];

function memberStatus(worker: Member) {
  if (worker.state !== "waiting") return taskLabel(worker.state);
  const pending = worker.pending_requests?.filter((request) => request.state === "pending");
  if (pending?.length === 1) return pending[0].kind === "approval" ? "等待批准" : "等待回答";
  return taskLabel(worker.state);
}

const statusIcons: Record<string, string> = {
  completed: "check", working: "play", queued: "clock", waiting: "pause",
  failed: "close", needs_reconciliation: "info", cancelled: "stop",
};

function MemberRow({
  worker, detail, batches,
}: { worker: Member; detail?: WorkerDetail; batches: number }) {
  return (
    <div className="subagent-row" data-state={worker.state}>
      <div className="subagent-member">
        <span className="subagent-symbol">
          <Icon name={statusIcons[worker.state] || "info"} size={13} />
        </span>
        <span className="subagent-role">{worker.role === "reader" ? "只读" :
          worker.workspace_strategy === "isolated" ? "独立副本" : "执行"}</span>
        <bdi>
          {batches > 1 && worker.batch && <small>第 {worker.batch} 批 · </small>}
          {worker.title}
          {detail?.profile && <small> · {detail.profile_name || detail.profile}</small>}
        </bdi>
      </div>
      {detail?.removed ? (
        <span className="subagent-stats">工作对话已删除</span>
      ) : (
        <div className="subagent-stats">
          <span title="子任务耗时">
            <Icon name="clock" size={13} />
            {detail ? elapsed(detail.elapsed_seconds) : "—"}
          </span>
          <span title={detail ? `输入 ${count(detail.input_tokens)} · 输出 ${count(detail.output_tokens)}` : undefined}>
            {detail ? tokenLabel(detail) : "—"}
          </span>
        </div>
      )}
      <span className="subagent-state">{memberStatus(worker)}</span>
    </div>
  );
}

function UsageSummary({ detail }: { detail: TurnDetail }) {
  const usage = detail.worker_usage;
  if (!usage && detail.wall_seconds == null) return null;
  return (
    <footer className="subagent-total" aria-label="子任务合计">
      {usage && (
        <>
          <strong title="所有批次的子智能体和复核员，不含主智能体">子任务合计</strong>
          <span title={`输入 ${count(usage.input_tokens)} · 输出 ${count(usage.output_tokens)}`}>
            {tokenLabel(usage)}
          </span>
          {usage.tool_calls != null && <span>工具调用 {count(usage.tool_calls)} 次</span>}
          <span>估算费用 {costLabel(usage.cost_estimate)}</span>
        </>
      )}
      {detail.wall_seconds != null && (
        <span className="subagent-elapsed">本轮用时 {elapsed(detail.wall_seconds)}</span>
      )}
    </footer>
  );
}

export function SubagentProgress({
  ticket,
  disabled,
  openTask,
  respond,
  links,
  live = false,
  history,
}: {
  ticket: SubagentTicket;
  disabled: boolean;
  openTask: (id: string) => void;
  respond: (pending: Pending, answer: string | boolean) => Promise<void>;
  links?: SupervisionLinks;
  live?: boolean;
  history?: { detail: TurnDetail; reload: () => void };
}) {
  const [expanded, setExpanded] = useState(true);
  const panelId = useId();
  const current = useTurnDetails(
    history ? undefined : links?.source,
    ticket.parent_run_id,
    ticket.id,
    live,
    JSON.stringify([
      ticket.state,
      ticket.batch_count,
      ...ticket.workers.map((w) => [
        w.run_id,
        w.state,
        w.pending_requests?.map((pending) => pending.id),
      ]),
    ]),
  );
  const { detail, reload } = history ?? current;
  // The lightweight run view and the detail projection arrive independently.
  // Never show a previous batch's totals against a newly expanded roster.
  const members = ticket.workers.map((worker) => ({
    worker,
    extra: detail?.workers.find(
      (value) => value.id === worker.id && value.session_id === worker.session_id &&
        value.run_id === worker.run_id,
    ),
  }));
  const sameRoster = detail?.workers.length === members.length &&
    members.every(({ worker, extra }) => extra && extra.state === worker.state);
  const batches = batchCount(ticket);
  const completed = ticket.workers.filter(
    (w) => w.state === "completed",
  ).length;
  const pendingCount = ticket.workers.reduce(
    (sum, w) => sum + (w.pending_requests?.filter((p) => p.state === "pending").length ?? 0), 0,
  );
  return (
    <section
      className="subagent-progress"
      aria-label={history ? "历史分工结果" : "子智能体进度"}
      data-subagent-turn={history ? undefined : ticket.parent_run_id}
      tabIndex={-1}
    >
      <header className="subagent-heading">
        <button
          className="subagent-toggle"
          type="button"
          aria-label={expanded ? "收起子智能体面板" : "展开子智能体面板"}
          aria-expanded={expanded}
          aria-controls={panelId}
          onClick={() => setExpanded((open) => !open)}
        >
          <span><Icon name="branch" size={16} /></span>
          <strong>子智能体</strong>
          <Icon name="down" size={15} />
        </button>
        <span role="status" data-state={ticket.state}>
          {taskLabel(ticket.state)} · {completed}/{ticket.workers.length}
        </span>
        {batches > 1 && <span>共 {batches} 批</span>}
        <button className="subagent-open-task" type="button" onClick={() => openTask(ticket.id)}>
          查看任务详情 <Icon name="chevron" size={13} />
        </button>
      </header>
      <div className="subagent-overview">
        <bdi>{ticket.title}</bdi>
        {pendingCount > 0 && (
          <span className="subagent-pending" aria-live="polite">
            <Icon name="clock" size={14} /> {pendingCount} 项待处理
          </span>
        )}
      </div>
      {current.error && (
        <p role="alert">
          {current.error}{" "}
          <button className="text-button" onClick={current.reload}>
            重新读取
          </button>
        </p>
      )}
      <div id={panelId} className="subagent-body" hidden={!expanded}>
        {ticket.attention && (
          <p className="subagent-notice">{ticket.attention}</p>
        )}
        <PeerMessages ticket={ticket} />
        <ul>
          {members.map(({ worker, extra }) => (
            <li key={worker.id}>
              <MemberRow worker={worker} detail={extra} batches={batches} />
              {extra && links && detail && (
                <WorkerActions
                  key={JSON.stringify([extra.id, extra.session_id, extra.run_id])}
                  worker={extra}
                  links={links}
                  turn={detail}
                  live={live && !disabled && extra.state === worker.state}
                  reload={reload}
                />
              )}
              {worker.pending_requests?.map((pending) => (
                <PendingCard
                  key={pending.id}
                  pending={pending}
                  busy={disabled}
                  submit={(answer) => respond(pending, answer)}
                />
              ))}
            </li>
          ))}
        </ul>
      </div>
      {detail && sameRoster && <UsageSummary detail={detail} />}
    </section>
  );
}
