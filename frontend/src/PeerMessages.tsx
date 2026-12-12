import { dateLabel } from "./ui";
import type { SubagentTicket } from "./types";

type Roster = Pick<SubagentTicket, "workers" | "batch_count" | "peer_messages">;

export function batchCount(ticket: Roster) {
  return Math.max(1, ticket.batch_count ?? 1, ...ticket.workers.map((w) => w.batch ?? 1));
}

// This is a read-only send log. A message is neither a read receipt nor a tool
// result. Resolve both participants exclusively against this ticket's roster.
export default function PeerMessages({ ticket }: { ticket: Roster }) {
  if (!ticket.peer_messages?.length) return null;
  const multiple = batchCount(ticket) > 1;
  const labels = new Map(ticket.workers.map((worker, index) => {
    const duplicate = ticket.workers.some((other) =>
      other.id !== worker.id && other.title === worker.title && other.batch === worker.batch);
    const batch = multiple && worker.batch ? `第 ${worker.batch} 批 · ` : "";
    const title = duplicate ? `${worker.title}（子任务 ${index + 1}）` : worker.title;
    return [worker.id, { label: batch + title, batch: worker.batch }];
  }));
  const messages = ticket.peer_messages.filter((message) =>
    labels.has(message.from_worker_id) && labels.has(message.to_worker_id) &&
    labels.get(message.from_worker_id)?.batch === labels.get(message.to_worker_id)?.batch &&
    message.from_worker_id !== message.to_worker_id && typeof message.text === "string");
  if (!messages.length) return null;
  return (
    <details className="subagent-peer-log">
      <summary>同级消息 · {messages.length}</summary>
      <p>仅记录已发送的消息，无法确认接收方是否已读。</p>
      <ol tabIndex={0} aria-label="同级消息发送记录">
        {messages.map((message) => (
          <li key={message.id}>
            <div>
              <bdi>{labels.get(message.from_worker_id)?.label}</bdi>
              {" 发往 "}
              <bdi>{labels.get(message.to_worker_id)?.label}</bdi>
              <time>{dateLabel(message.created_at)}</time>
            </div>
            <p dir="auto">{message.text}</p>
          </li>
        ))}
      </ol>
    </details>
  );
}
