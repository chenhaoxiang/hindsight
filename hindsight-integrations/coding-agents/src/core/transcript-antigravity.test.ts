import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { readAntigravityPromptTurn, readAntigravityTranscript } from "./transcript-antigravity";
import { summarizeTurns } from "./usage";

let root: string;
let file: string;

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), "hs-antigravity-transcript-"));
  file = join(root, "transcript.jsonl");
});
afterEach(() => rmSync(root, { recursive: true, force: true }));

describe("readAntigravityTranscript", () => {
  it("reads supported user and assistant message shapes while ignoring metadata", () => {
    writeFileSync(
      file,
      [
        JSON.stringify({ type: "system", content: "metadata" }),
        JSON.stringify({
          role: "user",
          content: "Fix the retry bug",
          timestamp: "2026-01-01T00:00:00Z",
        }),
        JSON.stringify({ message: { role: "assistant", text: "I will inspect it." } }),
      ].join("\n")
    );
    expect(readAntigravityTranscript(file)).toEqual([
      { role: "user", content: "Fix the retry bug", timestamp: "2026-01-01T00:00:00Z" },
      { role: "assistant", content: "I will inspect it." },
    ]);
  });

  it("reads Antigravity CLI's native USER_INPUT records without agy's envelope (#5791)", () => {
    writeFileSync(
      file,
      [
        JSON.stringify({
          type: "USER_INPUT",
          content:
            "<USER_REQUEST>\nCreate a bank for this repo.\n</USER_REQUEST>\n" +
            "<ADDITIONAL_METADATA>\nThe current local time is: 2026-10-23T18:00:00\n</ADDITIONAL_METADATA>",
        }),
        JSON.stringify({
          type: "USER_INPUT",
          content:
            "<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>\nNo request tag here.",
        }),
      ].join("\n")
    );
    expect(readAntigravityTranscript(file)).toEqual([
      { role: "user", content: "Create a bank for this repo." },
      { role: "user", content: "No request tag here." },
    ]);
  });

  it("strips injected memory and fails open for an unavailable transcript", () => {
    writeFileSync(
      file,
      JSON.stringify({
        role: "user",
        text: "<hindsight_memory>old</hindsight_memory>\nWhat changed?",
      })
    );
    expect(readAntigravityTranscript(file)).toEqual([{ role: "user", content: "What changed?" }]);
    expect(readAntigravityTranscript(join(root, "missing.jsonl"))).toEqual([]);
  });

  it("extracts PLANNER_RESPONSE tool_calls, unwraps call_mcp_tool, and preserves created_at", () => {
    writeFileSync(
      file,
      [
        JSON.stringify({
          type: "USER_INPUT",
          content: "<USER_REQUEST>\nCheck retry policy.\n</USER_REQUEST>",
          created_at: "2026-12-16T01:00:00Z",
        }),
        JSON.stringify({
          type: "PLANNER_RESPONSE",
          created_at: "2026-12-16T01:00:01Z",
          tool_calls: [
            {
              name: "call_mcp_tool",
              args: {
                ServerName: '"hindsight"',
                ToolName: '"hindsight_search_knowledge_pages"',
                Arguments: '{"query":"retry policy"}',
              },
            },
            {
              name: "read_file",
              args: {
                Path: '"/repo/src/retry.ts"',
              },
            },
            { name: "" },
            null,
          ],
        }),
        JSON.stringify({
          type: "PLANNER_RESPONSE",
          content: "From Hindsight memory (Conventions): retry only on 5xx.",
          created_at: "2026-12-16T01:00:02Z",
          tool_calls: [
            {
              name: "call_mcp_tool",
              args: {
                toolName: "hindsight_recall",
                arguments: "{not-valid-json}",
              },
            },
            {
              name: "call_mcp_tool",
              args: {
                ToolName: '"hindsight_reflect"',
                Arguments: '["array-not-object"]',
              },
            },
            {
              name: "call_mcp_tool",
              args: {
                ToolName: 123,
              },
            },
            {
              name: "run_command",
              args: ["not-an-object"],
            },
            {
              name: "list_files",
              args: null,
            },
          ],
        }),
        JSON.stringify({
          type: "USER_INPUT",
          content: "<USER_REQUEST>\nVerify timestamp fallback.\n</USER_REQUEST>",
          timestamp: "   ",
          created_at: "2026-12-16T01:00:05Z",
        }),
        JSON.stringify({
          type: "PLANNER_RESPONSE",
          content: "Ignored numeric timestamp.",
          timestamp: 1765846800,
          created_at: { seconds: 1765846800 },
        }),
      ].join("\n")
    );

    const turns = readAntigravityTranscript(file);
    expect(turns).toEqual([
      { role: "user", content: "Check retry policy.", timestamp: "2026-12-16T01:00:00Z" },
      {
        role: "action",
        content: "hindsight_search_knowledge_pages retry policy",
        timestamp: "2026-12-16T01:00:01Z",
      },
      {
        role: "action",
        content: "read_file /repo/src/retry.ts",
        timestamp: "2026-12-16T01:00:01Z",
      },
      {
        role: "assistant",
        content: "From Hindsight memory (Conventions): retry only on 5xx.",
        timestamp: "2026-12-16T01:00:02Z",
      },
      {
        role: "action",
        content: "hindsight_recall",
        timestamp: "2026-12-16T01:00:02Z",
      },
      {
        role: "action",
        content: "hindsight_reflect",
        timestamp: "2026-12-16T01:00:02Z",
      },
      {
        role: "action",
        content: "call_mcp_tool",
        timestamp: "2026-12-16T01:00:02Z",
      },
      {
        role: "action",
        content: "run_command",
        timestamp: "2026-12-16T01:00:02Z",
      },
      {
        role: "action",
        content: "list_files",
        timestamp: "2026-12-16T01:00:02Z",
      },
      {
        role: "user",
        content: "Verify timestamp fallback.",
        timestamp: "2026-12-16T01:00:05Z",
      },
      {
        role: "assistant",
        content: "Ignored numeric timestamp.",
      },
    ]);
    expect(summarizeTurns(turns)).toEqual([
      {
        turn: 1,
        calls: ["hindsight_search_knowledge_pages", "hindsight_recall", "hindsight_reflect"],
        credited: true,
      },
      {
        turn: 2,
        calls: [],
        credited: false,
      },
    ]);
  });
});

const rec = (type: string, content = "") => JSON.stringify({ type, content });
const ask = (text: string) => rec("USER_INPUT", `<USER_REQUEST>\n${text}\n</USER_REQUEST>`);

describe("readAntigravityPromptTurn", () => {
  it("returns the newest unwrapped user message and its line, even with tool records after it", () => {
    writeFileSync(
      file,
      [
        ask("Audit the retry logic."),
        rec("CHECKPOINT"),
        rec("PLANNER_RESPONSE"),
        rec("GENERIC", "x"),
      ].join("\n")
    );
    expect(readAntigravityPromptTurn(file)).toEqual({ prompt: "Audit the retry logic.", line: 0 });

    writeFileSync(
      file,
      [ask("first"), rec("GENERIC", "x"), ask("second"), rec("GENERIC", "y")].join("\n")
    );
    expect(readAntigravityPromptTurn(file)).toEqual({ prompt: "second", line: 2 });
  });

  it("returns undefined without a user message", () => {
    writeFileSync(file, rec("SYSTEM_MESSAGE", "Task finished"));
    expect(readAntigravityPromptTurn(file)).toBeUndefined();
    expect(readAntigravityPromptTurn(undefined)).toBeUndefined();
  });
});
