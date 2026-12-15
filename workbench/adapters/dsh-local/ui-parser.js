function safeParse(line) {
  try {
    return JSON.parse(line);
  } catch {
    return null;
  }
}

export function parseStdoutLine(line, ts) {
  const trimmed = typeof line === "string" ? line.trim() : "";
  if (!trimmed) return [];
  const obj = safeParse(trimmed);
  if (!obj || typeof obj !== "object") {
    return [{ kind: "stdout", ts, text: trimmed }];
  }

  if (obj.type === "session") {
    return [{ kind: "system", ts, text: `DSH session ${obj.sessionId || ""} (${obj.cwd || ""})`.trim() }];
  }

  if (obj.type === "thinking") {
    const text = String(obj.text || "").trim();
    return text ? [{ kind: "thinking", ts, text }] : [];
  }

  if (obj.type === "text") {
    const text = String(obj.text || "");
    return text.trim() ? [{ kind: "assistant", ts, text }] : [];
  }

  if (obj.type === "tool_call" || obj.type === "tool_use") {
    return [
      {
        kind: "tool_call",
        ts,
        name: String(obj.name || obj.tool || "tool"),
        input: obj.input ?? obj.arguments ?? obj.args ?? {},
      },
    ];
  }

  if (obj.type === "tool_result") {
    return [
      {
        kind: "tool_result",
        ts,
        toolUseId: String(obj.toolCallId || obj.tool_use_id || obj.id || ""),
        content: typeof obj.output === "string" ? obj.output : JSON.stringify(obj.output ?? obj.result ?? ""),
        isError: Boolean(obj.isError || obj.error),
      },
    ];
  }

  if (obj.type === "status") {
    return [];
  }

  if (obj.type === "final") {
    const reasonKind = obj.reason && typeof obj.reason === "object" ? obj.reason.kind : obj.reason;
    const isError = reasonKind === "error" || reasonKind === "failed";
    return [
      {
        kind: "result",
        ts,
        text: typeof obj.text === "string" ? obj.text : "",
        inputTokens: 0,
        outputTokens: 0,
        cachedTokens: 0,
        costUsd: 0,
        subtype: String(reasonKind || "completed"),
        isError,
        errors: isError ? [String(obj.error || reasonKind)] : [],
      },
    ];
  }

  return [{ kind: "stdout", ts, text: trimmed }];
}
