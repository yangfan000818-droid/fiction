"""读取本地作品、追加章节，按需保存和恢复正文与大纲。"""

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
_FILES = ("story.md", "outline.md")
_ID = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{64}")


def _work(name):
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name or "\\" in name:
        raise ValueError("请传入作品目录名。")
    folder = _ROOT / name
    if _ROOT.is_symlink() or folder.is_symlink() or not folder.is_dir():
        raise ValueError("请检查作品目录和符号链接。")
    return folder


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"请检查文件或符号链接：{path.name}")
    return path.read_bytes().decode("utf-8")


def _encode(files):
    return json.dumps(files, ensure_ascii=False, sort_keys=True)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_work(name):
    """返回现有稿件的文件名到全文映射，以及这组文件的版本。"""
    folder = _work(name)
    files = {}
    for filename in _FILES:
        path = folder / filename
        if path.is_symlink() or path.exists():
            files[filename] = _read(path)
    return files, _digest(_encode(files))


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


def writing_context(name=None, *, language="zh"):
    """一次取本章材料。version 同时覆盖正文和大纲，revision 只覆盖正文。"""
    from manuscript import chapter_material, inspect_progress

    if name is None:
        name = current_work()
        if name is None:
            return None
    files, version = read_work(name)
    story = files.get("story.md", "")
    outline = files.get("outline.md", "")
    progress = inspect_progress(story, outline, language=language, tail_chars=1201)
    context = {"name": name, "version": version, "original_chars": len(story)}
    for key in ("revision", "expected", "total", "recorded_status", "record_matches", "resume"):
        context[key] = progress[key]
    for key in ("issues", "warnings"):
        notes = progress[key]
        context[key] = notes[:3]
        if len(notes) > 3:
            context[key].append(f"另有 {len(notes) - 3} 条，请查完整进度。")
    preferences = _ROOT.parent / "preferences.md"
    if preferences.is_file():
        prefs = _read(preferences)
        if len(prefs) > 1600:
            prefs = prefs[:800] + "\n…按需补读 preferences.md…\n" + prefs[-800:]
        context["preferences"] = prefs
    context.update(chapter_material(story, outline, progress["resume"]))
    context["tail"] = progress["tail"][-1200:]
    context["tail_truncated"] = len(progress["tail"]) > 1200
    return context


def chapter_packet(name=None, *, request=""):
    """主编保留版本号，只把 material 交给子代理。异常时不派稿。"""
    from manuscript import chapter_limit

    context = writing_context(name)
    if not context:
        raise ValueError("请用 versions.list_works() 核对作品。")
    point = context["resume"]
    if (context["issues"] or not point or point["kind"] != "pending"
            or context["recorded_status"] in ("待审稿", "已完稿")
            or (context["total"] and context["record_matches"] is not True)):
        raise ValueError(f"请转入写作规则，先核对进度。\n{context}")
    lines = [
        f"《{context['name']}》已写 {context['total']} 字，本次写第{point['number']}章。",
        re.sub(r"(?m)^- 断点｜.*\n?", "", context["outline"]),
    ]
    # 长大纲只补回被省略的计划，下一章的动作留到下一次派稿。
    plan = context.get("plan", "")
    following = context.get("following", "")
    for section in (plan, following):
        if section and section not in context["outline"]:
            lines.append(section)
    if context.get("preferences"):
        lines.append("长期偏好\n" + context["preferences"])
    for chapter, page in context.get("sources", {}).items():
        lines.append(f"第{chapter}章原文\n{page['text']}")
        if page["next"]:
            lines.append(f"本章有后文，按需从 offset={page['next']} 补读。")
    tail = context["tail"]
    if tail:
        # 长章尽量从完整段落开始，短章保留全文。
        if context["tail_truncated"]:
            parts = tail.rsplit("\n\n", 2)
            if len(parts) > 1:
                tail = "\n\n".join(parts[1:])
        lines.append("上章结尾\n" + tail)
    lines.extend(context["warnings"])
    return {
        "name": context["name"], "version": context["version"], "number": point["number"],
        "stop": chapter_limit(request, point["number"]),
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
    if (not isinstance(files, dict) or not files or not files.keys() <= set(_FILES)
            or not all(isinstance(value, str) for value in files.values())):
        raise ValueError("快照内容无效。")
    return files


@contextmanager
def _lock(history):
    """同一作品的保存和恢复互斥。进程退出时由系统释放锁。"""
    if os.name == "nt":
        import msvcrt

        lock = history / ".lock"
        if lock.is_symlink():
            raise ValueError("请检查历史目录中的锁文件。")
        with lock.open("a+b") as stream:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            yield
        return

    import fcntl

    descriptor = os.open(history, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def _locked(name, expected_version):
    history = _history(name)
    history.mkdir(exist_ok=True)
    with _lock(history):
        files, version = read_work(name)
        if version != expected_version:
            raise ValueError("正文或大纲已变化，请重新核对。")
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


def _replace_work(name, current, target):
    """持锁更新两个文件。失败时只回滚本次写入且未被再次修改的文件。"""
    folder = _work(name)
    expected = current.copy()
    changed = []
    try:
        for filename in _FILES:
            if current.get(filename) == target.get(filename):
                continue
            if read_work(name)[0] != expected:
                raise ValueError("写入期间稿件发生变化，请重新核对。")
            _replace(folder / filename, target.get(filename))
            changed.append(filename)
            if filename in target:
                expected[filename] = target[filename]
            else:
                del expected[filename]
        if read_work(name)[0] != target:
            raise ValueError("写入后校验失败。")
    except BaseException:
        for filename in reversed(changed):
            if read_work(name)[0].get(filename) == target.get(filename):
                _replace(folder / filename, current.get(filename))
        raise


def preview_chapter(name, chapter, *, expected_version, state="", clues=None, language="zh"):
    """审稿前按正式保存的规则试排并计数，不写文件或创建历史目录。"""
    from manuscript import prepare_chapter

    files, version = read_work(name)
    if version != expected_version:
        raise ValueError("正文或大纲已变化，请重新核对。")
    return prepare_chapter(
        files.get("story.md", ""), files.get("outline.md", ""), name, chapter,
        state=state, clues=clues, language=language,
    )[2]


def append_chapter(name, chapter, *, expected_version, state="", clues=None, language="zh"):
    """只追加计划中的下一章。接续与正文一同校验、写入，返回磁盘已核对的进度。"""
    from manuscript import prepare_chapter

    with _locked(name, expected_version) as (files, _):
        story, outline, report = prepare_chapter(
            files.get("story.md", ""), files.get("outline.md", ""), name, chapter,
            state=state, clues=clues, language=language,
        )
        _replace_work(name, files, {"story.md": story, "outline.md": outline})
        return report


def restore_snapshot(name, snapshot, *, expected_version):
    """恢复整组文件。返回恢复前的快照编号，原稿为空或已经一致时返回 None。"""
    target = read_snapshot(name, snapshot)
    with _locked(name, expected_version) as (current, version):
        if current == target:
            return None
        backup = _save(name, current, version) if current else None
        _replace_work(name, current, target)
        return backup
