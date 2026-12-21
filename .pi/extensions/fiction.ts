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
    stop: number | null;
    plan: string;
    following: string;
    material: string;
}

interface Draft {
    id: string;
    group: string;
    chapter: Chapter;
    request: string;
    text: string;
    length: number;
    reviewText: string;
}

interface Batch {
    id: string;
    name: string;
    stop: number | null;
    saved: number;
    added: number;
    phase: "writing" | "revised" | "held" | "done" | "review";
}

interface ChapterDetails {
    batchId?: string;
    savedGroup?: string;
    draftGroup?: string;
    summary?: string;
    keep?: boolean;
}

// 仅处理 Pi 提供的请求副本。最近两章保留回执，历史纯工具轮次按调用与结果成对移出。
function chapterContext({ messages }: ContextEvent) {
    const recent = new Map<string, number>();
    const saved = new Set<string>();
    const older = new Set<string>();
    const removed = new Set<number>();
    let changed = false;
    for (let i = messages.length - 1; i >= 0; i--) {
        const message = messages[i];
        if (message.role !== "toolResult" || message.toolName !== "fiction_chapter" || message.isError) continue;
        const details = message.details as ChapterDetails | undefined;
        if (!details) continue;
        const { batchId, savedGroup, draftGroup, summary } = details;
        if (savedGroup) {
            saved.add(savedGroup);
            if (batchId) {
                const count = recent.get(batchId) ?? 0;
                recent.set(batchId, count + 1);
                if (count >= 2) older.add(savedGroup);
            }
        }
        const group = savedGroup ?? draftGroup;
        if (!group || !saved.has(group)) continue;
        const previous = messages[i - 1];
        if (older.has(group) && !details.keep && previous?.role === "assistant") {
            const calls = previous.content.filter(part => part.type === "toolCall");
            const hasText = previous.content.some(part => part.type === "text" && part.text.trim());
            if (!hasText && calls.length === 1 && calls[0].name === message.toolName && calls[0].id === message.toolCallId) {
                removed.add(i - 1);
                removed.add(i);
                continue;
            }
        }
        if (draftGroup && summary) {
            messages[i] = { ...message, content: [{ type: "text", text: summary }] };
            changed = true;
        }
    }
    if (removed.size) return { messages: messages.filter((_, index) => !removed.has(index)) };
    if (changed) return { messages };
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
function manuscript(action: "chapter_packet" | "preview_chapter" | "append_chapter" | "work_version" | "read_chapter", args: object) {
    const script = `import json, sys, versions
try:
    args = json.load(sys.stdin)
    result = versions.${action}(**args)
    print(json.dumps(result, ensure_ascii=False))
except (ValueError, OSError) as error:
    print(json.dumps({"error": str(error)}, ensure_ascii=False))`;
    const result = JSON.parse(execFileSync("python3", ["-B", "-c", script], {
        cwd: skill + "scripts",
        input: JSON.stringify(args),
        encoding: "utf8",
    }));
    if (result.error) throw new Error(result.error);
    return result;
}

function response(text: string, details: Record<string, unknown> = {}) {
    return { content: [{ type: "text" as const, text }], details };
}

function recordLine(text?: string) {
    return text?.trim().replace(/\s*[\r\n]+\s*/g, "；");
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
    let prompt = "";
    let batch: Batch | undefined;

    function reset() {
        draft = undefined;
        batch = undefined;
        prompt = "";
    }
    pi.on("session_start", reset);
    pi.on("session_tree", reset);
    // 同一会话的压缩只改变消息历史，仍按原范围和版本核对内存中的待审稿。
    pi.on("context", chapterContext);
    pi.on("message_start", ({ message }) => {
        if (message.role !== "user") return;
        // 等用户消息实际进入对话时再切换范围，兼顾写作中插入的暂停和后续指令。
        prompt = contentText(message.content, "").trim();
        if (batch && batch.phase !== "done" && batch.phase !== "review" && /^继续[。！!.]*$/.test(prompt)) {
            prompt = "";
            batch.phase = "writing";
        }
    });
    // 同一轮续写只经 save 同步正文和断点。新任务和全篇审读沿用宿主工具，草稿期间放行只读 bash 查证。
    pi.on("tool_call", event => {
        if (prompt || !batch || batch.phase === "review") return;
        if (!["edit", "write", "bash", "powershell"].includes(event.toolName)) return;
        if (batch.phase === "held") return { block: true, reason: "草稿待核，已暂停保存。", terminate: true };
        if (batch.phase !== "done" && event.toolName === "bash"
            && isReadOnlyBash((event.input as { command?: unknown } | undefined)?.command)) {
            return;
        }
        const reason = batch.phase === "done"
            ? "本次续写已完成。按保存回执汇报，遗留疑点列为待核。"
            : "草稿全文见上次返回，仅在内存中。补读前文用 fiction_chapter 的 read 指定章号，修改和保存用 revise、save。";
        return { block: true, reason };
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
        promptSnippet: "续写小说，自动选作取材、执笔、审稿，主编按编号保存",
        description: "分章续写。draft 自动取下一章材料、执笔、计数、独立审稿。read 按章补读前文。主编核实后用 save 保存，确需修改时用 revise 退修复审。",
        promptGuidelines: [
            "续写已有小说时直接调用 fiction_chapter 的 draft，自动选作并提取本章材料。查原文用 read 指定章号，查接续用 state.md，旧稿接续在 outline.md。",
            "fiction_chapter 每次只处理一章。按保存回执确认本次剩余章数，达到范围后立即汇报。",
        ],
        executionMode: "sequential",
        parameters: Type.Object({
            action: Type.Enum(["draft", "read", "revise", "save"], { type: "string" }),
            name: Type.Optional(Type.String({ description: "draft 或 read 时传作品目录名。续写中可省略。" })),
            chapter: Type.Optional(Type.Integer({ minimum: 1, description: "read 时必填已写章号。" })),
            offset: Type.Optional(Type.Integer({ minimum: 0, description: "read 时续读同章的字符下标。" })),
            request: Type.Optional(Type.String({ description: "本章特殊要求，或 revise 时的具体修法。" })),
            id: Type.Optional(Type.String({ description: "revise 和 save 必填最新草稿编号。" })),
            state: Type.Optional(Type.String({ description: "保存时可填一行章末事实，附第N章「短原句」。省略字段名前缀。" })),
            clues: Type.Optional(Type.String({ description: "伏笔变化时填一行，分号分隔，省略字段名前缀。「」仅引用已写正文，后续计划用概述。" })),
        }),
        async execute(_id, args, signal, update, ctx) {
            signal?.throwIfAborted();
            if (args.action === "read") {
                const name = args.name ?? batch?.name;
                if (!name || !args.chapter) throw new Error("请指定作品名和已写章号。");
                const page = manuscript("read_chapter", { name, chapter: args.chapter, offset: args.offset });
                const label = "《" + name + "》第" + args.chapter + "章 · " + page.path;
                const next = page.next === null ? "" : "\n本章有后文，续读传 offset=" + page.next + "。";
                return response(label + "\n" + page.text + next, {
                    draftGroup: !prompt && draft?.chapter.name === name ? draft.group : undefined,
                    summary: "已补读 " + label,
                });
            }
            if (/^(?:先)?(?:暂停|停一下|查进度|查看进度)[。！!.？?]*$/.test(prompt)) {
                return response("当前暂停写作。查进度请用 versions.list_works()。");
            }
            const current = prompt ? undefined : batch;
            const previous = prompt && args.action === "draft" ? undefined : draft;
            if (args.action !== "draft" && (!previous || previous.id !== args.id)) {
                throw new Error("草稿编号失效，请核对本会话最新草稿和磁盘进度。");
            }
            if (args.action !== "draft" && args.name && args.name !== previous?.chapter.name) {
                throw new Error("作品名与草稿不符，请核对。");
            }
            if (current?.phase === "held") {
                return { ...response("本章已退修一次，仍有待核问题。本轮到此为止，草稿仅保留在当前会话。"), terminate: true };
            }
            if (current?.phase === "done" || current?.phase === "review") {
                return response("本次续写已完成。请停止派稿，按上次保存回执处理。");
            }
            if (current && args.name && args.name !== current.name) {
                throw new Error("本次续写已选定《" + current.name + "》，请核对作品。");
            }
            const reused = Boolean(current && previous && args.action !== "draft");
            const chapter: Chapter = reused ? previous!.chapter :
                manuscript("chapter_packet", { name: current?.name ?? args.name ?? previous?.chapter.name, request: prompt });
            if (args.action !== "draft" && chapter.version !== previous?.chapter.version) {
                draft = undefined;
                throw new Error("正文或大纲已变化，请重新核对。");
            }
            if (args.action === "revise" && reused) {
                const disk = manuscript("work_version", { name: chapter.name });
                if (disk !== previous?.chapter.version) {
                    draft = undefined;
                    throw new Error("正文或大纲已变化，请重新核对。");
                }
            }
            // 仅在首次取材时确定截止章。退修、保存失败、再次取材都沿用该范围。
            batch = current ?? { id: randomUUID(), name: chapter.name, stop: chapter.stop, saved: 0, added: 0, phase: "writing" };
            prompt = "";
            draft = previous;
            if (batch.stop !== null && chapter.number > batch.stop) {
                batch.phase = "done";
                return response("已到本次指定的第" + batch.stop + "章。请停止派稿，核对进度并汇报。");
            }
            if (args.action === "save" && previous) {
                let receipt;
                try {
                    receipt = manuscript("append_chapter", {
                        name: chapter.name, expected_version: chapter.version,
                        chapter: previous.text, state: recordLine(args.state), clues: recordLine(args.clues),
                    });
                } catch (error) {
                    if (error instanceof Error && error.message.includes("正文或大纲已变化")) {
                        draft = undefined;
                    }
                    throw error;
                }
                draft = undefined;
                batch.phase = "writing";
                batch.saved++;
                batch.added += receipt.added;
                const progress = "本章已保存，本次共保存 " + batch.saved + " 章，新增 " + batch.added + " 字。";
                let next = "请按作者指定范围判断是否继续。";
                if (receipt.next === null) {
                    batch.phase = "review";
                    next = "已至大纲末章，停止派稿，按写作规则审读。";
                } else if (receipt.chapter === batch.stop) {
                    batch.phase = "done";
                    next = "本次续写已完成，停止派稿，立即按回执汇报。遗留问题列为待核。";
                } else if (batch.stop !== null) {
                    next = "本次还剩 " + (batch.stop - receipt.chapter) + " 章，继续 draft。";
                }
                // 完整末句保存在接续记录中，长句只在回执中显示末尾。
                if (receipt.last.length > 80) receipt.last = "…" + receipt.last.slice(-80);
                return response(progress + next + "\n" + JSON.stringify(receipt), {
                    savedGroup: previous.group, batchId: batch.id,
                    keep: Boolean(receipt.warnings.length || receipt.backup),
                });
            }

            if (args.action === "draft" && previous?.chapter.version === chapter.version) {
                return response(previous.reviewText, {
                    id: previous.id, draftGroup: previous.group, summary: "已复核第" + chapter.number + "章草稿。",
                });
            }
            const revision = args.action === "revise" ? previous : undefined;
            if (revision && !args.request?.trim()) throw new Error("请指出需修订的原句和修法。");
            if (revision && batch.phase === "revised") {
                batch.phase = "held";
                return response("本章已退修一次，主编仍要求修改。已暂停保存，草稿 " + revision.id +
                    " 在当前会话中。请直接汇报待解决的问题和最后保存的进度。作者说“继续”可再修一轮。");
            }
            const request = revision?.request ?? args.request ?? "";
            const heading = "## 第" + chapter.number + "章 章名";
            const originalHeading = revision?.text.match(/^## [^\r\n]+/)?.[0];
            const brief = chapter.material + "\n作者本章要求：" + request;
            const rewrite = revision ? "\n原稿实测 " + revision.length + " 字：\n" + revision.text +
                "\n按以下意见修订，遵守大纲的停点和作者指定篇幅：\n" + args.request : "";
            const writerRule = revision
                ? "\n只返回这一章，保留原标题「" + (originalHeading ?? heading) + "」（除非修订意见明确要求改标题），另起段写正文。"
                : "\n只返回这一章，以「" + heading + "」开头，替换章名（大纲已定章名时沿用），另起段写正文。默认约 700 字（通常 600～850 字），作者另有要求从其约定。";
            update?.(response("执笔中 · 第" + chapter.number + "章"));
            const written = await delegate(ctx, "writer", brief + rewrite + writerRule, signal);
            const text = written.text;
            if (/^\s*(?:state|clues)\s*=/m.test(text)) throw new Error("执笔稿夹带接续参数，请重新派稿。");
            const check = manuscript("preview_chapter", {
                name: chapter.name, expected_version: chapter.version, chapter: text,
            });
            update?.(response("独立审稿中 · 实测 " + check.added + " 字"));
            const reviewed = await delegate(ctx, "reviewer", "待审正文：\n" + text + "\n核对材料：\n" + brief +
                "\n本章实测 " + check.added + " 字。只报有原句依据的情节矛盾或偏离停点之处，限 150 字，无则答通过。", signal);
            const review = reviewed.text;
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
                "先核实计划中的数量、位置、交接和停点，符合要求才用 save 和本次 id 保存。" + (revision
                    ? "已经退修一轮。仍有关键矛盾时暂停并说明。"
                    : "退修时以本章计划和作者要求为准，合并确证的问题一次 revise。"),
            ].join("\n");
            draft = { id, group: revision?.group ?? randomUUID(), chapter, request, text, length: check.added, reviewText };
            batch.phase = revision ? "revised" : "writing";
            return response(reviewText, {
                id,
                draftGroup: draft.group,
                keep: review !== "通过",
                summary: "《" + chapter.name + "》第" + chapter.number + "章" + (revision ? "退修稿" : "初稿") +
                    "已审，见保存回执。" + (review === "通过" ? "" : review.slice(0, 180)),
                chapter: chapter.number,
                length: check.added,
                subagents: [written.meta, reviewed.meta],
            });
        },
    });
}
