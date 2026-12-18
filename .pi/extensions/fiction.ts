import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { Agent } from "@earendil-works/pi-agent-core";
import { contentText } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const skill = fileURLToPath(new URL("../../.agents/skills/write-fiction/", import.meta.url));
const roles = ["planner", "writer", "reviewer"] as const;
type Role = (typeof roles)[number];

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
    chapter: Chapter;
    request: string;
    text: string;
    length: number;
}

interface Batch {
    name: string;
    stop: number | null;
    saved: number;
    added: number;
    phase: "writing" | "revised" | "held" | "done" | "review";
}

// 每次新建无工具的 Pi Agent，只传本次任务。沿用主会话的模型、路由与推理档位。
async function delegate(ctx: ExtensionContext, role: Role, task: string, signal?: AbortSignal) {
    if (!ctx.model) throw new Error("请先在 Pi 中选择模型。");
    signal?.throwIfAborted();
    const instructions = readFileSync(skill + "agents/fiction-" + role + ".md", "utf8");
    const agent = new Agent({
        initialState: {
            model: ctx.model,
            thinkingLevel: ctx.thinkingLevel,
            tools: [],
            systemPrompt: instructions.replace(/^---\r?\n[\s\S]*?\r?\n---\s*/, ""),
        },
        streamFn: ctx.modelRegistry.streamSimple.bind(ctx.modelRegistry),
    });
    const abort = () => agent.abort();
    signal?.addEventListener("abort", abort, { once: true });
    try {
        await agent.prompt(task);
        signal?.throwIfAborted();
        const reply = agent.state.messages.at(-1);
        if (reply?.role !== "assistant" || reply.stopReason !== "stop") {
            throw new Error(role + " 未完整交稿，请核对模型响应。" + (agent.state.errorMessage ?? ""));
        }
        const text = contentText(reply.content, "").trim();
        if (!text) throw new Error(role + " 交稿为空。");
        return text;
    } finally {
        signal?.removeEventListener("abort", abort);
    }
}

