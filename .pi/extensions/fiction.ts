import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { Agent, type AgentEvent } from "@earendil-works/pi-agent-core";
import { contentText } from "@earendil-works/pi-ai";
import type { ContextEvent, ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const skill = fileURLToPath(new URL("../../.agents/skills/write-fiction/", import.meta.url));
const roles = ["planner", "writer", "reviewer"] as const;
type Role = (typeof roles)[number];
function parsePositiveMs(value: string | undefined): number | undefined {
    const parsed = Number(value);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : undefined;
}
const subagentIdleTimeoutMs =
    parsePositiveMs(process.env.FICTION_SUBAGENT_IDLE_TIMEOUT_MS) ??
    parsePositiveMs(process.env.FICTION_SUBAGENT_TIMEOUT_MS) ??
    180_000;
const readOnlyBins = new Set(["ls", "grep", "rg", "wc", "head", "tail", "cat", "find", "cd", "echo", "pwd"]);
const maxRevisionRounds = 5;

interface SubagentMeta {
    role: Role;
    provider: string;
    model: string;
    thinkingLevel: string;
    latencyMs: number;
    usage: {
        input: number;
        output: number;
        cacheRead: number;
        cacheWrite: number;
        totalTokens: number;
    };
}

interface Chapter {
    name: string;
    version: string;
    number: number;
    start: number;
    stop: number | null;
    plan: string;
    following: string;
    material: string;
}

interface CheckResult {
    chapter: number;
    added: number;
    total: number;
    status: string;
    next: number | null;
    last: string;
    warnings: string[];
}

interface Candidate {
    chapter: Chapter;
    text: string;
    request: string;
    kind: "draft" | "revise";
    check: CheckResult;
    writerMeta: SubagentMeta;
}

interface Draft {
    id: string;
    group: string;
    chapter: Chapter;
    request: string;
    text: string;
    length: number;
    reviewText: string;
    unresolved?: string;
}

interface Batch {
    id: string;
    name: string;
    stop: number | null;
    activeChapter?: number;
    pauseAfterChapter?: boolean;
    saved: number;
    added: number;
    phase: "writing" | "done" | "review";
    revisions: number;
    pending: string[];
    instruction: string;
}

interface ChapterDetails {
    name?: string;
    batchId?: string;
    savedGroup?: string;
    draftGroup?: string;
    summary?: string;
    keep?: boolean;
}

function isReviewPass(text: string): boolean {
    const review = text.trim().replace(/^#{1,6}[ \t]+/gm, "").replace(/\*\*|__/g, "")
        .replace(/^审稿意见[：:]?\s*\n+/, "").trim();
    const pass = /^通过[。.!！\s，,：:;；]*(?:(?:无|没有(?:任)?何?)(?:实质)?问题[。.!！\s]*)?$/;
    if (pass.test(review)) return true;

    // 有的审稿人会在通过结论后列出已核实的修订。保留仍有疑点的备注。
    const concern = /[不未]通过|待(?:复?核|主编|修)|存疑|[仍尚][有需未]|未解决|需要?[改修补调]|建议|但|不过|然而/;
    if (concern.test(review)) return false;
    const [verdict, note] = review.split(/\s*\n\s*/);
    const resolved = /^(?:[一二三两\d]+处)?修订均已(?:落实|落地)[，,]\s*/;
    if (resolved.test(verdict)) return pass.test(verdict.replace(resolved, ""));
    return pass.test(verdict) && /^无实质问题[：:。.!！]?$/.test((note ?? "").replace(resolved, ""));
}

function hasPositiveWritingCue(text: string): boolean {
    const writing = /(?:继续写|接着写|续写|顺接|再写|重写|写到(?:第|结局|完)|写完|写(?:下一?章|第|到|完|至)|写[0-9零一二两三四五六七八九十百]+章)/;
    const negative = /^(?:先)?(?:别|不要|暂不|禁止|勿)(?:再)?/;
    return text.split(/[，,。；;！!]/).some(clause => {
        const trimmed = clause.trim();
        return trimmed.length > 0 && !negative.test(trimmed) && writing.test(trimmed);
    });
}

function isReadOnlyPrompt(text: string): boolean {
    const trimmed = text.trim();
    if (/^(?:先)?(?:暂停|停一下|先停|停)(?:一下|一会儿?|吧)?(?:[，,。；;！!？?\s]|$)/.test(trimmed)) return true;
    if (/^(?:查|查看|看)?进度[。！!.？?]*$/.test(trimmed)) return true;
    if (/只讨论|仅讨论|只聊|只查询|只读|只看|只审稿|单独审稿|先看看|(?:暂不|先不|不要?|别|禁止)(?:保存|落盘|覆盖)|(?:暂不|先不|不要?|别)(?:改稿|动稿|改文件)/.test(trimmed)) {
        return true;
    }
    const discussion =
        /(?:^|[，,。；;！!])\s*(?:帮我|请|先|继续|深度|仔细|再|单独|只)?(?:讨论|分析|审核|审查|审稿|点评|评估|检查|看看)/;
    if (discussion.test(trimmed) && !hasPositiveWritingCue(trimmed)) return true;
    if (/^(?:先)?(?:别|不要|暂不)(?:动|改|继续写|写)(?!到|至|完|第)/.test(trimmed)
        && !hasPositiveWritingCue(trimmed)) {
        return true;
    }
    if (/写完(?:了)?(?:吗|么|没|没有)|写到哪|写到第几章|写了几章/.test(trimmed)) return true;
    return /查(?:一下)?进度|查看进度|看进度|进度(?:查询|如何|怎么样|怎样|多少|到哪|呢|？|\?)|写到哪(?:儿|里)?(?:了|呢|？|\?|$)|查到哪|目前(?:写到|进度)|现在(?:写到|进度)|当前进度/.test(trimmed);
}

function isResumePrompt(text: string): boolean {
    const trimmed = text.trim();
    if (/^(?:继续|接着)(?:写|修改|修|改)?[。！!.\s]*$/.test(trimmed)) return true;
    if (/^(?:继续|接着)?(?:写)?[，,\s]*按(?:刚才|上次|之前|上面)?(?:的)?(?:意见|要求|审稿意见)(?:再)?(?:修(?:改|一轮)?|改)[。！!.\s]*$/.test(trimmed)) {
        return true;
    }
    if (/^继续(?:写)?[，,\s]*(?:按|照)(?:刚才|上次|之前|上面)?(?:的)?(?:意见|要求|审稿意见)(?:再)?修(?:改|一轮)?[。！!.\s]*$/.test(trimmed)) {
        return true;
    }
    if (/^(?:继续|接着)(?:写)?[，,\s]*(?:直到|到|至)?第?[0-9零一二两三四五六七八九十百]+章[。！!.\s]*$/.test(trimmed)) {
        return true;
    }
    return /^(?:继续|接着)(?:写)?[，,\s]*(?:直到|到|写到)?(?:结局|完)[。！!.\s]*$/.test(trimmed);
}

// 只匹配完整指令，避免把讨论、否定、别的作品或指定后续章号当成本章授权。
function finishThenPause(text: string): boolean {
    const command = text.replace(/\s+/g, "")
        .replace(/^(?:请)?(?:继续|接着)?[，,]?(?:先|等)?(?:把|将)?/, "")
        .replace(/(?:(?:当前)?这(?:一|个)?章|当前章|本章)节?/, "本章");
    const stop = /(?:了|之后|以后|后)?[，,。；;]?(?:然后|就|再)?(?:先|暂时)?(?:暂停|停下?|停一停)(?:一下|一会儿?)?(?:吧|了)?[。！!.]*$/;
    if (!stop.test(command)) return false;
    const task = command.replace(stop, "");
    return /^(?:本章)?(?:写完|写好|完成|保存|落盘)(?:本章)?(?:并?保存)?$/.test(task);
}

// 只检查单次推理的末段。滑动窗口兼容一次返回多行的模型。
function repeatingThoughts(text: string): boolean {
    const prefixes = text.slice(-8192).split("\n").map(line => line.trim().slice(0, 20).toLowerCase()).filter(Boolean);
    if (prefixes.length < 16) return false;
    for (const [i, prefix] of prefixes.entries()) {
        if (prefix.length < 20) continue;
        const window = prefixes.slice(i, i + 16);
        if (window.filter(item => item === prefix).length >= 12) return true;
    }
    return false;
}

function hasExplicitScope(text: string): boolean {
    const cleaned = text.replace(/\s+/g, "");
    return /第[0-9零一二两三四五六七八九十百]+|章|直到|直至|写到|到第|结局|全篇|全文|剩余|剩下|写完/.test(cleaned);
}

// 只精简模型请求副本。先找已保存组，再成对移出旧工具调用及结果，保留同轮说明与其他工具。
function chapterContext({ messages }: ContextEvent) {
    const works = new Map<string, string>();
    const calls = new Map<string, number>();
    for (const [i, message] of messages.entries()) {
        if (message.role === "assistant") {
            for (const part of message.content) {
                if (part.type === "toolCall" && part.name === "fiction_chapter") calls.set(part.id, i);
            }
        }
        if (message.role !== "toolResult" || message.toolName !== "fiction_chapter" || message.isError) continue;
        const details = message.details as ChapterDetails | undefined;
        const group = details?.draftGroup ?? details?.savedGroup;
        if (!group) continue;
        // 旧版回执没有 name，从同组草稿标题取书名。
        const name = details?.name ?? contentText(message.content, "").match(/^《([^》\n]+)》/)?.[1];
        if (name) works.set(group, name);
    }
    const recent = new Map<string, number>();
    const saved = new Set<string>();
    const older = new Set<string>();
    const removed = new Set<number>();
    const output = messages.slice();
    for (let i = messages.length - 1; i >= 0; i--) {
        const message = messages[i];
        if (message.role !== "toolResult" || message.toolName !== "fiction_chapter" || message.isError) continue;
        const details = message.details as ChapterDetails | undefined;
        const group = details?.savedGroup ?? details?.draftGroup;
        if (!group || !details) continue;
        if (details.savedGroup) {
            saved.add(group);
            const work = works.get(group) ?? details.batchId ?? group;
            const count = recent.get(work) ?? 0;
            recent.set(work, count + 1);
            if (count >= 2) older.add(group);
        }
        if (!saved.has(group)) continue;
        const index = calls.get(message.toolCallId);
        if (older.has(group) && !details.keep && index !== undefined && index < i) {
            const prior = output[index];
            if (prior.role === "assistant") {
                const kept = prior.content.filter(part => part.type !== "toolCall" || part.id !== message.toolCallId);
                if (kept.some(part => part.type !== "text" || part.text.trim().length > 0)) {
                    output[index] = { ...prior, content: kept };
                } else {
                    removed.add(index);
                }
                removed.add(i);
                continue;
            }
        }
        if (details.draftGroup && details.summary) {
            output[i] = { ...message, content: [{ type: "text", text: details.summary }] };
        }
    }
    if (saved.size) return { messages: output.filter((_, i) => !removed.has(i)) };
}

function hasStreamProgress(event: AgentEvent): boolean {
    if (event.type === "message_start") {
        return event.message.role === "assistant"
            && event.message.stopReason !== "aborted"
            && event.message.stopReason !== "error";
    }
    if (event.type === "message_update") {
        const part = event.assistantMessageEvent;
        if ("delta" in part) return part.delta.length > 0;
        return part.type !== "error";
    }
    return false;
}

// 每次新建无工具的 Pi Agent，只传本次任务。沿用主会话的模型、路由与推理档位。
// 按流式空闲超时保护：持续输出时不中断，仅在连续超过阈值无新内容时中止。
async function delegate(ctx: ExtensionContext, role: Role, task: string, signal?: AbortSignal) {
    if (!ctx.model) throw new Error("请先在 Pi 中选择模型。");
    signal?.throwIfAborted();
    const systemPrompt = readFileSync(skill + "agents/fiction-" + role + ".md", "utf8");
    const agent = new Agent({
        initialState: {
            model: ctx.model,
            thinkingLevel: ctx.thinkingLevel,
            tools: [],
            systemPrompt,
        },
        streamFn: ctx.modelRegistry.streamSimple.bind(ctx.modelRegistry),
    });
    const startedAt = Date.now();
    let timedOut = false;
    let finished = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const clearIdleTimer = () => {
        if (timer !== undefined) {
            clearTimeout(timer);
            timer = undefined;
        }
    };
    const resetIdleTimer = () => {
        if (finished || timedOut) return;
        clearIdleTimer();
        timer = setTimeout(() => {
            timedOut = true;
            agent.abort();
        }, subagentIdleTimeoutMs);
    };
    const idleTimeoutError = () =>
        new Error(role + " 流式输出空闲超时（>" + Math.round(subagentIdleTimeoutMs / 1000) + "s 无新内容），未改写文件，请重试。");
    const unsubscribe = agent.subscribe(event => {
        if (hasStreamProgress(event)) {
            resetIdleTimer();
        } else if (event.type === "agent_end" || (event.type === "message_end" && event.message.role === "assistant")) {
            clearIdleTimer();
        }
    });
    const abort = () => {
        finished = true;
        clearIdleTimer();
        agent.abort();
    };
    signal?.addEventListener("abort", abort, { once: true });
    resetIdleTimer();
    try {
        await agent.prompt(task);
        if (timedOut) {
            throw idleTimeoutError();
        }
        signal?.throwIfAborted();
        const reply = agent.state.messages.at(-1);
        if (reply?.role !== "assistant" || reply.stopReason !== "stop") {
            throw new Error(role + " 未完整交稿，请核对模型响应。" + (agent.state.errorMessage ?? ""));
        }
        const text = contentText(reply.content, "").trim();
        if (!text) throw new Error(role + " 交稿为空。");
        const usage = reply.usage ?? { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 };
        const meta: SubagentMeta = {
            role,
            provider: reply.provider ?? ctx.model.provider ?? "",
            model: reply.model ?? ctx.model.id ?? "",
            thinkingLevel: ctx.thinkingLevel ?? "",
            latencyMs: Date.now() - startedAt,
            usage: {
                input: usage.input ?? 0,
                output: usage.output ?? 0,
                cacheRead: usage.cacheRead ?? 0,
                cacheWrite: usage.cacheWrite ?? 0,
                totalTokens: usage.totalTokens ?? 0,
            },
        };
        return { text, meta };
    } catch (error) {
        if (timedOut) {
            throw idleTimeoutError();
        }
        throw error;
    } finally {
        finished = true;
        clearIdleTimer();
        unsubscribe();
        signal?.removeEventListener("abort", abort);
    }
}

// 稿件只经标准输入传递。校验和保存共用项目原有的 Python 规则。
function manuscript(
    action: "chapter_packet" | "preview_chapter" | "append_chapter" | "work_version"
        | "read_chapter" | "list_works" | "check_work" | "sync_work",
    args: object,
) {
    const script = `import json, sys, versions
try:
    args = json.load(sys.stdin)
    result = versions.${action}(**args)
    if "${action}" == "list_works":
        fields = ("total", "numbers", "expected", "recorded_status", "record_matches", "resume",
            "issues", "missing", "incomplete", "warnings", "error")
        result = {name: {key: data[key] for key in fields if key in data} for name, data in result.items()}
    print(json.dumps(result, ensure_ascii=False))
except (ValueError, OSError) as error:
    print(json.dumps({"error": str(error)}, ensure_ascii=False))`;
    const result = JSON.parse(execFileSync("python3", ["-B", "-c", script], {
        cwd: skill + "scripts",
        input: JSON.stringify(args),
        encoding: "utf8",
    }));
    if (typeof result.error === "string") throw new Error(result.error);
    return result;
}

function response(text: string, details: Record<string, unknown> = {}) {
    return { content: [{ type: "text" as const, text }], details };
}

// 一行中同一对象的两个分句共用末尾引文。独立键、清除指令和各自带引文的条目保留分隔符。
function joinStateClauses(line: string) {
    const [first, second, extra] = line.split(/[；;]/);
    if (!second || extra !== undefined || first.includes("「")) return line;
    const subject = first.match(/^[^｜|：:]+[｜|]([^：:]+)[：:]/)?.[1];
    const continuation = second.trimStart();
    if (!subject || !/^[^｜|：:「」]+第\s*[0-9零一二两三四五六七八九十百]+\s*章「/.test(continuation)) return line;
    const sameSubject = subject.split(/[、和与及]/).some(item => item && continuation.startsWith(item));
    return sameSubject ? first + "，" + continuation : line;
}

function recordLine(field: "state" | "clues", text?: string) {
    const lines = text?.trim().split(/\s*[\r\n]+\s*/);
    if (!lines) return;
    // 连写的同章引文逐条补齐章号，仍交给 Python 在对应章内逐字核对。
    return (field === "state" ? lines.map(joinStateClauses) : lines).join("；")
        .replace(/(第\s*[0-9零一二两三四五六七八九十百]+\s*章)\s*(「[^「」]+」(?:\s*「[^「」]+」)+)/g,
            (_, label: string, quotes: string) => label + quotes.replace(/」\s*「/g, "」" + label + "「"));
}

// 与 manuscript.py 的摘要上限一致；待核标记放在末尾，超长时保留标记。
const summaryLimit = 500;
function summaryWithPending(summary: string | undefined, unresolved: string | undefined): string | undefined {
    const base = summary?.trim() ?? "";
    const note = unresolved?.trim();
    if (!note) return base || undefined;
    const marker = "【待核】" + (note.length > 200 ? note.slice(0, 200) + "…" : note);
    if (marker.length >= summaryLimit || !base) return marker.slice(0, summaryLimit);
    const room = summaryLimit - marker.length - 1;
    return room > 0 ? base.slice(0, room).trimEnd() + " " + marker : marker;
}

function isReadOnlyBash(command: unknown): boolean {
    if (typeof command !== "string") return false;
    const stripped = command.replace(/(?:^|\s)2>(?:&1|\/dev\/null)(?=\s|$)/g, " ").trim();
    if (!stripped || /[><`\r\n]|\$\(|\$\{|(?:^|[^&])&(?:$|[^&])/.test(stripped)) return false;

    const segments: string[] = [];
    let current = "";
    let quote: "'" | '"' | null = null;
    for (let i = 0; i < stripped.length; i++) {
        const ch = stripped[i];
        if (quote) {
            current += ch;
            if (ch === "\\" && quote === '"' && i + 1 < stripped.length) {
                current += stripped[++i];
            } else if (ch === quote) {
                quote = null;
            }
            continue;
        }
        if (ch === "'" || ch === '"') {
            quote = ch;
            current += ch;
        } else if (ch === "\\" && i + 1 < stripped.length) {
            current += ch + stripped[++i];
        } else if (ch === ";" || ch === "|") {
            segments.push(current.trim());
            current = "";
        } else if (ch === "&" && stripped[i + 1] === "&") {
            segments.push(current.trim());
            current = "";
            i++;
        } else {
            current += ch;
        }
    }
    if (quote) return false;
    segments.push(current.trim());
    if (segments.some(seg => !seg)) return false;

    for (const seg of segments) {
        const tokens = seg.match(/(?:"(?:\\.|[^"])*"|'[^']*'|\\.|[^\s"'])+/g)
            ?.map(tok => tok.replace(/['"]/g, ""));
        if (!tokens || tokens.length === 0) return false;
        const bin = tokens[0];
        if (!readOnlyBins.has(bin)) return false;
        if (bin === "find" && tokens.some(a => /^-(?:exec|execdir|ok|okdir|delete|fls|fprint|fprint0|fprintf)$/.test(a))) {
            return false;
        }
        if (bin === "rg" && tokens.some(a => /^--pre(?:-glob)?(?:=|$)/.test(a))) {
            return false;
        }
    }
    return true;
}

export default function fiction(pi: ExtensionAPI) {
    let draft: Draft | undefined;
    let candidate: Candidate | undefined;
    let prompt = "";
    let batch: Batch | undefined;
    let readOnlyTurn = false;
    let resumeText = "";
    let blockedAttempts = 0;

    function allowsDraftAction(action: string) {
        if (readOnlyTurn) return false;
        if (!prompt) return true;
        const requested = prompt.match(/《([^》]+)》/)?.[1];
        if (requested && requested !== batch?.name) return false;
        if (action === "save") return /保存|落盘|定稿/.test(prompt);
        return action === "revise" && /退修|修改|修订|改|重写|调整/.test(prompt);
    }

    function draftStatus(paused = false) {
        const chapter = candidate?.chapter ?? draft?.chapter;
        if (!chapter) return;
        const id = candidate ? undefined : draft?.id;
        const status = candidate ? "候选尚待独立审稿" : "草稿已审，id=" + id;
        let next = "请汇报进度，等待作者说“继续”。";
        if (paused) {
            next = "发送“继续”可承接。";
        } else if (allowsDraftAction("draft")) {
            next = candidate ? "用 draft 重试审稿。" : "用 draft 取回原稿，核实后用 save 保存，确需修改才用 revise。";
        } else if (id && allowsDraftAction("save")) {
            next = "核实后用此 id 调用 save。";
        } else if (id && allowsDraftAction("revise")) {
            next = "用此 id 调用 revise。";
        }
        return {
            name: chapter.name, chapter: chapter.number, id, stop: batch?.stop,
            status: candidate ? "awaiting_review" : "reviewed",
            hint: "《" + chapter.name + "》第" + chapter.number + "章" + status + "，尚未保存。" + next,
        };
    }

    function withProgress(name: string, report: { resume?: { kind: string; number: number } }) {
        const current = draftStatus();
        return {
            ...report,
            resume_hint: report.resume?.kind === "pending"
                ? "磁盘下一章是第" + report.resume.number + "章。pending 表示待写，无需清除。" : undefined,
            session_draft: current?.name === name ? current : undefined,
        };
    }

    // 宿主工具和分章工具共用重试次数，换工具也能结束反复被拦截的调用。
    function blockCall(reason: string) {
        const terminate = ++blockedAttempts >= 3;
        return { block: true, reason: reason + (terminate ? "重复操作已暂停。" : ""), terminate };
    }

    function blocked(reason: string) {
        const { reason: message, terminate } = blockCall(reason);
        const current = draftStatus(terminate);
        return { ...response(message + (current?.hint ?? ""), { session_draft: current }), isError: true, terminate };
    }

    function reporting() {
        return batch?.phase === "done" && !prompt && !readOnlyTurn;
    }

    function reset() {
        draft = undefined;
        candidate = undefined;
        batch = undefined;
        prompt = "";
        readOnlyTurn = false;
        resumeText = "";
        blockedAttempts = 0;
    }
    pi.on("session_start", reset);
    pi.on("session_tree", reset);
    // 同一会话的压缩只改变消息历史，仍按原范围和版本核对内存中的待审稿。
    pi.on("context", chapterContext);
    // 到达停点后，仅在文字汇报的请求副本中移除工具声明。
    pi.on("context_with_system", ({ messages }) => {
        if (!reporting()) return;
        return {
            messages: messages.map(message => message.role === "system"
                ? { ...message, toolsAdded: [], toolsRemoved: [] } : message),
        };
    });
    pi.on("message_start", ({ message }) => {
        if (message.role !== "user") return;
        // 等用户消息实际进入对话时再切换范围，兼顾写作中插入的暂停和后续指令。
        const text = contentText(message.content, "").trim();
        blockedAttempts = 0;
        // /chapter 会把提示模板原文送入会话，模板中的只读提醒不是作者指令。
        readOnlyTurn = !text.startsWith("按 AGENTS.md 担任主编，顺接一章") && isReadOnlyPrompt(text);
        resumeText = "";
        if (batch && !readOnlyTurn && finishThenPause(text)) {
            prompt = "";
            if (batch.activeChapter === undefined) {
                // 保存期间排队的指令可能在保存回执之后才送到。
                batch.phase = "done";
            } else {
                batch.stop = batch.activeChapter;
                batch.pauseAfterChapter = true;
            }
            return;
        }
        if (batch?.phase === "writing" && !readOnlyTurn && isResumePrompt(text)) {
            prompt = "";
            resumeText = text;
            return;
        }
        prompt = text;
    });
    pi.on("message_update", ({ assistantMessageEvent: event }, ctx) => {
        if (event.type !== "thinking_delta" || !event.delta.includes("\n") || ctx.signal?.aborted) return;
        if (readOnlyTurn || batch?.phase !== "writing" || (!draft && !candidate)) return;
        const block = event.partial.content[event.contentIndex];
        if (block?.type !== "thinking" || !repeatingThoughts(block.thinking)) return;
        ctx.ui.notify("检测到重复推理，已暂停本轮。" + draftStatus(true)?.hint, "warning");
        ctx.abort();
    });
    // 同一轮续写只经 save 同步正文和断点。新任务和全篇审读沿用宿主工具，草稿期间放行只读 bash 查证。
    pi.on("tool_call", event => {
        if (reporting()) {
            return blockCall("本次续写已完成，扩展已拦截 " + event.toolName + "，调用未执行。请停止调用工具，直接按保存回执汇报。");
        }
        if (!["edit", "write", "bash", "powershell"].includes(event.toolName)) return;
        const command = (event.input as { command?: unknown } | undefined)?.command;
        if (readOnlyTurn) {
            if (event.toolName === "bash" && isReadOnlyBash(command)) return;
            return blockCall("本轮只讨论或查询，已拦截 " + event.toolName + "，调用未执行。请用 read 或 progress 查证。");
        }
        if (prompt && !draft && !candidate) return;
        if (!batch || batch.phase === "review") return;
        if (event.toolName === "bash" && isReadOnlyBash(command)) return;
        return blockCall("续写中已拦截 " + event.toolName + "，调用未执行。草稿全文见上次返回，仅在内存中。" +
            "补读前文用 fiction_chapter 的 read 指定章号，修改和保存用 revise、save。");
    });

    pi.registerTool({
        name: "fiction_agent",
        label: "小说分工",
        promptSnippet: "派策划、执笔或独立审稿子代理，按所给材料交稿",
        description: "独立子代理。新作拟纲用 planner，单篇或选段写作用 writer，独立审稿用 reviewer。分章续写直接用 fiction_chapter。",
        executionMode: "sequential",
        parameters: Type.Object({
            role: Type.Enum(roles, { type: "string" }),
            task: Type.String({ description: "任务和必要原文。子代理看不到主会话和文件。", minLength: 1 }),
        }),
        async execute(_id, { role, task }, signal, _update, ctx) {
            const result = await delegate(ctx, role, task, signal);
            return response(result.text, { subagent: result.meta });
        },
    });

    pi.registerTool({
        name: "fiction_chapter",
        label: "小说分章",
        promptSnippet: "续写小说，按范围取材、执笔、审稿，主编按编号保存，可核对同步",
        description: "分章续写。draft 按用户范围和磁盘下一章取本章材料、执笔、计数、独立审稿；审稿失败重试只复审缓存候选。read 按章补读。主编核实后用 save 保存，确需修改用 revise 退修。check 只读核对，sync 在手工改稿后同步断点与合订本。",
        promptGuidelines: [
            "续写已有小说时直接调用 fiction_chapter 的 draft，自动选作并提取本章材料。用户明确范围（只写一章/直到第N章/写第1章和第2章等）转成 start/stop/count，批次指示用 batch_request，单章要求用 request；范围与磁盘下一章不符会拒绝越序。",
            "fiction_chapter 每次只处理一章。按保存回执确认本次剩余章数，达到范围后立即汇报。同一章自动退修累计最多 5 轮；五轮后仍有确证问题，带「待核」标记 save 并继续写后续章，最后统一汇报待核项。用户说“继续”“继续写”承接暂停稿；只讨论、查进度或暂停时不得 save/revise。查进度用 progress。",
            "作者要求本章写完再停时，承接本章，保存后立即汇报。progress 和 check 的 resume.kind=pending 表示磁盘下一章待写。会话草稿见 session_draft，按提示操作。",
            "state 只传变化项（按变化增量更新，支持“清除｜类别”）。分号和换行用于分隔条目，每条新事实附第N章「逐字原句」，多句逐句标章号。省略 state 保留已有明确事实。clues 沿用或写仍有效的伏笔。",
            "手工改稿后用 check 或 versions.check_work 核对结构、引文、末句、摘要与合订本，再用 sync 或 versions.sync_work 显式同步断点与合订本。",
        ],
        executionMode: "sequential",
        parameters: Type.Object({
            action: Type.Enum(["draft", "read", "revise", "save", "progress", "check", "sync"], { type: "string" }),
            name: Type.Optional(Type.String({ description: "draft、read、check、sync 时传作品目录名。续写中可省略。" })),
            chapter: Type.Optional(Type.Integer({ minimum: 1, description: "read 时必填已写章号。" })),
            offset: Type.Optional(Type.Integer({ minimum: 0, description: "read 时续读同章的字符下标。" })),
            request: Type.Optional(Type.String({ description: "本章特殊要求（与用户本轮范围指示分开），或 revise 时的具体修法。" })),
            batch_request: Type.Optional(Type.String({ description: "首次 draft 时传作者要求全程遵守的指示，随每章派发。" })),
            start: Type.Optional(Type.Integer({ minimum: 1, description: "draft 时可指定起始章，须等于磁盘下一章，否则拒绝越序。" })),
            stop: Type.Optional(Type.Integer({ minimum: 1, description: "draft 时可指定截止章（含）；默认依用户范围或只写一章，不得超过计划章数。" })),
            count: Type.Optional(Type.Integer({ minimum: 1, description: "draft 时可指定本次章数，与 start/stop 一致。" })),
            id: Type.Optional(Type.String({ description: "revise 和 save 必填最新草稿编号。" })),
            state: Type.Optional(Type.String({ description: "保存时填变化的事实，可多项以分号分隔：人物｜张三：在书房（第2章「原句」）；省略则保留已有明确事实；清除用“清除｜人物｜张三”或“清除｜物件”。新事实须附第N章「逐字原句」。" })),
            state_mode: Type.Optional(Type.Enum(["merge", "replace"], { type: "string", description: "state 默认 merge 增量更新；replace 或 state 以“替换｜”开头时整体替换。" })),
            clues: Type.Optional(Type.String({ description: "伏笔变化时填一行，分号分隔，省略字段名前缀。「」仅引用已写正文并注明章号；清除用“清除｜关键词”或 clues_mode=clear。" })),
            clues_mode: Type.Optional(Type.Enum(["replace", "merge", "clear"], { type: "string", description: "clues 默认 replace；clear 清除伏笔；merge 按键名合并更新。" })),
            summary: Type.Optional(Type.String({ description: "save 时填本章简短事实摘要（500字内），写入 summaries.md 供按需提取。" })),
            expected_version: Type.Optional(Type.String({ description: "sync 必填，传 check 返回的 version。" })),
        }),
        async execute(_id, args, signal, update, ctx) {
            signal?.throwIfAborted();
            const pending = candidate?.chapter ?? draft?.chapter;
            const requested = prompt.match(/《([^》]+)》/)?.[1];
            const name = args.name ?? (prompt ? pending && (requested ?? pending.name) : batch?.name);
            if (args.action === "progress") {
                const works = manuscript("list_works", {});
                for (const work of Object.keys(works)) works[work] = withProgress(work, works[work]);
                return response(JSON.stringify(works));
            }
            if (args.action === "read") {
                if (!name || !args.chapter) throw new Error("请指定作品名和已写章号。");
                if (pending?.name === name && args.chapter === pending.number
                    && manuscript("work_version", { name }) === pending.version) {
                    return blocked("read 只能补读已保存章节。");
                }
                const page = manuscript("read_chapter", { name, chapter: args.chapter, offset: args.offset });
                const label = "《" + name + "》第" + args.chapter + "章 · " + page.path;
                const next = page.next === null ? "" : "\n本章有后文，续读传 offset=" + page.next + "。";
                return response(label + "\n" + page.text + next, {
                    name,
                    draftGroup: draft?.chapter.name === name ? draft.group : undefined,
                    summary: "已补读 " + label,
                });
            }
            if (args.action === "check") {
                if (!name) throw new Error("请指定作品名。");
                return response(JSON.stringify(withProgress(name, manuscript("check_work", { name }))), { name });
            }
            if (readOnlyTurn) {
                return blocked("本轮只讨论、查询或暂停。查进度用 progress。");
            }
            if (args.action === "sync") {
                if (pending) return blocked("sync 只同步手工改稿，无法处理会话草稿。");
                if (!name || !args.expected_version) throw new Error("请传作品名和 check 返回的 version。");
                const report = manuscript("sync_work", { name, expected_version: args.expected_version });
                return response(JSON.stringify(report), { name });
            }
            if (pending && !allowsDraftAction(args.action)) {
                return blocked("本轮指令未授权对当前草稿执行 " + args.action + "。");
            }
            const current = prompt && !pending ? undefined : batch;
            const previous = draft;
            if (args.action === "save" && candidate) {
                return blocked("保存前须完成复核。");
            }
            if (args.action !== "draft" && (!previous || previous.id !== args.id)) {
                return blocked("草稿编号失效，请核对本会话最新草稿和磁盘进度。");
            }
            if (current && (current.phase === "done" || current.phase === "review")) {
                return response("本次续写已完成。请停止派稿，按上次保存回执处理。" +
                    (current.pending.length ? "本次待核：" + current.pending.join("；") + "。" : ""));
            }
            if (current && args.name && args.name !== current.name) {
                throw new Error("本次续写已选定《" + current.name + "》，请核对作品。");
            }
            const resumeScope = current && hasExplicitScope(resumeText);
            if (pending && (args.action !== "save" || resumeScope)) {
                if (manuscript("work_version", { name: pending.name }) !== pending.version) {
                    draft = undefined;
                    candidate = undefined;
                    throw new Error("正文或大纲已变化，请重新核对。");
                }
            }
            let chapter = pending;
            if (!chapter || resumeScope) {
                const focusText = args.action === "draft"
                    ? [args.request, args.batch_request, current?.instruction, current ? "" : prompt || resumeText]
                        .filter(Boolean).join("\n")
                    : undefined;
                chapter = manuscript("chapter_packet", {
                    name: current?.name ?? args.name,
                    request: resumeScope ? resumeText : (current ? "" : prompt),
                    focus: focusText,
                    start: args.start,
                    stop: current && !resumeScope ? current.stop ?? undefined : args.stop,
                    count: current && !resumeScope ? undefined : args.count,
                }) as Chapter;
                if (current && resumeScope) {
                    current.stop = chapter.stop;
                    current.pauseAfterChapter = false;
                }
            }
            // 批次要求与本章 request 分开，退修、审稿重试和版本冲突沿用同一批次。
            const instruction = args.batch_request?.trim() ?? prompt.split(/[，,。；;\n]/)
                .filter(line => /全程|每章|各章|所有章节|整部|全书|本批/.test(line)).join("；");
            const pauseAfterChapter = !current && finishThenPause(prompt);
            batch = current ?? {
                id: randomUUID(), name: chapter.name, stop: pauseAfterChapter ? chapter.number : chapter.stop,
                pauseAfterChapter, saved: 0, added: 0,
                phase: "writing", revisions: 0, pending: [], instruction,
            };
            prompt = "";
            resumeText = "";
            if (batch.stop !== null && chapter.number > batch.stop) {
                batch.phase = "done";
                return response("已到本次指定的第" + batch.stop + "章。请停止派稿，核对进度并汇报。");
            }
            batch.activeChapter = chapter.number;
            blockedAttempts = 0;
            if (args.action === "save" && previous) {
                const unresolved = previous.unresolved?.trim();
                let receipt;
                try {
                    receipt = manuscript("append_chapter", {
                        name: chapter.name, expected_version: chapter.version,
                        chapter: previous.text, state: recordLine("state", args.state), clues: recordLine("clues", args.clues),
                        state_mode: args.state_mode, clues_mode: args.clues_mode,
                        summary: summaryWithPending(args.summary, unresolved),
                    });
                } catch (error) {
                    if (error instanceof Error && error.message.includes("正文或大纲已变化")) {
                        draft = undefined;
                        candidate = undefined;
                    }
                    if (error instanceof Error && /引文|新事实|重复条目/.test(error.message)) {
                        throw new Error(error.message + "\n每条事实单独标注章号和逐字引文，同一条内用逗号，分号和换行只隔开不同条目。请修正参数后用原 id=" + previous.id + " 重试 save。");
                    }
                    throw error;
                }
                draft = undefined;
                candidate = undefined;
                batch.activeChapter = undefined;
                batch.phase = "writing";
                batch.revisions = 0;
                batch.saved++;
                batch.added += receipt.added;
                if (unresolved) {
                    receipt.warnings = ["第" + chapter.number + "章带「待核」保存：" + unresolved, ...(receipt.warnings ?? [])];
                    batch.pending.push("第" + chapter.number + "章：" + unresolved);
                }
                const progress = "本章已保存，本次共保存 " + batch.saved + " 章，新增 " + batch.added + " 字。" +
                    (unresolved ? "本章带「待核」标记保存。" : "");
                const pendingText = batch.pending.length ? "本次待核：" + batch.pending.join("；") + "。" : "";
                let next = "请按作者指定范围判断是否继续。";
                if (batch.pauseAfterChapter) {
                    batch.phase = "done";
                    next = "按作者要求，已在第" + receipt.chapter + "章保存后暂停。立即汇报进度和待核项。" + pendingText;
                } else if (receipt.next === null) {
                    batch.phase = "review";
                    next = "已至大纲末章，停止派稿，按写作规则审读。" + pendingText;
                } else if (receipt.chapter === batch.stop) {
                    batch.phase = "done";
                    next = "本次续写已完成，停止派稿，立即按回执汇报。遗留问题列为待核。" + pendingText;
                } else if (batch.stop !== null) {
                    next = "本次还剩 " + (batch.stop - receipt.chapter) + " 章，继续 draft。" +
                        (batch.pending.length ? "待核项最后统一汇报。" : "");
                }
                // 完整末句保存在接续记录中，长句只在回执中显示末尾。
                if (receipt.last.length > 80) receipt.last = "…" + receipt.last.slice(-80);
                return response(progress + next + "\n" + JSON.stringify(receipt), {
                    name: chapter.name, savedGroup: previous.group, batchId: batch.id,
                    keep: Boolean(receipt.warnings.length || receipt.backup),
                });
            }

            const cached = candidate;
            const revision = args.action === "revise" || cached?.kind === "revise" ? previous : undefined;
            if (args.action === "draft" && !cached && previous) {
                return response(previous.reviewText, {
                    id: previous.id, name: chapter.name, draftGroup: previous.group, stop: batch.stop,
                    summary: "已复核第" + chapter.number + "章草稿。",
                });
            }
            const chapterRequest = revision?.request ?? cached?.request ?? args.request?.trim() ?? "";
            const writerRequest = cached?.request ?? (revision ? args.request?.trim() || "" : chapterRequest);
            if (revision && !writerRequest) throw new Error("请指出需修订的原句和修法。");
            if (revision && batch.revisions >= maxRevisionRounds) {
                const unresolved = revision.unresolved?.trim() || writerRequest;
                draft = { ...revision, unresolved };
                return response(
                    "本章已自动退修 " + batch.revisions + " 轮，仍有待核问题：" + unresolved +
                    "\n不再继续退修。请用 save 和最新 id=" + revision.id + " 保存本章，摘要与回执会标记「待核」，随后按范围继续。",
                    {
                        id: revision.id, name: chapter.name, draftGroup: revision.group, stop: batch.stop,
                        keep: true, summary: "第" + chapter.number + "章达到自动退修上限，待核保存。",
                    },
                );
            }
            const heading = "## 第" + chapter.number + "章 章名";
            const originalHeading = revision?.text.match(/^## [^\r\n]+/)?.[0];
            const brief = chapter.material + (batch.instruction ? "\n作者全程要求：" + batch.instruction : "") +
                "\n作者本章要求：" + chapterRequest;
            let text: string;
            let check: CheckResult;
            let writerMeta: SubagentMeta;
            if (cached) {
                text = cached.text;
                check = cached.check;
                writerMeta = cached.writerMeta;
                update?.(response("复核审稿中 · 实测 " + check.added + " 字"));
            } else {
                const rewrite = revision ? "\n原稿实测 " + revision.length + " 字：\n" + revision.text +
                    "\n按以下意见修订，遵守大纲的停点和作者指定篇幅：\n" + writerRequest : "";
                const writerRule = revision
                    ? "\n只返回这一章，保留原标题「" + (originalHeading ?? heading) + "」（除非修订意见明确要求改标题），另起段写正文。"
                    : "\n只返回这一章，以「" + heading + "」开头，替换章名（大纲已定章名时沿用），另起段写正文。默认约 700 字（通常 600～850 字），作者另有要求从其约定。";
                update?.(response("执笔中 · 第" + chapter.number + "章"));
                const written = await delegate(ctx, "writer", brief + rewrite + writerRule, signal);
                text = written.text;
                writerMeta = written.meta;
                if (/^\s*(?:state|clues)\s*=/m.test(text)) throw new Error("执笔稿夹带接续参数，请重新派稿。");
                check = manuscript("preview_chapter", {
                    name: chapter.name, expected_version: chapter.version, chapter: text,
                });
                candidate = {
                    chapter, text, request: writerRequest,
                    kind: revision ? "revise" : "draft",
                    check, writerMeta,
                };
                update?.(response("独立审稿中 · 实测 " + check.added + " 字"));
            }
            let reviewed: { text: string; meta: SubagentMeta };
            try {
                reviewed = await delegate(ctx, "reviewer", "待审正文：\n" + text + "\n核对材料：\n" + brief +
                    (revision ? "\n修订要求：\n" + writerRequest : "") +
                    "\n本章实测 " + check.added + " 字。只报有原句依据的情节矛盾或偏离停点之处，限 150 字，无则答通过。", signal);
            } catch (error) {
                const reason = error instanceof Error ? error.message : String(error);
                throw new Error("独立审稿失败，第" + chapter.number + "章候选已缓存，未保存也未计数；再次 draft 只重新审稿。" + reason);
            }
            candidate = undefined;
            const review = reviewed.text;
            const passed = isReviewPass(review);
            if (revision) batch.revisions++;
            const exhausted = Boolean(revision) && batch.revisions >= maxRevisionRounds && !passed;
            const lengthNote = (check.added > 850 || check.added < 600)
                ? ["篇幅提示：本章实测 " + check.added + " 字，偏离默认 600～850 字常规区间；如无作者指定篇幅或高潮需要，可在退修时顺带收紧，勿仅因小幅偏差反复退修。"]
                : [];
            const id = randomUUID().slice(0, 8);
            const reviewText = [
                "《" + chapter.name + "》草稿 id=" + id + "，实测 " + check.added + " 字。尚未保存。",
                "草稿仅在内存中，直接核对下文全文。补读前文用 fiction_chapter 的 read 指定章号。",
                ...(chapter.plan ? ["本章计划", chapter.plan] : []),
                ...(chapter.following ? ["留给下一章", chapter.following] : []),
                text, ...check.warnings, ...lengthNote, "独立审稿意见", review,
                "先核实计划中的数量、位置、交接和停点，符合要求才用 save 和本次 id 保存。" + (
                    exhausted
                        ? "本章已自动退修 " + batch.revisions + " 轮，剩余问题将随 save 以「待核」标记写入摘要；请核对后用 save 保存本章并继续。"
                        : revision
                        ? (batch.revisions >= maxRevisionRounds
                            ? "已自动退修 " + batch.revisions + " 轮（达上限）；请核对后用 save 保存。"
                            : "已自动退修 " + batch.revisions + " 轮（最多 " + maxRevisionRounds + " 轮）；仍有确证问题可继续 revise。")
                        : "退修时以本章计划和作者要求为准，合并确证的问题一次 revise，同一章自动退修最多 " + maxRevisionRounds + " 轮。"),
            ].join("\n");
            draft = {
                id, group: revision?.group ?? randomUUID(), chapter, request: chapterRequest,
                text, length: check.added, reviewText,
                unresolved: exhausted ? review.trim() : undefined,
            };
            return response(reviewText, {
                id,
                name: chapter.name,
                draftGroup: draft.group, stop: batch.stop,
                keep: !passed || check.warnings.length > 0 || lengthNote.length > 0,
                summary: "《" + chapter.name + "》第" + chapter.number + "章" + (revision ? "退修稿" : "初稿") +
                    "已审，见保存回执。" + [passed ? "" : review, ...check.warnings, ...lengthNote].filter(Boolean).join("\n"),
                chapter: chapter.number,
                length: check.added,
                subagents: [writerMeta, reviewed.meta],
            });
        },
    });
}
