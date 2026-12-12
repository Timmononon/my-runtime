import type { WorkerDetail } from "./SubagentDetails";

export type ActivityEvent = {
  event_id: number;
  at: number;
  type:
    | "run.started"
    | "run.finished"
    | "model.request"
    | "model.finished"
    | "model.retry"
    | "tool.started"
    | "tool.finished"
    | "approval.waiting"
    | "question.waiting";
  name?: string;
  duration_ms?: number;
  is_error?: boolean;
  outcome?: string;
  status?: string;
};

const clock = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

// A model or process exit is not proof that the assignment succeeded.
// Only the worker's authoritative state may mark it complete.
export function eventLabel(item: ActivityEvent) {
  switch (item.type) {
    case "run.started": return "开始执行";
    case "run.finished": return "运行结束";
    case "model.request": return "请求模型";
    case "model.retry": return "重试模型请求";
    case "model.finished":
      switch (item.outcome) {
        case "completed": return "模型已返回";
        case "cancelled": return "模型请求已取消";
        case "interrupted": return "模型请求中断";
        case "failed": return "模型请求失败";
        default: return "模型结果未知";
      }
    case "approval.waiting": return "等待批准";
    case "question.waiting": return "等待回答";
    case "tool.started": return "调用工具";
    case "tool.finished":
      if (item.outcome === "not_executed") return "工具未执行";
      if (item.outcome !== "known") return "工具结果待核验";
      if (item.is_error === true) return "工具调用失败";
      return "工具已返回";
    default: return "状态更新";
  }
}

export function WorkerActivity({ worker }: { worker: WorkerDetail }) {
  const items = worker.activity ?? [];
  if (!items.length)
    return <p className="fine-print">暂无执行记录。</p>;
  return (
    <div className="subagent-activity">
      <div className="subagent-activity-caption">
        <strong>执行过程</strong>
        <span>{worker.activity_truncated && `最近 ${items.length} 条 · `}最新在前</span>
      </div>
      <ol aria-label={`执行记录 · ${worker.title}`} tabIndex={0}>
        {items.slice().reverse().map((item) => {
          const date = new Date(item.at * 1000);
          const duration = item.duration_ms;
          const warning = item.is_error || item.outcome === "failed" || item.outcome === "unknown";
          return (
            <li key={item.event_id} data-warning={warning || undefined}>
              <time>{Number.isFinite(date.getTime()) ? clock.format(date) : "时间未知"}</time>
              <span>
                {eventLabel(item)}
                {(item.type === "tool.started" || item.type === "tool.finished") &&
                  item.name && <code>{item.name}</code>}
              </span>
              {duration != null && Number.isFinite(duration) && duration >= 0 && (
                <small>{duration < 1000 ? `${Math.round(duration)} ms` : `${(duration / 1000).toFixed(2)} 秒`}</small>
              )}
            </li>
          );
        })}
      </ol>
    </div>
  );
}
