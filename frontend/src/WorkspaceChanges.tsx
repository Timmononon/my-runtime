import { useEffect, useRef, useState } from "react";
import { ApiError, post, readableError, request } from "./api";
import { Icon } from "./icons";
import { Modal } from "./ui";
import "./workspaceChanges.css";

type Action = "restore" | "apply";
export type FileChange = {
  id: string;
  path: string;
  kind: "added" | "modified" | "deleted";
  action: Action;
  state: "ready" | "conflict" | "applied" | "restored" | "blocked" | "unknown";
  before_size: number | null;
  after_size: number | null;
  worker_id?: string;
  worker_title?: string;
};
type Review = {
  run_id: string;
  revision: string;
  changes: FileChange[];
  warnings: string[];
};
type Detail = FileChange & {
  revision: string;
  diff: string | null;
  binary: boolean;
  truncated: boolean;
};

const labels = { added: "新增", modified: "修改", deleted: "删除" };
const status = {
  ready: "",
  conflict: "有冲突",
  applied: "已应用",
  restored: "已恢复",
  blocked: "受限",
  unknown: "待核验",
};
const verb = { apply: "应用", restore: "恢复" };

// Use the server's IDs, not paths. Parallel workers can propose the same path.
export function selectedChanges(
  changes: FileChange[],
  action: Action,
  checked: string[],
) {
  const ids = new Set(checked);
  return changes.filter(
    (c) => c.action === action && c.state === "ready" && ids.has(c.id),
  );
}

// Match Windows path comparisons for immediate feedback. The server also
// verifies each file's live path and hashes under the write locks.
export function hasCompetingChanges(selection: FileChange[]) {
  const paths = selection.map((c) =>
    c.path.replaceAll("\\", "/").toLowerCase(),
  );
  return new Set(paths).size !== paths.length;
}

function size(value: number | null) {
  if (value === null) return "无";
  if (value < 1024) return value + " B";
  return value < 1024 * 1024
    ? (value / 1024).toFixed(1) + " KB"
    : (value / (1024 * 1024)).toFixed(1) + " MB";
}

function fileLabel(change: FileChange) {
  return change.worker_id
    ? change.path +
        " · " +
        (change.worker_title || "子任务") +
        " · " +
        change.worker_id.slice(-8)
    : change.path;
}

export function DiffText({ text }: { text: string }) {
  // Never let untrusted file contents create links, markup, or live previews.
  return (
    <pre tabIndex={0} aria-label="文本差异" className="changes-diff">
      {text.split("\n").map((line, i) => {
        const type = line.startsWith("@@")
          ? "hunk"
          : i < 2 && /^(---|\+\+\+) /.test(line)
            ? "header"
            : line[0] === "+"
              ? "add"
              : line[0] === "-"
                ? "remove"
                : "context";
        return (
          <span key={i} data-line={type}>
            {line}
            {"\n"}
          </span>
        );
      })}
    </pre>
  );
}

function Preview({
  item,
  url,
  revision,
  invalidate,
}: {
  item: FileChange;
  url: string;
  revision: string;
  invalidate: () => void;
}) {
  const [data, setData] = useState<Detail>();
  const [error, setError] = useState("");
  const stale = useRef(invalidate);
  stale.current = invalidate;
  useEffect(() => {
    const ctrl = new AbortController();
    request<Detail>(url + "/" + encodeURIComponent(item.id), {
      signal: ctrl.signal,
    })
      .then((view) => {
        if (ctrl.signal.aborted) return;
        if (view.id !== item.id || view.revision !== revision) {
          stale.current();
          return;
        }
        setData(view);
      })
      .catch((e) => {
        if (ctrl.signal.aborted) return;
        if (e instanceof ApiError && [403, 404, 409].includes(e.status))
          stale.current();
        else setError(readableError(e));
      });
    return () => ctrl.abort();
  }, [item.id, revision, url]);

  return (
    <section className="changes-preview" aria-label="文件差异">
      <div className="changes-file-head">
        <strong dir="auto">{item.path}</strong>
        <small>
          原文件 {size(item.before_size)}　→　
          {item.action === "apply" ? "副本" : "本轮写入"}{" "}
          {size(item.after_size)}
        </small>
      </div>
      {item.state === "conflict" && (
        <p className="changes-note">
          项目文件已变化或存在其他提案。无法直接覆盖，请先核对当前文件。
        </p>
      )}
      {error ? (
        <p className="changes-note" role="alert">
          {error}
        </p>
      ) : !data ? (
        <p className="changes-note" role="status">
          正在读取差异…
        </p>
      ) : (
        <>
          {data.truncated && (
            <p className="changes-note">内容较长，仅显示部分差异。</p>
          )}
          {data.diff ? (
            <DiffText text={data.diff} />
          ) : (
            <p className="changes-note">
              {data.binary
                ? "二进制文件无法显示文本差异。"
                : "没有可显示的文本差异。"}
            </p>
          )}
        </>
      )}
    </section>
  );
}

