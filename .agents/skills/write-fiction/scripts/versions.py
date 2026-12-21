"""按章读写作品，合并全文并保存、恢复版本。"""

import hashlib
import json
import os
import re
import shlex
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[4] / "manuscripts"
_FILES = ("story.md", "outline.md", "state.md", "summaries.md")
_CHAPTER = re.compile(r"chapters/([0-9]{3,})(?:-[^/\\\x00\r\n]+)?\.md")
_ID = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{64}")


def _work(name):
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name or "\\" in name:
        raise ValueError("请传入作品目录名。")
    folder = _ROOT / name
    if _ROOT.is_symlink() or folder.is_symlink():
        raise ValueError(f"请检查作品目录《{name}》的符号链接。")
    if not folder.is_dir():
        raise ValueError(f"未找到作品目录《{name}》。")
    return folder


def _read(path):
    if path.is_symlink():
        raise ValueError(f"拒绝读取符号链接：{path.name}")
    if not path.is_file():
        raise ValueError(f"未找到文件：{path.name}")
    return path.read_bytes().decode("utf-8")


def _encode(files):
    return json.dumps(files, ensure_ascii=False, sort_keys=True)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _chapter_paths(folder):
    directory = folder / "chapters"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ValueError("请检查 chapters 目录和符号链接。")
    paths = {}
    if not directory.exists():
        return paths
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if path.name.startswith("."):
            continue
        filename = "chapters/" + path.name
        if path.is_symlink():
            raise ValueError(f"请检查分章文件符号链接：{filename}。")
        if path.is_dir():
            raise ValueError(f"chapters 中有异常目录：{path.name}，请核对是否改名或误放。")
        if not path.name.endswith(".md"):
            raise ValueError(f"chapters 中有无法识别的文件：{path.name}，分章文件应为 001-章名.md。")
        match = _CHAPTER.fullmatch(filename)
        if not match or not path.is_file():
            raise ValueError(f"分章文件名无法识别：{filename}，请核对是否改名，应为 001-章名.md。")
        number = int(match[1])
        if number in paths:
            raise ValueError(f"分章文件序号重复：{number:03d}。")
        paths[number] = filename
    return paths


def _read_disk(name, chapter=None):
    folder = _work(name)
    paths = _chapter_paths(folder)
    if paths and type(chapter) is int:
        if chapter not in paths:
            raise ValueError(f"未找到第{chapter}章，请核对进度。")
        filename = paths[chapter]
        return {filename: _read(folder / filename)}
    files = {}
    for filename in _FILES:
        path = folder / filename
        if path.is_symlink() or path.exists():
            files[filename] = _read(path)
    for filename in paths.values():
        files[filename] = _read(folder / filename)
    return files


def _read_files(name, chapter=None):
    """取最后一次提交的版本。按号补读时只打开对应章节，事务中断时按日志还原视图。"""
    history = _history(name)
    lock = history / ".lock" if os.name == "nt" else history
    if not lock.exists() and not lock.is_symlink():
        files = _read_disk(name, chapter)
        if not lock.exists():
            return files
    with _lock(history, reading=True):
        return _committed_files(name, repair=False, chapter=chapter)


def _chapter_files(files):
    return sorted((int(match[1]), key) for key in files if (match := _CHAPTER.fullmatch(key)))


def _story(name, files):
    """只用分章原文合成书名与正文。旧稿和单篇直接读取 story.md。"""
    from manuscript import chapter_separator, check_chapter_file

    chapters = _chapter_files(files)
    if not chapters:
        if "state.md" in files and files.get("story.md"):
            raise ValueError("已有接续和合订本，请检查缺失的分章文件。")
        return files.get("story.md", "")
    newline = "\r\n" if "\r\n" in files[chapters[0][1]] else "\n"
    parts = [f"# {name}"]
    for number, key in chapters:
        text = files[key]
        check_chapter_file(number, text, source=key)
        parts.extend((chapter_separator(parts[-1], newline), text))
    return "".join(parts)


