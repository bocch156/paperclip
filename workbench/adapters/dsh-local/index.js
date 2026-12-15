import fs from "node:fs/promises";
import { constants as fsConstants } from "node:fs";
import os from "node:os";
import path from "node:path";
import { createProviderStoppedBoundary } from "@paperclipai/adapter-utils/provider-stopped-boundary";
import {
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

const DEFAULT_DSH_COMMAND = "dsh";
const DEFAULT_CREDENTIALS_FILE = path.join(os.homedir(), ".dsh", ".credentials.yaml");

function readNonEmptyString(value) {
  return typeof value === "string" && value.trim().length > 0 ? value.trim() : null;
}

async function resolveDeepseekApiKey(env, credentialsFile) {
  const fromEnv = readNonEmptyString(env.DEEPSEEK_API_KEY);
  if (fromEnv) return fromEnv;
  const target = credentialsFile || DEFAULT_CREDENTIALS_FILE;
  try {
    const raw = await fs.readFile(target, "utf-8");
    for (const line of raw.split(/\r?\n/)) {
      const trimmed = line.trim();
      if (trimmed.startsWith("DEEPSEEK_API_KEY:")) {
        const val = trimmed.slice("DEEPSEEK_API_KEY:".length).trim().replace(/^["']|["']$/g, "");
        if (val) return val;
      }
    }
  } catch {
    // ignore missing credentials file
  }
  return null;
}

async function canonicalPath(target) {
  try {
    return await fs.realpath(target);
  } catch {
    return path.resolve(target);
  }
}

function buildApiAccessNote(env) {
  if (!env.PAPERCLIP_API_URL || (!env.PAPERCLIP_API_KEY && !env.PAPERCLIP_CURL_CONFIG)) return "";
  const authFlag = env.PAPERCLIP_CURL_CONFIG
    ? `-K "$PAPERCLIP_CURL_CONFIG"`
    : `-H "Authorization: Bearer $PAPERCLIP_API_KEY"`;
  return [
    "Paperclip coordination API note:",
    "You are running inside Paperclip as a team engineer. Use curl via your shell tool to interact with Paperclip (do NOT expand $PAPERCLIP_API_KEY directly because dsh scrubs *_KEY env vars; always use -K \"$PAPERCLIP_CURL_CONFIG\"):",
    `- Read current issue: curl -s ${authFlag} "$PAPERCLIP_API_URL/api/issues/$PAPERCLIP_TASK_ID"`,
    `- Comment on issue: curl -s -X POST ${authFlag} -H "Content-Type: application/json" -H "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID" -d '{"body":"..."}' "$PAPERCLIP_API_URL/api/issues/$PAPERCLIP_TASK_ID/comments"`,
    `- Update issue status: curl -s -X PATCH ${authFlag} -H "Content-Type: application/json" -H "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID" -d '{"status":"in_review"}' "$PAPERCLIP_API_URL/api/issues/$PAPERCLIP_TASK_ID"`,
    "For waiting on pjob jobs, NEVER schedule short-interval Paperclip issue monitors; always attach `nohup ~/.local/bin/pjob-paperclip-monitor <job-id> --issue \"$PAPERCLIP_TASK_ID\" >/dev/null 2>&1 &` and end the turn.",
    "",
  ].join("\n");
}

function parseDshJsonl(stdout) {
  let sessionId = null;
  let sessionCwd = null;
  let finalText = "";
  let finalReason = null;
  let finalObj = null;
  const textChunks = [];
  let inputTokens = 0;
  let outputTokens = 0;
  let cachedInputTokens = 0;
  let cacheWriteTokens = 0;
  let sawUsage = false;

  for (const rawLine of stdout.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || !line.startsWith("{")) continue;
    let parsed;
    try {
      parsed = JSON.parse(line);
    } catch {
      continue;
    }
    if (parsed.type === "session") {
      if (typeof parsed.sessionId === "string" && parsed.sessionId.trim()) {
        sessionId = parsed.sessionId.trim();
      }
      if (typeof parsed.cwd === "string" && parsed.cwd.trim()) {
        sessionCwd = parsed.cwd.trim();
      }
    } else if (parsed.type === "status" && parsed.phase === "step_end" && parsed.usage && typeof parsed.usage === "object") {
      sawUsage = true;
      inputTokens += Number(parsed.usage.inputTokens || 0);
      outputTokens += Number(parsed.usage.outputTokens || 0);
      cachedInputTokens += Number(parsed.usage.cacheReadTokens || 0);
      cacheWriteTokens += Number(parsed.usage.cacheWriteTokens || 0);
    } else if (parsed.type === "text" && typeof parsed.text === "string") {
      textChunks.push(parsed.text);
    } else if (parsed.type === "final") {
      finalObj = parsed;
      if (typeof parsed.sessionId === "string" && parsed.sessionId.trim()) {
        sessionId = parsed.sessionId.trim();
      }
      if (typeof parsed.text === "string" && parsed.text.trim()) {
        finalText = parsed.text.trim();
      }
      if (parsed.reason) {
        finalReason = parsed.reason;
      }
    }
  }

  return {
    sessionId,
    sessionCwd,
    summary: finalText || textChunks.join("").trim() || null,
    finalReason,
    resultJson: finalObj,
    usage: sawUsage
      ? {
          inputTokens,
          outputTokens,
          cachedInputTokens,
          cacheWriteTokens,
        }
      : undefined,
  };
}

const sessionCodec = {
  deserialize(raw) {
    if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
    const sessionId = readNonEmptyString(raw.sessionId) ?? readNonEmptyString(raw.session_id);
    if (!sessionId) return null;
    const cwd = readNonEmptyString(raw.cwd);
    return { sessionId, ...(cwd ? { cwd } : {}) };
  },
  serialize(params) {
    if (!params) return null;
    const sessionId = readNonEmptyString(params.sessionId) ?? readNonEmptyString(params.session_id);
    if (!sessionId) return null;
    const cwd = readNonEmptyString(params.cwd);
    return { sessionId, ...(cwd ? { cwd } : {}) };
  },
  getDisplayId(params) {
    if (!params) return null;
    return readNonEmptyString(params.sessionId) ?? readNonEmptyString(params.session_id);
  },
};

function getConfigSchema() {
  return {
    fields: [
      {
        key: "command",
        label: "DSH command",
        type: "text",
        default: DEFAULT_DSH_COMMAND,
        hint: "Path to the local DeepSeek Harness (dsh) executable.",
      },
      {
        key: "profile",
        label: "DSH profile",
        type: "text",
        default: "headless",
        hint: "DSH profile name under ~/.dsh/profiles (default: headless).",
      },
      {
        key: "approvalPolicy",
        label: "Approval policy",
        type: "select",
        default: "never",
        options: [
          { value: "never", label: "Never ask (non-interactive)" },
          { value: "ask", label: "Ask" },
        ],
        hint: "Use 'never' for unattended Paperclip runs.",
      },
      {
        key: "permissionMode",
        label: "Permission preset",
        type: "text",
        default: "",
        hint: "Optional --permission-mode preset (e.g. workspace-write). Leave blank for profile default.",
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
  const command = asString(config.command, DEFAULT_DSH_COMMAND);
  const profile = asString(config.profile, "headless");
  const checks = [];

  try {
    await fs.access(command, fsConstants.X_OK);
    checks.push({
      code: "dsh_binary_ok",
      level: "info",
      message: `DeepSeek Harness executable found at ${command}`,
    });
  } catch (err) {
    checks.push({
      code: "dsh_binary_missing",
      level: "error",
      message: `DSH not executable at ${command}: ${err instanceof Error ? err.message : String(err)}`,
    });
    return {
      adapterType: "dsh_local",
      status: "fail",
      checks,
      testedAt: new Date().toISOString(),
    };
  }

  const profileDir = path.join(os.homedir(), ".dsh", "profiles", profile);
  try {
    await fs.access(profileDir, fsConstants.R_OK);
    checks.push({
      code: "dsh_profile_ok",
      level: "info",
      message: `DSH profile "${profile}" found at ${profileDir}`,
    });
  } catch {
    checks.push({
      code: "dsh_profile_missing",
      level: "error",
      message: `DSH profile "${profile}" not found at ${profileDir}`,
    });
    return {
      adapterType: "dsh_local",
      status: "fail",
      checks,
      testedAt: new Date().toISOString(),
    };
  }

  const key = await resolveDeepseekApiKey(process.env, asString(config.credentialsFile, ""));
  if (key) {
    checks.push({
      code: "dsh_api_key_ok",
      level: "info",
      message: "DEEPSEEK_API_KEY resolved (env or ~/.dsh/.credentials.yaml)",
    });
  } else {
    checks.push({
      code: "dsh_api_key_missing",
      level: "warn",
      message: "DEEPSEEK_API_KEY not found in env or ~/.dsh/.credentials.yaml",
    });
  }

  return {
    adapterType: "dsh_local",
    status: key ? "pass" : "warn",
    checks,
    testedAt: new Date().toISOString(),
  };
}

async function execute(ctx) {
  const { runId, agent, runtime, config, context, onLog, onMeta, onSpawn, authToken } = ctx;
  const cfg = parseObject(config);
  const command = asString(cfg.command, DEFAULT_DSH_COMMAND);
  const profile = asString(cfg.profile, "headless");
  const approvalPolicy = asString(cfg.approvalPolicy, "never");
  const permissionMode = asString(cfg.permissionMode, "").trim();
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
  const apiKey = await resolveDeepseekApiKey(runtimeEnv, asString(cfg.credentialsFile, ""));
  if (apiKey) {
    runtimeEnv.DEEPSEEK_API_KEY = apiKey;
  }

  let curlConfigPath = null;
  if (runtimeEnv.PAPERCLIP_API_KEY) {
    // dsh's bash tool scrubs *_KEY env vars; write an ephemeral 0600 curl config file instead.
    curlConfigPath = path.join(os.tmpdir(), `paperclip-curl-${runId}.cfg`);
    await fs.writeFile(
      curlConfigPath,
      `header = "Authorization: Bearer ${runtimeEnv.PAPERCLIP_API_KEY}"\n`,
      { mode: 0o600 },
    );
    runtimeEnv.PAPERCLIP_CURL_CONFIG = curlConfigPath;
  }

  const prevSession = sessionCodec.deserialize(runtime?.sessionParams);
  const [resolvedPrevCwd, resolvedCwd] = await Promise.all([
    prevSession?.cwd ? canonicalPath(prevSession.cwd) : Promise.resolve(null),
    canonicalPath(cwd),
  ]);
  const canResume = Boolean(prevSession?.sessionId && (!resolvedPrevCwd || resolvedPrevCwd === resolvedCwd));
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
  // Only inject full role instructions & API guide on a fresh session to avoid wasting tokens on resumed sessions.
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
      await onLog("stderr", `[dsh_local] Warning: could not read instructions file ${instructionsFilePath}: ${err instanceof Error ? err.message : String(err)}\n`);
    }
  }

  const apiNote = resumeSessionId
    ? (runtimeEnv.PAPERCLIP_CURL_CONFIG
        ? `Paperclip note: use \`curl -s -K "$PAPERCLIP_CURL_CONFIG"\` with \`$PAPERCLIP_API_URL\` and \`$PAPERCLIP_RUN_ID\` for API calls.\n`
        : "")
    : buildApiAccessNote(runtimeEnv);

  const fullPrompt = [instructionsPrefix, apiNote, renderedPrompt]
    .filter(Boolean)
    .join("\n");

  const args = ["--profile", profile, "--json"];
  if (approvalPolicy) args.push("--approval-policy", approvalPolicy);
  if (permissionMode) args.push("--permission-mode", permissionMode);
  args.push("--add-dir", cwd);
  if (resumeSessionId) args.push("--session-id", resumeSessionId);
  if (extraArgs.length > 0) args.push(...extraArgs);
  args.push("-");

  if (onMeta) {
    const safeRuntimeEnv = { ...runtimeEnv };
    delete safeRuntimeEnv.DEEPSEEK_API_KEY;
    await onMeta({
      adapterType: "dsh_local",
      command,
      cwd,
      commandArgs: args,
      env: buildInvocationEnvForLogs(env, { runtimeEnv: safeRuntimeEnv }),
      prompt: fullPrompt,
      context: context ?? {},
    });
  }

  const providerStop = createProviderStoppedBoundary(ctx.onProviderStopped);
  const markStopped = providerStop.beginInvocation();
  let proc;
  try {
    proc = await runChildProcess(runId, command, args, {
      cwd,
      env: runtimeEnv,
      timeoutSec,
      graceSec,
      stdin: fullPrompt,
      onLog,
      onSpawn,
    });
    markStopped();
  } finally {
    await providerStop.collectBeforeRestore();
    if (curlConfigPath) {
      await fs.unlink(curlConfigPath).catch(() => {});
    }
  }

  const parsed = parseDshJsonl(proc.stdout);
  const nextSessionId = parsed.sessionId || resumeSessionId;
  const nextCwd = parsed.sessionCwd || cwd;
  const sessionParams = nextSessionId ? { sessionId: nextSessionId, cwd: nextCwd } : null;
  const failed = proc.timedOut || (proc.exitCode ?? 0) !== 0;

  return {
    exitCode: proc.exitCode,
    signal: proc.signal,
    timedOut: proc.timedOut,
    errorMessage: failed
      ? (proc.timedOut ? `dsh timed out after ${timeoutSec}s` : `dsh exited with code ${proc.exitCode}`)
      : null,
    usage: parsed.usage,
    sessionId: nextSessionId,
    sessionParams,
    sessionDisplayId: nextSessionId,
    provider: "deepseek",
    model: "deepseek",
    billingType: "api",
    summary: parsed.summary,
    resultJson: parsed.resultJson,
  };
}

export function createServerAdapter() {
  return {
    type: "dsh_local",
    execute,
    testEnvironment,
    sessionCodec,
    getConfigSchema,
    supportsLocalAgentJwt: true,
    supportsInstructionsBundle: true,
    instructionsPathKey: "instructionsFilePath",
    models: [
      { id: "deepseek", label: "DeepSeek (configured in dsh profile)" },
    ],
    agentConfigurationDoc:
      "Runs local DeepSeek Harness (`dsh --profile headless --json`) with session persistence, usage accounting, and automatic credential loading.",
  };
}
