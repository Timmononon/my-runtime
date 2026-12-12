import { useEffect, useState } from "react";
import { request, readableError } from "./api";
import { Modal } from "./ui";
import type {
  Artifact,
  CommandSandbox,
  ModelProvider,
  SubagentMode,
  SubagentOptions,
  SubagentRole,
  TurnSandbox,
} from "./types";

export const SUBAGENT_WORKFLOWS = "subagent_workflows_v2";
export const SUBAGENT_WORKFLOWS_V3 = "subagent_workflows_v3";
export const ISOLATED_WORKSPACES = "isolated_workspaces_v1";

export function canAssignWorker(mode: SubagentMode, workflowsV3 = false) {
  return mode === "work" || (mode === "auto" && workflowsV3);
}
export type DraftOptions = SubagentOptions & {
  targetTitle?: string;
  sandboxMode?: TurnSandbox;
};
type Profiles = { revision: number; profiles: SubagentRole[] };

export function useProfiles() {
  const [data, setData] = useState<Profiles | null>(null);
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  useEffect(() => {
    const ctrl = new AbortController();
    request<Profiles>("/subagents/profiles", { signal: ctrl.signal })
      .then((value) => {
        if (!ctrl.signal.aborted) {
          setData(value);
          setError("");
        }
      })
      .catch((err) => {
        if (!ctrl.signal.aborted) setError(readableError(err));
      });
    return () => ctrl.abort();
  }, [version]);
  return {
    data,
    setData,
    error,
    setError,
    reload: () => setVersion((value) => value + 1),
  };
}

export function submissionOptions(
  draft: DraftOptions | undefined,
): SubagentOptions | undefined {
  if (!draft) return;
  const options: SubagentOptions = {};
  if (draft.workspace_strategy) options.workspace_strategy = draft.workspace_strategy;
  if (draft.edit_plan) options.edit_plan = true;
  if (draft.verify) options.verify = true;
  if (draft.profiles?.length) options.profiles = draft.profiles;
  if (draft.share_attachments?.length)
    options.share_attachments = draft.share_attachments;
  if (draft.followup) options.followup = draft.followup;
  return Object.keys(options).length ? options : undefined;
}

export function toggleItem(list: string[] | undefined, item: string) {
  return list?.includes(item)
    ? list.filter((value) => value !== item)
    : [...(list || []), item];
}

