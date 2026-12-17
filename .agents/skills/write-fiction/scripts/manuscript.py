"""供写作 Agent 在内存中核对 Markdown 正文。"""

import hashlib
import re
from itertools import groupby
from statistics import median_high


def _chapter_number(title):
    match = re.match(r"^(?:第\s*(\d+)\s*章|Chapter\s+(\d+)\b)", title, re.I)
    if match:
        return int(match.group(1) or match.group(2))
    digits = "一二三四五六七八九"
    match = re.match(rf"^第\s*([{digits}]?十)?([{digits}]?)\s*章", title)
    if not match or not any(match.groups()):
        return None
    tens, units = match.groups()
    value = digits.index(units) + 1 if units else 0
    if tens:
        value += 10 if tens == "十" else (digits.index(tens[0]) + 1) * 10
    return value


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
        if re.fullmatch(r"(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}", stripped):
            continue
        if re.match(r"^(?:#|#{3,6})(?:\s|$)", stripped):
            continue
        lines.append(stripped)
    if fence:
        issues.append(f"第 {fence_line} 行的代码围栏未闭合，后续内容未计入正文。")
    if in_comment:
        issues.append("稿件注释未闭合，后续内容未计入正文。")
    return re.sub(r"(?m)^(?:（(?:全文)?完）|\((?:全文)?完\)|【(?:全文)?完】)\s*\Z", "", "\n".join(lines))


def _plain_text(body):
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


_EXTRA = re.compile(r"^(?:序章|序言|序幕|楔子|引子|尾声|终章|终曲|后记|番外|Prologue|Epilogue)(?!\w)", re.I)
_NOTE = (
    r"(?:此处)?(?:待补(?![偿办])(?:充|写)?|待写(?!入)|占位(?:符)?(?!\w)|"
    r"未完待续|(?:TODO|TBD)(?![a-z]))"
)
_NOTE_IN_COMMENT = re.compile(_NOTE, re.I)
_PLACEHOLDER = re.compile(
    rf"[【（［\[(][ \t]*{_NOTE}[^】）］\])\n]*[】）］\])]|"
    rf"^{_NOTE}(?:[：:].*|[。.…]*)$", re.I | re.M
)
_WRITING_NOTE = re.compile(
    r"^(?:以上[是为]|以下[是为]|下面是)(?:本章|这章|第.{1,6}章|小说|故事|正文|按.{1,20}要求)|"
    r"^(?:是否需要我|需要我继续|如果你(?:愿意|需要)[，, ]*我可以|作为(?:一个)?AI|"
    r"下一章(?:将写|将会|我会)|本章(?:共计|字数)|(?:全文|正文)共[约计]?\s*\d+\s*字)"
)
_SENTENCE_END = re.compile(r"""[。！？…!?.]+[’”」』）》】)'"]*\s*""")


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
    if not re.search(r"""[。！？…!?\.][’”」』）》】)'"]*$""", prose):
        warnings.append(f"{label} 末句可能截断，请回读「{prose[-24:]}」。")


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
    if expected < 1 or minimum < 1 or (maximum is not None and maximum < minimum):
        raise ValueError("请检查计划章数和单章篇幅范围。")
    if language not in ("zh", "en"):
        raise ValueError("计数方式应为 zh 或 en。")
    if not isinstance(draft, bool):
        raise ValueError("draft 应为布尔值。")

    issues = []
    warnings = []
    sections = re.split(r"(?m)^##(?:[ \t]+([^\n]*))?$", _markdown(text, issues, warnings))
    preface = sections[0].strip()
    chapters = list(zip(sections[1::2], sections[2::2]))
    if expected == 1 and preface and all(_EXTRA.match(title or "") for title, _ in chapters):
        chapters.insert(0, ("第1章", preface))
    elif preface:
        issues.append("首章前有独立文字，请另核对引子或缺失的章名。")
        chapters.insert(0, ("引子", preface))

    lengths = []
    numbers = []
    total = 0
    seen = {}
    paragraphs = {}
    for position, (heading, body) in enumerate(chapters, 1):
        title = (heading or "").strip()
        label = title or f"第 {position} 个章节"
        caption = re.sub(r"^(?:第\s*\S+?\s*章|Chapter\s+\d+)[\s：:]*", "", title, flags=re.I)
        prose = _plain_text(body)
        if _PLACEHOLDER.search(prose) or _PLACEHOLDER.search(caption):
            issues.append(f"{label} 含有待补内容。")
            prose = _PLACEHOLDER.sub("", prose).strip()
        count = _length(prose, language) if any(c.isalnum() for c in prose) else 0
        total += count
        if not _EXTRA.match(title):
            number = _chapter_number(title)
            numbers.append(number)
            lengths.append(count)
            if number is None:
                issues.append(f"第 {position} 个标题缺少可核对的章号，请对照大纲。")
            if count and (count < minimum or (maximum is not None and count > maximum)):
                issues.append(f"{label} 的实测篇幅为 {count}，超出指定范围。")
        if not count:
            issues.append(f"{label} 正文为空或仅含符号。")
            continue
        content = " ".join(prose.split()) if language == "en" else "".join(prose.split())
        if content in seen:
            issues.append(f"{label} 与 {seen[content]} 整章重复。")
        seen[content] = label
        _check_prose(prose, label, paragraphs, warnings)

    typical = median_high([count for count in lengths if count]) if any(lengths) else 0
    for number, count in zip(numbers, lengths):
        if number and count and count * 5 < typical:
            warnings.append(f"第{number}章仅 {count}，相对其他章节偏短，请核对是否写完。")

    missing, pending = _check_progress(numbers, expected, draft, issues)
    if target is not None:
        _check_total(total, target, draft, issues)
    if "\ufffd" in text:
        issues.append("稿件中出现了损坏的字符。")
    return {
        "revision": _revision(text),
        "numbers": numbers,
        "lengths": lengths,
        "total": total,
        "missing": missing,
        "pending": pending,
        "issues": issues,
        "warnings": warnings,
    }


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
