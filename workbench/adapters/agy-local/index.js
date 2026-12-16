import fs from "node:fs/promises";
import { constants as fsConstants } from "node:fs";
import path from "node:path";
import { createProviderStoppedBoundary } from "@paperclipai/adapter-utils/provider-stopped-boundary";
import {
  asBoolean,
  asNumber,
  asString,
  asStringArray,
  buildInvocationEnvForLogs,
  buildPaperclipEnv,
  buildRuntimeToolsEnv,
  DEFAULT_PAPERCLIP_AGENT_PROMPT_TEMPLATE,
  DEFAULT_PAPERCLIP_CONVERSATION_PROMPT_TEMPLATE,
  ensurePathInEnv,
  parseObject,
  renderTemplate,
  runChildProcess,
} from "@paperclipai/adapter-utils/server-utils";

const DEFAULT_AGY_COMMAND = "$HOME/.local/bin/agy";

async function canonicalPath(target) {
  try {
    return await fs.realpath(target);
  } catch {
    return path.resolve(target);
  }
}

function readNonEmptyString(value) {
  return typeof value === "string" && value.trim().length > 0 ? value.trim() : null;
}

function buildApiAccessNote(env) {
  if (!env.PAPERCLIP_API_URL || !env.PAPERCLIP_API_KEY) return "";
  return [
    "Paperclip coordination API note:",
    "You are running inside Paperclip as a team agent. Use curl via your shell tool to interact with Paperclip:",
    `- Who am I: curl -s -H "Authorization: Bearer $PAPERCLIP_API_KEY" "$PAPERCLIP_API_URL/api/agents/me"`,
    `- List teammates/org: curl -s -H "Authorization: Bearer $PAPERCLIP_API_KEY" "$PAPERCLIP_API_URL/api/companies/$PAPERCLIP_COMPANY_ID/agents"`,
    `- Read current issue: curl -s -H "Authorization: Bearer $PAPERCLIP_API_KEY" "$PAPERCLIP_API_URL/api/issues/$PAPERCLIP_TASK_ID"`,
    `- Comment on issue: curl -s -X POST -H "Authorization: Bearer $PAPERCLIP_API_KEY" -H "Content-Type: application/json" -H "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID" -d '{"body":"..."}' "$PAPERCLIP_API_URL/api/issues/$PAPERCLIP_TASK_ID/comments"`,
    `- Create & assign subtask: curl -s -X POST -H "Authorization: Bearer $PAPERCLIP_API_KEY" -H "Content-Type: application/json" -H "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID" -d '{"title":"...","description":"...","parentId":"'"$PAPERCLIP_TASK_ID"'","assigneeAgentId":"<AGENT_UUID>","status":"todo"}' "$PAPERCLIP_API_URL/api/companies/$PAPERCLIP_COMPANY_ID/issues"`,
    `- Update issue status: curl -s -X PATCH -H "Authorization: Bearer $PAPERCLIP_API_KEY" -H "Content-Type: application/json" -H "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID" -d '{"status":"in_review"}' "$PAPERCLIP_API_URL/api/issues/$PAPERCLIP_TASK_ID"`,
    "Always leave a clear summary comment on the issue when you finish or delegate work.",
    "",
  ].join("\n");
}

