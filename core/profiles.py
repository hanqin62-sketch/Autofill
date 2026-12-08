import re
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from core.form_detector import FIELD_NAMES, question_name, validate_custom_key


PROFILE_DB = Path(__file__).resolve().parents[1] / "config" / "profiles.sqlite3"


def phone_length_hint(phone: str) -> str:
    phone = phone.strip()
    digits = re.sub(r"[^0-9]", "", phone)
    if phone.startswith("+86"):
        digits = digits[2:]
    elif phone.startswith("+") or not re.match(r"1[3-9]", digits):
        return ""
    if len(digits) != 11:
        return f"当前号码部分有 {len(digits)} 位。若填写中国大陆手机号，请核对 11 位号码。"
    return ""


@dataclass(frozen=True, repr=False)
class Profile:
    name: str
    phone: str
    student_id: str
    extra: dict[str, str] = field(default_factory=dict)
    alias: str = ""
    other_names: dict[str, list[str]] = field(default_factory=dict)

    @property
    def answers(self) -> dict[str, str]:
        return {**{k: getattr(self, k) for k in FIELD_NAMES if getattr(self, k).strip()}, **self.extra}

    @property
    def submission_identity(self) -> str:
        return self.student_id or "profile:" + self.alias.strip()

    def __post_init__(self):
        seen = set()
        for key, value in self.extra.items():
            hint = validate_custom_key(key)
            if hint in seen or not value.strip():
                raise ValueError("自定义题目的名称重复或答案为空。")
            seen.add(hint)
        if not self.answers:
            raise ValueError("请至少填写一项个人信息或自定义答案。")
        for key, names in self.other_names.items():
            if key not in self.answers or not isinstance(names, list):
                raise ValueError("其他叫法需要对应一个已填写的答案。")
            for name in names:
                if not isinstance(name, str) or not question_name(name):
                    raise ValueError("其他叫法需要包含有效的题目名。")
                if re.search(r"密码|口令|验证码|password|passcode|onetimecode|^otp$", question_name(name)):
                    raise ValueError("登录密码和验证码应在浏览器中手动输入。")
        if self.phone and (not re.fullmatch(r"\+?[0-9][0-9 ()-]*", self.phone) or not (
            5 <= len(re.sub(r"\D", "", self.phone)) <= 15
        )):
            raise ValueError("请检查手机号的格式和位数。")


class ProfileStore:
    def __init__(self, path: Path = PROFILE_DB):
        self.path = path

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        db.execute("""CREATE TABLE IF NOT EXISTS profiles (
            alias TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL, student_id TEXT NOT NULL
        )""")
        db.execute("CREATE TABLE IF NOT EXISTS profile_answers (alias TEXT PRIMARY KEY, answers TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS profile_question_names (alias TEXT PRIMARY KEY, names TEXT NOT NULL)")
        return db

    def names(self) -> list[str]:
        with closing(self._connect()) as db:
            return [row[0] for row in db.execute("SELECT alias FROM profiles ORDER BY alias")]

    def get(self, alias: str) -> Profile | None:
        with closing(self._connect()) as db:
            row = db.execute("""SELECT name, phone, student_id, COALESCE(answers, '{}'), COALESCE(names, '{}')
                                FROM profiles LEFT JOIN profile_answers USING(alias)
                                LEFT JOIN profile_question_names USING(alias) WHERE alias=?""",
                             (alias,)).fetchone()
        return Profile(*row[:3], json.loads(row[3]), alias, json.loads(row[4])) if row else None

    def save(self, alias: str, profile: Profile) -> None:
        if not alias.strip():
            raise ValueError("方案名不能为空。")
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO profiles VALUES (?, ?, ?, ?)
                   ON CONFLICT(alias) DO UPDATE SET name=excluded.name, phone=excluded.phone,
                   student_id=excluded.student_id""",
                (alias, profile.name, profile.phone, profile.student_id),
            )
            db.execute("""INSERT INTO profile_answers VALUES (?,?)
                          ON CONFLICT(alias) DO UPDATE SET answers=excluded.answers""",
                       (alias, json.dumps(profile.extra, ensure_ascii=False)))
            db.execute("""INSERT INTO profile_question_names VALUES (?,?)
                          ON CONFLICT(alias) DO UPDATE SET names=excluded.names""",
                       (alias, json.dumps(profile.other_names, ensure_ascii=False)))
