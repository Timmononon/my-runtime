import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import Conversation from "./Conversation";
import { submissionOptions } from "./SubagentOptions";
import { SubmissionLedger } from "./state";
import type { MessageRecord } from "./types";
import {
  DiffText,
  hasCompetingChanges,
  selectedChanges,
  type FileChange,
} from "./WorkspaceChanges";

describe("file change review", () => {
  it("never submits conflicts, unrelated workers or restore IDs with an apply", () => {
    const change: FileChange = {
      id: "proposal",
      path: "summary.md",
      kind: "added",
      action: "apply",
      state: "ready",
      before_size: null,
      after_size: 120,
    };
    const rows: FileChange[] = [
      change,
      { ...change, id: "other", worker_id: "other" },
      { ...change, id: "conflict", state: "conflict" },
      { ...change, id: "done", state: "applied" },
      { ...change, id: "restore", action: "restore" },
    ];
    expect(
      hasCompetingChanges([change, { ...change, path: "SUMMARY.MD" }]),
    ).toBe(true);
    expect(
      hasCompetingChanges([change, { ...change, path: "report.csv" }]),
    ).toBe(false);
    const checked = [
      "proposal",
      "conflict",
      "done",
      "restore",
      "proposal",
      "invalid",
    ];
    expect(selectedChanges(rows, "apply", checked)).toEqual([change]);
    expect(selectedChanges(rows, "restore", checked)).toEqual([rows[4]]);
  });

  it("shows diff text without interpreting project HTML or Markdown", () => {
    const out = renderToStaticMarkup(
      <DiffText
        text={
          "--- old\n+++ new\n@@ -3 +3 @@\n-before\n+<img src='https://example.test/x'>"
        }
      />,
    );
    expect(out).toContain("&lt;img");
    expect(out).not.toContain("<img");
    expect(out).toContain('data-line="add"');
    expect(out).toContain('data-line="remove"');
  });

  it("only offers a review once per recorded run, never on inherited history", () => {
    const records: MessageRecord[] = [
      "assistant",
      "user",
      "assistant",
      "assistant",
    ].map((role, i) => ({
      seq: i,
      id: String(i),
      created_at: 0,
      run_id: i === 3 ? "parent" : "this",
      message: {
        role,
        content: "note",
        tool_calls: [],
        metadata: i === 3 ? { inherited_from_session: "source" } : {},
      },
    }));
    const show = (busy: boolean) =>
      renderToStaticMarkup(
        <Conversation
          records={records}
          stream=""
          runId="this"
          busy={busy}
          report={() => {}}
          changeRuns={["parent", "this"]}
          onChanges={() => {}}
        />,
      );
    expect(show(false).match(/本轮文件变更/g)).toHaveLength(1);
    expect(show(true)).not.toContain("本轮文件变更");
  });

  it("binds the workspace strategy to a turn without changing old submissions", () => {
    expect(submissionOptions({})).toBeUndefined();
    const ledger = new SubmissionLedger();
    const prepare = (isolated = true) =>
      ledger.prepare(
        "s",
        "go",
        [],
        false,
        false,
        undefined,
        "work",
        submissionOptions(
          isolated
            ? { workspace_strategy: "isolated", targetTitle: "local" }
            : {},
        ),
      );
    const first = prepare();
    expect(first.body.subagent_options).toEqual({
      workspace_strategy: "isolated",
    });
    expect(prepare()).toEqual(first);
    expect(prepare(false).request_id).not.toEqual(first.request_id);
  });
});
