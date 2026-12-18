"""只读列出本地作品，按需在作品的 .history 里保存和恢复正文与大纲。"""

import hashlib
import json
import os
import re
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


def restore_snapshot(name, snapshot, *, expected_version):
    """恢复整组文件。返回恢复前的快照编号，原稿为空或已经一致时返回 None。"""
    target = read_snapshot(name, snapshot)
    folder = _work(name)
    with _locked(name, expected_version) as (current, version):
        if current == target:
            return None
        backup = _save(name, current, version) if current else None
        expected = current.copy()
        changed = []
        try:
            for filename in _FILES:
                if current.get(filename) == target.get(filename):
                    continue
                if read_work(name)[0] != expected:
                    raise ValueError("恢复期间稿件发生变化，请重新核对。")
                _replace(folder / filename, target.get(filename))
                changed.append(filename)
                if filename in target:
                    expected[filename] = target[filename]
                else:
                    del expected[filename]
            if read_work(name)[0] != target:
                raise ValueError("恢复后校验失败。")
        except BaseException:
            for filename in reversed(changed):
                if read_work(name)[0].get(filename) == target.get(filename):
                    _replace(folder / filename, current.get(filename))
            raise
        return backup
