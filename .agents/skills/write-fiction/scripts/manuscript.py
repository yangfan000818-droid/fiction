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


def chapter_limit(request, first):
    """把作者本次明确指定的续写范围换算成末章。其他表述交给主编判断。"""
    if re.match(r"^\s*/chapter(?:\s|$)", request):
        return first
    text = re.sub(r"《[^》\n]*》|\s+", "", request).replace("两", "二")
    action = r"(?:写|续|顺接|往后|再来)"
    digits = _NUMERAL
    # “写到第六章”“写第3-6章”给的是末章，“再写两章”给的是数量。
    target = re.search(rf"{action}(?:(?:第?{digits}章?)?(?:到|至|[-~～—])第?|完?第)({digits})章", text)
    if target:
        return _chapter_number("第" + target[1] + "章")
    count = re.search(rf"{action}(?:接下来的?|后面?|下)?({digits})章", text)
    if count:
        number = _chapter_number("第" + count[1] + "章")
        return first + number - 1 if number is not None else None
    if re.search(r"写到|写至|写完|全篇|全文|整篇|剩余|剩下", text):
        return None
    if re.search(r"下一章|下章|继续写|接着写|续写", text) or re.fullmatch(r"继续[。！!.]*", text):
        return first
    return None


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


def check_chapter_file(number, text):
    """一个分章文件只容纳一个可见章节，文件序号与正文章号须一致。"""
    issues = []
    visible = _markdown(text, issues, []).strip()
    sections = _chapters(visible, None, issues)
    if issues or not visible.startswith("## ") or len(sections) != 1:
        raise ValueError(f"请核对序号 {number:03d} 的分章文件及标题。")
    title = sections[0][0] or ""
    if not _EXTRA.match(title) and _chapter_number(title) != number:
        raise ValueError(f"文件序号 {number:03d} 与标题「{title}」不符。")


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


def _planned_chapters(outline):
    counts = set()
    for value in re.findall(
        r"(?m)^[ \t*-]*(?:计划(?:章数)?|全篇|全书)[ \t：:]*"
        rf"(单篇|不分章|{_NUMERAL}[ \t]*章)", outline
    ):
        count = 1 if value in ("单篇", "不分章") else _chapter_number("第" + value)
        if count:
            counts.add(count)
    return counts.pop() if len(counts) == 1 else None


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


def inspect_progress(text, outline, expected=None, *, language="zh", tail_chars=0):
    """旧稿计划不明时只查现有章节。record_matches 核对正文指纹、章节和末句。"""
    if not isinstance(tail_chars, int) or tail_chars < 0:
        raise ValueError("章尾长度应为非负整数。")
    if expected is None:
        expected = _planned_chapters(outline)
    result, passages = _inspect_story(text, expected, language, draft=True)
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
    # 优先取本章要用、或本章计划点名的旧章线索。保留未标章号的短记录。
    related = {number}.union(_references(plan))
    selected = []
    other = []
    for clue in re.split(r"[；;](?![^「」]*」)", text):
        clue = clue.strip()
        if not clue:
            continue
        refs = set(_references(clue))
        if related.intersection(refs):
            selected.append(clue)
        elif re.search(r"不得|不能|禁止|之前|以前|章前|尚未|仍在|一直", clue):
            selected.append(clue)
        elif "已回收" not in clue and not any(ref > number for ref in refs if ref):
            other.append(clue)
    clues = "；".join(selected + other)
    if len(clues) > 800:
        return clues[:800] + "…（伏笔有省略）"
    return clues


def chapter_material(story, outline, resume):
    """按章取计划和接续。缺少逐字引文时，随附至多两处相关原文。"""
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
    relevant = "\n".join([plan, *notes])
    cited = {_chapter_number(label) for label, _ in _CITATION.findall(relevant) if label}
    sources = {}
    for ref in _references(relevant):
        if not ref or ref >= number - 1 or ref in cited or ref in sources:
            continue
        page = chapter_page(story, ref, limit=1200)
        sources[ref] = {"text": page["text"], "next": page["next"]}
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
    """只替换接续区的指定行，保留其他文字、批注和换行。"""
    newline = "\r\n" if "\r\n" in outline else "\n"
    lines = outline.splitlines(keepends=True)
    headings = [i for i, line in enumerate(lines) if line.strip() == "## 接续"]
    if len(headings) > 1:
        raise ValueError("大纲有多处接续，请先核对。")
    if not headings:
        if outline and not outline.endswith("\n"):
            lines.append(newline)
        lines.append("## 接续" + newline)
    start = headings[0] + 1 if headings else len(lines)
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    for key, value in fields.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} 需要写在一行内。")
        prefix = f"- {key}｜"
        matches = [i for i in range(start, end) if lines[i].strip().startswith(prefix)]
        if len(matches) > 1:
            raise ValueError(f"接续有多条{key}，请先核对。")
        if matches:
            i = matches[0]
            ending = lines[i][len(lines[i].rstrip("\r\n")):]
            lines[i] = prefix + value + ending
        else:
            if not lines[end - 1].endswith("\n"):
                lines[end - 1] += newline
            lines.insert(end, prefix + value + newline)
            end += 1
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
    state = re.sub(r"^[ \t]*(?:-[ \t]*)?现状｜[ \t]*", "", state)
    if clues is not None:
        clues = re.sub(r"^[ \t]*(?:-[ \t]*)?伏笔｜[ \t]*", "", clues)
    return "\n".join(lines), state, clues


def chapter_separator(base, newline):
    if base.endswith(newline * 2):
        return ""
    return newline if base.endswith(newline) else newline * 2


def prepare_chapter(story, outline, name, chapter, *, state="", clues=None, language="zh"):
    """在内存中验证一章新稿，生成与之匹配的大纲和交付数据。"""
    before = inspect_progress(story, outline, language=language)
    point = before["resume"]
    if before["issues"] or not point or point["kind"] != "pending":
        raise ValueError("请核对计划章数、缺章、断句或完稿状态。")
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

    last_line = passages[-1][1].splitlines()[-1]
    start = max((m.end() for m in _SENTENCE_END.finditer(last_line) if m.end() < len(last_line)), default=0)
    last = last_line[start:]
    pending = result["pending"]
    status = "创作中" if pending else "待审稿"
    fields = {
        "断点": f"{status}｜第{number}章｜{last}｜revision={result['revision']}",
        "现状": state or f"第{number}章「{last}」",
        "下一场": f"第{pending[0]}章，按大纲接续" if pending else "顺读全文，核对结局和伏笔",
    }
    if clues is not None:
        fields["伏笔"] = clues
    # 本次写入的引文必须可核对。沿用旧稿的伏笔疑点随回执提示，留给主编核实。
    for key in ("现状", "伏笔"):
        for warning in _quote_warnings(fields.get(key, ""), passages, before["expected"]):
            raise ValueError(warning)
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