def _outline_prefix(outline):
    if outline and not outline.endswith("\n"):
        outline += "\r\n" if "\r\n" in outline else "\n"
    return outline


def _outline(files):
    outline = files.get("outline.md", "")
    if "state.md" in files:
        return _outline_prefix(outline) + files["state.md"]
    return outline


def work_version(name):
    """按磁盘原件核对版本，供退修或恢复结构异常的稿件时使用。"""
    return _digest(_encode(_read_files(name)))


def _view(name, files):
    if "state.md" not in files and not _chapter_files(files):
        return files
    view = {"outline.md": _outline(files)}
    story = _story(name, files)
    if story:
        view["story.md"] = story
    return view


def read_work(name):
    """提供兼容的全文与含接续的大纲视图。版本覆盖实际文件名及内容。"""
    files = _read_files(name)
    version = _digest(_encode(files))
    return _view(name, files), version


def read_chapter(name, chapter, *, offset=0, limit=4000):
    """按章分页；分章作品按数字查找时只打开选中的正文文件。"""
    from manuscript import chapter_page, check_chapter_file

    files = _read_files(name, chapter)
    paths = dict(_chapter_files(files))
    if type(chapter) is int and chapter in paths:
        filename = paths[chapter]
        text = files[filename]
        check_chapter_file(chapter, text, source=filename)
    else:
        text = _story(name, files)
        filename = "chapters/" if paths else "story.md"
    page = chapter_page(text, chapter, offset=offset, limit=limit)
    return {**page, "path": filename}


def list_works(*, language="zh"):
    """只读汇总作品进度。单部读取失败时保留错误信息。"""
    from manuscript import inspect_progress

    if _ROOT.is_symlink():
        raise ValueError("请检查 manuscripts 目录的符号链接。")
    works = {}
    if not _ROOT.exists():
        return works
    for folder in sorted(_ROOT.iterdir()):
        if folder.name.startswith(".") or not folder.is_dir():
            continue
        try:
            files, _ = read_work(folder.name)
            if files:
                works[folder.name] = inspect_progress(
                    files.get("story.md", ""), files.get("outline.md", ""), language=language
                )
        except (OSError, ValueError) as error:
            works[folder.name] = {"error": str(error)}
    return works


def current_work():
    """返回唯一可接手的作品名。记录不可靠或候选不明时交给作者和 Agent 核对。"""
    writing = []
    waiting = []
    for name, progress in list_works().items():
        status = progress.get("recorded_status")
        if status == "待写":
            if progress["total"] or progress["issues"] or progress["record_matches"] is not None:
                return None
            waiting.append(name)
        elif progress.get("record_matches") is not True:
            return None
        elif status == "创作中":
            writing.append(name)
        elif progress["resume"] or not progress["total"]:
            return None
        elif status == "待审稿":
            waiting.append(name)
        elif status != "已完稿":
            return None
    candidates = writing or waiting
    return candidates[0] if len(candidates) == 1 else None


def writing_context(name=None, *, language="zh", request=""):
    """一次取本章材料。version 覆盖作品文件，revision 只覆盖合成正文。"""
    from manuscript import (
        chapter_material, chapter_preferences, chapter_tail, inspect_progress,
    )

    if name is None:
        name = current_work()
        if name is None:
            return None
    raw = _read_files(name)
    version = _digest(_encode(raw))
    files = _view(name, raw)
    story = files.get("story.md", "")
    outline = files.get("outline.md", "")
    progress = inspect_progress(story, outline, language=language)
    context = {"name": name, "version": version, "original_chars": len(story)}
    for key in ("revision", "expected", "total", "recorded_status", "record_matches", "resume"):
        context[key] = progress[key]
    for key in ("issues", "warnings"):
        notes = progress[key]
        context[key] = [note[:300] for note in notes[:3]]
        if len(notes) > 3:
            context[key].append(f"另有 {len(notes) - 3} 条，请查完整进度。")
    preferences = _ROOT.parent / "preferences.md"
    if preferences.is_file():
        point = progress["resume"]
        context["preferences"] = chapter_preferences(_read(preferences), point["number"] if point else None)
    summaries, summary_issues = _summaries(raw)
    context["warnings"].extend(summary_issues[:3])
    if not progress["issues"] and progress["record_matches"] is not False:
        context.update(chapter_material(story, outline, progress["resume"], summaries=summaries, request=request))
    tail = chapter_tail(story)
    context["tail"] = tail["text"]
    context["tail_truncated"] = tail["truncated"]
    return context


