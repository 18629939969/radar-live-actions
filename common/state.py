"""持久化状态（原子写 JSON）+ 文件锁（flock）+ 日志。"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path


class JsonState(dict):
    """dict 子类：load() 读取，save() 原子写入（写临时文件后 os.replace，断电/被杀也不会写坏）。"""

    def __init__(self, path: str | Path):
        super().__init__()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file():
            try:
                self.update(json.loads(self.path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                bad = self.path.with_suffix(".corrupt.json")
                os.replace(self.path, bad)          # 损坏文件改名保留，重新开始

    def save(self):
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)


class RunLock:
    """非阻塞文件锁：上一轮还没跑完时，本轮直接退出。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = None

    def acquire(self) -> bool:
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.fh.write(str(os.getpid()))
            self.fh.flush()
            return True
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            return False

    def release(self):
        if self.fh:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()
            self.fh = None


def get_logger(name: str, log_dir: str | Path) -> logging.Logger:
    """同时输出到终端和 logs/<name>.log（单文件 5MB，保留 5 份滚动）。"""
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(Path(log_dir) / f"{name}.log", maxBytes=5 * 1024 * 1024, backupCount=5,
                             encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger
