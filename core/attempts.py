import hashlib
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4


HISTORY_DB = Path(__file__).resolve().parents[1] / "logs" / "submissions.sqlite3"


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def recent_attempts(path: Path = HISTORY_DB):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path)) as db:
        return db.execute("""SELECT id, target, updated, state, COALESCE(detail, '')
                             FROM attempts ORDER BY started DESC LIMIT 20""").fetchall()


class Attempt:
    def __init__(self, target: datetime, path: Path = HISTORY_DB,
                 notify: Callable[[str, str], None] | None = None):
        self.path = path
        self.notify = notify
        self.id = uuid4().hex
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                id TEXT PRIMARY KEY, target TEXT, started TEXT, updated TEXT, state TEXT,
                detail TEXT, click_key TEXT UNIQUE, reserved TEXT)""")
            db.execute("INSERT INTO attempts(id,target,started,updated,state) VALUES(?,?,?,?,?)",
                       (self.id, target.isoformat(), now(), now(), "等待开始"))

    def record(self, state: str, detail: str = "") -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE attempts SET state=?, detail=?, updated=? WHERE id=?",
                       (state, detail, now(), self.id))
        self._announce(state, detail)

    def _announce(self, state: str, detail: str = "") -> None:
        if self.notify:
            self.notify(state, detail)
        else:
            print(f"{state} {detail}".rstrip(), flush=True)

    def reserve(self, url: str, student_id: str, *, previous_urls: Iterable[str] = ()) -> None:
        key = hashlib.sha256((url + "\0" + student_id).encode()).hexdigest()
        previous_keys = {hashlib.sha256((previous + "\0" + student_id).encode()).hexdigest()
                         for previous in previous_urls if previous != url}
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                if previous_keys:
                    db.execute("BEGIN IMMEDIATE")
                    placeholders = ", ".join("?" for _ in previous_keys)
                    existing = db.execute(f"SELECT 1 FROM attempts WHERE click_key IN ({placeholders}) LIMIT 1",
                                          tuple(previous_keys)).fetchone()
                    if existing:
                        raise ValueError("同一表单和学号已有提交尝试，请在网站核对记录。")
                db.execute("UPDATE attempts SET click_key=?, reserved=?, updated=?, state=? WHERE id=?",
                           (key, now(), now(), "正在提交", self.id))
        except sqlite3.IntegrityError:
            raise ValueError("同一表单和学号已有提交尝试，请在网站核对记录。") from None
        self._announce("正在提交")

    @property
    def reserved(self) -> bool:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT reserved IS NOT NULL FROM attempts WHERE id=?", (self.id,)).fetchone()[0]