def chapter_scope(request, first=1):
    """供 Pi 扩展读取结构化写作范围。"""
    from manuscript import chapter_scope as scope

    return scope(request, first)


def chapter_packet(name=None, *, request="", start=None, stop=None, count=None, focus=""):
    """主编保留版本号，只把 material 交给子代理。异常时不派稿。"""
    context = writing_context(name, request=focus or request)
    if not context:
        raise ValueError("请用 versions.list_works() 核对作品。")
    point = context["resume"]
    if (context["issues"] or not point or point["kind"] != "pending"
            or context["recorded_status"] in ("待审稿", "已完稿")
            or context["record_matches"] is False
            or (context["total"] and context["record_matches"] is not True)):
        reason = context["issues"] or context["warnings"] or [context["recorded_status"] or "断点异常"]
        if not context["issues"] and context["record_matches"] is False:
            reason = ["正文与断点不符，请核对手工改稿或目录改名，按 check 结果同步。"]
        raise ValueError(f"请转入写作规则，先核对《{context['name']}》进度。{reason[0]}")

    number = point["number"]
    scope = chapter_scope(request if isinstance(request, str) else "", number)
    chapters = scope.get("chapters")
    if chapters and scope["start"] is not None and scope["stop"] is not None:
        wanted = list(range(scope["start"], scope["stop"] + 1))
        if chapters != wanted:
            raise ValueError("指定章节不连续或顺序有误：" + "、".join(f"第{n}章" for n in chapters)
                             + "，请按顺序连续写。")
    if start is None:
        start = scope["start"]
    elif scope["start"] is not None and start != scope["start"]:
        raise ValueError(f"指定起始章第{start}章与用户要求第{scope['start']}章不符。")
    if stop is None and count is None:
        stop = scope["stop"]
    elif stop is not None and scope["stop"] is not None and stop != scope["stop"]:
        raise ValueError(f"指定截止章第{stop}章与用户要求第{scope['stop']}章不符。")
    for value, label in ((start, "起始章"), (stop, "截止章"), (count, "章数")):
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"{label}应为正整数。")
    if count is not None:
        count_stop = number + count - 1
        if stop is not None and stop != count_stop:
            raise ValueError(f"写 {count} 章应到第{count_stop}章，与截止章第{stop}章不一致。")
        if scope.get("explicit") and scope["stop"] is not None and count_stop != scope["stop"]:
            raise ValueError(f"写 {count} 章应到第{count_stop}章，与用户要求第{scope['stop']}章不符。")
        stop = count_stop
    planned = context.get("expected")
    if scope.get("explicit") and scope["stop"] is None:
        if stop is not None and (type(planned) is not int or stop != planned):
            raise ValueError("用户要求写到结局，不能用截止章提前收笔。")
        if count is not None and (type(planned) is not int or stop != planned):
            raise ValueError("用户要求写到结局，不能用章数提前收笔。")
    if not scope["explicit"] and stop is None:
        stop = number
    if start is not None and stop is not None and stop < start:
        raise ValueError(f"截止章第{stop}章早于起始章第{start}章，请核对范围。")
    if start is not None:
        if start > number:
            raise ValueError(f"越序：磁盘下一章是第{number}章，不能跳过第{number}章直接写第{start}章。")
        if start < number:
            raise ValueError(f"越序：第{start}章已写，磁盘下一章是第{number}章，请核对进度。")
    if stop is not None:
        if stop < number:
            raise ValueError(f"指定范围到第{stop}章，磁盘下一章已是第{number}章，请核对进度。")
        if type(planned) is int and stop > planned:
            raise ValueError(f"越界：指定写到第{stop}章，超过大纲计划章数 {planned}。")

    lines = [
        f"《{context['name']}》已写 {context['total']} 字，本次写第{number}章。",
        context["outline"],
    ]
    plan = context.get("plan", "")
    following = context.get("following", "")
    if plan:
        lines.append("本章计划\n" + plan)
    if following:
        lines.append("留给下一章\n" + following)
    if context.get("preferences"):
        lines.append("长期偏好\n" + context["preferences"])
    for chapter, summary in context.get("summaries", {}).items():
        lines.append(f"第{chapter}章摘要\n{summary}")
    for chapter, page in context.get("sources", {}).items():
        lines.append(f"第{chapter}章原文\n{page['text']}")
        if page.get("offset"):
            lines.append(f"此段从第{chapter}章第{page['offset']}字起，可按需补读前文或全文。")
        if page["next"]:
            lines.append(f"本章有后文，按需从 offset={page['next']} 补读。")
    tail = context["tail"]
    if tail:
        lines.append("上章结尾\n" + tail)
    lines.extend(context["warnings"])
    return {
        "name": context["name"], "version": context["version"], "number": number,
        "start": start if start is not None else number, "stop": stop,
        "plan": plan, "following": following,
        "material": "\n".join(line for line in lines if line),
    }