function parseAgyStreamJson(stdout) {
  let conversationId = null;
  let finalResponse = "";
  let errorMessage = null;
  let status = null;
  let usage = null;
  let lastResult = null;
  const textChunks = [];

  for (const rawLine of stdout.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || !line.startsWith("{")) continue;
    let parsed;
    try {
      parsed = JSON.parse(line);
    } catch {
      continue;
    }
    if (typeof parsed.conversation_id === "string" && parsed.conversation_id.trim()) {
      conversationId = parsed.conversation_id.trim();
    }
    if (parsed.event === "result" && parsed.result && typeof parsed.result === "object") {
      const r = parsed.result;
      lastResult = r;
      if (typeof r.conversation_id === "string" && r.conversation_id.trim()) {
        conversationId = r.conversation_id.trim();
      }
      if (typeof r.status === "string") status = r.status;
      if (typeof r.response === "string" && r.response.trim()) {
        finalResponse = r.response.trim();
      }
      if (typeof r.error === "string" && r.error.trim()) {
        errorMessage = r.error.trim();
      }
      if (r.usage && typeof r.usage === "object") {
        const u = r.usage;
        usage = {
          inputTokens: Number(u.input_tokens || 0),
          outputTokens: Number(u.output_tokens || 0) + Number(u.thinking_tokens || 0),
          cachedInputTokens: Number(u.cache_read_tokens || 0),
        };
      }
    } else if (typeof parsed.text === "string" && parsed.text.trim()) {
      textChunks.push(parsed.text);
    } else if (typeof parsed.response === "string" && parsed.response.trim()) {
      textChunks.push(parsed.response);
    }
  }

  return {
    conversationId,
    summary: finalResponse || textChunks.join("").trim() || null,
    errorMessage,
    status,
    usage,
    resultJson: lastResult,
  };
}

const sessionCodec = {
  deserialize(raw) {
    if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
    const sessionId = readNonEmptyString(raw.sessionId) ?? readNonEmptyString(raw.conversationId);
    if (!sessionId) return null;
    const cwd = readNonEmptyString(raw.cwd);
    const resumeCount = Number.isFinite(Number(raw.resumeCount)) ? Number(raw.resumeCount) : 0;
    const lastContextTokens = Number.isFinite(Number(raw.lastContextTokens)) ? Number(raw.lastContextTokens) : 0;
    return {
      sessionId,
      ...(cwd ? { cwd } : {}),
      ...(resumeCount > 0 ? { resumeCount } : {}),
      ...(lastContextTokens > 0 ? { lastContextTokens } : {}),
    };
  },
  serialize(params) {
    if (!params) return null;
    const sessionId = readNonEmptyString(params.sessionId) ?? readNonEmptyString(params.conversationId);
    if (!sessionId) return null;
    const cwd = readNonEmptyString(params.cwd);
    const resumeCount = Number.isFinite(Number(params.resumeCount)) ? Number(params.resumeCount) : 0;
    const lastContextTokens = Number.isFinite(Number(params.lastContextTokens)) ? Number(params.lastContextTokens) : 0;
    return {
      sessionId,
      ...(cwd ? { cwd } : {}),
      ...(resumeCount > 0 ? { resumeCount } : {}),
      ...(lastContextTokens > 0 ? { lastContextTokens } : {}),
    };
  },
  getDisplayId(params) {
    if (!params) return null;
    return readNonEmptyString(params.sessionId) ?? readNonEmptyString(params.conversationId);
  },
};

function getConfigSchema() {
  return {
    fields: [
      {
        key: "command",
        label: "Antigravity CLI command",
        type: "text",
        default: DEFAULT_AGY_COMMAND,
        hint: "Path to the local agy binary.",
      },
      {
        key: "model",
        label: "Model override",
        type: "text",
        hint: "Optional --model override for agy.",
      },
      {
        key: "effort",
        label: "Reasoning effort",
        type: "select",
        default: "",
        options: [
          { value: "", label: "Default" },
          { value: "low", label: "Low" },
          { value: "medium", label: "Medium" },
          { value: "high", label: "High" },
          { value: "xhigh", label: "XHigh" },
        ],
        hint: "Optional --effort level passed to agy.",
      },
      {
        key: "maxContextTokens",
        label: "Session rotate context threshold (tokens)",
        type: "number",
        default: 120000,
        hint: "Rotate to a fresh agy session when estimated per-turn context exceeds this threshold (0 disables).",
      },
      {
        key: "maxSessionResumes",
        label: "Max session resumes before rotation",
        type: "number",
        default: 8,
        hint: "Rotate to a fresh agy session after this many resumed heartbeats (0 disables).",
      },
      {
        key: "dangerouslySkipPermissions",
        label: "Auto-approve tools (--dangerously-skip-permissions)",
        type: "checkbox",
        default: true,
        hint: "Required for non-interactive Paperclip heartbeat runs.",
      },
      {
        key: "timeoutSec",
        label: "Timeout (seconds)",
        type: "number",
        default: 900,
        hint: "Maximum duration per heartbeat run (0 = no timeout).",
      },
    ],
  };
}

