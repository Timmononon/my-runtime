import { useEffect, useState } from "react";
import { Avatar, Button, Chip } from "@heroui/react";
import { Icon, Star } from "./icons";
import { Markdown, Popup } from "./ui";
import { branchBoundaries, displayContent, groupConversation } from "./state";
import type { ChatMessage, MessageRecord, SubagentTurn } from "./types";
import type { SupervisionLinks } from "./SubagentDetails";
import { HistoricalTurn } from "./Subagents";
import { toolErrorSummary } from "./toolErrors";

declare global {
  interface Window {
    asterClipboard?: { writeText: (text: string) => Promise<void> };
  }
}

function CopyAnswer({ text, report }: { text: string; report: (error: unknown) => void }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timeout = window.setTimeout(() => setCopied(false), 2000);
    return () => window.clearTimeout(timeout);
  }, [copied]);

  async function copy() {
    try {
      const clipboard = window.asterClipboard ?? navigator.clipboard;
      await clipboard.writeText(text);
      setCopied(true);
    } catch {
      setCopied(false);
      report(new Error("复制失败，请选中回答文字后按 Ctrl+C 复制。"));
    }
  }

  const label = copied ? "已复制回答" : "复制回答";
  return (
    <Button isIconOnly size="sm" variant="ghost" aria-label={label} onPress={copy}>
      <Icon name={copied ? "check" : "copy"} size={14} />
    </Button>
  );
}

function isSubagentDelegation(message: ChatMessage) {
  return (
    message.metadata.subagent_delegation === true &&
    message.tool_calls?.length === 1 &&
    message.tool_calls[0].name === "task_delegate"
  );
}

function AssistantAvatar() {
  return (
    <Avatar
      className="message-avatar"
      size="sm"
      color="accent"
      variant="soft"
      aria-hidden="true"
    >
      <Avatar.Fallback>
        <Star size={19} />
      </Avatar.Fallback>
    </Avatar>
  );
}