def chapter_brief(name=None):
    """兼容单会话，给主编附上带版本号的保存命令。"""
    try:
        context = chapter_packet(name)
    except ValueError as error:
        return str(error)
    command = (
        'import sys, versions; print("本章已保存，原稿与接续已核验。若作者要求的章节还有待写，继续取下一章材料，否则直接汇报。", '
        f'versions.append_chapter({json.dumps(context["name"], ensure_ascii=False)}, '
        f'sys.stdin.read(), expected_version="{context["version"]}"))'
    )
    return (
        context["material"] + "\n"
        "主编审定后用下方命令保存。替换章名和正文，保留原样的版本号。"
        "把早先的事实写成人物的记忆或动作，章号只用于标题和接续记录。\n"
        f"PYTHONPATH=.agents/skills/write-fiction/scripts python3 -B -c {shlex.quote(command)} <<'STORY'\n"
        f"## 第{context['number']}章 章名\n\n本章正文\nSTORY"
    )


def _history(name):
    history = _work(name) / ".history"
    if history.is_symlink() or (history.exists() and not history.is_dir()):
        raise ValueError("请检查作品的 .history 目录。")
    return history


def list_snapshots(name):
    """按保存时间从新到旧返回快照编号，查询时不创建目录。"""
    ids = [
        p.stem for p in _history(name).glob("*.json")
        if _ID.fullmatch(p.stem) and not p.is_symlink() and p.is_file()
    ]
    return sorted(ids, reverse=True)


def read_snapshot(name, snapshot):
    if not _ID.fullmatch(snapshot):
        raise ValueError("快照编号无效。")
    text = _read(_history(name) / (snapshot + ".json"))
    if _digest(text) != snapshot.split("-")[1]:
        raise ValueError("快照校验失败。")
    files = json.loads(text)
    _check_files(files)
    return files


def _check_files(files):
    if (not isinstance(files, dict) or not files
            or any(key not in _FILES and not _CHAPTER.fullmatch(key) for key in files)
            or not all(isinstance(value, str) for value in files.values())):
        raise ValueError("快照内容无效。")
    numbers = [number for number, _ in _chapter_files(files)]
    if len(set(numbers)) != len(numbers):
        raise ValueError("快照中的分章序号重复。")


