"""供写作 Agent 核对 Markdown 正文和定位接续位置。"""

import hashlib
import re
from itertools import groupby
from statistics import median_high


_NUMERAL = r"(?:[0-9]{1,3}|[零一二两三四五六七八九十百]{1,5})"
_CHAPTER_LABEL = rf"第\s*{_NUMERAL}\s*章|Chapter\s+\d+\b"


def _chapter_number(title):
    match = re.match(r"^(?:第\s*(\d+)\s*章|Chapter\s+(\d+)\b)", title, re.I)
    if match:
        return int(match.group(1) or match.group(2))
    digits = "一二三四五六七八九"
    match = re.match(
        rf"^第\s*(?:([{digits}])百)?(?:([{digits}]?)十|(零))?([{digits}]?)\s*章",
        title.replace("两", "二"),
    )
    if not match:
        return None
    hundreds, tens, zero, units = match.groups()
    if zero and not (hundreds and units):
        return None
    value = digits.index(units) + 1 if units else 0
    if hundreds and units and tens is None and not zero:
        value *= 10  # “一百二章”与“一百零二章”分别为 120、102 章。
    if tens is not None:
        value += (digits.index(tens) + 1 if tens else 1) * 10
    if hundreds:
        value += (digits.index(hundreds) + 1) * 100
    return value or None


def chapter_filename(number, chapter):
    """从已验收的标题取文件名，保留正文中的原始标题。"""
    heading = chapter.splitlines()[0][3:].strip()
    caption = re.sub(rf"^(?:{_CHAPTER_LABEL})\s*[：:]?", "", heading, flags=re.I)
    caption = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", caption).strip(" .-")[:50].rstrip(" .")
    return f"{number:03d}-{caption}.md" if caption else f"{number:03d}.md"


_SCOPE_ACTION = r"(?:写|续|顺接|往后|再来)"


def chapter_scope(request, first=1):
    """只从写作指令提取范围，剧情中的章号和结局不改变截止章。"""
    scope = {"start": None, "stop": None, "explicit": False, "chapters": None}
    text = re.sub(r"《[^》\n]*》|\s+", "", request or "").replace("两", "二")
    if re.match(r"^/chapter(?:\s|$)", (request or "").strip()) or text.startswith("按AGENTS.md担任主编，顺接一章"):
        return dict(scope, stop=first, explicit=True)
    text = re.sub(r"(?:不要|不用|不必|无需|不需要|不能|别|勿|不)(?:再)?(?:继续)?(?:写|续)[^，,。；;！!]*", "", text)
    number = rf"({_NUMERAL})"

    def parse(token):
        value = _chapter_number(f"第{token}章")
        if not value:
            raise ValueError("请使用正整数章号。")
        return value

    span = re.search(rf"(?:{_SCOPE_ACTION}|从|^)第?{number}章?(?:到|至|写到|写至|[-~～—])第?{number}章", text)
    if span:
        return dict(scope, start=parse(span[1]), stop=parse(span[2]), explicit=True)
    listed = re.search(rf"{_SCOPE_ACTION}(第{_NUMERAL}章?(?:[、和及与,，]第?{_NUMERAL}章?)*)(?<=章)", text)
    if listed:
        chapters = [parse(token) for token in re.findall(_NUMERAL, listed[1])]
        return dict(scope, start=chapters[0], stop=chapters[-1], chapters=chapters, explicit=True)
    count = re.search(rf"{_SCOPE_ACTION}(?:接下来的?|后面?|下)?{number}章", text)
    if count:
        return dict(scope, stop=first + parse(count[1]) - 1, explicit=True)
    target = re.search(rf"(?:写完|写到|写至|(?:^|继续|接着|写)[，,]*(?:直到|直至|到|至))第?{number}章", text)
    if target:
        return dict(scope, stop=parse(target[1]), explicit=True)
    done_target = re.search(rf"(?:把|将)?({_CHAPTER_LABEL})(?:给)?写完", text)
    if done_target:
        value = _chapter_number(done_target[1])
        if not value:
            raise ValueError("请使用正整数章号。")
        return dict(scope, stop=value, explicit=True)
    whole = (
        r"(?:整本(?:书|小说)?|整部(?:书|小说)?|整篇(?:文章|小说|故事)?|"
        r"全书|全篇|全文|这本书?|这篇(?:文章|小说|故事)?|故事|小说|"
        r"全部(?:章节?)?|所有章节?|剩(?:下|余)的?)"
    )
    if re.search(
        rf"写到结局|写至结局|直到结局|写到底|写到(?:最后|终章)|"
        rf"(?:把|将){whole}(?:都)?写完|写完{whole}|(?:全部|全都|都)写完|"
        rf"写(?:全篇|全文|整篇|剩余|剩下)|(?:剩余|剩下).*写|"
        r"^(?:继续|接着|帮我|请)?写完(?:吧|了)?[。.!！]*$",
        text,
    ):
        return dict(scope, explicit=True)
    if re.search(r"下一章|下章|继续写|接着写|续写|只要一章", text) or re.fullmatch(r"继续[。！!.]*", text):
        return dict(scope, stop=first, explicit=True)
    return scope


def chapter_limit(request, first):
    """把作者本次明确指定的续写范围换算成末章。其他表述交给主编判断。"""
    return chapter_scope(request, first)["stop"]


def _markdown(text, issues, warnings):
    """按项目的 Markdown 约定提取章节标题与正文，先排除非正文中的伪标题。"""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    header = re.match(r"\A---[ \t]*\n(.*?)^(?:---|\.\.\.)[ \t]*$", text, re.M | re.S)
    if header and re.search(r"^[^#\s:][^:\n]*:(?:\s|$)", header[1], re.M):
        text = "\n" * header[0].count("\n") + text[header.end():]
    lines = []
    fence = None
    in_comment = False
    for number, line in enumerate(text.split("\n"), 1):
        stripped = line.strip()
        if fence:
            if len(stripped) >= len(fence) and not stripped.strip(fence[0]):
                fence = None
            continue
        marker = re.match(r"^(`{3,}|~{3,})", stripped)
        if marker and not in_comment:
            fence = marker.group()
            fence_line = number
            continue
        visible = []
        while in_comment or "<!--" in stripped:
            if not in_comment:
                prefix, _, stripped = stripped.partition("<!--")
                visible.append(prefix)
            note, closing, stripped = stripped.partition("-->")
            if _NOTE_IN_COMMENT.search(note):
                warnings.append(f"第 {number} 行的注释可能有遗留事项「{note.strip()[:36]}」。")
            in_comment = not closing
            if in_comment:
                break
        stripped = ("".join(visible) + stripped).strip()
        if re.match(r"^(?:#|#{3,6})(?:\s|$)", stripped):
            continue
        lines.append(stripped)
    if fence:
        issues.append(f"第 {fence_line} 行的代码围栏未闭合，后续内容未计入正文。")
    if in_comment:
        issues.append("稿件注释未闭合，后续内容未计入正文。")
    return re.sub(r"(?m)^(?:（(?:全文)?完）|\((?:全文)?完\)|【(?:全文)?完】)\s*\Z", "", "\n".join(lines))