export function TurnSettings({
  mode,
  workflowsV3,
  supportsIsolation,
  value,
  files,
  sandbox,
  onSave,
  onClose,
}: {
  mode: SubagentMode;
  workflowsV3?: boolean;
  supportsIsolation?: boolean;
  value: DraftOptions;
  files: Artifact[];
  sandbox?: CommandSandbox;
  onSave: (value: DraftOptions) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState(value);
  const { data, error, reload } = useProfiles();
  const readOnly = sandbox?.mode === "read-only" || draft.sandboxMode === "read-only";
  const roles =
    data?.profiles.filter(
      (item) => canAssignWorker(mode, workflowsV3) || item.role === "reader",
    ) ?? [];
  const invalid = draft.profiles?.some(
    (id) => !roles.some((role) => role.id === id),
  );
  return (
    <Modal
      title="本轮子智能体"
      onClose={onClose}
      className="supervision-dialog"
    >
      <p className="fine-print">
        仅应用到本次发送。沿用当前对话的提供商、权限和审批要求。
      </p>
      {draft.followup && <p>跟进目标 · {draft.targetTitle}</p>}
      {mode === "auto" && workflowsV3 && (
        <p className="fine-print">
          主智能体可直接完成或提议分工。子任务默认只读，可提议执行，仍受沙箱与审批限制。
        </p>
      )}
      {sandbox && (
        <label className="field">
          本轮沙箱上限
          <select
            aria-label="本轮沙箱上限"
            value={draft.sandboxMode || ""}
            onChange={(e) => setDraft({
              ...draft,
              sandboxMode: e.target.value === "read-only" || e.target.value === "workspace-write"
                ? e.target.value : undefined,
            })}
          >
            <option value="">沿用当前配置</option>
            <option value="read-only">只读 · 命令禁网</option>
            <option value="workspace-write" disabled={sandbox.mode === "read-only"}>
              {sandbox.mode === "read-only" ? "工作区写入不可用（全局只读）" : "最多工作区写入 · 命令禁网"}
            </option>
          </select>
          <small>
            只能收紧本轮主智能体和子任务的文件与命令权限。若原配置更严格，仍按原配置执行。
            子任务命令始终禁网，只读角色不能写入。
          </small>
        </label>
      )}
      {supportsIsolation && canAssignWorker(mode, workflowsV3) && (
        <label className="field">
          执行型子任务的工作区
          <select
            aria-label="执行型子任务的工作区"
            disabled={readOnly}
            value={draft.workspace_strategy || "shared"}
            onChange={(e) => setDraft({
              ...draft, workspace_strategy: e.target.value === "isolated" ? "isolated" : "shared",
            })}
          >
            <option value="shared">共享工作区（默认）</option>
            <option value="isolated">独立副本 · 审查后应用</option>
          </select>
          <small>
            {readOnly
              ? "本轮只读，不创建可写副本。"
              : draft.workspace_strategy === "isolated"
                ? "每个执行者在自己的项目副本中修改文件。任务结束后，在回答下方查看差异并选择应用。主智能体仍使用原工作区。"
                : "执行者可直接修改获准的项目文件。重复声明的交付路径会被拒绝，脚本仍可能改到同一文件。"}
          </small>
        </label>
      )}
      <div className="supervision-settings">
        <label>
          <input
            type="checkbox"
            checked={!!draft.edit_plan}
            onChange={(e) =>
              setDraft({ ...draft, edit_plan: e.target.checked })
            }
          />
          <span>
            先编辑分工<small>{workflowsV3 ? "每批开始前" : "开始前"}核对分工，可以修改目标和预算权重。</small>
          </span>
        </label>
        <label>
          <input
            type="checkbox"
            checked={!!draft.verify}
            onChange={(e) => setDraft({ ...draft, verify: e.target.checked })}
          />
          <span>
            独立复核
            <small>{workflowsV3 ? "每批增加一名只读审核员，占用工单名额和本轮预算。" : "分工完成后再由一名只读审核员核查，额外消耗本轮预算。"}</small>
          </span>
        </label>
        <details>
          <summary>可用角色 · {draft.profiles?.length || "默认"}</summary>
          <p className="fine-print">
            勾选后才可在分工中使用该角色，本轮最多选择 16 个。
          </p>
          {error && (
            <p role="alert">
              {error}{" "}
              <button type="button" onClick={reload}>
                重新读取
              </button>
            </p>
          )}
          {roles.map((role) => (
            <label key={role.id}>
              <input
                type="checkbox"
                checked={!!draft.profiles?.includes(role.id)}
                disabled={
                  (draft.profiles?.length || 0) >= 16 &&
                  !draft.profiles?.includes(role.id)
                }
                onChange={() =>
                  setDraft({
                    ...draft,
                    profiles: toggleItem(draft.profiles, role.id),
                  })
                }
              />
              <span>
                {role.name} · {role.role === "reader" ? "只读" : "执行"}
                <small>
                  {role.description}
                  {role.model && ` · ${role.model}`}
                </small>
              </span>
            </label>
          ))}
        </details>
        <details open={files.length > 0}>
          <summary>
            共享附件 · {draft.share_attachments?.length || 0}/{files.length}
          </summary>
          <p className="fine-print">
            仅允许子智能体读取勾选的本轮附件。未勾选的附件只随消息交给主智能体。
          </p>
          {files.map(
            (file) =>
              file.attachment_id && (
                <label key={file.attachment_id}>
                  <input
                    type="checkbox"
                    checked={
                      !!draft.share_attachments?.includes(file.attachment_id)
                    }
                    onChange={() =>
                      setDraft({
                        ...draft,
                        share_attachments: toggleItem(
                          draft.share_attachments,
                          file.attachment_id!,
                        ),
                      })
                    }
                  />
                  <span>
                    {file.filename || file.attachment_id}
                    {file.filename &&
                      files.filter((entry) => entry.filename === file.filename)
                        .length > 1 && <small>{file.attachment_id}</small>}
                  </span>
                </label>
              ),
          )}
        </details>
      </div>
      {invalid && (
        <p role="alert">
          角色已变更。
          <button
            className="text-button"
            onClick={() => setDraft({ ...draft, profiles: [] })}
          >
            清除已选角色
          </button>
        </p>
      )}
      <div className="modal-actions">
        <button type="button" className="button secondary" onClick={onClose}>
          取消
        </button>
        <button
          type="button"
          className="button primary"
          disabled={!!invalid}
          onClick={() => onSave(draft)}
        >
          应用到本轮
        </button>
      </div>
    </Modal>
  );
}

const emptyProfile: SubagentRole = {
  id: "",
  name: "",
  description: "",
  instructions: "",
  role: "reader",
  model: null,
  reasoning_effort: null,
};
export function SubagentProfiles({ provider }: { provider?: ModelProvider }) {
  const { data, setData, error, setError, reload } = useProfiles();
  const [edit, setEdit] = useState<SubagentRole | null>(null);
  const [original, setOriginal] = useState("");
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [notice, setNotice] = useState("");
  const models = provider?.configured ? provider.models : [];
  const selected = models.find((model) => model.id === edit?.model);
  const start = (profile: SubagentRole) => {
    setEdit(profile);
    setOriginal(profile.id);
    setRemoving(false);
    setNotice("");
  };
  const save = async (remove = false) => {
    if (!data || !edit || busy) return;
    const profiles = data.profiles.filter(
      (p) => !p.builtin && p.id !== original,
    );
    if (!remove) profiles.push(edit);
    setBusy(true);
    setError("");
    try {
      const result = await request<Profiles>("/subagents/profiles", {
        method: "PATCH",
        body: JSON.stringify({
          expected_revision: data.revision,
          profiles: profiles.map(({ builtin: _, ...rest }) => rest),
        }),
      });
      setData(result);
      setEdit(null);
      setNotice(
        remove ? "已删除自定义角色。" : "已保存角色，后续新任务可选择。",
      );
    } catch (err) {
      setError(readableError(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="subagent-profiles">
      <div className="settings-section-heading">
        <h3>子智能体角色</h3>
        {!edit && (
          <button
            className="button secondary"
            type="button"
            disabled={!data}
            onClick={() => start(emptyProfile)}
          >
            新增角色
          </button>
        )}
      </div>
      <p className="fine-print">
        角色可细化指令。模型仅可在主智能体的提供商内选择，不增加工具或文件权限。
      </p>
      {notice && <p role="status">{notice}</p>}
      {error && (
        <p role="alert">
          {error}{" "}
          <button
            className="text-button"
            onClick={() => {
              setEdit(null);
              reload();
            }}
          >
            重新读取
          </button>
        </p>
      )}
      {edit ? (
        <fieldset disabled={busy} className="subagent-profile-form">
          <div className="form-row">
            <label className="field">
              角色标识
              <input
                disabled={!!original}
                placeholder="review_notes"
                value={edit.id}
                onChange={(e) => setEdit({ ...edit, id: e.target.value })}
              />
            </label>
            <label className="field">
              角色名称
              <input
                value={edit.name}
                onChange={(e) => setEdit({ ...edit, name: e.target.value })}
              />
            </label>
          </div>
          <label className="field">
            角色描述
            <input
              value={edit.description}
              onChange={(e) =>
                setEdit({ ...edit, description: e.target.value })
              }
            />
          </label>
          <label className="field">
            工作指令
            <textarea
              rows={4}
              value={edit.instructions}
              onChange={(e) =>
                setEdit({ ...edit, instructions: e.target.value })
              }
            />
          </label>
          <label className="field">
            权限范围
            <select
              value={edit.role}
              onChange={(e) =>
                setEdit({
                  ...edit,
                  role: e.target.value === "worker" ? "worker" : "reader",
                })
              }
            >
              <option value="reader">只读审查</option>
              <option value="worker">分工执行</option>
            </select>
          </label>
          <div className="form-row">
            <label className="field">
              模型 · {provider?.name || "当前提供商"}
              <select
                value={edit.model || ""}
                onChange={(e) =>
                  setEdit({
                    ...edit,
                    model: e.target.value || null,
                    reasoning_effort: null,
                  })
                }
              >
                <option value="">继承主智能体</option>
                {edit.model && !selected && (
                  <option disabled value={edit.model}>
                    {edit.model}（不可用）
                  </option>
                )}
                {models.map((model) => (
                  <option key={model.id} value={model.id}>
                    {model.name || model.id}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              推理强度
              <select
                value={edit.reasoning_effort || ""}
                disabled={!selected}
                onChange={(e) =>
                  setEdit({ ...edit, reasoning_effort: e.target.value || null })
                }
              >
                <option value="">继承主智能体</option>
                {selected?.effort_levels
                  ?.filter((item) =>
                    ["none", "low", "medium", "high", "xhigh", "max"].includes(
                      item,
                    ),
                  )
                  .map((item) => (
                    <option key={item} value={item}>
                      {item}
                    </option>
                  ))}
              </select>
            </label>
          </div>
          <div className="modal-actions">
            {original && (
              <button
                className="text-button danger-text"
                type="button"
                onClick={() => (removing ? void save(true) : setRemoving(true))}
              >
                {removing ? "确认删除角色" : "删除角色"}
              </button>
            )}
            <button
              className="button secondary"
              type="button"
              onClick={() => setEdit(null)}
            >
              取消
            </button>
            <button
              className="button primary"
              type="button"
              disabled={
                !edit.id.trim() ||
                !edit.name.trim() ||
                !edit.description.trim() ||
                !edit.instructions.trim() ||
                (!!edit.model && !selected)
              }
              onClick={() => void save()}
            >
              保存角色
            </button>
          </div>
        </fieldset>
      ) : (
        data?.profiles.map((role) => (
          <div key={role.id} className="subagent-profile-row">
            <div>
              <strong>{role.name}</strong>
              <small>
                {role.role === "reader" ? "只读" : "执行"} ·{" "}
                {role.model || "继承模型"}
              </small>
              <p>{role.description}</p>
            </div>
            {role.builtin ? (
              <small>内置</small>
            ) : (
              <button
                type="button"
                className="text-button"
                aria-label={`编辑角色 ${role.name}`}
                onClick={() => start(role)}
              >
                编辑
              </button>
            )}
          </div>
        ))
      )}
    </section>
  );
}