@contextmanager
def _lock(history, *, reading=False):
    """同一作品的保存和恢复互斥。进程退出时由系统释放锁。"""
    if os.name == "nt":
        import msvcrt

        lock = history / ".lock"
        if lock.is_symlink():
            raise ValueError("请检查历史目录中的锁文件。")
        with lock.open("rb" if reading else "a+b") as stream:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBRLCK if reading else msvcrt.LK_NBLCK, 1)
            yield
        return

    import fcntl

    descriptor = os.open(history, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        mode = fcntl.LOCK_SH if reading else fcntl.LOCK_EX
        fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def _locked(name, expected_version):
    history = _history(name)
    history.mkdir(exist_ok=True)
    with _lock(history):
        files = _committed_files(name, repair=True)
        version = _digest(_encode(files))
        if version != expected_version:
            raise ValueError("正文或大纲已变化，请重新核对分章与接续。")
        yield files, version


def _replace(path, data):
    if path.is_symlink():
        raise ValueError(f"拒绝修改符号链接：{path.name}")
    if data is None:
        path.unlink()
        return
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data.encode("utf-8"))
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _save(name, files, version):
    if not files:
        raise ValueError("没有可保存的正文或大纲。")
    history = _history(name)
    encoded = _encode(files)
    snapshots = list_snapshots(name)
    if snapshots and snapshots[0].endswith("-" + version):
        latest = history / (snapshots[0] + ".json")
        if latest.read_bytes() == encoded.encode("utf-8"):
            return snapshots[0]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    snapshot = f"{stamp}-{version}"
    _replace(history / (snapshot + ".json"), encoded)
    read_snapshot(name, snapshot)
    return snapshot


def save_snapshot(name, *, expected_version):
    with _locked(name, expected_version) as (files, version):
        return _save(name, files, version)


def _committed_files(name, *, repair, chapter=None):
    """持锁核对事务中变动的原件。进程中断后，仅在下一次写入前回滚。"""
    pending = _history(name) / ".pending"
    if not pending.exists() and not pending.is_symlink():
        return _read_disk(name, chapter)
    files = _read_disk(name)
    journal = json.loads(_read(pending))
    if not isinstance(journal, dict) or not journal:
        raise ValueError("请检查未完成的保存记录。")
    original = files.copy()
    for key, change in journal.items():
        if (key not in _FILES and not _CHAPTER.fullmatch(key)) or not isinstance(change, list) or len(change) != 2:
            raise ValueError("请检查未完成的保存记录。")
        before, after_digest = change
        if files.get(key) != before:
            actual = _digest(files[key]) if key in files else None
            if actual != after_digest:
                raise ValueError(f"上次保存中断后 {key} 被改动，请核对原件和 .history/.pending。")
        if before is None:
            original.pop(key, None)
        else:
            original[key] = before
    if original:
        _check_files(original)
    if repair:
        _write_changes(name, files, original, recovering=True)
        pending.unlink()
    return original


def _replace_work(name, current, target):
    # 原件逐个原子替换，移除日志才算整组提交。仅暂存变动项，避免逐章复制整部作品。
    pending = _history(name) / ".pending"
    changes = {
        key: [current.get(key), _digest(target[key]) if key in target else None]
        for key in current.keys() | target.keys() if current.get(key) != target.get(key)
    }
    if not changes:
        return
    _replace(pending, _encode(changes))
    _write_changes(name, current, target)
    pending.unlink()


def _write_changes(name, current, target, *, recovering=False):
    """持锁更新作品。先移除同号旧文件，失败时仅回滚本次写入且未被再次修改的文件。"""
    folder = _work(name)
    removed = sorted(current.keys() - target.keys())
    updated = sorted(key for key in target if current.get(key) != target[key])
    changed = []
    try:
        if _read_disk(name) != current:
            raise ValueError("写入期间稿件发生变化，请重新核对。")
        if _chapter_files(target):
            (folder / "chapters").mkdir(exist_ok=True)
        for filename in removed + updated:
            path = folder / filename
            if path.parent.is_symlink() or (_read(path) if path.exists() else None) != current.get(filename):
                raise ValueError("写入期间稿件发生变化，请重新核对。")
            _replace(path, target.get(filename))
            changed.append(filename)
        if _read_disk(name) != target:
            raise ValueError("写入后校验失败。")
    except BaseException:
        for filename in reversed(changed):
            path = folder / filename
            if path.parent.is_symlink() or path.is_symlink():
                continue
            if (_read(path) if path.exists() else None) == target.get(filename):
                _replace(path, current.get(filename))
        # 正常回滚已经撤销本次写入，保留作者并发修改。恢复本身被中断时仍须保留日志。
        if not recovering:
            (_history(name) / ".pending").unlink()
        raise


