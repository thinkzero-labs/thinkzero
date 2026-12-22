export interface TzCommandSpec {
  command: string;
  baseArgs: string[];
  /** Set when no `tz` and no Python 3.12+ was found. One line with the fix. */
  problem?: string;
}

export interface McpServerSpec {
  command: string;
  args: string[];
  exposure: "direct" | string;
  timeout: number;
  env?: Record<string, string>;
}

export interface BeforeAgentStartResult {
  message: {
    customType: "tz-alert";
    content: string;
    display: boolean;
  };
}

/** What one `tz` call gave back. `code` is -1 when `tz` was slow, missing or killed. */
export interface TzResult {
  code: number;
  stdout: string;
  stderr: string;
}

/**
 * `held`: the file is yours. `shared`: someone else holds it too, the edit still runs.
 * `refused`: an exclusive holder or a full quota, the edit is blocked. `unknown`: tz gave no answer, the edit runs.
 */
export interface ClaimReading {
  state: "held" | "shared" | "refused" | "unknown";
  /** Who holds the file, their intent and the next command. Empty when there is nothing to tell the agent. */
  text: string;
  /** Seconds the lease lives with no `tz` call from this seat. 0 when not granted. */
  ttl: number;
}

export interface ToolCallBlock {
  block: true;
  reason: string;
}

export interface ToolResultPatch {
  content: unknown[];
  structuredContent?: unknown;
}

export interface ToolCallEvent {
  toolCallId?: string;
  toolName?: string;
  name?: string;
  tool?: string;
  input?: Record<string, unknown>;
  args?: Record<string, unknown>;
  params?: Record<string, unknown>;
  arguments?: Record<string, unknown>;
}

export interface PiHookContext {
  cwd?: string;
  mode?: "tui" | "rpc" | "json" | "print";
}

export interface PiExtensionApi {
  registerCommand?(name: string, command: {
    description: string;
    handler(args: string, ctx: PiHookContext & { ui: { notify(text: string, level: "info" | "warning"): void } }): Promise<void>;
  }): void;
  registerMcpServer(name: string, spec: McpServerSpec): void;
  on?(event: "before_agent_start", handler: (event?: { prompt?: string }, ctx?: PiHookContext) => Promise<BeforeAgentStartResult | undefined>): void;
  on?(event: "tool_call", handler: (event: ToolCallEvent, ctx?: PiHookContext) => Promise<ToolCallBlock | undefined>): void;
  on?(event: "tool_result", handler: (event: { toolCallId?: string; content?: unknown[]; structuredContent?: unknown }) => ToolResultPatch | undefined | Promise<ToolResultPatch | undefined>): void;
  sendMessage?(message: { customType: string; content: string; display: boolean }, options?: { triggerTurn?: boolean; deliverAs?: "steer" | "followUp" | "nextTurn" }): void;
  on?(event: "agent_settled", handler: (event?: { aborted?: boolean }, ctx?: PiHookContext) => void): void;
  on?(event: "session_shutdown", handler: (event?: unknown, ctx?: PiHookContext) => Promise<void>): void;
  on?(event: string, handler: (...args: unknown[]) => unknown): void;
  addHook?(event: string, handler: (...args: unknown[]) => unknown): void;
}

export interface ThinkzeroOptions {
  fleet?: string;
  home?: string;
  socket?: string;
  agent?: string;
  seat?: string;
  session?: string;
  serverName?: string;
  bin?: string;
  command?: string;
  args?: string[];
  exposure?: "direct" | string;
  timeout?: number;
  /** Deadline for each `tz` call before an edit or a run, in ms (default 300). Past it, the edit goes on. */
  timeoutMs?: number;
  /** Old name for `timeoutMs`. */
  peekTimeoutMs?: number;
  /** `false` turns off claims on `edit` and `write` (default `true`, or `TZ_TRACK_WRITES=0`). */
  trackWrites?: boolean;
  /** `false` turns off read interest on `read` (default `true`, or `TZ_TRACK_READS=0`). */
  trackReads?: boolean;
  /** `false` stops mail from starting a turn while the session is idle (default `true`, or `TZ_WAKE=0`). */
  wake?: boolean;
  /** Output path -> complete text inputs required before an edit. Local to the current directory. */
  reviewInputs?: Record<string, string[]>;
  /** Seconds a read interest lives when the file is not edited (default 60, or `TZ_READ_TTL`). */
  readTtl?: number;
  /** `exclusive` makes this session's claims block other agents. Default: the fleet's policy, else advisory. Or `TZ_CLAIM_MODE`. */
  claimMode?: "advisory" | "exclusive";
  /** Seconds a claim lives with no `tz` call from this seat. Default: the fleet's policy, else 120. */
  claimTtl?: number;
  /** The intent other agents see on a conflict. Default: the first line of the user's prompt, cut to 80 characters. Or `TZ_CLAIM_INTENT`. */
  intent?: string | ((event: ToolCallEvent, ctx?: PiHookContext) => string);
  /** Longest `tz brief` text injected at the start of a run (default 2000 characters). */
  briefMaxChars?: number;
  cwd?: string;
  env?: Record<string, string>;
}

export function resolveTzCommand(opts?: ThinkzeroOptions, env?: NodeJS.ProcessEnv): TzCommandSpec;
export function pythonVersion(bin: string): string;
export function pythonRunsTz(bin: string, env?: NodeJS.ProcessEnv): boolean;
export function runTz(cmdSpec: TzCommandSpec, args: string[], opts?: { timeoutMs?: number; cwd?: string; env?: NodeJS.ProcessEnv }): Promise<TzResult>;
export function readClaim(result: TzResult): ClaimReading;
export function extractWritePath(event: ToolCallEvent, cwd?: string): string | null;
/** The file a `read` call opens, relative to `cwd`. Null for a file outside `cwd`. */
export function extractReadPath(event: ToolCallEvent, cwd?: string): string | null;
/** What a reader is told, from what `tz claim read:<path>` printed. Empty when nobody else is on the file. */
export function readInterestText(stdout: string, target: string, notes?: boolean): string;
export default function thinkzeroExtension(pi: PiExtensionApi, opts?: ThinkzeroOptions): void;