_DIVIDER = re.compile(r"^(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$", re.M)
_INTRO = r"序章|序言|序幕|楔子|引子|Prologue"
_EXTRA_NAMES = rf"{_INTRO}|尾声|终章|终曲|后记|番外|Epilogue"
_EXTRA = re.compile(rf"^(?:{_EXTRA_NAMES})(?!\w)", re.I)


def _chapters(markdown, expected, issues):
    sections = re.split(r"(?m)^##(?:[ \t]+([^\n]*))?$", markdown)
    preface = _DIVIDER.sub("", sections[0]).strip()
    chapters = list(zip(sections[1::2], sections[2::2]))
    single = expected in (1, None) and all(_EXTRA.match(title or "") for title, _ in chapters)
    if preface:
        if not single:
            issues.append("首章前有独立文字，请另核对引子或缺失的章名。")
        chapters.insert(0, ("第1章" if single else "引子", preface))
    elif single and chapters:
        # 单篇可用序章后的第一条分隔线引出正文，其余分隔线仍为场景切换。
        title, body = chapters[0]
        if re.match(rf"^(?:{_INTRO})(?!\w)", title, re.I):
            parts = _DIVIDER.split(body, maxsplit=1)
            if len(parts) == 2 and all(_DIVIDER.sub("", part).strip() for part in parts):
                chapters[:1] = [(title, parts[0]), ("第1章", parts[1])]
    return chapters


def check_chapter_file(number, text, source=None):
    """一个分章文件只容纳一个可见章节，文件序号与正文章号须一致。"""
    suffix = f"（{source}）" if source else ""
    issues = []
    visible = _markdown(text, issues, []).strip()
    sections = _chapters(visible, None, issues)
    if issues or not visible.startswith("## ") or len(sections) != 1:
        raise ValueError(f"请核对序号 {number:03d} 的分章文件及标题{suffix}。")
    title = sections[0][0] or ""
    if not _EXTRA.match(title) and _chapter_number(title) != number:
        raise ValueError(f"文件序号 {number:03d} 与标题「{title}」不符{suffix}。")


def _plain_text(body):
    body = _DIVIDER.sub("", body)
    body = re.sub(r"^(?:>[ \t]*)+", "", body, flags=re.M)
    body = re.sub(r"!?\[([^\]\n]*)\]\([^)\n]*\)", r"\1", body)
    # 保留词内下划线和数字间的乘号。
    emphasis = r"((?<!\d)\*{1,3}|(?<![A-Za-z0-9])_{1,3}|~~)(?=\S)(.+?)(?<!\s)\1"
    return re.sub(emphasis, r"\2", body, flags=re.S).strip()