def _summaries(files):
    """保留手写原件。仅将与正文版本相符的摘要用于自动派稿。"""
    from manuscript import (
        chapter_revisions, inspect_progress, parse_summaries, summary_issues, _chapter_number,
    )

    text = files.get("summaries.md", "")
    if not text:
        return {}, []
    chapters = dict(_chapter_files(files))
    values = parse_summaries(text)
    if chapters:
        written = set(chapters)
    elif files.get("story.md"):
        written = set(inspect_progress(files["story.md"], _outline(files))["numbers"])
    else:
        written = set()
    issues = summary_issues(text, written)
    if issues:
        return {}, issues
    file_revisions = None
    for title, digest in re.findall(r"(?m)^##[ \t]+(.+?)[ \t]+<!-- revision=([a-f0-9]{64}) -->[ \t]*\r?$", text):
        number = _chapter_number(title)
        filename = chapters.get(number)
        if filename:
            current = _digest(files.get(filename, ""))
        else:
            if file_revisions is None:
                file_revisions = chapter_revisions(files.get("story.md", ""))
            current = file_revisions.get(number)
        if current != digest:
            values.pop(number, None)
            issues.append(f"第{number}章原文已改，旧摘要暂停使用，请核对后用 save_summary 更新。")
    return values, issues


def _apply_summary(target, number, summary):
    from manuscript import chapter_revisions, update_summary

    if summary is None:
        return
    filename = dict(_chapter_files(target)).get(number)
    current = target.get("summaries.md", "")
    if filename:
        revision = _digest(target[filename])
    else:
        revision = chapter_revisions(target.get("story.md", "")).get(number)
    updated = update_summary(current, number, summary, revision)
    if updated is None:
        target.pop("summaries.md", None)
    else:
        target["summaries.md"] = updated


def _prepare(name, files, chapter, state, clues, language,
             state_mode="merge", clues_mode="replace", summary=None):
    from manuscript import chapter_filename, prepare_chapter, split_record

    before = _story(name, files)
    story, outline, report = prepare_chapter(
        before, _outline(files), name, chapter,
        state=state, clues=clues, language=language,
        state_mode=state_mode, clues_mode=clues_mode,
    )
    target = files.copy()
    chapters = dict(_chapter_files(files))
    number = report["chapter"]
    if not chapters and "state.md" not in files and (before or report["next"] is None):
        # 单篇及已有单文件稿沿用原格式。
        target.update({"story.md": story, "outline.md": outline})
        _apply_summary(target, number, summary)
        report["path"] = "story.md"
        return target, report

    if number in chapters:
        raise ValueError(f"分章文件序号 {number:03d} 已占用，请核对。")
    text = story[len(before or f"# {name}"):].lstrip("\r\n")
    filename = "chapters/" + chapter_filename(number, text)
    target[filename] = text
    if "state.md" in files:
        prefix = _outline_prefix(files["outline.md"])
        if not outline.startswith(prefix):
            raise ValueError("请核对大纲和 state.md 中的接续位置。")
        target["state.md"] = outline[len(prefix):]
    else:
        # 仅有旧版待写大纲时，首次落笔移出接续小节，保留大纲原始换行。
        target["outline.md"] = split_record(files["outline.md"])[0]
        target["state.md"] = split_record(outline)[1]
    if _story(name, target) != story:
        raise ValueError("分章合并与试排正文不符，请核对标题和换行。")
    _apply_summary(target, number, summary)
    report["path"] = filename
    if report["next"] is None or "story.md" in files:
        if "story.md" in files:
            _guard_merged_story(files, before)
        target["story.md"] = story
        report["export"] = "story.md"
    return target, report


