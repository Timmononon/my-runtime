import { useState } from "react";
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
  elapsed,
  useTurnDetails,
  type SupervisionLinks,
  type TurnDetail,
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
  const batches = batchCount(ticket);
  const completed = ticket.workers.filter(
    (w) => w.state === "completed",
  ).length;
  return (
    <section
      className="subagent-progress"
      aria-label={history ? "历史分工结果" : "子智能体进度"}
      data-subagent-turn={history ? undefined : ticket.parent_run_id}
      tabIndex={-1}
    >
      <header>
        <Icon name="branch" size={17} />
        <strong>子智能体</strong>
        {batches > 1 && <span>共 {batches} 批</span>}
        <span role="status">
          {taskLabel(ticket.state)} · {completed}/{ticket.workers.length}
        </span>
        {detail?.wall_seconds != null && (
          <span>共 {elapsed(detail.wall_seconds)}</span>
        )}
        <button type="button" onClick={() => openTask(ticket.id)}>
          查看任务详情
          <Icon name="chevron" size={13} />
        </button>
      </header>
      <p className="subagent-title">{ticket.title}</p>
      {current.error && (
        <p role="alert">
          {current.error}{" "}
          <button className="text-button" onClick={current.reload}>
            重新读取
          </button>
        </p>
      )}
      {ticket.attention && (
        <p className="subagent-notice">{ticket.attention}</p>
      )}
      <PeerMessages ticket={ticket} />
      <ul>
        {ticket.workers.map((worker) => {
          const extra = detail?.workers.find(
            (value) =>
              value.id === worker.id &&
              value.session_id === worker.session_id &&
              value.run_id === worker.run_id,
          );
          return (
            <li key={worker.id}>
              <div className="subagent-row">
                <span>{worker.role === "reader" ? "只读" : "执行"}</span>
                <bdi>
                  {batches > 1 && worker.batch && <small>第 {worker.batch} 批 · </small>}
                  {worker.title}
                  {extra?.profile && (
                    <small> · {extra.profile_name || extra.profile}</small>
                  )}
                </bdi>
                <span data-state={worker.state}>{taskLabel(worker.state)}</span>
              </div>
              {extra && links && detail && (
                <WorkerActions
                  key={extra.id}
                  worker={extra}
                  links={links}
                  turn={detail}
                  live={live && !disabled}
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
          );
        })}
      </ul>
    </section>
  );
}
