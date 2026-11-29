#!/usr/bin/env python3
"""
Надёжное хранилище JSON-файлов данных (только stdlib).

- read_json: отсутствующий файл -> значение по умолчанию; повреждённый -> JsonStoreError
  (никогда не возвращаем пустую базу молча — иначе следующая запись затрёт данные).
- atomic_write_json: запись во временный файл в том же каталоге + fsync + os.replace.
- locked: эксклюзивная межпроцессная блокировка (fcntl.flock на <path>.lock),
  реентерабельная в пределах одного потока.
- daily_backup: не чаще раза в сутки копия в <dir>/backups/<name>.<YYYY-MM-DD>.json,
  хранятся последние `keep` копий.
"""
import contextlib
import fcntl
import json
import os
import re
import shutil
import tempfile
import threading
import time

__all__ = ["JsonStoreError", "read_json", "atomic_write_json", "locked", "daily_backup"]


class JsonStoreError(Exception):
    """Файл данных существует, но не читается как JSON (повреждён/нечитаем)."""


def read_json(path, default_factory):
    """Читает JSON. Нет файла -> default_factory(). Файл повреждён -> JsonStoreError."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default_factory()
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise JsonStoreError(f"Файл данных повреждён: {path}: {e}") from e
    except OSError as e:
        raise JsonStoreError(f"Файл данных не читается: {path}: {e}") from e


def _fsync_dir(dirname):
    try:
        fd = os.open(dirname, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_json(path, data):
    """Атомарно записывает data в path: tmp в том же каталоге, flush, fsync, os.replace."""
    dirname = os.path.dirname(os.path.abspath(path))
    os.makedirs(dirname, exist_ok=True)
    # Сериализуем заранее: ошибка сериализации не должна оставлять мусор на диске.
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp_path = tempfile.mkstemp(dir=dirname, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_path, os.stat(path).st_mode & 0o7777)
        except FileNotFoundError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise
    _fsync_dir(dirname)


class _PathLock:
    __slots__ = ("rlock", "depth", "fd")

    def __init__(self):
        self.rlock = threading.RLock()
        self.depth = 0
        self.fd = None


_registry_guard = threading.Lock()
_registry = {}


def _path_lock(lock_path):
    key = os.path.realpath(lock_path)
    with _registry_guard:
        pl = _registry.get(key)
        if pl is None:
            pl = _PathLock()
            _registry[key] = pl
        return pl


@contextlib.contextmanager
def locked(path):
    """Эксклюзивная блокировка файла данных `path` (через `path + '.lock'`).

    Потоки одного процесса сериализуются через RLock, процессы — через fcntl.flock.
    Повторный вход тем же потоком не блокирует.
    """
    lock_path = str(path) + ".lock"
    pl = _path_lock(lock_path)
    pl.rlock.acquire()
    try:
        if pl.depth == 0:
            os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            pl.fd = fd
        pl.depth += 1
    except BaseException:
        pl.rlock.release()
        raise
    try:
        yield
    finally:
        pl.depth -= 1
        if pl.depth == 0:
            fd, pl.fd = pl.fd, None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        pl.rlock.release()


def daily_backup(path, keep=14, today=None):
    """Не чаще раза в сутки копирует `path` в <dir>/backups/<name>.<YYYY-MM-DD>.json.

    Хранит последние `keep` копий этого файла. Повреждённый файл не копируется
    (JsonStoreError), чтобы не вытеснять им хорошие снимки. Возвращает путь
    созданной копии или None, если копия не создавалась.
    `today` — дата 'YYYY-MM-DD' (по умолчанию — локальная дата системы).
    """
    if not os.path.exists(path):
        return None
    day = today or time.strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError(f"Некорректная дата снимка: {day!r}")
    dirname = os.path.dirname(os.path.abspath(path))
    stem = os.path.basename(path)
    if stem.endswith(".json"):
        stem = stem[: -len(".json")]
    backup_dir = os.path.join(dirname, "backups")
    target = os.path.join(backup_dir, f"{stem}.{day}.json")

    created = None
    with locked(path):
        if not os.path.exists(target):
            read_json(path, dict)  # повреждённый файл -> JsonStoreError, копию не делаем
            os.makedirs(backup_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=backup_dir, prefix="." + stem + ".", suffix=".tmp")
            os.close(fd)
            try:
                shutil.copy2(path, tmp_path)
                os.replace(tmp_path, target)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_path)
                raise
            created = target

    if os.path.isdir(backup_dir):
        pattern = re.compile(re.escape(stem) + r"\.\d{4}-\d{2}-\d{2}\.json")
        ours = sorted(n for n in os.listdir(backup_dir) if pattern.fullmatch(n))
        for old in ours[: max(0, len(ours) - max(1, int(keep)))]:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(backup_dir, old))
    return created