def _merged_report(files, story):
    from collections import Counter
    from manuscript import story_sections

    previous = files.get("story.md")
    stale = previous is not None and previous != story
    extra = []
    if stale:
        difference = Counter(story_sections(previous)) - Counter(story_sections(story))
        extra = list(difference.elements())
    return {
        "present": previous is not None, "stale": stale, "extra_sections": extra,
        "extra_chapters": [int(label[1:-1]) for label in extra if re.fullmatch(r"第\d+章", label)],
    }


def _guard_merged_story(files, story):
    """对照追加前的分章，避免新章恰好占用合订本中已有的章号。"""
    from manuscript import inspect_progress

    progress = inspect_progress(story, _outline(files))
    if progress["issues"]:
        raise ValueError(progress["issues"][0])
    if progress["pending"] and progress["recorded_status"] in ("已完稿", "待审稿"):
        raise ValueError("接续记录显示已写到结局，请先核对缺失的末章。")
    extra = _merged_report(files, story)["extra_sections"]
    if extra:
        raise ValueError("合订本中有分章目录缺失的额外章节：" + "、".join(extra) + "，请先核对。")


def preview_chapter(name, chapter, *, expected_version, state=None, clues=None, language="zh",
                    state_mode="merge", clues_mode="replace", summary=None):
    """审稿前按正式保存的规则试排并计数，不写文件或创建历史目录。"""
    files = _read_files(name)
    if _digest(_encode(files)) != expected_version:
        raise ValueError("正文或大纲已变化，请重新核对分章与接续。")
    return _prepare(
        name, files, chapter, state, clues, language,
        state_mode=state_mode, clues_mode=clues_mode, summary=summary,
    )[1]


def append_chapter(name, chapter, *, expected_version, state=None, clues=None, language="zh",
                   state_mode="merge", clues_mode="replace", summary=None):
    """只追加计划中的下一章。接续与正文一同校验、写入，返回磁盘已核对的进度。"""
    with _locked(name, expected_version) as (files, version):
        target, report = _prepare(
            name, files, chapter, state, clues, language,
            state_mode=state_mode, clues_mode=clues_mode, summary=summary,
        )
        if "export" in report and files.get("story.md") and files["story.md"] != _story(name, files):
            report["backup"] = _save(name, files, version)
        _replace_work(name, files, target)
        return report


def export_story(name, *, expected_version):
    """按章合并为 Markdown。合订本有差异时先备份，旧版正文可直接通读。"""
    with _locked(name, expected_version) as (files, version):
        story = _story(name, files)
        if not story:
            raise ValueError("没有可合并的正文。")
        backup = None
        if files.get("story.md") != story:
            _guard_merged_story(files, story)
            if "story.md" in files:
                backup = _save(name, files, version)
            _replace_work(name, files, {**files, "story.md": story})
        return {"path": "story.md", "backup": backup}


def save_summary(name, chapter, summary, *, expected_version):
    """主编验收后显式写入或更新一章摘要，纳入版本、锁、快照与回滚。"""
    if type(chapter) is not int or chapter < 1:
        raise ValueError("章号应为正整数。")
    with _locked(name, expected_version) as (files, version):
        chapters = dict(_chapter_files(files))
        if chapters:
            if chapter not in chapters:
                raise ValueError(f"未找到第{chapter}章分章文件，请核对进度。")
            from manuscript import check_chapter_file

            filename = chapters[chapter]
            check_chapter_file(chapter, files[filename], source=filename)
        elif "story.md" in files and "state.md" not in files:
            from manuscript import inspect_progress

            progress = inspect_progress(files["story.md"], _outline(files))
            if progress["issues"] or chapter not in progress["numbers"]:
                raise ValueError(f"未找到第{chapter}章正文，请核对进度。")
        else:
            raise ValueError("未找到可分章记录摘要的正文，请核对进度。")
        target = files.copy()
        _apply_summary(target, chapter, summary)
        if target == files:
            return {"name": name, "chapter": chapter, "backup": None, "version": version}
        backup = _save(name, files, version)
        _replace_work(name, files, target)
        return {"name": name, "chapter": chapter, "backup": backup, "version": _digest(_encode(target))}


