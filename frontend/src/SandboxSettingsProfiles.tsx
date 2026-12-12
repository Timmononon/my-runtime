import { useState } from "react";
import type { CommandSandbox, SandboxFilesystem } from "./types";

const fields = [
  ["read_only", "只读目录", "raw_data"],
  ["read_write", "读写目录", "results"],
  ["deny", "禁止访问", "private"],
] as const;

const templates: Record<string, SandboxFilesystem> = {
  科研分析: {
    read_only: ["raw_data"],
    read_write: ["code", "results"],
    deny: ["private"],
  },
  文档处理: { read_only: ["input"], read_write: ["output"], deny: ["private"] },
  代码开发: { read_only: [], read_write: ["."], deny: ["private"] },
  自定义: { read_only: ["."], read_write: [], deny: [] },
};

export function withTemplate(
  draft: CommandSandbox,
  template: string,
): CommandSandbox {
  const profiles = draft.profiles ?? {};
  if (
    draft.mode === "danger-full-access" ||
    !Object.hasOwn(templates, template) ||
    Object.keys(profiles).length >= 16
  )
    return draft;
  let profile = template;
  for (let n = 2; Object.hasOwn(profiles, profile); n++)
    profile = template + " " + n;
  return {
    ...draft,
    profile,
    profiles: { ...profiles, [profile]: templates[template] },
  };
}

// Preserve blank lines while typing, and remove them only from the save body.
export function sandboxPayload(draft: CommandSandbox): CommandSandbox {
  if (!draft.profiles) return draft;
  const profiles = Object.fromEntries(
    Object.entries(draft.profiles).map(([name, entry]) => [
      name,
      {
        read_only: entry.read_only.filter(Boolean),
        read_write: entry.read_write.filter(Boolean),
        deny: entry.deny.filter(Boolean),
      },
    ]),
  );
  return { ...draft, profiles };
}

export function profilesChanged(saved: CommandSandbox, draft: CommandSandbox) {
  return (
    saved.profile !== draft.profile ||
    JSON.stringify(saved.profiles ?? {}) !==
      JSON.stringify(sandboxPayload(draft).profiles ?? {})
  );
}