def _length(prose, language):
    if language == "en":
        return len(re.findall(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*", prose))
    return len(re.sub(r"\s", "", prose))


def _revision(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_total(total, target, draft, issues):
    if isinstance(target, int) and target > 0:
        if not draft and abs(total - target) * 10 > target:
            issues.append(f"全文实测 {total}，与目标 {target} 相差超过一成，请核对篇幅。")
    elif (isinstance(target, (tuple, list)) and len(target) == 2
          and all(isinstance(n, int) for n in target) and 0 < target[0] <= target[1]):
        if not draft and not target[0] <= total <= target[1]:
            issues.append(f"全文实测 {total}，超出指定范围 {target[0]} 至 {target[1]}。")
    else:
        raise ValueError("全文目标应为正整数或从小到大的篇幅区间。")


_NOTE = (
    r"(?:此处)?(?:待补(?![票偿办缴发贴考课签齐救助货款])(?:充|写)?|待写(?!入)|占位(?:符)?(?!\w)|"
    r"未完待续|(?:TODO|TBD)(?![a-z]))"
)
_NOTE_IN_COMMENT = re.compile(_NOTE, re.I)
_PLACEHOLDER = re.compile(
    rf"[【（［\[(][ \t]*{_NOTE}[^】）］\])\n]*[】）］\])]|"
    rf"^(?:(?:标题|章名)[：: ]*)?{_NOTE}(?:标题|章名|人物|对白|段落|场景|结尾)?"
    rf"(?:[：:].*|[。.…]*)$", re.I | re.M
)
_WRITING_NOTE = re.compile(
    r"^(?:以上[是为]|以下[是为]|下面是)(?:本章|这章|第.{1,6}章|小说|故事|正文|按.{1,20}要求)|"
    r"^(?:是否需要我|需要我继续|如果你(?:愿意|需要)[，, ]*我可以|作为(?:一个)?AI|"
    r"下一章(?:将写|将会|我会)|本章(?:共计|字数)|(?:全文|正文)共[约计]?\s*\d+\s*字)"
)
_PUNCTUATION = r"""[。！？…!?.]+[’”」』）》】)'"]*"""
_SENTENCE_END = re.compile(_PUNCTUATION + r"\s*")
_FINAL_STOP = re.compile(_PUNCTUATION + r"$")
_PROSE_REFERENCE = re.compile(rf"{_CHAPTER_LABEL}|[A-Za-z]{{2,}}")


def _reference_warnings(prose, label):
    """章号和外文可能是有意为之，只提示每章前三处供作者核对。"""
    for index, match in enumerate(_PROSE_REFERENCE.finditer(prose)):
        if index == 3:
            break
        excerpt = prose[max(0, match.start() - 8):match.end() + 8].strip()
        yield f"{label} 请核对正文中的章号或外文「{excerpt}」。"


def _check_prose(prose, label, paragraphs, warnings):
    """保留可疑文字供回读。长段重复两次、短句重复四次时各提醒一次。"""
    for index, line in enumerate(prose.splitlines(), 1):
        if _WRITING_NOTE.match(line):
            warnings.append(f"{label} 疑似混入写作说明「{line[:36]}」。")
        content = " ".join(line.split())
        if len(content) < 2:
            continue
        location = f"{label} 正文第 {index} 行"
        first, times = paragraphs.get(content, (location, 0))
        times += 1
        paragraphs[content] = (first, times)
        threshold = 2 if len(content) >= 40 else 4
        if times == threshold:
            warnings.append(f"{location} 与 {first} 段落重复，请核对「{content[:24]}」。")
        if times > 1:
            continue
        for sentence, copies in groupby(_SENTENCE_END.split(content)):
            if len(sentence) >= 2 and sum(1 for _ in copies) >= 4:
                warnings.append(f"{location} 有连续重复的句子，请核对「{sentence[:24]}」。")
                break
    punctuation = re.sub(r"(?<=[A-Za-z])’(?=[A-Za-z])", "'", prose)
    for left, right in ("“”", "‘’", "「」", "『』", "（）", "《》"):
        if punctuation.count(left) != punctuation.count(right):
            warnings.append(f"{label} 的 {left}{right} 数量不匹配，请核对标点。")


def _point(kind, number=None, anchor=""):
    return {"kind": kind, "number": number, "anchor": anchor}


def _check_placeholders(title, prose, number, incomplete, issues):
    caption = re.sub(r"^(?:第\s*\S+?\s*章|Chapter\s+\d+)[\s：:]*", "", title, flags=re.I)
    title_note = _PLACEHOLDER.search(caption)
    notes = list(_PLACEHOLDER.finditer(prose))
    if title_note or notes:
        issues.append(f"{title} 含有待补内容。")
    if title_note:
        incomplete.append(_point("title", number, title))
    if not notes:
        return prose, False
    for note in notes:
        start = max(0, note.start() - 24)
        incomplete.append(_point("placeholder", number, prose[start:note.end() + 24]))
    rest = prose[notes[-1].end():]
    return _PLACEHOLDER.sub("", prose).strip(), not any(c.isalnum() for c in rest)


def _check_progress(numbers, expected, draft, issues):
    planned = list(range(1, expected + 1))
    present = set(planned).intersection(numbers)
    last = max(present, default=0) if draft else expected
    missing = sorted(set(planned[:last]) - present)
    if numbers != planned[:last]:
        issues.append(f"计划第 1 至 {expected} 章，实际章号为 {numbers}，请核对缺章、重章或顺序。")
    return missing, planned[last:]


def inspect_story(text, expected, *, minimum=1, maximum=None, language="zh", target=None, draft=False):
    """expected 为计划章数，target 为全文约数或区间。草稿模式将后续待写章列入 pending。"""
    result, _ = _inspect_story(text, expected, language, draft, minimum=minimum, maximum=maximum, target=target)
    return result


def _inspect_story(text, expected, language, draft, *, minimum=1, maximum=None, target=None):
    """同时返回按原顺序排列的可见正文，供接续核对使用。"""
    if expected is None and not draft:
        raise ValueError("完稿检查需要计划章数。")
    if (expected is not None and expected < 1) or minimum < 1 or (maximum is not None and maximum < minimum):
        raise ValueError("请检查计划章数和单章篇幅范围。")
    if language not in ("zh", "en"):
        raise ValueError("计数方式应为 zh 或 en。")
    if not isinstance(draft, bool):
        raise ValueError("draft 应为布尔值。")

    issues = []
    warnings = []
    chapters = _chapters(_markdown(text, issues, warnings), expected, issues)
    known_plan = expected is not None
    if not known_plan:
        # 旧稿只检查已有章号之间的缺口，避免拿误写为章号的年份生成上千条待写提示。
        numbers = (_chapter_number(title or "") for title, _ in chapters)
        expected = max((n for n in numbers if n and n < 1000), default=1)

    check_structure = bool(issues) or "\ufffd" in text
    passages = []
    incomplete = []
    previous = 0
    chapter_tail = ""
    lengths = []
    numbers = []
    total = 0
    seen = {}
    paragraphs = {}
    for position, (heading, body) in enumerate(chapters, 1):
        title = (heading or "").strip()
        label = title or f"第 {position} 个章节"
        number = None
        extra = _EXTRA.match(title)
        if not extra:
            number = _chapter_number(title)
            numbers.append(number)
            if number is None:
                issues.append(f"第 {position} 个标题缺少可核对的章号，请对照大纲。")
            if number is None or not previous < number <= expected:
                check_structure = True
            else:
                for gap in range(previous + 1, number):
                    incomplete.append(_point("missing", gap, chapter_tail))
                previous = number

        prose, trailing_note = _check_placeholders(label, _plain_text(body), number, incomplete, issues)
        if passages:
            ending = passages[-1][1].rsplit("\n", 1)[-1]
            if len(ending) >= 12 and prose.startswith(ending):
                warnings.append(f"{label} 开头重复上一节末段，请核对「{ending[:36]}」。")
        passages.append((extra.group().lower() if extra else number, prose))
        count = _length(prose, language) if any(c.isalnum() for c in prose) else 0
        total += count
        tail = prose.rsplit("\n", 1)[-1][-64:]
        if not extra:
            chapter_tail = tail
            lengths.append(count)
            if count and (count < minimum or (maximum is not None and count > maximum)):
                issues.append(f"{label} 的实测篇幅为 {count}，超出指定范围。")
        if not count:
            issues.append(f"{label} 正文为空或仅含符号。")
            if not trailing_note:
                incomplete.append(_point("empty", number, label))
            continue
        content = " ".join(prose.split()) if language == "en" else "".join(prose.split())
        if content in seen:
            issues.append(f"{label} 与 {seen[content]} 整章重复。")
        seen[content] = label
        _check_prose(prose, label, paragraphs, warnings)
        if language == "zh" and not draft:
            warnings.extend(_reference_warnings(prose, label))
        if not trailing_note and not _FINAL_STOP.search(prose):
            warnings.append(f"{label} 末句可能截断，请回读「{prose[-24:]}」。")
            incomplete.append(_point("possible_cut", number, tail))

    typical = median_high([count for count in lengths if count]) if any(lengths) else 0
    for number, count in zip(numbers, lengths):
        if number and count and count * 5 < typical:
            warnings.append(f"第{number}章仅 {count}，相对其他章节偏短，请核对是否写完。")

    missing, pending = _check_progress(numbers, expected, draft, issues)
    if target is not None:
        _check_total(total, target, draft, issues)
    if "\ufffd" in text:
        issues.append("稿件中出现了损坏的字符。")
    if check_structure:
        resume = _point("check_structure")
    elif incomplete:
        resume = incomplete[0]
    elif known_plan and previous < expected:
        resume = _point("pending", previous + 1, chapter_tail)
    else:
        resume = None
    return {
        "revision": _revision(text),
        "numbers": numbers,
        "lengths": lengths,
        "total": total,
        "missing": missing,
        "pending": pending if known_plan else [],
        "incomplete": incomplete,
        "resume": resume,
        "issues": issues,
        "warnings": warnings,
    }, passages


def _plan_report(outline, expected=None):
    """按与取材相同的章号规则核对计划，单篇可以只写总章数。"""
    issues = []
    counts = set()
    entries = set()
    visible = _markdown(split_record(outline)[0], [], [])
    for raw in visible.splitlines():
        line = _plain_text(raw)
        count = re.match(r"^[ \t*-]*(计划(?:章数)?|全篇|全书)[ \t：:]*(.*)$", line)
        if count:
            match = re.match(rf"(单篇|不分章|{_NUMERAL})(?:[ \t]*章)?(?:$|[ \t（(，,；;。])", count[2])
            if match:
                value = match[1]
                number = 1 if value in ("单篇", "不分章") else _chapter_number(f"第{value}章")
                if number:
                    counts.add(number)
                    continue
            if count[1] == "计划章数":
                issues.append(f"计划章数无法识别或为空：「{line.strip()[:40]}」。")
            continue
        title = line.lstrip(" \t#*-")
        label = re.match(_CHAPTER_LABEL, title, re.I)
        if not label:
            continue
        number = _chapter_number(title)
        if not number:
            issues.append(f"分章计划章号无效：{label[0]}。")
            continue
        if not title[label.end():].strip(" \t：:、.。—-"):
            issues.append(f"第{number}章的计划为空，请补充行动和停点。")
        if number in entries:
            issues.append(f"分章计划重号：第{number}章重复。")
        entries.add(number)
    if len(counts) > 1:
        issues.append("计划章数不一致：" + "、".join(map(str, sorted(counts))) + " 章。")
    elif counts:
        planned = counts.pop()
        if expected is not None and planned != expected:
            issues.append(f"计划章数 {planned} 与核对使用的章数 {expected} 不一致。")
        else:
            expected = planned
    if expected is None:
        return None, issues
    if expected > 1 and not entries:
        issues.append(f"空计划：大纲缺少 {expected} 章的逐章计划。")
    elif entries:
        required = set(range(1, expected + 1))
        for label, numbers in (("越界", entries - required), ("缺号", required - entries)):
            if numbers:
                issues.append(f"分章计划{label}：" + "、".join(f"第{n}章" for n in sorted(numbers)) + "。")
    return expected, issues


def _section_key(label, expected):
    label = label.strip()
    if label in ("单篇", "不分章"):
        return 1 if expected in (None, 1) else None
    extra = _EXTRA.match(label)
    return extra.group().lower() if extra else _chapter_number(label)


def _matches_tail(prose, tail):
    # 大纲可用「」标出引文，也允许末句本身就是带引号的对白。
    if tail.startswith("「") and tail.endswith("」") and not prose.endswith(tail):
        tail = tail[1:-1]
    if not tail or not prose.endswith(tail):
        return False
    # 避免把“他没有回家。”的后半截“回家。”误认作完整末句。
    before = prose[:-len(tail)].rstrip(" \t")
    return not before or before.endswith(("\n", "：", ":")) or bool(_FINAL_STOP.search(before))


def _check_record(record, result, passages):
    revision = re.search(r"｜\s*revision=([0-9a-fA-F]{64})$", record)
    if not revision:
        return None
    if revision[1].lower() != result["revision"]:
        return False
    fields = record[:revision.start()].split("｜", 3)
    if len(fields) < 4 or not passages:
        result["warnings"].append("断点缺少可核对的章节或末句。")
        return None

    last, prose = passages[-1]
    label, tail = fields[2:]
    if last is None or _section_key(label, result["expected"]) != last:
        result["warnings"].append(f"断点章节「{label}」与正文最后一节不符。")
        return False
    if not _matches_tail(prose, _plain_text(tail)):
        result["warnings"].append(f"断点末句与正文不符，请回读「{prose[-48:]}」。")
        return False
    return True


_CITATION = re.compile(
    rf"(?:({_CHAPTER_LABEL}|单篇|不分章|{_EXTRA_NAMES})"
    r"\s*[：:]?\s*)?「([^「」]+)」", re.I
)


def _quote_warnings(line, passages, expected):
    for label, raw in _CITATION.findall(line):
        quote = _plain_text(raw)
        # 旧稿可能没记章号，只在可见正文中逐节查找。
        key = _section_key(label, expected)
        bodies = (prose for section, prose in passages if not label or (key is not None and section == key))
        if not quote or not any(quote in prose for prose in bodies):
            yield f"接续引文未在{label or '正文'}中找到，请复核「{raw}」。"


_FACT_KEY = re.compile(r"^([^｜|：:「」（(]+(?:[｜|][^｜|：:「」（(]+)?)[：:]\s*(.+)$")
_FACT_CLEAR = r"(?:清除|移除|删除|删去|去掉|作废|失效)"
_FACT_CLEAR_VALUE = {"清除", "移除", "删除", "删去", "去掉", "作废", "失效", "已清除", "已删除", "已失效"}


def _record_value(outline, key):
    prefix = f"- {key}｜"
    values = [line.strip()[len(prefix):] for line in split_record(outline)[1].splitlines()
              if line.strip().startswith(prefix)]
    if len(values) > 1:
        raise ValueError(f"接续有多条{key}，请先核对。")
    return values[0] if values else ""


def _default_state(outline):
    # 旧版自动记录的末句随断点一起更新，其他已核实的事实一直沿用。
    point = _record_value(outline, "断点").rsplit("｜revision=", 1)[0].split("｜", 2)
    if len(point) == 3:
        return f"{point[1]}「{point[2]}」"
    return ""


def _fact_items(text):
    return [part.strip() for part in re.split(r"[；;\r\n](?![^「」]*」)", text) if part.strip()]


def _fact_key(text):
    match = _FACT_KEY.match(text)
    if not match:
        return ""
    return "｜".join(part.strip() for part in match[1].replace("|", "｜").split("｜"))


def _matches_note(item, target, facts):
    name = _fact_key(item)
    if not facts and not name:
        return target in item
    return name == target or name.startswith(target + "｜")


def _update_notes(outline, key, changes, mode, passages, expected, default=None):
    """只用精确键或类别更新记录。旧式无键现状作为一个整体替换。"""
    facts = key == "现状"
    if mode == "clear" and not facts:
        return None
    if mode not in ("merge", "replace"):
        raise ValueError(f"请核对{key}更新方式。")
    existing = _record_value(outline, key)
    if facts and existing == _default_state(outline):
        existing = ""
    text = (changes or "").strip()
    if not text:
        if not facts and changes is not None and mode == "replace":
            return None
        if facts and mode == "replace":
            raise ValueError("整体替换现状时请提供 state。")
        return existing or default
    if text in ("清除", "清空", "清除全部", "清空全部", "删除全部"):
        return None
    if text.startswith("替换｜"):
        text = text[len("替换｜"):].strip()
        mode = "replace"
        if not text:
            raise ValueError(f"请提供替换后的{key}。")
    parts = _fact_items(text)
    if not parts:
        raise ValueError(f"{key}为空，请核对。")
    if any(part.startswith("清除｜") for part in parts):
        mode = "merge"
    items = _fact_items(existing) if mode == "merge" else []
    seen = set()
    for part in parts:
        subject = _fact_key(part)
        clear = re.match(rf"^{_FACT_CLEAR}(?:全部|所有|现状)?(?:[｜|：:](.*))?$", part)
        inline = _FACT_KEY.match(part)
        if clear or (subject and inline[2].strip().rstrip("。.!！") in _FACT_CLEAR_VALUE):
            target = clear.group(1).strip() if clear and clear.group(1) else subject
            if target in ("", "全部", "所有", "现状"):
                items = []
            else:
                items = [item for item in items if not _matches_note(item, target, facts)]
            continue
        quotes = _CITATION.findall(part)
        if facts and not quotes:
            raise ValueError(f"新事实须注明章号和逐字引文（第N章「原句」）：{part[:60]}")
        if any(not label for label, _ in quotes) or part.count("「") != len(quotes) or part.count("」") != len(quotes):
            raise ValueError(f"{key}引文须注明章号并成对使用「」：{part[:60]}")
        for warning in _quote_warnings(part, passages, expected):
            raise ValueError(warning)
        if subject and subject in seen:
            raise ValueError(f"{key}有重复条目：{subject}。")
        if subject or (facts and subject not in seen):
            items = [item for item in items if _fact_key(item) != subject]
        seen.add(subject)
        items.append(part)
    return "；".join(items) or None


def inspect_progress(text, outline, expected=None, *, language="zh", tail_chars=0):
    """旧稿计划不明时只查现有章节。record_matches 核对正文指纹、章节和末句。"""
    if not isinstance(tail_chars, int) or tail_chars < 0:
        raise ValueError("章尾长度应为非负整数。")
    expected, plan_issues = _plan_report(outline, expected)
    if expected is None and not text.strip():
        plan_issues.append("大纲缺少计划章数，请核对分章计划。")
    result, passages = _inspect_story(text, expected, language, draft=True)
    result["issues"] = plan_issues + result["issues"]
    if tail_chars:
        result["tail"] = passages[-1][1][-tail_chars:] if passages else ""
    result["expected"] = expected
    lines = [line.strip() for line in outline.splitlines()]
    records = [line for line in lines if line.startswith("- 断点｜")]
    result["recorded_status"] = None
    result["record_matches"] = None
    if len(records) == 1:
        result["recorded_status"] = records[0].split("｜")[1].strip() or None
        result["record_matches"] = _check_record(records[0], result, passages)
    if result["recorded_status"] in ("已完稿", "待审稿") and (result["resume"] or not result["total"]):
        result["warnings"].append("接续记录显示已写到结局，请核对正文断点与有意留白。")
    for line in lines:
        if line.startswith(("- 现状｜", "- 伏笔｜")):
            result["warnings"].extend(_quote_warnings(line, passages, expected))
    return result


def chapter_page(text, chapter, *, offset=0, limit=4000):
    """按章号或节名读取可见正文。next 是同章下一页的字符下标。"""
    if not isinstance(offset, int) or offset < 0 or not isinstance(limit, int) or limit < 1:
        raise ValueError("起点应为非负整数，页长应为正整数。")
    key = _section_key(chapter, None) if isinstance(chapter, str) else chapter
    if not isinstance(key, str) and (type(key) is not int or key < 1):
        raise ValueError("请传入正整数章号或节名。")
    result, passages = _inspect_story(text, None, "zh", draft=True)
    matches = [prose for section, prose in passages if section == key]
    if not matches:
        raise ValueError(f"正文没有此章节（{chapter}），待写章请查大纲。")
    if len(matches) > 1:
        raise ValueError(f"正文中有重名章节（{chapter}），请核对标题。")
    prose = matches[0]
    if offset > len(prose):
        raise ValueError("起点超出本章范围。")
    end = offset + limit
    return {
        "revision": result["revision"],
        "text": prose[offset:end],
        "next": end if end < len(prose) else None,
    }


def _paragraph_tail(prose, *, minimum=600, maximum=1200):
    if len(prose) <= maximum:
        return prose, False
    pattern = re.compile(r"\n[ \t]*\n+") if re.search(r"\n[ \t]*\n", prose) else re.compile(r"\n+")
    blocks = []
    start = 0
    for match in pattern.finditer(prose):
        if prose[start:match.start()].strip():
            blocks.append(start)
        start = match.end()
    if prose[start:].strip():
        blocks.append(start)
    chosen = len(prose)
    for start in reversed(blocks):
        if len(prose) - start > maximum:
            break
        chosen = start
        if len(prose) - chosen >= minimum:
            break
    if len(prose) - chosen >= minimum:
        return prose[chosen:], True
    return prose[-maximum:], True


def chapter_tail(text, *, minimum=600, maximum=1200):
    """自上章末尾向前按完整段落取 600～1200 字符；短章返回全文。"""
    _, passages = _inspect_story(text, None, "zh", draft=True)
    if not passages:
        return {"text": "", "truncated": False, "chapter": None}
    section, prose = passages[-1]
    tail, truncated = _paragraph_tail(prose, minimum=minimum, maximum=maximum)
    return {"text": tail, "truncated": truncated, "chapter": section}


def story_sections(text):
    """按实际二级标题核对合订本，保留番外及重复标题的次数。"""
    labels = []
    for title in re.findall(r"(?m)^##[ \t]+(.+)$", _markdown(text, [], [])):
        number = _chapter_number(title)
        labels.append(f"第{number}章" if number else title.strip())
    return labels


def chapter_revisions(text):
    """返回合订本各章可见正文指纹，供单文件摘要核对是否过期。"""
    _, passages = _inspect_story(text, None, "zh", draft=True)
    revisions = {}
    for number, prose in passages:
        if type(number) is int and number not in revisions:
            revisions[number] = _revision(prose)
    return revisions


def _excerpt_anchor(query, prose):
    text = re.sub(rf"{_CHAPTER_LABEL}|[，。、；：！？!?,.：:；\s「」…—\-]", "", query or "")
    text = re.sub(r"第[^章]{1,6}章", "", text)
    stop = {"这一章", "上一章", "本章", "前文", "情节", "内容", "故事", "时候", "已经",
            "一个", "没有", "什么", "怎么", "结尾", "开头", "末尾", "最后", "提到", "出现"}
    for size in range(min(12, len(text)), 1, -1):
        for start in range(0, len(text) - size + 1):
            piece = text[start:start + size]
            if piece in stop or piece not in prose:
                continue
            if all(ch in "的了是在有和与及就也都还把被到说" for ch in piece):
                continue
            return piece
    return ""


def chapter_excerpt(text, chapter, query="", *, limit=1200):
    """按章号取相关片段：可用“结尾/开头”或原句、关键词定位，其余可补读。"""
    if isinstance(chapter, str):
        chapter = _section_key(chapter, None)
    if type(chapter) is not int or chapter < 1:
        raise ValueError("请传入正整数章号。")
    if limit < 1:
        raise ValueError("页长应为正整数。")
    _, passages = _inspect_story(text, None, "zh", draft=True)
    matches = [prose for section, prose in passages if section == chapter]
    if not matches:
        raise ValueError(f"正文没有第{chapter}章，待写章请查大纲。")
    if len(matches) > 1:
        raise ValueError(f"正文中有重名章节（第{chapter}章），请核对标题。")
    prose = matches[0]
    if len(prose) <= limit:
        return {"text": prose, "offset": 0, "next": None, "position": "full"}
    windows = []
    for match in re.finditer(_CHAPTER_LABEL, query or "", re.I):
        if _chapter_number(match.group()) == chapter:
            following = re.split(_CHAPTER_LABEL, query[match.end():match.end() + 90], maxsplit=1, flags=re.I)[0]
            windows.append(match.group() + following)
    window = "\n".join(windows) if windows else (query or "")
    if re.search(r"结尾|末尾|末段|最后|末句|收尾|章尾|尾段|结束处", window):
        tail, _ = _paragraph_tail(prose, minimum=min(600, limit), maximum=limit)
        offset = len(prose) - len(tail)
        return {"text": tail, "offset": offset, "next": None, "position": "tail"}
    if re.search(r"开头|开篇|起初|起始|最初|章首|开头处", window):
        return {"text": prose[:limit], "offset": 0, "next": limit if limit < len(prose) else None,
                "position": "head"}
    anchor = ""
    for raw in re.findall(r"「([^「」]{2,})」", window):
        plain = _plain_text(raw)
        if plain and plain in prose:
            anchor = plain
            break
    if not anchor:
        anchor = _excerpt_anchor(window, prose)
    if anchor:
        position = prose.find(anchor)
        start = max(0, min(position - limit // 3, len(prose) - limit))
        if position + len(anchor) > start + limit:
            start = max(0, position + len(anchor) - limit)
        end = min(len(prose), start + limit)
        return {"text": prose[start:end], "offset": start,
                "next": end if end < len(prose) else None, "position": "match", "anchor": anchor}
    tail, _ = _paragraph_tail(prose, minimum=min(600, limit), maximum=limit)
    offset = len(prose) - len(tail)
    return {"text": tail, "offset": offset, "next": None, "position": "tail"}


def _references(text):
    for label in re.findall(_CHAPTER_LABEL, text, re.I):
        yield _chapter_number(label)


def chapter_preferences(text, number):
    """全局偏好照常使用，明确以章号和冒号限定的条目仅在该章派发。"""
    general = []
    specific = []
    for line in text.splitlines(keepends=True):
        scoped = re.match(rf"[ \t*-]*({_CHAPTER_LABEL})\s*[：:]", line, re.I)
        if not scoped:
            general.append(line)
        elif _chapter_number(scoped[1]) == number:
            specific.append(line)
    prefs = "".join(general)
    if len(prefs) > 1600:
        prefs = prefs[:800] + "\n…按需补读 preferences.md…\n" + prefs[-800:]
    if specific:
        prefs = prefs.rstrip() + "\n" + "".join(specific)
    return prefs


def _active_clues(text, plan, number):
    # 优先取本章要用、或本章计划点名的旧章线索。保留仍有效的约束与未标章号的短记录。
    related = {number}.union(_references(plan))
    selected = []
    other = []
    constraint = (
        r"不得|不能|不可|禁止|之前|以前|章前|尚未|仍在|一直|必须|须|只能|只有|仅|"
        r"才|等到|留到|直到|暂不|先不|先别|方可|要等|要到|并未|还没|仍|保持|不能提前|不可提前|别"
    )
    for clue in re.split(r"[；;](?![^「」]*」)", text):
        clue = clue.strip()
        if not clue:
            continue
        refs = set(_references(clue))
        if related.intersection(refs):
            selected.append(clue)
        elif re.search(constraint, clue):
            selected.append(clue)
        elif "已回收" not in clue and not any(ref > number for ref in refs if ref):
            other.append(clue)
    clues = "；".join(selected + other)
    if len(clues) > 800:
        return clues[:800] + "…（伏笔有省略）"
    return clues


_SUMMARY_LIMIT = 500


def parse_summaries(text):
    """读取 summaries.md，返回 {章号: 摘要}。缺失或旧行格式也兼容。"""
    summaries = {}
    if not text:
        return summaries
    current = None
    buf = []

    def flush():
        nonlocal current, buf
        if current is not None:
            value = " ".join(" ".join(buf).split())
            if value:
                summaries[current] = value
        current = None
        buf = []

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        heading = re.match(r"^[ \t]*##[ \t]+(.+?)[ \t]*$", line)
        if heading:
            flush()
            current = _chapter_number(heading[1].strip())
            continue
        if current is None:
            inline = re.match(rf"^[ \t]*[-*][ \t]*({_CHAPTER_LABEL})[ \t]*[｜:：][ \t]*(.+)$", line, re.I)
            if inline:
                number = _chapter_number(inline[1])
                value = inline[2].strip()
                if number and value:
                    summaries[number] = value
            continue
        buf.append(line)
    flush()
    return summaries


def update_summary(text, number, summary, revision=None):
    """按章更新 summaries.md，保留其他章节与原有说明。摘要为空时移除该章。"""
    if type(number) is not int or number < 1:
        raise ValueError("章号应为正整数。")
    value = " ".join(str(summary or "").split())
    if len(value) > _SUMMARY_LIMIT:
        raise ValueError(f"每章摘要应简短，不超过 {_SUMMARY_LIMIT} 字。")
    if value.startswith("## "):
        raise ValueError("请只提交本章摘要正文。")
    heading = f"## 第{number}章"
    if revision:
        heading += f" <!-- revision={revision} -->"
    source = text or ""
    newline = "\r\n" if "\r\n" in source else "\n"
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n") if source else []
    heading_re = re.compile(r"^[ \t]*##[ \t]+(.+?)[ \t]*$")
    section_re = re.compile(r"^[ \t]*##[ \t]")
    inline_re = re.compile(rf"^[ \t]*[-*][ \t]*({_CHAPTER_LABEL})[ \t]*[｜:：][ \t]*(.+?)[ \t]*$", re.I)
    start = None
    end = None
    for index, line in enumerate(lines):
        match = heading_re.match(line)
        inline = inline_re.match(line)
        if match:
            current = _chapter_number(match[1].strip())
            if current != number:
                continue
            if start is not None:
                raise ValueError(f"摘要有多条第{number}章，请先核对。")
            start = index
            end = next((j for j in range(index + 1, len(lines)) if section_re.match(lines[j])), len(lines))
        elif inline and _chapter_number(inline[1]) == number:
            if start is not None:
                raise ValueError(f"摘要有多条第{number}章，请先核对。")
            start = index
            end = index + 1
    if start is not None:
        if value:
            lines[start:end] = [heading, value]
        else:
            cut_end = end
            while cut_end > start and cut_end == len(lines) and lines[cut_end - 1] == "":
                cut_end -= 1
            del lines[start:cut_end]
    elif value:
        if not lines:
            lines = ["# 分章摘要", ""]
        else:
            while lines and lines[-1] == "":
                lines.pop()
            if lines:
                lines.append("")
        lines.extend([heading, value])
    else:
        return source or None
    while lines and lines[-1] == "":
        lines.pop()
    has_chapter = any(
        (match := heading_re.match(line)) and _chapter_number(match[1].strip()) for line in lines
    )
    if not has_chapter:
        preamble = [line for line in lines if line.strip() and not line.startswith("# ")]
        if not preamble:
            return None
    return newline.join(lines) + newline


def summary_issues(text, written_numbers=None, expected=None):
    issues = []
    if not text or not text.strip():
        return issues
    heading_re = re.compile(r"^[ \t]*##[ \t]+(.+?)[ \t]*$")
    inline_re = re.compile(rf"^[ \t]*[-*][ \t]*({_CHAPTER_LABEL})[ \t]*[｜:：][ \t]*(.+?)[ \t]*$", re.I)
    seen = []
    for line in text.replace("\r\n", "\n").split("\n"):
        match = heading_re.match(line)
        if match:
            number = _chapter_number(match[1].strip())
            if number is not None:
                seen.append(number)
            continue
        inline = inline_re.match(line)
        if inline:
            number = _chapter_number(inline[1])
            if number is not None:
                seen.append(number)
    duplicates = sorted({n for n in seen if seen.count(n) > 1})
    if duplicates:
        issues.append("摘要重号：" + "、".join(f"第{n}章" for n in duplicates) + "重复。")
    for number, value in sorted(parse_summaries(text).items()):
        if written_numbers is not None and number not in written_numbers:
            issues.append(f"第{number}章摘要没有对应正文，请核对。")
        if expected is not None and number > expected:
            issues.append(f"第{number}章摘要越界，超出计划章数 {expected}。")
        if len(value) > _SUMMARY_LIMIT:
            issues.append(f"第{number}章摘要过长（{len(value)} 字），应不超过 {_SUMMARY_LIMIT} 字。")
    return issues


def chapter_material(story, outline, resume, summaries=None, request=""):
    """按章取计划、接续与摘要。缺少逐字引文时，按位置或关键词附上至多两处原文。"""
    if not resume or resume["kind"] != "pending":
        return {"outline": outline[:1600]}

    number = resume["number"]
    lines = outline.splitlines()
    plans = [(line, _chapter_number(line.lstrip(" \t#*-"))) for line in lines]
    plan = "\n".join(line for line, chapter in plans if chapter == number)
    background = []
    notes = []
    for line, chapter in plans:
        line = line.strip()
        if chapter or not line or line == "## 接续" or line.startswith("- 断点｜"):
            continue
        if line.startswith("- 伏笔｜"):
            clues = _active_clues(line.partition("｜")[2], plan, number)
            if clues:
                notes.append("- 伏笔｜" + clues)
        elif line.startswith(("- 现状｜", "- 下一场｜")):
            notes.append(line[:800])
        else:
            background.append(line)
    setting = "\n".join(background)
    if len(setting) > 1600:
        setting = setting[:1200] + "\n…中段省略…\n" + setting[-400:]
    material = {"outline": "\n".join([setting, *notes]).strip()}
    if plan:
        material["plan"] = plan
    following = next((line for line, chapter in plans if chapter == number + 1), "")
    if following:
        material["following"] = following[:600]
    focus = "\n".join([request, plan])
    relevant = "\n".join([focus, *notes])
    if summaries:
        selected = {}
        refs = set(_references(relevant))
        for ref in dict.fromkeys([*_references(focus), number - 1, *sorted(n for n in refs if n)]):
            if not ref or ref >= number or len(selected) >= 3:
                continue
            value = summaries.get(ref)
            if value:
                selected[ref] = value
        if selected:
            material["summaries"] = selected
    sources = {}
    explicit = set(_references(focus))
    cited = {_chapter_number(label) for label, _ in _CITATION.findall(relevant) if label}
    for ref in _references(relevant):
        if not ref or ref >= number or ref in sources or (ref in cited and ref not in explicit):
            continue
        query = focus if ref in explicit else relevant
        page = chapter_excerpt(story, ref, query=query, limit=1200)
        if ref == number - 1 and page["position"] in ("tail", "full"):
            continue
        sources[ref] = {
            "text": page["text"], "next": page["next"],
            "offset": page.get("offset", 0), "position": page.get("position", "head"),
        }
        if len(sources) == 2:
            break
    if sources:
        material["sources"] = sources
    return material


def split_record(outline):
    """分离接续小节，保留原始换行及其后的其他大纲小节。"""
    headings = list(re.finditer(r"(?m)^[ \t]*## 接续[ \t]*\r?$", outline))
    if len(headings) > 1:
        raise ValueError("大纲有多处接续，请先核对。")
    if not headings:
        return outline, ""
    start = headings[0].start()
    following = re.compile(r"(?m)^## ").search(outline, headings[0].end())
    end = following.start() if following else len(outline)
    return outline[:start] + outline[end:], outline[start:end]


def _update_record(outline, fields):
    """只替换或删除接续区的指定行，保留其他文字、批注和换行。"""
    newline = "\r\n" if "\r\n" in outline else "\n"
    lines = outline.splitlines(keepends=True)
    for key, value in fields.items():
        headings = [i for i, line in enumerate(lines) if line.strip() == "## 接续"]
        if len(headings) > 1:
            raise ValueError("大纲有多处接续，请先核对。")
        if not headings:
            if outline and lines and not lines[-1].endswith("\n"):
                lines[-1] += newline
            lines.append("## 接续" + newline)
            headings = [len(lines) - 1]
        start = headings[0] + 1
        end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
        if value is not None and ("\n" in value or "\r" in value):
            raise ValueError(f"{key} 需要写在一行内。")
        prefix = f"- {key}｜"
        matches = [i for i in range(start, end) if lines[i].strip().startswith(prefix)]
        if len(matches) > 1:
            raise ValueError(f"接续有多条{key}，请先核对。")
        if value is None:
            if matches:
                del lines[matches[0]]
            continue
        if matches:
            i = matches[0]
            ending = lines[i][len(lines[i].rstrip("\r\n")):]
            lines[i] = prefix + value + ending
        else:
            if end > 0 and not lines[end - 1].endswith("\n"):
                lines[end - 1] += newline
            lines.insert(end, prefix + value + newline)
    return "".join(lines)


_CHAPTER_NOTE = re.compile(r"^(state|clues)\s*=\s*(.*)$")


def _separate_notes(chapter, state, clues):
    """模型有时把保存参数写在文末。只接收末尾独立成行、完整加引号的值。"""
    lines = chapter.strip().splitlines()
    notes = {}
    while lines:
        match = _CHAPTER_NOTE.match(lines[-1].strip())
        if not match:
            break
        key, value = match.groups()
        if key in notes or len(value) < 3 or value[0] not in ("'", '"') or value[-1] != value[0]:
            raise ValueError("接续参数格式不明，请将正文和接续分开提交。")
        notes[key] = value[1:-1]
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    if ("state" in notes and state) or ("clues" in notes and clues is not None):
        raise ValueError("接续参数重复，请核对。")
    state = notes.get("state", state)
    clues = notes.get("clues", clues)
    # 主编可能照抄大纲的字段名。每项只保留一份前缀，分行记录仍由 _update_record 拒绝。
    if state is not None:
        state = re.sub(r"^[ \t]*(?:-[ \t]*)?现状｜[ \t]*", "", state)
    if clues is not None:
        clues = re.sub(r"^[ \t]*(?:-[ \t]*)?伏笔｜[ \t]*", "", clues)
    return "\n".join(lines), state, clues


def chapter_separator(base, newline):
    if base.endswith(newline * 2):
        return ""
    return newline if base.endswith(newline) else newline * 2


def _last_sentence(prose):
    last_line = prose.splitlines()[-1]
    start = max((m.end() for m in _SENTENCE_END.finditer(last_line) if m.end() < len(last_line)), default=0)
    return last_line[start:]


def prepare_chapter(story, outline, name, chapter, *, state=None, clues=None, language="zh",
                    state_mode="merge", clues_mode="replace"):
    """在内存中验证一章新稿，生成与之匹配的大纲和交付数据。"""
    before = inspect_progress(story, outline, language=language)
    point = before["resume"]
    if before["issues"] or not point or point["kind"] != "pending":
        raise ValueError(before["issues"][0] if before["issues"] else "请核对计划章数、缺章、断句或完稿状态。")
    if before["recorded_status"] in ("待审稿", "已完稿"):
        raise ValueError("已到审稿或完稿阶段，请先核对续写计划。")
    if before["record_matches"] is False or (before["total"] and before["record_matches"] is not True):
        raise ValueError("请先按正文核对并修复接续断点。")

    number = point["number"]
    chapter, state, clues = _separate_notes(chapter, state, clues)
    headings = re.findall(r"(?m)^[ \t]*#+(?:[ \t]+.*)?$", chapter)
    if len(headings) != 1 or not chapter.startswith("## ") or _chapter_number(headings[0][3:]) != number:
        raise ValueError(f"只提交一章，从「## 第{number}章 章名」开始。")
    for line in chapter.splitlines():
        line = line.strip()
        if _WRITING_NOTE.match(line) or _CHAPTER_NOTE.match(line) or line.startswith(
            ("- 断点｜", "- 现状｜", "- 伏笔｜", "- 下一场｜")
        ):
            raise ValueError("请从新增正文中移除写作说明或接续记录。")

    newline = "\r\n" if "\r\n" in (story or outline) else "\n"
    base = story or f"# {name}"
    after = base + chapter_separator(base, newline) + chapter.replace("\n", newline) + newline
    check_append(after, len(story), expected_revision=before["revision"])
    result, passages = _inspect_story(after, before["expected"], language, draft=True)
    if result["issues"] or result["incomplete"] or not passages or passages[-1][0] != number:
        raise ValueError(result["issues"][0] if result["issues"] else "请核对新增章的标题、正文和末句。")

    last = _last_sentence(passages[-1][1])
    pending = result["pending"]
    status = "创作中" if pending else "待审稿"
    new_state = _update_notes(outline, "现状", state, state_mode, passages, before["expected"],
                              default=f"第{number}章「{last}」")
    fields = {
        "断点": f"{status}｜第{number}章｜{last}｜revision={result['revision']}",
        "现状": new_state,
        "下一场": f"第{pending[0]}章，按大纲接续" if pending else "顺读全文，核对结局和伏笔",
    }
    if clues is not None or clues_mode == "clear":
        fields["伏笔"] = _update_notes(outline, "伏笔", clues, clues_mode, passages, before["expected"])
    updated = _update_record(outline, fields)
    checked = inspect_progress(after, updated, language=language)
    if not checked["record_matches"]:
        raise ValueError("接续断点核对失败。")
    warnings = [note for note in checked["warnings"]
                if note.startswith("接续引文") or note not in before["warnings"]]
    if language == "zh":
        warnings.extend(_reference_warnings(passages[-1][1], f"第{number}章"))
    return after, updated, {
        "chapter": number, "added": checked["total"] - before["total"], "total": checked["total"],
        "status": status, "next": pending[0] if pending else None, "last": last,
        "warnings": warnings[:3],
    }


def rebuild_record(story, outline, *, language="zh"):
    """手工改稿后重建断点，旧版自动记录的末句随之更新。"""
    planned, issues = _plan_report(outline)
    if issues:
        raise ValueError(issues[0])
    result, passages = _inspect_story(story, planned, language, draft=True)
    if result["issues"]:
        raise ValueError(result["issues"][0])
    if not passages or result["incomplete"]:
        raise ValueError("请先核对空章、占位或截断的末句。")
    section, prose = passages[-1]
    label = f"第{section}章" if isinstance(section, int) else str(section)
    last = _last_sentence(prose)
    status = _record_value(outline, "断点").partition("｜")[0]
    if status in ("待审稿", "已完稿") and result["pending"]:
        raise ValueError("接续记录显示已写到结局，请先核对缺失的末章。")
    if status != "已完稿" and (planned or status != "待审稿"):
        status = "创作中" if result["pending"] or planned is None else "待审稿"
    fields = {"断点": f"{status}｜{label}｜{last}｜revision={result['revision']}"}
    previous_tail = _default_state(outline)
    if previous_tail and _record_value(outline, "现状") == previous_tail:
        fields["现状"] = f"{label}「{last}」"
    updated = _update_record(outline, fields)
    checked = inspect_progress(story, updated, language=language)
    if not checked["record_matches"]:
        raise ValueError("接续断点核对失败。")
    for note in checked["warnings"]:
        if note.startswith("接续引文"):
            raise ValueError(note + "请修正后再同步。")
    return updated, {
        "status": status, "chapter": section, "label": label, "last": last,
        "revision": result["revision"], "warnings": checked["warnings"],
    }


def check_append(after, original_chars, *, expected_revision):
    """跨工具调用核对追加前的原文，按原始 Markdown 字符数切分，保留换行和格式。"""
    if type(original_chars) is not int or not 0 <= original_chars <= len(after):
        raise ValueError("请核对追加前的原稿长度。")
    if _revision(after[:original_chars]) != expected_revision:
        raise ValueError("追加前的原文发生变化，请核对版本和修改范围。")
    if not after[original_chars:].strip():
        raise ValueError("未追加正文。")


def check_edit(before, after, passage, *, expected_revision=None):
    """before 传入写前重读的全文。passage 为唯一原句或一组 (原稿下标, 原文, 新文)。"""
    if expected_revision is not None and _revision(before) != expected_revision:
        raise ValueError("稿件版本已变化，请按最新正文重新定位。")
    if before == after:
        raise ValueError("选段尚未修改。")
    if not isinstance(passage, str):
        cursor = 0
        parts = []
        for start, original, replacement in sorted(passage):
            if start < cursor or not original.strip() or not before.startswith(original, start):
                raise ValueError("选段重叠、为空或与原文不符。")
            parts.extend((before[cursor:start], replacement))
            cursor = start + len(original)
        parts.append(before[cursor:])
        if "".join(parts) != after:
            raise ValueError("拟稿与指定修改不符。")
        return

    start = before.find(passage)
    if not passage.strip() or start < 0 or before.find(passage, start + 1) >= 0:
        raise ValueError("选段为空、已变化或出现多次，请用上下文重新定位。")
    prefix = before[:start]
    suffix = before[start + len(passage):]
    if len(after) < len(prefix) + len(suffix) or not after.startswith(prefix) or not after.endswith(suffix):
        raise ValueError("选段之外的文字发生变化。")
