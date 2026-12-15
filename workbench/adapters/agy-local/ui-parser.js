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

  if (obj.event === "result" && obj.result && typeof obj.result === "object") {
    const r = obj.result;
    const u = r.usage || {};
    const isError = r.status === "ERROR" || Boolean(r.error);
    return [
      {
        kind: "result",
        ts,
        text: typeof r.response === "string" ? r.response : "",
        inputTokens: Number(u.input_tokens || 0),
        outputTokens: Number(u.output_tokens || 0) + Number(u.thinking_tokens || 0),
        cachedTokens: Number(u.cache_read_tokens || 0),
        costUsd: 0,
        subtype: String(r.finished_reason || r.status || "result"),
        isError,
        errors: isError && r.error ? [String(r.error)] : [],
      },
    ];
  }

  if (obj.event === "thinking" || obj.type === "thinking") {
    const text = String(obj.text || obj.thinking || "").trim();
    return text ? [{ kind: "thinking", ts, text }] : [];
  }

  if (obj.event === "tool_call" || obj.type === "tool_call") {
    return [
      {
        kind: "tool_call",
        ts,
        name: String(obj.name || obj.tool || "tool"),
        input: obj.input ?? obj.args ?? obj.arguments ?? {},
      },
    ];
  }

  if (obj.event === "text" || obj.type === "text" || obj.event === "message") {
    const text = String(obj.text || obj.content || obj.response || "").trim();
    return text ? [{ kind: "assistant", ts, text }] : [];
  }

  return [{ kind: "stdout", ts, text: trimmed }];
}