// 稿件只经标准输入传递。校验和保存共用项目原有的 Python 规则。
function manuscript(action: "chapter_packet" | "preview_chapter" | "append_chapter", args: object) {
    const script = `import json, sys, versions
try:
    result = versions.${action}(**json.load(sys.stdin))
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

function response(text: string) {
    return { content: [{ type: "text" as const, text }], details: {} };
}

function recordLine(text?: string) {
    return text?.trim().replace(/\s*[\r\n]+\s*/g, "；");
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
    pi.on("message_start", ({ message }) => {
        if (message.role !== "user") return;
        // 等用户消息实际进入对话时再切换范围，兼顾写作中插入的暂停和后续指令。
        prompt = contentText(message.content, "").trim();
        if (batch && batch.phase !== "done" && batch.phase !== "review" && /^继续[。！!.]*$/.test(prompt)) {
            prompt = "";
            batch.phase = "writing";
        }
    });
    // 同一轮续写只经 save 同步正文和断点。新任务和全篇审读沿用宿主工具。
    pi.on("tool_call", event => {
        if (prompt || !batch || batch.phase === "review") return;
        if (!["edit", "write", "bash", "powershell"].includes(event.toolName)) return;
        if (batch.phase === "held") return { block: true, reason: "草稿待核，已暂停保存。", terminate: true };
        const reason = batch.phase === "done"
            ? "本次续写已完成。按保存回执汇报，遗留疑点列为待核。"
            : "草稿全文见上次返回，仅在内存中。查大纲用 read manuscripts/" + batch.name +
                "/outline.md。修改和保存用 fiction_chapter 的 revise、save。";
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
            return response(await delegate(ctx, role, task, signal));
        },
    });

    pi.registerTool({
        name: "fiction_chapter",
        label: "小说分章",
        promptSnippet: "续写小说，自动选作取材、执笔、审稿，主编按编号保存",
        description: "分章续写。draft 自动取下一章材料、执笔、计数、独立审稿。主编核实后用 save 保存，确需修改时用 revise 退修复审。",
        promptGuidelines: [
            "续写已有小说时直接调用 fiction_chapter 的 draft。它会自动选择唯一作品、读取大纲和章尾。省去前置的 bash 和 read。",
            "fiction_chapter 每次只处理一章。按保存回执确认本次剩余章数，达到范围后立即汇报。",
        ],
        executionMode: "sequential",
        parameters: Type.Object({
            action: Type.Enum(["draft", "revise", "save"], { type: "string" }),
            name: Type.Optional(Type.String({ description: "draft 时传作品目录名。唯一作品可省略。" })),
            request: Type.Optional(Type.String({ description: "本章特殊要求，或 revise 时的具体修法。" })),
            id: Type.Optional(Type.String({ description: "revise 和 save 必填最新草稿编号。" })),
            state: Type.Optional(Type.String({ description: "保存时可填一行章末事实，附第N章「短原句」。省略字段名前缀。" })),
            clues: Type.Optional(Type.String({ description: "伏笔变化时填一行，分号分隔，省略字段名前缀。「」仅引用已写正文，后续计划用概述。" })),
        }),
        async execute(_id, args, signal, update, ctx) {
            signal?.throwIfAborted();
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
            const chapter: Chapter = current && previous && args.action !== "draft" ? previous.chapter :
                manuscript("chapter_packet", { name: current?.name ?? args.name ?? previous?.chapter.name, request: prompt });
            if (args.action !== "draft" && chapter.version !== previous?.chapter.version) {
                throw new Error("正文或大纲已变化，请重新核对。");
            }
            // 仅在首次取材时确定截止章。退修、保存失败、再次取材都沿用该范围。
            batch = current ?? { name: chapter.name, stop: chapter.stop, saved: 0, added: 0, phase: "writing" };
            prompt = "";
            draft = previous;
            if (batch.stop !== null && chapter.number > batch.stop) {
                batch.phase = "done";
                return response("已到本次指定的第" + batch.stop + "章。请停止派稿，核对进度并汇报。");
            }
            if (args.action === "save" && previous) {
                const receipt = manuscript("append_chapter", {
                    name: chapter.name, expected_version: chapter.version,
                    chapter: previous.text, state: recordLine(args.state), clues: recordLine(args.clues),
                });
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
                return response(progress + next + "\n" + JSON.stringify(receipt));
            }

            if (args.action === "draft" && previous?.chapter.version === chapter.version) {
                return response("已有待审定草稿 " + previous.id + "。请用 save 保存或用 revise 指定修改。");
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
            const brief = chapter.material + "\n作者本章要求：" + request;
            const rewrite = revision ? "\n原稿实测 " + revision.length + " 字：\n" + revision.text +
                "\n按以下意见修订，遵守大纲的停点和作者指定篇幅：\n" + args.request : "";
            update?.(response("执笔中 · 第" + chapter.number + "章"));
            const text = await delegate(ctx, "writer", brief + rewrite +
                "\n只返回这一章，以「" + heading + "」开头，替换章名，另起段写正文。", signal);
            if (/^\s*(?:state|clues)\s*=/m.test(text)) throw new Error("执笔稿夹带接续参数，请重新派稿。");
            const check = manuscript("preview_chapter", {
                name: chapter.name, expected_version: chapter.version, chapter: text,
            });
            update?.(response("独立审稿中 · 实测 " + check.added + " 字"));
            const review = await delegate(ctx, "reviewer", "待审正文：\n" + text + "\n核对材料：\n" + brief +
                "\n本章实测 " + check.added + " 字。只报有原句依据的情节矛盾或偏离停点之处，限 150 字，无则答通过。", signal);
            draft = { id: randomUUID().slice(0, 8), chapter, request, text, length: check.added };
            batch.phase = revision ? "revised" : "writing";
            return response([
                "《" + chapter.name + "》草稿 id=" + draft.id + "，实测 " + check.added + " 字。尚未保存。",
                "草稿仅在内存中，直接核对下文全文。需要补读大纲时用 read manuscripts/" + chapter.name + "/outline.md。",
                ...(chapter.plan ? ["本章计划", chapter.plan] : []),
                ...(chapter.following ? ["留给下一章", chapter.following] : []),
                text, ...check.warnings, "独立审稿意见", review,
                "先核实计划中的数量、位置、交接和停点，符合要求才用 save 和本次 id 保存。" + (revision
                    ? "已经退修一轮。仍有关键矛盾时暂停并说明。"
                    : "退修时以本章计划和作者要求为准，合并确证的问题一次 revise。"),
            ].join("\n"));
        },
    });
}
