<div align="center">

# 中短篇小说

面向 [Pi](https://pi.dev) 的本地优先 AI 中短篇小说工作台

[![Pi 1.10.0](https://img.shields.io/badge/Pi-1.10.0-6D5DFB?style=flat-square)](https://pi.dev)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Markdown](https://img.shields.io/badge/Format-Markdown-1F2328?style=flat-square&logo=markdown&logoColor=white)](#作品目录与数据约定)
[![Local first](https://img.shields.io/badge/Data-Local--first-2EA043?style=flat-square)](#隐私与仓库范围)

**分章取材 · 独立审稿 · 连续续写 · 版本可恢复**

</div>

## 把长稿写作拆成可检查的工序

这个仓库把 Pi 变成一个分章创作的中短篇小说工作台。主编会话负责确定范围、调度写作、核实审稿意见和保存稿件；执笔与审稿在各自独立的上下文中工作；正文与连续性记录以 Markdown 留在本地。

- **分章存储**：正文按章独立存放，续写时按需读取相关章节，减少每轮反复装入整部小说的开销。
- **按需取材**：每章只提取设定、计划、现状、伏笔、相关摘要、上章结尾和至多两段关联原文。
- **独立审稿**：候选稿先经过本地结构、章号、字数统计和末句完整性校验，再由独立审稿子代理对照计划、事实与停点复核。
- **可验证连续性**：人物位置、物件和伏笔写入接续记录，新事实必须附章号和逐字引文；摘要绑定正文指纹。
- **安全落盘**：版本哈希、作品级互斥锁、原子替换、事务日志与快照共同保护写入。
- **可恢复流程**：审稿调用失败可重试，同一会话内暂停或压缩上下文后可继续处理当前稿。

## 系统架构

![系统架构：作者经由 Pi 主编调度 fiction_chapter，并将结果保存到本地作品库](docs/architecture.svg)

分章续写中，主编负责最终核实与保存。`fiction_chapter` 依次完成取材、执笔、本地校验和独立审稿；策划、执笔与审稿子代理只收到任务所需材料，不直接操作作品文件。

## 一章如何落盘

![单章流程：取材、执笔、校验、审稿、主编核实、定向退修与原子保存](docs/chapter-flow.svg)

- `draft` 和 `revise` 只生成内存候选，不修改作品文件。
- 自动续写通过 `save` 推进正文与断点，并按需写入摘要。
- 审稿子代理调用失败或响应截断时，会缓存内存候选；再次 `draft` 只重新审稿。
- 每轮退修后重新校验、独立审稿并由主编复核。确证的问题自动退修直至修好，轮次不限。主编验收并保存本章后才进入下一章。
- 独立审稿提出疑点时，直接调用 `save` 会被拦截。若主编逐条核实本轮意见均为误报，可在 `save` 的 `review_resolution` 中写明原文依据。核对说明保留在会话中，章节摘要只记录故事事实。

## 快速开始

### 1. 准备环境

需要 Git、Python 3.9+ 和 Pi；当前配置已在 Pi 1.10.0 验证。

```bash
curl -fsSL https://pi.dev/install.sh | sh
git clone https://github.com/yangfan000818-droid/fiction.git
cd fiction
pi --approve
```

macOS 和 Linux 可用上面的官方安装脚本，其他平台按 [Pi 官网](https://pi.dev) 的说明安装。启动后可在交互界面用 `/login` 连接模型提供商、用 `/model` 选择模型，也可以提前运行 `pi auth login <provider>`。`pi --approve` 会在本次运行中信任仓库里的项目扩展、技能和提示模板；如果新会话再次询问是否信任项目，按提示确认即可。

### 2. 开始一部新作

直接用自然语言给主编一段构想：

```text
我想写一部约 3 万字的中篇，主题是……请先拟纲。大纲确认后再开始逐章写。
```

主编会先派策划拟纲，核对章数、篇幅、伏笔和结局，再把计划写入 `manuscripts/<作品名>/`。确认大纲后，可以直接说：

```text
写到第六章
```

### 3. 续写或指定本章要求

```text
/chapter 雨停之前 第1章 以旧伞出现在车站收尾
```

`/chapter` 固定顺接一章，适合带一句明确的本章要求。需要连续写多章、指定终点或起止章时，直接用自然语言即可。

> [!TIP]
> 所有范围都从磁盘上的下一章开始，越序或超过计划章数的请求会被拒绝。每章保存后会返回实测字数、总字数、接续位置和校验提示。

## 自然语言入口

| 意图 | 示例 | 行为 |
| --- | --- | --- |
| 写一章 | `继续写`、`下一章` | 从当前断点续写一章 |
| 写多章 | `再写三章`、`写第1章和第2章` | 按章号顺序逐章完成并保存 |
| 指定终点 | `写到第六章`、`写到结局` | 一直写到指定章或大纲末章 |
| 本章要求 | `/chapter 作品名 以旧伞收尾` | 只写一章，并附上本次要求 |
| 查进度 | `查一下进度` | 只读汇总作品、字数、章号和状态 |
| 只读讨论 | `只讨论结局`、`审稿一下第2章` | 不修改文件 |
| 暂停 | `暂停，先保留草稿` | 同一会话内保留当前草稿，不落盘 |
| 恢复 | `继续` | 承接同一会话暂停时保留的草稿与范围 |

自然语言范围支持中文数字、否定范围和“结局”等表达。重载会话或换一个会话后，从最近一次成功保存的章节接手。

## 作品目录与数据约定

分章作品保存在 `manuscripts/<作品名>/`：

```text
manuscripts/
└── 雨停之前/
    ├── outline.md        # 大纲、计划章数、逐章行动与停点
    ├── state.md          # 断点、现状、伏笔、下一场
    ├── summaries.md      # 每章摘要及对应正文指纹
    ├── chapters/
    │   ├── 001-旧伞.md
    │   └── 002-车站.md
    ├── story.md          # 合订本，末章或显式导出后生成
    └── .history/
        ├── *.json        # 带内容哈希的快照
        └── .pending      # 写入中断时保留的事务日志
```

| 文件 | 作用 |
| --- | --- |
| `outline.md` | 作品设定、目标篇幅、计划章数、逐章计划和停点 |
| `state.md` | 断点与 `revision`、人物与物件现状、有效伏笔、下一场计划 |
| `summaries.md` | 每章最多 500 字的摘要，并记录该章正文指纹 |
| `chapters/001-章名.md` | 分章正文原件，文件名保留三位章号 |
| `story.md` | 由分章原件合成的合订本；末章保存时自动生成，也可提前导出 |
| `.history/` | 快照、恢复记录与未完成事务日志 |

> [!NOTE]
> 旧版只使用 `story.md` 和 `outline.md` 的作品可以继续使用，接续记录保留在 `outline.md` 末尾，无需强制迁移。

## 连续性如何保持

### 只给当前章必要的材料

`chapter_packet` 会按磁盘断点组装材料，包括作品设定、相关偏好、本章和下一章计划、现状、伏笔、相关章节摘要、上章结尾，以及最多两段与本章相关的原文。需要更多上下文时，主编再按章号或偏移量补读。

### 事实必须能回到原句

保存时可以把新事实写入 `state`，例如：

```text
人物｜张三：在书房（第2章「门在他身后合上」）；物件｜钥匙：在抽屉（第2章「钥匙还在最上层」）
```

每条新事实都要有对应章号和逐字引文。省略 `state` 会保留已有明确事实，也可以按类别或单个键清除过时内容。`clues` 用来记录仍有效的伏笔、来源和预计回收位置。

### 摘要跟着正文版本走

摘要写入 `summaries.md` 时会绑定该章正文指纹。摘要校验发现正文已改时，会暂停使用摘要并从取材中剔除，主编会收到核对提示；核对正文并更新摘要后可恢复使用。缺少摘要时仍可续写。

### 上下文压缩后仍可接手

分章续写会按作品保留最近两章普通保存回执。带警告或待核信息的回执、未保存稿、用户消息和其他工具记录继续保留；清理旧普通回执时，会成对移除对应的工具调用与结果，保持消息配对。上下文压缩不会丢掉内存草稿；重载或换会话后，主编从磁盘断点重新取材。

## 保存、并发与恢复

作品写入由 `.history/` 下的作品级锁保护，每次写入都核对初读的版本哈希。

1. `check` 读取完整作品版本，汇总结构、断点、引文、摘要和合订本问题。
2. `save` 使用取材时记录的版本，`sync` 显式携带 `expected_version`；版本变化时拒绝覆盖。
3. 写入前先记录 `.pending` 事务日志，再逐个原子替换文件并复核结果。
4. 进程中断后，读取会按日志呈现最后一次提交的视图，下一次写入前自动回滚未完成改动。
5. 需要保留人工版本或恢复旧稿时，使用 `.history/` 中的内容哈希快照；恢复前会先备份当前稿。

手工改稿后的推荐顺序是 `check` → 修正 `issues` 和 `citations` → 重新 `check` 取得最新 `version`；如有 `summary_issues`，先用 `versions.save_summary(name, chapter, summary, expected_version=version)` 更新摘要，再重新 `check` → 运行 `sync`。Pi 扩展目前没有 `save_summary` 操作，摘要更新直接调用 Python 脚本。

## `fiction_chapter` 操作一览

| 操作 | 用途 | 是否写入 |
| --- | --- | --- |
| `draft` | 取材、执笔、本地校验和独立审稿 | 否，候选仅在内存 |
| `read` | 按章号和 `offset` 补读已有正文 | 否 |
| `revise` | 带最新草稿编号定向退修 | 否，生成新候选 |
| `save` | 保存正文与接续，按需更新事实、伏笔和摘要 | 是 |
| `progress` | 查询作品、字数、章号和状态 | 否 |
| `check` | 核对结构、断点、引文、摘要和合订本 | 否 |
| `sync` | 手工改稿后显式同步断点与合订本 | 是，写入前备份 |

`draft` 支持 `start`、`stop`、`count`、`request` 和 `batch_request`。`request` 只约束本章，`batch_request` 随本次范围内每一章派发。`save` 默认增量更新 `state`，也可整体替换；`clues` 支持替换、合并或清除，并可附带本章 `summary`。

<details>
<summary>直接调用本地 Python 脚本</summary>

```bash
python3 -B - <<'PY'
import sys

sys.path.insert(0, ".agents/skills/write-fiction/scripts")
import versions

print(versions.list_works())
PY
```

`manuscript.py` 负责章节解析、范围判断、字数、引文、摘要与正文核对；`versions.py` 负责按章读取、取材、快照、加锁、事务恢复和合订本同步。完整的函数约定见[写作规则](.agents/skills/write-fiction/SKILL.md)。

</details>

## 仓库结构

| 路径 | 职责 |
| --- | --- |
| [`README.md`](README.md) | 项目说明、快速开始、操作约定与压测记录 |
| [`docs/`](docs/) | 自适应深浅主题的 SVG 流程图 |
| [`AGENTS.md`](AGENTS.md) | Pi 主编入口、调度规则、保存与交接约定 |
| [`.pi/extensions/fiction.ts`](.pi/extensions/fiction.ts) | 注册 `fiction_agent` 和 `fiction_chapter`，管理候选稿、审稿重试、暂停恢复与上下文裁剪 |
| [`.pi/prompts/chapter.md`](.pi/prompts/chapter.md) | `/chapter` 提示模板 |
| [`.agents/skills/write-fiction/SKILL.md`](.agents/skills/write-fiction/SKILL.md) | 完整写作、审稿、修改、保存与恢复规则 |
| [`.agents/skills/write-fiction/agents/`](.agents/skills/write-fiction/agents/) | 策划、执笔和审稿的独立提示 |
| [`.agents/skills/write-fiction/scripts/manuscript.py`](.agents/skills/write-fiction/scripts/manuscript.py) | 章节范围、计划、正文、事实和摘要校验 |
| [`.agents/skills/write-fiction/scripts/versions.py`](.agents/skills/write-fiction/scripts/versions.py) | 分章存储、快照、锁、事务恢复与合订本同步 |

## 本地压测记录

以下为维护者在合成稿件上的一次本地压力测试记录。消息与字符数来自同一组上下文精简前后的对照；仓库目前未配置 CI，也未包含压测脚本或固定基线提交。

| 场景 | 结果 |
| --- | --- |
| 30 次单章续写 | 主编末次请求从 180 条消息降到 68 条；累计可见文本从 330,977 字符降到 85,055 字符，减少约 74% |
| 100 章合成稿件 | 110 次执笔或退修、100 次保存、20 次补读、4 次错误引文拦截；最终合订 75,810 字且逐字一致；主编末次请求 22 条消息 |
| 并发与事务恢复 | 10 轮、每轮 10 个并发写入进程通过互斥与版本校验；9 个普通事务和 11 个带摘要事务的强制退出恢复点通过 |
| Pi 集成 | TypeScript strict、RPC 上下文压缩恢复、`/chapter`、暂停恢复与上下文裁剪测试通过 |

这些数字用于说明当前实现的机制效果，不代表所有模型、稿件长度和运行环境下的固定性能。

## 隐私与仓库范围

- `.gitignore` 默认忽略 `manuscripts/` 和 `preferences.md`，真实作品与个人偏好不会随仓库提交。
- 仓库只包含写作系统、扩展、脚本和提示规则，不包含真实稿件、模型密钥或本机路径。
- 模型调用会把当前任务所需材料发送到你配置的 Pi 模型提供商；作品文件保存在本地，校验、同步和恢复由本仓库脚本完成。

## 进一步阅读

- [主编调度规则](AGENTS.md)
- [完整写作规则](.agents/skills/write-fiction/SKILL.md)
- [构思与场景](.agents/skills/write-fiction/references/writing.md)
- [文风与对白](.agents/skills/write-fiction/references/style.md)
- [审稿与修订](.agents/skills/write-fiction/references/review.md)
