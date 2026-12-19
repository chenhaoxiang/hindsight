import type { TransportTurn } from "./chat";
import { readJsonl } from "./jsonl";
import { stripInjectedMemory, toolTurn } from "./transcript-util";

/** agy wraps each prompt as `<USER_REQUEST>…</USER_REQUEST>` plus an `<ADDITIONAL_METADATA>` block
 * (local time and the like); keep only the request so recall and retain see what the user typed (#5791). */
function unwrapUserRequest(text: string): string {
  const request = /<USER_REQUEST>([\s\S]*?)<\/USER_REQUEST>/.exec(text);
  return request
    ? request[1]
    : text.replace(/<ADDITIONAL_METADATA>[\s\S]*?<\/ADDITIONAL_METADATA>/g, "");
}

/** Antigravity transcripts serialize tool argument values as JSON-encoded strings (for example
 * `ToolName: "\"hindsight_recall\""` or `Arguments: "{\"query\":\"...\"}"`). Decode structured
 * values defensively and fall back to the original string on malformed input. */
function parseAntigravityArgValue(raw: unknown): unknown {
  if (typeof raw !== "string") return raw;
  const trimmed = raw.trim();
  if (!trimmed) return "";
  if (
    (trimmed.startsWith('"') && trimmed.endsWith('"')) ||
    (trimmed.startsWith("{") && trimmed.endsWith("}")) ||
    (trimmed.startsWith("[") && trimmed.endsWith("]"))
  ) {
    try {
      return JSON.parse(trimmed);
    } catch {
      return raw;
    }
  }
  return raw;
}

/** Normalize an Antigravity `PLANNER_RESPONSE.tool_calls[]` entry into a tool name + decoded input
 * object, unwrapping lazy MCP invocations (`call_mcp_tool`) to the inner MCP tool name/arguments so
 * retain and `usage.jsonl` observe actual `hindsight_*` calls. */
function unwrapAntigravityToolCall(
  tc: unknown
): { name: string; input: Record<string, unknown> } | null {
  if (!tc || typeof tc !== "object") return null;
  const rec = tc as { name?: unknown; args?: unknown };
  if (typeof rec.name !== "string" || !rec.name.trim()) return null;
  const name = rec.name.trim();
  const rawArgs =
    rec.args && typeof rec.args === "object" && !Array.isArray(rec.args)
      ? (rec.args as Record<string, unknown>)
      : {};
  if (name === "call_mcp_tool") {
    const innerName = parseAntigravityArgValue(
      rawArgs.ToolName ?? rawArgs.toolName ?? rawArgs.tool_name
    );
    const innerArgs = parseAntigravityArgValue(rawArgs.Arguments ?? rawArgs.arguments);
    if (typeof innerName === "string" && innerName.trim()) {
      return {
        name: innerName.trim(),
        input:
          innerArgs && typeof innerArgs === "object" && !Array.isArray(innerArgs)
            ? (innerArgs as Record<string, unknown>)
            : {},
      };
    }
  }
  const decoded: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(rawArgs)) {
    const val = parseAntigravityArgValue(v);
    decoded[k] = val;
    const low = k.toLowerCase();
    if (low !== k && !Object.hasOwn(decoded, low)) decoded[low] = val;
  }
  return { name, input: decoded };
}

function readTimestamp(event: { timestamp?: unknown; created_at?: unknown }): string | undefined {
  for (const candidate of [event.timestamp, event.created_at]) {
    if (typeof candidate === "string") {
      const trimmed = candidate.trim();
      if (trimmed) return trimmed;
    }
  }
  return undefined;
}

/** Read Antigravity's transcript JSONL defensively. The documented hook contract guarantees only
 * the path, not the internal event schema, so support its user/assistant role and message variants. */
export function readAntigravityTranscript(path: string | undefined): TransportTurn[] {
  if (!path) return [];
  const turns: TransportTurn[] = [];
  for (const line of readJsonl(path)) {
    try {
      const event = JSON.parse(line) as {
        role?: string;
        type?: string;
        content?: string;
        text?: string;
        message?: { role?: string; content?: string; text?: string };
        timestamp?: unknown;
        created_at?: unknown;
        tool_calls?: unknown[];
      };
      const role = event.role ?? event.message?.role ?? event.type;
      const normalizedRole =
        role === "user" || role === "USER_INPUT"
          ? "user"
          : role === "assistant" || role === "model" || role === "PLANNER_RESPONSE"
            ? "assistant"
            : undefined;
      const ts = readTimestamp(event);
      const content = event.content ?? event.text ?? event.message?.content ?? event.message?.text;
      const text = typeof content === "string" ? stripInjectedMemory(content) : "";
      const clean = (normalizedRole === "user" ? unwrapUserRequest(text) : text).trim();
      if (normalizedRole && clean) {
        turns.push({
          role: normalizedRole,
          content: clean,
          ...(ts ? { timestamp: ts } : {}),
        });
      }
      if (normalizedRole === "assistant" && Array.isArray(event.tool_calls)) {
        for (const tc of event.tool_calls) {
          const unwrapped = unwrapAntigravityToolCall(tc);
          if (!unwrapped) continue;
          turns.push({
            ...toolTurn(unwrapped.name, unwrapped.input),
            ...(ts ? { timestamp: ts } : {}),
          });
        }
      }
    } catch {
      // Transcript records may include agent/tool metadata; ignore unknown or malformed lines.
    }
  }
  return turns;
}

/** The newest user record in an Antigravity transcript. `line` is its position in the JSONL, which
 *  only grows (agy appends), so it tells a newer user message from one already recalled. */
export interface AntigravityPromptTurn {
  prompt: string;
  line: number;
}

/**
 * The transcript's newest user message, for Antigravity's `PreInvocation` hook.
 *
 * Antigravity fires `PreInvocation` before every planner step — after every tool result
 * (`GENERIC`), tool-only planner step and background wakeup (`SYSTEM_MESSAGE`) too — and its
 * payload carries no prompt. Returning the newest user message on each of those would re-recall the
 * opening prompt on every tool step (182 times across a 9-turn session), so the caller recalls a
 * turn only when its `line` is newer than the one it last recalled.
 *
 * It must NOT require the transcript to END on the user record: a message sent while the agent is
 * working is written AFTER the PreInvocation that follows it, and by the next one tool records
 * already sit behind it, so that rule never saw a follow-up (#6944).
 */
export function readAntigravityPromptTurn(
  path: string | undefined
): AntigravityPromptTurn | undefined {
  if (!path) return undefined;
  let latest: AntigravityPromptTurn | undefined;
  let index = -1;
  for (const line of readJsonl(path)) {
    index++;
    try {
      const event = JSON.parse(line) as {
        role?: string;
        type?: string;
        content?: string;
        text?: string;
        message?: { role?: string; content?: string; text?: string };
      };
      const role = event.role ?? event.message?.role ?? event.type;
      if (role !== "user" && role !== "USER_INPUT") continue;
      const content = event.content ?? event.text ?? event.message?.content ?? event.message?.text;
      const text = typeof content === "string" ? stripInjectedMemory(content) : "";
      const clean = unwrapUserRequest(text).trim();
      if (clean) latest = { prompt: clean, line: index };
    } catch {
      // Ignore malformed lines.
    }
  }
  return latest;
}