export default function WorkspaceChanges({
  runId,
  locked,
  close,
  refresh,
}: {
  runId: string;
  locked: boolean;
  close: () => void;
  refresh: () => void;
}) {
  const url = "/runs/" + encodeURIComponent(runId) + "/changes";
  const [review, setReview] = useState<Review>();
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [reload, setReload] = useState(0);
  const [tab, setTab] = useState<Action>("apply");
  const [focused, setFocused] = useState("");
  const [checked, setChecked] = useState<string[]>([]);
  const [confirming, setConfirming] = useState(false);
  const [writing, setWriting] = useState(false);
  const sending = useRef(false);

  function changeTab(next: Action) {
    setTab(next);
    setChecked([]);
    setFocused("");
    setConfirming(false);
  }
  function display(next: Review) {
    if (next.run_id !== runId || !next.revision)
      throw new Error("本轮文件变更已失效。");
    setReview(next);
    const available =
      next.changes.find((c) => c.action === "apply" && c.state === "ready") ||
      next.changes.find((c) => c.state === "ready") ||
      next.changes[0];
    changeTab(available?.action ?? "apply");
  }
  function invalidate(message: string) {
    setReview(undefined);
    setError(message);
    setNotice("");
    setConfirming(false);
    setChecked([]);
  }
  useEffect(() => {
    const ctrl = new AbortController();
    setError("");
    setNotice("");
    setReview(undefined);
    request<Review>(url, { signal: ctrl.signal })
      .then((value) => {
        if (!ctrl.signal.aborted) display(value);
      })
      .catch((e) => {
        if (!ctrl.signal.aborted) invalidate(readableError(e));
      });
    return () => ctrl.abort();
  }, [url, reload]);

  const all = review?.changes || [];
  const items = all.filter((c) => c.action === tab);
  const eligible = items.filter((c) => c.state === "ready");
  const selected = selectedChanges(all, tab, checked);
  const competing = hasCompetingChanges(selected);
  const current = items.find((c) => c.id === focused) ?? items[0];
  const hasAll = !!eligible.length && selected.length === eligible.length;
  const stale = "文件、权限或任务状态已变化。请刷新后重新核对。";

  async function commit() {
    if (
      locked ||
      sending.current ||
      !review ||
      !confirming ||
      !selected.length ||
      competing
    )
      return;
    sending.current = true;
    setWriting(true);
    try {
      const next = await post<Review>(url + "/" + tab, {
        revision: review.revision,
        change_ids: selected.map((c) => c.id),
      });
      display(next);
      setNotice("已" + verb[tab] + " " + selected.length + " 个文件。");
    } catch (e) {
      // A lost response must never trigger another write, including on refresh.
      invalidate(
        e instanceof ApiError && [403, 404, 409, 422].includes(e.status)
          ? stale
          : "未能确认所有文件的处理结果。请刷新并核对工作区，系统不会自动重试。",
      );
    } finally {
      sending.current = false;
      setWriting(false);
      refresh();
    }
  }

  return (
    <Modal
      title="本轮文件变更"
      className="workspace-changes"
      onClose={() => {
        if (!sending.current) close();
      }}
    >
      {error ? (
        <div className="changes-empty" role="alert">
          <p>{error}</p>
          <button
            className="button secondary"
            onClick={() => setReload((x) => x + 1)}
          >
            刷新变更
          </button>
        </div>
      ) : !review ? (
        <p role="status">正在读取变更记录…</p>
      ) : (
        <>
          <div className="changes-bar">
            <div className="changes-tabs" aria-label="变更来源">
              {(["apply", "restore"] as const).map((action) => {
                const total = all.filter((c) => c.action === action).length;
                return (
                  <button
                    type="button"
                    key={action}
                    aria-pressed={tab === action}
                    disabled={!total || writing || confirming}
                    onClick={() => changeTab(action)}
                  >
                    {action === "apply" ? "独立副本" : "项目修改"} · {total}
                  </button>
                );
              })}
            </div>
            <button
              type="button"
              className="icon-button"
              aria-label="刷新变更"
              disabled={writing || confirming}
              onClick={() => setReload((x) => x + 1)}
            >
              <Icon name="refresh" />
            </button>
          </div>
          {notice && (
            <p className="changes-success" role="status">
              <Icon name="check" size={15} />
              {notice}
            </p>
          )}
          {!!review.warnings.length && (
            <div className="changes-warnings" role="note">
              {review.warnings.map((message, i) => (
                <div key={i}>{message}</div>
              ))}
            </div>
          )}
          {confirming ? (
            <section className="changes-confirm" aria-label="核对文件">
              <h3>
                确认{verb[tab]} {selected.length} 个文件？
              </h3>
              <p>
                {tab === "apply"
                  ? "将选中的副本变更写入原项目。未选择的文件保持原样。"
                  : "将选中的项目文件恢复到本轮修改前。对话、执行记录和外部操作保持原样。"}
              </p>
              <ul>
                {selected.map((c) => (
                  <li key={c.id}>
                    <span>
                      {(
                        tab === "apply"
                          ? c.kind === "deleted"
                          : c.kind === "added"
                      )
                        ? "删除"
                        : c.kind === "modified"
                          ? "替换"
                          : "创建"}
                    </span>{" "}
                    <bdi>{fileLabel(c)}</bdi>
                  </li>
                ))}
              </ul>
            </section>
          ) : items.length && current ? (
            <>
              <p className="changes-intro" aria-live="polite">
                {competing
                  ? "多个子任务修改了同一个文件。请比较差异，每个文件只选一份。"
                  : tab === "apply"
                    ? "对比副本和任务开始时的项目。只将选中的变更写回原项目。"
                    : "对比项目修改前后的文件。恢复会撤销所选修改，包括删除本轮新建的文件。"}
              </p>
              <div className="changes-main">
                <section className="changes-files" aria-label="文件列表">
                  <label className="changes-select-all">
                    <input
                      type="checkbox"
                      checked={hasAll}
                      disabled={!eligible.length || locked}
                      onChange={() =>
                        setChecked(hasAll ? [] : eligible.map((c) => c.id))
                      }
                    />
                    全选可{verb[tab]}的文件 · {eligible.length}
                  </label>
                  <div className="changes-rows">
                    {items.map((c) => (
                      <div
                        key={c.id}
                        className="changes-row"
                        data-current={current.id === c.id}
                      >
                        <input
                          type="checkbox"
                          aria-label={"选择 " + fileLabel(c)}
                          disabled={locked || c.state !== "ready"}
                          checked={checked.includes(c.id)}
                          onChange={() => {
                            setFocused(c.id);
                            setChecked((old) =>
                              old.includes(c.id)
                                ? old.filter((id) => id !== c.id)
                                : [...old, c.id],
                            );
                          }}
                        />
                        <button
                          type="button"
                          aria-pressed={current.id === c.id}
                          aria-label={"查看 " + fileLabel(c)}
                          onClick={() => setFocused(c.id)}
                        >
                          <bdi>{c.path}</bdi>
                          <small>
                            <span data-kind={c.kind}>{labels[c.kind]}</span>
                            {c.worker_id && (
                              <bdi>
                                {c.worker_title || "子任务"} ·{" "}
                                {c.worker_id.slice(-8)}
                              </bdi>
                            )}
                            {status[c.state] && (
                              <span data-state={c.state}>
                                {status[c.state]}
                              </span>
                            )}
                          </small>
                        </button>
                      </div>
                    ))}
                  </div>
                </section>
                <Preview
                  key={current.id + review.revision}
                  item={current}
                  url={url}
                  revision={review.revision}
                  invalidate={() => invalidate(stale)}
                />
              </div>
            </>
          ) : (
            <p className="changes-empty">本轮没有可查看的文件变更。</p>
          )}
          <div className="changes-actions">
            <span>
              {locked ? "当前仅可查看" : "已选 " + selected.length + " 项"}
            </span>
            <button
              type="button"
              className="button secondary"
              disabled={writing}
              onClick={() => (confirming ? setConfirming(false) : close())}
            >
              {confirming ? "返回核对" : "关闭"}
            </button>
            <button
              type="button"
              className="button primary"
              disabled={writing || locked || !selected.length || competing}
              onClick={() => (confirming ? void commit() : setConfirming(true))}
            >
              {writing
                ? "处理中…"
                : confirming
                  ? "确认" + verb[tab]
                  : verb[tab] + "所选"}
            </button>
          </div>
        </>
      )}
    </Modal>
  );
}
