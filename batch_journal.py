"""桌面批次断点。仅在整理引擎确认提交后推进游标，以文件身份核对恢复范围。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from app_config import resolve_app_path
from audio_tags import AUDIO_EXTS
from cue_sheet import CueTrack


def batch_scope(cfg: dict, root: Path) -> str:
    """读取目录、输出方式或曲库变动时，原断点仍归原路径所有。"""
    paths = cfg["paths"]
    key = [os.path.normcase(os.path.abspath(resolve_app_path(paths[k], root)))
           for k in ("input", "library", "database", "unmatched")]
    return json.dumps([*key, cfg["organize"]["save_to_source_dir"]])


def _stamp(path: Path) -> list[int]:
    try:
        info = path.lstat()
    except (OSError, ValueError):
        return []
    if not stat.S_ISREG(info.st_mode):
        return []
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


class Target(NamedTuple):
    path: str
    stamp: list[int]
    number: int = 0
    audio: str = ""
    audio_stamp: list[int] | None = None

    @classmethod
    def capture(cls, task: Path | CueTrack) -> Target:
        if isinstance(task, CueTrack):
            return cls(str(task.sheet.absolute()), _stamp(task.sheet), task.number,
                       str(task.source.absolute()), _stamp(task.source))
        return cls(str(task.absolute()), _stamp(task))

    def matches(self, allowed: set[str], split: bool) -> bool:
        path = Path(self.path)
        if not path.is_absolute() or not self.stamp or _stamp(path) != self.stamp:
            return False
        if self.number:
            audio = Path(self.audio)
            return (split and path.suffix.lower() == ".cue" and audio.parent == path.parent
                    and audio.suffix.lower() in allowed and bool(self.audio_stamp)
                    and _stamp(audio) == self.audio_stamp)
        return path.suffix.lower() in allowed


@dataclass
class BatchState:
    pending: list[Target] = field(default_factory=list)
    failures: list[tuple[dict[str, str], Target]] = field(default_factory=list)

    def select(self, cfg: dict, action: str, index: int = 0) -> tuple[list[Target], BatchState]:
        """只取当前操作覆盖的文件，保留未选中的失败项和中途停止的队列。"""
        org = cfg["organize"]
        allowed = set(AUDIO_EXTS).intersection(e.lower() for e in org["supported_extensions"])
        split = org["split_cue"]
        waiting = BatchState()
        selected = []
        if action == "resume":
            waiting.failures.extend(self.failures)
            for item in self.pending:
                if item.matches(allowed, split):
                    selected.append(item)
                else:
                    waiting.unavailable(item)
        else:
            waiting.pending.extend(self.pending)
            for i, (issue, item) in enumerate(self.failures):
                if ((action == "retry_all" or i == index) and issue["status"] != "升级失败"
                        and item.matches(allowed, split)):
                    selected.append(item)
                    continue
                waiting.failures.append((issue, item))
        return selected, waiting

    def unavailable(self, item: Target) -> None:
        self.failures.append(({
            "orig": Path(item.path).name, "path": item.path, "status": "待核对",
            "reason": "文件缺失、已变动或不符合当前扫描设置，请核对后重新选择。",
        }, item))


class BatchJournal:
    """一次写入有序任务清单，后续只保存已提交的位置与新增的失败明细。"""

    def __init__(self, root: Path, cfg: dict, warn: Callable[[str], None]):
        self.path = root / ".musiclibrary-batch.db"
        self.scope = batch_scope(cfg, root)
        self.warn = warn
        self.id = uuid4().hex
        self.state = BatchState()
        self.plan: list[Target] | None = None
        self.position = self.done = self._written = self._failures = 0
        self._last = 0.0
        self._disabled = False
        self.requested: list[Target] = []

    def read(self) -> BatchState:
        if not self.path.is_file():
            return BatchState()
        try:
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db:
                db.execute("BEGIN")
                row = db.execute("SELECT plan, done FROM batch_queue JOIN batch_state USING(scope) WHERE scope=?",
                                 (self.scope,)).fetchone()
                if not row:
                    return BatchState()
                pending = [Target(*item) for item in json.loads(row[0])[row[1]:]]
                failures = []
                for data, in db.execute("SELECT data FROM batch_issues WHERE scope=? ORDER BY rowid", (self.scope,)):
                    issue, target = json.loads(data)
                    if not all(isinstance(issue[k], str) for k in ("orig", "status", "reason", "path")):
                        raise ValueError("待处理清单格式无效")
                    failures.append((issue, Target(*target)))
                return BatchState(pending, failures)
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            self.warn(f"无法读取上次整理断点（{exc}）")
            return BatchState()

    def start(self, tasks: list[Path | CueTrack]) -> None:
        self.plan = [Target.capture(task) for task in tasks]
        # 读取时可能因 CUE 引用变化而无法再展开原来的某轨。
        if self.requested:
            planned = {(t.path, t.number): t for t in self.plan}
            failed = {item.path for _, item in self.state.failures}
            for item in self.requested:
                found = planned.get((item.path, item.number))
                if found and found != item:
                    self.plan = None
                    raise ValueError("恢复检索前文件发生了变化，请重新核对。")
                if not found and item.path not in failed:
                    self.state.unavailable(item)
        self._flush(initial=True)

    def issue(self, issue: dict[str, str]) -> None:
        # 处理失败前可能已移动文件，使用引擎返回的真实位置。
        if self.plan and self.position < len(self.plan) and self.plan[self.position].path == issue["path"]:
            item = self.plan[self.position]
        else:
            item = Target.capture(Path(issue["path"]))
        self.state.failures.append((issue, item))

    def checkpoint(self, completed: int) -> None:
        self.done = completed
        if not self.plan or completed >= len(self.plan):
            # 歌曲都已入库后，自动升级歌手目录仍可能报告失败。在 finish 中一并写入。
            return
        # 大量本地命中时控制刷盘频率，缓慢的联网批次也能及时保存。
        elapsed = time.monotonic() - self._last
        if self.done > self._written and (elapsed >= 5 or (elapsed >= 1 and self.done - self._written >= 128)):
            self._flush()

    def finish(self) -> BatchState:
        if self.plan is None:
            return self.read()
        if self._written != self.done or self._failures != len(self.state.failures):
            self._flush()
        self.state.pending = self.plan[self.done:] + self.state.pending
        return self.state

    def _flush(self, initial: bool = False) -> None:
        if self._disabled:
            return
        try:
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if initial:
                    # 游标单独存储，更新时无需重写包含数万条路径的任务清单。
                    db.execute("CREATE TABLE IF NOT EXISTS batch_state(scope TEXT PRIMARY KEY, id TEXT, done INTEGER)")
                    db.execute("CREATE TABLE IF NOT EXISTS batch_queue(scope TEXT PRIMARY KEY, plan TEXT)")
                    db.execute("CREATE TABLE IF NOT EXISTS batch_issues(scope TEXT, data TEXT)")
                    db.execute("DELETE FROM batch_issues WHERE scope=?", (self.scope,))
                    db.execute("INSERT OR REPLACE INTO batch_state VALUES (?,?,0)", (self.scope, self.id))
                    db.execute("INSERT OR REPLACE INTO batch_queue VALUES (?,?)",
                               (self.scope, json.dumps(self.plan + self.state.pending)))
                elif not db.execute("UPDATE batch_state SET done=? WHERE scope=? AND id=?",
                                    (self.done, self.scope, self.id)).rowcount:
                    raise sqlite3.Error("另一个窗口已经开始新的整理任务")
                db.executemany("INSERT INTO batch_issues VALUES (?, ?)",
                               ((self.scope, json.dumps(row)) for row in self.state.failures[self._failures:]))
                if self.done == len(self.plan) and not self.state.pending:
                    if self.state.failures:
                        db.execute("UPDATE batch_queue SET plan='[]' WHERE scope=?", (self.scope,))
                    else:
                        db.execute("DELETE FROM batch_queue WHERE scope=?", (self.scope,))
                        db.execute("DELETE FROM batch_state WHERE scope=?", (self.scope,))
            self._written = self.done
            self._failures = len(self.state.failures)
            self._last = time.monotonic()
        except (sqlite3.Error, OSError) as exc:
            self._disabled = True
            self.warn(f"整理断点保存失败，关闭程序前请导出待处理清单（{exc}）")