export default function Conversation({
  records,
  stream,
  runId,
  busy,
  readOnly = false,
  onBranch,
  supervision,
  turns,
  changeRuns,
  onChanges,
  failedWorkerRun,
  report,
}: {
  records: MessageRecord[];
  stream: string;
  runId: string | null;
  busy: boolean;
  readOnly?: boolean;
  onBranch?: (index: number) => void;
  supervision?: SupervisionLinks;
  turns?: SubagentTurn[];
  changeRuns?: string[];
  onChanges?: (runId: string) => void;
  failedWorkerRun?: string;
  report: (error: unknown) => void;
}) {
  const groups = groupConversation(records),
    boundaries = branchBoundaries(records);
  const [boundaryMenu, setBoundaryMenu] = useState<string | null>(null);
  // A steer can split one run across several assistant groups. Offer a review
  // at its final group only and never on inherited messages from other sessions.
  const recorded = new Set(changeRuns);
  const changes = new Map<string, string>();
  if (onChanges && recorded.size) {
    for (const group of groups) {
      if (group.role === "assistant" && group.runId && recorded.has(group.runId) &&
          !group.records.some(({record}) => record.message.metadata.inherited_from_session))
        changes.set(group.runId, group.id);
    }
  }
  const last = groups.at(-1),
    appendStream =
      !!stream && last?.role === "assistant" && last.runId === runId;
  return (
    <>
      {groups.map((group) => {
        const live = busy && group.runId === runId;
        if (group.role === "user") {
          const message = group.records[0].record.message;
          return (
            <article
              className="message thread-message user"
              key={group.id}
              data-testid="message-user"
            >
              <div className="message-body">
                {message.metadata.artifacts?.length ? (
                  <div className="message-attachments">
                    {message.metadata.artifacts.map((a) => (
                      <Chip key={a.artifact_id} variant="soft" size="sm">
                        <Icon name="file" size={14} />
                        <Chip.Label>
                          {a.filename || a.path?.split(/[\\/]/).pop() || "附件"}
                        </Chip.Label>
                      </Chip>
                    ))}
                  </div>
                ) : null}
                <div className="message-bubble">
                  <Markdown>{displayContent(message)}</Markdown>
                </div>
              </div>
            </article>
          );
        }
        const textRecords = group.records.filter(
          ({ record }) =>
            record.message.role === "assistant" &&
            record.message.content &&
            !isSubagentDelegation(record.message),
        );
        const finalText = textRecords.at(-1)?.record.message.content || "";
        const unverified = !!failedWorkerRun && group.runId === failedWorkerRun &&
          !group.records.some(({ record }) => record.message.metadata.inherited_from_session);
        return (
          <article
            className={`message thread-message assistant assistant-group ${live ? "live" : ""}`}
            key={group.id}
            data-testid="message-assistant"
            data-message-boundary={group.boundary}
          >
            <AssistantAvatar />
            <div className="message-body">
              <div className="message-label">
                Aster
                {group.records.some(
                  ({ record }) =>
                    record.message.metadata.inherited_from_session,
                ) && (
                  <Chip size="sm" variant="soft">
                    继承的上下文
                  </Chip>
                )}
              </div>
              {group.records.map(({ record }) => {
                const message = record.message;
                if (message.role !== "assistant") return null;
                const calls = message.tool_calls || [];
                const delegated = isSubagentDelegation(message);
                const historical = delegated && !message.metadata.inherited_from_session &&
                  group.runId !== runId && turns?.find((item) =>
                    item.run_id === group.runId && item.tool_call_id === calls[0].id);
                return (
                  <div className="assistant-segment" key={record.id}>
                    {!delegated && message.content && (unverified ? (
                      <details className="subagent-history">
                        <summary>子任务未完成，查看未经核验的原始回答</summary>
                        <Markdown>{message.content}</Markdown>
                      </details>
                    ) : <Markdown>{message.content}</Markdown>)}
                    {calls.length > 0 && (
                      <details className="tool-group">
                        <summary>
                          <span className="tool-group-icon">
                            <Icon name="bolt" size={14} />
                          </span>
                          <span>
                            {delegated
                              ? "子智能体分工"
                              : calls.length === 1
                                ? `使用 ${calls[0].name}`
                                : `使用 ${calls.length} 个工具`}
                          </span>
                          <Icon name="down" size={13} />
                        </summary>
                        <div className="tool-list">
                          {calls.map((call) => {
                            const result = group.records.find(
                              (item) =>
                                item.record.message.tool_call_id === call.id,
                            )?.record.message;
                            const error = toolErrorSummary(result, call.name);
                            return (
                              <div className="tool-result-row" key={call.id}>
                                <div className="tool-result-header">
                                  <Icon
                                    name={
                                      error
                                        ? "info"
                                        : result
                                          ? "check"
                                          : "clock"
                                    }
                                    size={14}
                                  />
                                  <code>{call.name}</code>
                                  <Chip
                                    size="sm"
                                    variant="soft"
                                    color={
                                      !result
                                        ? "default"
                                        : result.metadata.outcome === "unknown"
                                          ? "warning"
                                          : result.metadata.is_error
                                            ? "danger"
                                            : "success"
                                    }
                                  >
                                    {result
                                      ? result.metadata.outcome === "unknown"
                                        ? "结果待核验"
                                        : result.metadata.is_error
                                          ? "返回错误"
                                          : "已返回"
                                      : "等待结果"}
                                  </Chip>
                                </div>
                                {error && (
                                  <div
                                    className="tool-result-error"
                                    aria-label={`${call.name} 错误原因`}
                                  >
                                    <strong>{error.title}</strong>
                                    <p>{error.detail}</p>
                                  </div>
                                )}
                              </div>
                            );
                          })}
                          <p>
                            执行参数在审批时展示，内部推理不会出现在对话中。
                          </p>
                        </div>
                      </details>
                    )}
                    {historical && supervision && (
                      <HistoricalTurn turn={historical} links={supervision} />
                    )}
                  </div>
                );
              })}
              {appendStream && group === last && (
                <div className="assistant-segment streaming">
                  <Markdown>{stream}</Markdown>
                  <span className="stream-caret" />
                </div>
              )}
              {!live && (
                <div className="message-actions">
                  {finalText && !unverified && <CopyAnswer text={finalText} report={report} />}
                  {group.runId && changes.get(group.runId) === group.id && (
                    <Button size="sm" variant="ghost" onPress={() => group.runId && onChanges?.(group.runId)}>
                      <Icon name="file" size={14} />
                      本轮文件变更
                    </Button>
                  )}
                  {!readOnly && onBranch && boundaries.has(group.boundary) && (
                    <Button
                      size="sm"
                      variant="ghost"
                      onPress={() => onBranch(group.boundary)}
                    >
                      <Icon name="branch" size={14} />
                      从这里分支
                    </Button>
                  )}
                  {!readOnly &&
                    onBranch &&
                    group.records.filter((r) => boundaries.has(r.rawIndex + 1))
                      .length > 1 && (
                      <div className="option-anchor">
                        <Button
                          isIconOnly
                          size="sm"
                          variant="ghost"
                          aria-label="选择更早的分支位置"
                          aria-expanded={boundaryMenu === group.id}
                          onPress={() =>
                            setBoundaryMenu(
                              boundaryMenu === group.id ? null : group.id,
                            )
                          }
                        >
                          <Icon name="more" size={16} />
                        </Button>
                        {boundaryMenu === group.id && (
                          <Popup
                            label="完整历史分支位置"
                            onClose={() => setBoundaryMenu(null)}
                            className="boundary-popup"
                          >
                            <div className="popup-heading">
                              从完整历史位置继续
                            </div>
                            {group.records
                              .filter((r) => boundaries.has(r.rawIndex + 1))
                              .map(({ record, rawIndex }) => (
                                <button
                                  key={record.id}
                                  onClick={() => {
                                    setBoundaryMenu(null);
                                    onBranch(rawIndex + 1);
                                  }}
                                >
                                  <span>
                                    原始消息 {rawIndex + 1}
                                    <small>
                                      {record.message.role === "tool"
                                        ? "工具结果已返回"
                                        : record.message.content.slice(0, 48) ||
                                          "助手步骤完成"}
                                    </small>
                                  </span>
                                  <Icon name="branch" size={14} />
                                </button>
                              ))}
                          </Popup>
                        )}
                      </div>
                    )}
                </div>
              )}
            </div>
          </article>
        );
      })}
      {stream && !appendStream && (
        <article
          className="message thread-message assistant streaming"
          data-testid="message-assistant"
        >
          <AssistantAvatar />
          <div className="message-body">
            <div className="message-label">
              Aster
              <Chip size="sm" variant="soft" color="accent">
                正在回应
              </Chip>
            </div>
            <Markdown>{stream}</Markdown>
            <span className="stream-caret" />
          </div>
        </article>
      )}
    </>
  );
}