export function profileIssue(draft: CommandSandbox) {
  const names = new Set<string>();
  for (const [name, entry] of Object.entries(
    sandboxPayload(draft).profiles ?? {},
  )) {
    if (
      !/^[a-zA-Z0-9\u3400-\u9fff][a-zA-Z0-9\u3400-\u9fff _.-]{0,47}$/.test(
        name,
      ) ||
      /[. ]$/.test(name) ||
      /^(prototype|constructor)$/i.test(name)
    )
      return "方案名须以中文、字母或数字开头，最多 48 个字符。";
    if (names.has(name.toLowerCase()))
      return "方案名称重复，请选择另一个名字。";
    names.add(name.toLowerCase());
    const seen = new Set<string>();
    const blocked: string[] = [];
    const granted: string[] = [];
    for (const [field] of fields) {
      for (const raw of entry[field]) {
        const path = raw
          .toLowerCase()
          .replaceAll("\\", "/")
          .replace(/\/+$/, "")
          .replace(/^\.\//, "");
        if (
          !path ||
          raw.length > 1024 ||
          raw.trim() !== raw ||
          /^(~|\/|[a-z]:(?!\/))/.test(path) ||
          /[<>:"|?*]/.test(path.replace(/^[a-z]:\//, "")) ||
          path.split("/").some((part) => part !== "." && /[. ]$/.test(part))
        )
          return "请填写相对目录或本地绝对目录。不能使用上级路径、设备名或通配符。";
        if (seen.has(path)) return "同一目录只能出现一次。";
        seen.add(path);
        if (field === "deny") blocked.push(path);
        else granted.push(path);
      }
    }
    if (!seen.size || seen.size > 32)
      return "每个方案需要 1 至 32 条目录规则。";
    if (blocked.includes(".")) return "当前项目根目录必须可读。";
    if (
      granted.some((path) =>
        blocked.some((parent) => path.startsWith(parent + "/")),
      )
    )
      return "禁止访问的目录下不能再授权子目录。";
  }
  return "";
}

export default function SandboxSettingsProfiles({
  draft,
  busy,
  onChange,
}: {
  draft: CommandSandbox;
  busy: boolean;
  onChange: (draft: CommandSandbox) => void;
}) {
  const [collision, setCollision] = useState(false);
  const [removing, setRemoving] = useState(false);
  const { profile, profiles = {}, ...base } = draft;
  const current = profile !== undefined ? profiles[profile] : undefined;
  const issue = profileIssue(draft);
  const choose = (value: string) => {
    setRemoving(false);
    setCollision(false);
    if (value.startsWith("template/"))
      onChange(withTemplate(draft, value.slice(9)));
    else if (value.startsWith("named/"))
      onChange({ ...draft, profile: value.slice(6) });
    else onChange({ ...base, profiles });
  };
  const rename = (name: string) => {
    if (name !== profile && Object.hasOwn(profiles, name)) {
      setCollision(true);
      return;
    }
    setRemoving(false);
    setCollision(false);
    onChange({
      ...draft,
      profile: name,
      profiles: Object.fromEntries(
        Object.entries(profiles).map(([key, item]) => [
          key === profile ? name : key,
          item,
        ]),
      ),
    });
  };
  return (
    <div className="sandbox-profiles">
      <label className="field">
        目录权限方案
        <select
          aria-label="目录权限方案"
          disabled={busy || !!issue}
          value={current ? "named/" + profile : ""}
          onChange={(event) => choose(event.target.value)}
        >
          <option value="">沿用沙箱模式</option>
          {Object.keys(profiles).length > 0 && (
            <optgroup label="我的方案">
              {Object.keys(profiles).map((name) => (
                <option value={"named/" + name} key={name}>
                  {name || "未命名"}
                </option>
              ))}
            </optgroup>
          )}
          <optgroup
            label="从模板新建"
            disabled={Object.keys(profiles).length >= 16}
          >
            {Object.keys(templates).map((name) => (
              <option value={"template/" + name} key={name}>
                {name}
              </option>
            ))}
          </optgroup>
        </select>
      </label>
      {current && profile !== undefined && (
        <div className="sandbox-profile-editor">
          <div className="sandbox-profile-heading">
            <label className="field">
              方案名称
              <input
                aria-label="方案名称"
                maxLength={48}
                disabled={busy}
                value={profile}
                onChange={(event) => rename(event.target.value)}
              />
            </label>
            <button
              className="button secondary"
              type="button"
              disabled={busy}
              onClick={() => setRemoving(!removing)}
            >
              {removing ? "取消" : "删除方案"}
            </button>
          </div>
          {collision && (
            <p className="sandbox-warning" role="alert">
              名称已存在，保留了原名。
            </p>
          )}
          {removing && (
            <div className="sandbox-delete">
              <span>保存后将删除当前方案，并恢复所选沙箱模式的默认范围。</span>
              <button
                type="button"
                className="button danger"
                disabled={busy}
                onClick={() => {
                  const remaining = { ...profiles };
                  delete remaining[profile];
                  setRemoving(false);
                  setCollision(false);
                  onChange({ ...base, profiles: remaining });
                }}
              >
                确认删除
              </button>
            </div>
          )}
          <p className="sandbox-caption">
            方案对所有项目生效。工作区默认只读，子目录按更具体的规则执行，禁止访问优先。
          </p>
          <p className="sandbox-caption">
            每行一个目录，运行命令前请先建好读写目录。相对路径从项目根目录（.）开始。绝对路径可额外授权本机目录，仍受全局根目录限制。
          </p>
          <div className="sandbox-directory-grid">
            {fields.map(([key, label, placeholder]) => (
              <label className="field" key={key}>
                {label}
                <textarea
                  aria-label={label}
                  rows={3}
                  spellCheck={false}
                  placeholder={placeholder}
                  disabled={busy}
                  value={current[key].join("\n")}
                  onChange={(event) =>
                    onChange({
                      ...draft,
                      profiles: {
                        ...profiles,
                        [profile]: {
                          ...current,
                          [key]: event.target.value.split("\n"),
                        },
                      },
                    })
                  }
                />
              </label>
            ))}
          </div>
          {draft.mode === "read-only" && (
            <p className="sandbox-caption">
              当前模式为只读，方案中的读写目录也只能读取。
            </p>
          )}
          {issue && (
            <p className="sandbox-warning" role="alert">
              {issue}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