def read_summaries(name, chapters=None):
    """只读提取按章摘要；可按章号列表按需筛选。"""
    from manuscript import parse_summaries

    files = _read_files(name)
    summaries = parse_summaries(files.get("summaries.md", ""))
    if chapters is None:
        return summaries
    if type(chapters) is int:
        chapters = [chapters]
    if not isinstance(chapters, (list, tuple, set)):
        raise ValueError("chapters 应为章号列表。")
    selected = {}
    for number in chapters:
        if type(number) is not int or number < 1:
            raise ValueError("章号应为正整数。")
        if number in summaries:
            selected[number] = summaries[number]
    return selected


def restore_snapshot(name, snapshot, *, expected_version):
    """恢复整组文件。返回恢复前的快照编号，原稿为空或已经一致时返回 None。"""
    target = read_snapshot(name, snapshot)
    with _locked(name, expected_version) as (current, version):
        if current == target:
            return None
        backup = _save(name, current, version) if current else None
        _replace_work(name, current, target)
        return backup


def check_work(name):
    """在同一只读版本上核对结构、引文、断点、摘要和合订本。"""
    from manuscript import inspect_progress

    raw = None
    try:
        raw = _read_files(name)
        view = _view(name, raw)
        story = view.get("story.md", "")
        progress = inspect_progress(story, view.get("outline.md", ""))
        merged = _merged_report(raw, story)
        _, summary_issues = _summaries(raw)
        citations = [note for note in progress["warnings"] if note.startswith("接续引文")]
        needs_sync = []
        directory_issues = []
        if story and progress["record_matches"] is not True:
            needs_sync.append("断点")
            if _chapter_files(raw):
                directory_issues.append("分章合成的正文与断点不符，请核对手工改稿或作品目录改名。")
        if merged["stale"]:
            needs_sync.append("story.md")
        if summary_issues:
            needs_sync.append("summaries.md")
        return {
            "name": name, "version": _digest(_encode(raw)), "chapters": progress["numbers"],
            "total": progress["total"], "recorded_status": progress["recorded_status"],
            "record_matches": progress["record_matches"], "expected": progress["expected"],
            "resume": progress["resume"], "issues": progress["issues"],
            "warnings": progress["warnings"] + directory_issues + summary_issues,
            "citations": citations, "summary_issues": summary_issues, "directory_issues": directory_issues,
            "merged": merged, "needs_sync": needs_sync,
        }
    except (OSError, ValueError) as error:
        return {
            "name": name, "version": _digest(_encode(raw)) if raw is not None else None,
            "issues": [str(error)], "directory_issues": [str(error)],
        }


def sync_work(name, *, expected_version):
    """手工改稿后显式同步断点与合订本，保护现状、伏笔、摘要及人工改动。"""
    from manuscript import rebuild_record

    with _locked(name, expected_version) as (files, version):
        view = _view(name, files)
        story = view.get("story.md", "")
        outline = view.get("outline.md", "")
        if not story:
            raise ValueError("没有可同步的正文。")
        chapters = _chapter_files(files)
        updated_outline, info = rebuild_record(story, outline)
        target = files.copy()
        if updated_outline != outline:
            if "state.md" in files:
                prefix = _outline_prefix(files["outline.md"])
                if not updated_outline.startswith(prefix):
                    raise ValueError("请核对大纲和 state.md 中的接续位置。")
                target["outline.md"] = files["outline.md"]
                target["state.md"] = updated_outline[len(prefix):]
            else:
                target["outline.md"] = updated_outline
        if chapters and "story.md" in files and files["story.md"] != story:
            _guard_merged_story(files, story)
            target["story.md"] = story
        _, summary_report = _summaries(files)
        changed = target != files
        backup = None
        if changed:
            backup = _save(name, files, version)
            _replace_work(name, files, target)
        updated_files = sorted(key for key in target.keys() | files.keys()
                               if target.get(key) != files.get(key))
        return {
            "name": name, "changed": changed, "backup": backup,
            "version": _digest(_encode(target)), "updated": updated_files,
            "record": info,
            "summary_issues": summary_report,
        }
