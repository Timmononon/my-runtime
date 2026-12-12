import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import PendingCard from "./PendingCard";
import SandboxSettings, {
  sandboxSummary,
  selectSandboxMode,
} from "./SandboxSettings";
import type { CommandSandbox } from "./types";

const offline: CommandSandbox = {
  mode: "workspace-write",
  network_access: false,
};
const full: CommandSandbox = {
  mode: "danger-full-access",
  network_access: true,
};

describe("command sandbox", () => {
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
