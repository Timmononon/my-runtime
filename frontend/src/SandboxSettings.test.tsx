import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import PendingCard from "./PendingCard";
import SandboxSettings, {
  sandboxSummary,
  selectSandboxMode,
} from "./SandboxSettings";
import type { CommandSandbox } from "./types";
import {
  profileIssue,
  profilesChanged,
  sandboxPayload,
  withTemplate,
} from "./SandboxSettingsProfiles";

const offline: CommandSandbox = {
  mode: "workspace-write",
  network_access: false,
};
const full: CommandSandbox = {
  mode: "danger-full-access",
  network_access: true,
};

describe("command sandbox", () => {
  it("keeps registry drafts separate from the selected scope", () => {
    const research = withTemplate(offline, "科研分析");
    const next = withTemplate(research, "科研分析");
    expect(research.profile).toBe("科研分析");
    expect(next.profile).toBe("科研分析 2");
    expect(Object.keys(research.profiles!)).toEqual(["科研分析"]);
    expect(sandboxSummary(research)).toContain("科研分析");
    expect(withTemplate(full, "科研分析")).toBe(full);
    expect(selectSandboxMode(next, "read-only").profile).toBe(next.profile);
    const unrestricted = selectSandboxMode(next, "danger-full-access");
    expect(unrestricted.profiles).toEqual(next.profiles);
    expect(unrestricted.profile).toBeUndefined();
    expect(profilesChanged(next, unrestricted)).toBe(true);
    expect(profilesChanged(research, sandboxPayload(research))).toBe(false);
  });

  it("requires valid and unambiguous local directory rules before saving", () => {
    const sample = withTemplate(offline, "自定义");
    const edited = (read_write: string[], deny: string[]) => ({
      ...sample,
      profiles: { 自定义: { read_only: ["."], read_write, deny } },
    });
    expect(profileIssue(edited(["code"], ["CODE"]))).toContain("一次");
    expect(profileIssue(edited(["private/data"], ["private"]))).toContain(
      "子目录",
    );
    for (const raw of [
      "../input",
      "C:output",
      "\\\\server\\share",
      "D:\\",
      "code*",
    ])
      expect(profileIssue(edited([raw], []))).toBeTruthy();
    const valid = edited(
      ["data/结果", "D:\\Research\\Data", ""],
      ["private", ""],
    );
    expect(profileIssue(valid)).toBe("");
    expect(sandboxPayload(valid).profiles?.自定义.read_write).toEqual([
      "data/结果",
      "D:\\Research\\Data",
    ]);
    expect(profilesChanged(sample, valid)).toBe(true);
  });

  it("shows that a directory profile is global and a read-only ceiling wins", () => {
    const readOnly = selectSandboxMode(
      withTemplate(offline, "文档处理"),
      "read-only",
    );
    const html = renderToStaticMarkup(
      <SandboxSettings
        saved={offline}
        draft={readOnly}
        confirmed={false}
        busy={false}
        onChange={() => {}}
        onConfirm={() => {}}
      />,
    );
    expect(html).toContain("工作区默认只读");
    expect(html).toContain("禁止访问优先");
    expect(html).toContain("方案中的读写目录也只能读取");
    expect(html).toContain("方案对所有项目生效");
    expect(html).toContain("修改未保存");
  });

  it("resets implicit network access on leaving full access", () => {
    expect(selectSandboxMode(offline, "danger-full-access")).toEqual(full);
    expect(selectSandboxMode(full, "workspace-write")).toEqual(offline);
    expect(selectSandboxMode(full, "read-only").network_access).toBe(false);
    expect(
      selectSandboxMode({ ...offline, network_access: true }, "read-only")
        .network_access,
    ).toBe(true);
  });

  it("keeps unsaved full access distinct from the saved configuration", () => {
    const html = renderToStaticMarkup(
      <SandboxSettings
        saved={offline}
        draft={full}
        status={{
          available: false,
          backend: "mxc",
          version: "1.2.0",
          reason: "private-probe-diagnostic",
        }}
        confirmed={false}
        busy={false}
        onChange={() => {}}
        onConfirm={() => {}}
      />,
    );
    expect(html).toContain("确认启用完全访问");
    expect(html).toContain("当前配置为工作区写入");
    expect(html).toContain("暂不可用");
    expect(html).not.toContain("private-probe-diagnostic");
  });

  it("shows only the Runtime-provided approval scope or no scope for old payloads", () => {
    function card(sandbox?: CommandSandbox) {
      return renderToStaticMarkup(
        <PendingCard
          pending={{
            id: "fixture",
            state: "pending",
            kind: "approval",
            payload: {
              tool_name: "process_exec",
              arguments: { sandbox: { mode: "danger-full-access" } },
              sandbox,
            },
          }}
          busy={false}
          submit={async () => {}}
        />,
      );
    }
    expect(card()).not.toContain("本次沙箱范围");
    expect(card(offline)).toContain("工作区写入 · 禁止命令联网");
    expect(card(offline)).not.toContain("当前 Windows 用户权限");
    expect(card(full)).toContain("当前 Windows 用户权限");
    expect(
      sandboxSummary(JSON.parse('{"mode":"bad","network_access":true}')),
    ).toBeNull();
  });
});
