import type { CommandSandbox, SandboxStatus } from "./types";
import SandboxSettingsProfiles, {
  profilesChanged,
} from "./SandboxSettingsProfiles";
import "./sandbox.css";

const labels = {
  "workspace-write": "工作区写入",
  "read-only": "只读",
  "danger-full-access": "完全访问",
};

export function sandboxSummary(value?: CommandSandbox) {
  if (
    !value ||
    !Object.hasOwn(labels, value.mode) ||
    typeof value.network_access !== "boolean"
  )
    return null;
  return value.mode === "danger-full-access"
    ? "完全访问 · 命令使用当前 Windows 用户权限，可联网"
    : labels[value.mode] +
        (value.network_access ? " · 允许命令出站联网" : " · 禁止命令联网") +
        (value.profile ? " · " + value.profile : "");
}

export function selectSandboxMode(
  current: CommandSandbox,
  mode: CommandSandbox["mode"],
): CommandSandbox {
  const full = mode === "danger-full-access";
  return {
    ...(current.profiles ? { profiles: current.profiles } : {}),
    ...(!full && current.profile !== undefined
      ? { profile: current.profile }
      : {}),
    mode,
    network_access:
      full || (current.mode !== "danger-full-access" && current.network_access),
  };
}

export default function SandboxSettings({
  saved,
  draft,
  status,
  confirmed,
  busy,
  onChange,
  onConfirm,
}: {
  saved: CommandSandbox;
  draft: CommandSandbox;
  status?: SandboxStatus;
  confirmed: boolean;
  busy: boolean;
  onChange: (value: CommandSandbox) => void;
  onConfirm: (value: boolean) => void;
}) {
  const full = draft.mode === "danger-full-access";
  const invalidConfig = status?.reason?.startsWith("Invalid command sandbox");
  const changed =
    saved.mode !== draft.mode ||
    saved.network_access !== draft.network_access ||
    profilesChanged(saved, draft);
  return (
    <section className="settings-card sandbox-settings" aria-label="命令沙箱">
      <div className="sandbox-heading">
        <h4>命令沙箱</h4>
        <span className="sandbox-check" data-available={!!status?.available}>
          MXC {status?.version} ·{" "}
          {status?.available ? "离线检测通过" : "暂不可用"}
        </span>
      </div>
      {!status?.available && (
        <p className="sandbox-warning">
          {invalidConfig
            ? "沙箱配置无效，请重新选择模式并保存。"
            : "无法确认本机支持沙箱。受限命令将停止执行，请检查 Windows 更新和 Aster 安装。"}
        </p>
      )}
      <label className="field">
        沙箱模式
        <select
          aria-label="沙箱模式"
          value={draft.mode}
          disabled={busy}
          onChange={(event) =>
            onChange(
              selectSandboxMode(
                draft,
                event.target.value as CommandSandbox["mode"],
              ),
            )
          }
        >
          <option value="workspace-write">工作区写入（默认）</option>
          <option value="read-only">只读</option>
          <option
            value="danger-full-access"
            disabled={draft.profile !== undefined}
          >
            完全访问（高风险）
          </option>
        </select>
      </label>
      {full ? (
        <div className="sandbox-danger">
          <strong>命令将直接在本机运行</strong>
          <p>
            程序可访问当前 Windows
            用户能读写的文件和网络，包括工作区外的私人数据。
          </p>
          {saved.mode !== "danger-full-access" && (
            <label className="check-field">
              <input
                type="checkbox"
                checked={confirmed}
                disabled={busy}
                onChange={(event) => onConfirm(event.target.checked)}
              />
              我了解风险，确认启用完全访问
            </label>
          )}
        </div>
      ) : (
        <p className="sandbox-caption">
          {draft.mode === "read-only"
            ? "命令与文件工具只可读取授权项目。命令仍可写入专用临时目录。"
            : draft.profile !== undefined
              ? "只允许写入方案中的读写目录。若需完全访问，请先将目录权限方案改为“沿用沙箱模式”。"
              : "命令与文件工具可修改授权工作区内的普通文件。敏感目录仍受保护。"}
        </p>
      )}
      {!full && (
        <SandboxSettingsProfiles
          draft={draft}
          busy={busy}
          onChange={onChange}
        />
      )}
      <label className="check-field">
        <input
          type="checkbox"
          disabled={busy || full}
          checked={draft.network_access}
          onChange={(event) =>
            onChange({ ...draft, network_access: event.target.checked })
          }
        />
        允许命令出站联网
      </label>
      <p className="sandbox-caption">
        {full
          ? "完全访问模式下无法通过沙箱关闭联网。"
          : "受限命令不能接收入站连接、连接本机服务或使用 WSL。"}
        此开关只影响普通命令。模型、浏览器和外部服务沿用各自的权限。
      </p>
      <p className="sandbox-caption">
        仍需按工具权限审批。后台任务和子智能体最多可写入工作区，其命令始终禁网。
      </p>
      <p className="sandbox-caption">
        在部分 Windows 环境中，MXC {status?.version} 可能收集必要的诊断数据。
      </p>
      {!invalidConfig && (
        <p className="sandbox-saved" aria-live="polite">
          {changed ? "修改未保存。当前配置为" : "当前配置为"}
          {sandboxSummary(saved)}
        </p>
      )}
    </section>
  );
}