async function testEnvironment(ctx) {
  const config = parseObject(ctx?.config);
  const command = asString(config.command, DEFAULT_AGY_COMMAND);
  const checks = [];
  try {
    await fs.access(command, fsConstants.X_OK);
    checks.push({
      code: "agy_binary_ok",
      level: "info",
      message: `Antigravity CLI executable found at ${command}`,
    });
  } catch (err) {
    checks.push({
      code: "agy_binary_missing",
      level: "error",
      message: `Antigravity CLI not executable at ${command}: ${err instanceof Error ? err.message : String(err)}`,
      hint: "Verify ~/.local/bin/agy exists and is executable.",
    });
    return {
      adapterType: "agy_local",
      status: "fail",
      checks,
      testedAt: new Date().toISOString(),
    };
  }
  return {
    adapterType: "agy_local",
    status: "pass",
    checks,
    testedAt: new Date().toISOString(),
  };
}

async function execute(ctx) {
  const { runId, agent, runtime, config, context, onLog, onMeta, onSpawn, authToken } = ctx;
  const cfg = parseObject(config);
  const command = asString(cfg.command, DEFAULT_AGY_COMMAND);
  const model = asString(cfg.model, "").trim();
  const effort = asString(cfg.effort, "").trim();
  const skipPermissions = asBoolean(cfg.dangerouslySkipPermissions, true);
  const timeoutSec = asNumber(cfg.timeoutSec, 900);
  const graceSec = asNumber(cfg.graceSec, 20);
  const extraArgs = asStringArray(cfg.extraArgs);

  const workspaceContext = parseObject(context?.paperclipWorkspace);
  const workspaceCwd = asString(workspaceContext.cwd, "");
  const workspaceSource = asString(workspaceContext.source, "");
  const configuredCwd = asString(cfg.cwd, "");
  const effectiveWorkspaceCwd = workspaceSource === "agent_home" && configuredCwd ? "" : workspaceCwd;
  const cwd = effectiveWorkspaceCwd || configuredCwd || process.cwd();
  await fs.mkdir(cwd, { recursive: true });

  const envConfig = parseObject(cfg.env);
  const env = {
    ...buildPaperclipEnv(agent, ctx.agentIdentity),
    ...buildRuntimeToolsEnv(ctx.runtimeTools),
  };
  env.PAPERCLIP_RUN_ID = runId;
  const wakeTaskId = readNonEmptyString(context?.taskId) ?? readNonEmptyString(context?.issueId);
  const wakeReason = readNonEmptyString(context?.wakeReason);
  const wakeCommentId = readNonEmptyString(context?.wakeCommentId) ?? readNonEmptyString(context?.commentId);
  if (wakeTaskId) env.PAPERCLIP_TASK_ID = wakeTaskId;
  if (wakeReason) env.PAPERCLIP_WAKE_REASON = wakeReason;
  if (wakeCommentId) env.PAPERCLIP_WAKE_COMMENT_ID = wakeCommentId;
  if (authToken) env.PAPERCLIP_API_KEY = authToken;
  for (const [k, v] of Object.entries(envConfig)) {
    if (typeof v === "string") env[k] = v;
  }

  const runtimeEnv = Object.fromEntries(
    Object.entries(ensurePathInEnv({ ...process.env, ...env })).filter(([, v]) => typeof v === "string"),
  );
  // On headless Linux (e.g. systemd --user), agy falls back to desktop keyring unless SSH_CONNECTION is present.
  if (!runtimeEnv.SSH_CONNECTION && !runtimeEnv.SSH_CLIENT) {
    runtimeEnv.SSH_CONNECTION = "127.0.0.1 0 127.0.0.1 22";
  }

  const maxContextTokens = asNumber(cfg.maxContextTokens, 120000);
  const maxSessionResumes = asNumber(cfg.maxSessionResumes, 8);
  const prevSession = sessionCodec.deserialize(runtime?.sessionParams);
  const [resolvedPrevCwd, resolvedCwd] = await Promise.all([
    prevSession?.cwd ? canonicalPath(prevSession.cwd) : Promise.resolve(null),
    canonicalPath(cwd),
  ]);
  const cwdMatches = Boolean(prevSession?.sessionId && (!resolvedPrevCwd || resolvedPrevCwd === resolvedCwd));
  const hitContextCap = Boolean(
    cwdMatches && maxContextTokens > 0 && Number(prevSession?.lastContextTokens || 0) >= maxContextTokens,
  );
  const hitResumeCap = Boolean(
    cwdMatches && maxSessionResumes > 0 && Number(prevSession?.resumeCount || 0) >= maxSessionResumes,
  );
  if (hitContextCap || hitResumeCap) {
    await onLog(
      "stderr",
      `[agy_local] Rotating session ${prevSession.sessionId} to bound context growth ` +
        `(lastContextTokens=${prevSession.lastContextTokens || 0}/${maxContextTokens}, ` +
        `resumeCount=${prevSession.resumeCount || 0}/${maxSessionResumes}).\n`,
    );
  }
  const canResume = cwdMatches && !hitContextCap && !hitResumeCap;
  const resumeSessionId = canResume ? prevSession.sessionId : null;

  const promptTemplate = asString(
    cfg.promptTemplate,
    context?.conversationMode === true
      ? DEFAULT_PAPERCLIP_CONVERSATION_PROMPT_TEMPLATE
      : DEFAULT_PAPERCLIP_AGENT_PROMPT_TEMPLATE,
  );
  const renderedPrompt = renderTemplate(promptTemplate, {
    agentId: agent.id,
    companyId: agent.companyId,
    runId,
    company: { id: agent.companyId },
    agent,
    run: { id: runId, source: "on_demand" },
    context: context ?? {},
  });

  let instructionsPrefix = "";
  const instructionsFilePath = asString(cfg.instructionsFilePath, "").trim();
  // Only inject full role instructions & API note on a fresh session to avoid redundant token usage.
  if (!resumeSessionId && instructionsFilePath) {
    try {
      const resolvedInstructions = path.isAbsolute(instructionsFilePath)
        ? instructionsFilePath
        : path.resolve(cwd, instructionsFilePath);
      const text = await fs.readFile(resolvedInstructions, "utf-8");
      if (text.trim()) {
        instructionsPrefix = `${text.trim()}\n\n`;
      }
    } catch (err) {
      await onLog("stderr", `[agy_local] Warning: could not read instructions file ${instructionsFilePath}: ${err instanceof Error ? err.message : String(err)}\n`);
    }
  }

  const fullPrompt = [instructionsPrefix, resumeSessionId ? "" : buildApiAccessNote(runtimeEnv), renderedPrompt]
    .filter(Boolean)
    .join("\n");

  const args = ["--output-format", "stream-json", "--add-dir", cwd];
  if (skipPermissions) args.push("--dangerously-skip-permissions");
  if (model) args.push("--model", model);
  if (effort) args.push("--effort", effort);
  if (resumeSessionId) args.push("--resume", resumeSessionId);
  if (extraArgs.length > 0) args.push(...extraArgs);
  args.push("--print", fullPrompt);

  if (onMeta) {
    await onMeta({
      adapterType: "agy_local",
      command,
      cwd,
      commandArgs: args.map((a, idx) => (idx === args.length - 1 ? "<prompt>" : a)),
      env: buildInvocationEnvForLogs(env, { runtimeEnv }),
      prompt: fullPrompt,
      context: context ?? {},
    });
  }

  const isTransientBootstrapError = (result, procRes) => {
    if (procRes.timedOut || (procRes.exitCode ?? 0) === 0) return false;
    const turns = Number(result.resultJson?.num_turns ?? 0);
    if (turns > 0) return false;
    const msg = `${result.errorMessage || ""}\n${procRes.stderr || ""}`;
    return /Eligibility check failed|EOF|ECONNRESET|TLS|handshake|connection reset/i.test(msg);
  };

  const providerStop = createProviderStoppedBoundary(ctx.onProviderStopped);
  let proc;
  let parsed;
  const maxAttempts = 3;
  try {
    for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
      const markStopped = providerStop.beginInvocation();
      proc = await runChildProcess(runId, command, args, {
        cwd,
        env: runtimeEnv,
        timeoutSec,
        graceSec,
        onLog,
        onSpawn,
      });
      markStopped();
      parsed = parseAgyStreamJson(proc.stdout);
      if (!isTransientBootstrapError(parsed, proc) || attempt === maxAttempts) {
        break;
      }
      await onLog("stderr", `[agy_local] Transient network/proxy bootstrap error (attempt ${attempt}/${maxAttempts}), retrying in 3s...\n`);
      await new Promise((resolve) => setTimeout(resolve, 3000));
    }
  } finally {
    await providerStop.collectBeforeRestore();
  }

  const nextSessionId = parsed.conversationId || resumeSessionId;
  const numTurns = Math.max(1, Number(parsed.resultJson?.num_turns || 1));
  const totalInput = Number(parsed.usage?.inputTokens || 0) + Number(parsed.usage?.cachedInputTokens || 0);
  const estContextTokens = totalInput > 0 ? Math.round(totalInput / numTurns) : Number(prevSession?.lastContextTokens || 0);
  const nextResumeCount = resumeSessionId && nextSessionId === resumeSessionId
    ? Number(prevSession?.resumeCount || 0) + 1
    : 0;
  const sessionParams = nextSessionId
    ? {
        sessionId: nextSessionId,
        cwd,
        ...(nextResumeCount > 0 ? { resumeCount: nextResumeCount } : {}),
        ...(estContextTokens > 0 ? { lastContextTokens: estContextTokens } : {}),
      }
    : null;
  const failed = proc.timedOut || (proc.exitCode ?? 0) !== 0 || parsed.status === "ERROR";
  const bootstrapFailed = failed && Number(parsed.resultJson?.num_turns ?? 0) === 0 && !parsed.conversationId;

  return {
    ...(bootstrapFailed ? { executionRecovery: { kind: "bootstrap", providerWorkStarted: false } } : {}),
    exitCode: proc.exitCode,
    signal: proc.signal,
    timedOut: proc.timedOut,
    errorMessage: failed
      ? parsed.errorMessage || (proc.timedOut ? `agy timed out after ${timeoutSec}s` : `agy exited with code ${proc.exitCode}`)
      : null,
    usage: parsed.usage ?? undefined,
    sessionId: nextSessionId,
    sessionParams,
    sessionDisplayId: nextSessionId,
    provider: "google-antigravity",
    model: model || null,
    billingType: "subscription",
    summary: parsed.summary,
    resultJson: parsed.resultJson,
  };
}

export function createServerAdapter() {
  return {
    type: "agy_local",
    execute,
    testEnvironment,
    sessionCodec,
    getConfigSchema,
    supportsLocalAgentJwt: true,
    supportsInstructionsBundle: true,
    instructionsPathKey: "instructionsFilePath",
    models: [
      { id: "", label: "Default (configured in agy)" },
    ],
    agentConfigurationDoc:
      "Runs local Google Antigravity CLI (`agy`) in headless stream-json print mode with session resume and workspace access.",
  };
}
