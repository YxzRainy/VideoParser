"""Single-host SQLite storage. Never store media URLs, passwords or raw session keys."""
import getpass
import hashlib
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

ROOT = Path(os.environ.get("STATE", "/state"))
LIMIT = int(os.getenv("DAILY_LIMIT", "30"))
TTL = 12 * 3600
HASH_SLOTS = threading.BoundedSemaphore(2)


@contextmanager
def db():
    conn = sqlite3.connect(ROOT / "accounts.sqlite", timeout=6)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init():
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with db() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, name TEXT UNIQUE, salt BLOB, password BLOB,
            admin INTEGER DEFAULT 0, banned INTEGER DEFAULT 0, day INTEGER DEFAULT 0, used INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, uid INTEGER, expires INTEGER);
        CREATE INDEX IF NOT EXISTS session_user ON sessions(uid);
        CREATE TABLE IF NOT EXISTS limits(k TEXT PRIMARY KEY, n INTEGER, expires INTEGER);
        CREATE INDEX IF NOT EXISTS limit_expiry ON limits(expires);
        CREATE TABLE IF NOT EXISTS stats(day INTEGER, event TEXT, n INTEGER, PRIMARY KEY(day,event));
        """)


def now():
    return int(time.time())


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def record(event):
    with db() as c:
        c.execute("INSERT INTO stats VALUES (?,?,1) ON CONFLICT(day,event) DO UPDATE SET n=n+1",
                  (now()//86400, event))


def take(key, maximum, seconds):
    t = now()
    with db() as c:
        c.execute("DELETE FROM limits WHERE expires<=?", (t,))
        row = c.execute("""INSERT INTO limits VALUES (?,1,?)
            ON CONFLICT(k) DO UPDATE SET n=n+1 RETURNING n,expires""", (digest(key),t+seconds)).fetchone()
    if row["n"] > maximum:
        record("limited")
        raise HTTPException(429, "请求过于频繁，请稍后再试", headers={"Retry-After":str(row["expires"]-t)})


def credentials(name, password, create=False, admin=False):
    if not re.fullmatch(r"[a-z0-9_]{3,32}", name) or not 12 <= len(password) <= 128:
        raise HTTPException(400, "用户名使用 3–32 位字母、数字或下划线，密码需 12–128 位")
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
    salt = secrets.token_bytes(16) if not row else row["salt"]
    if not HASH_SLOTS.acquire(False):
        raise HTTPException(429, "登录服务忙，请稍后重试")
    try:
        value = hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=192*1024**2)
    finally:
        HASH_SLOTS.release()
    if create:
        with db() as c:
            try:
                return c.execute("INSERT INTO users(name,salt,password,admin) VALUES (?,?,?,?)",
                                 (name,salt,value,int(admin))).lastrowid
            except sqlite3.IntegrityError:
                raise HTTPException(409, "此用户名不可用") from None
    if not row or not secrets.compare_digest(value,row["password"]) or row["banned"]:
        record("failed_login")
        raise HTTPException(401, "登录失败，请检查账号和密码")
    return row["id"]


def issue(uid):
    token = secrets.token_urlsafe(32)
    with db() as c:
        c.execute("DELETE FROM sessions WHERE expires<=?", (now(),))
        c.execute("DELETE FROM sessions WHERE uid=?", (uid,))
        c.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token),uid,now()+TTL))
        c.execute("DELETE FROM stats WHERE day<?", (now()//86400-30,))
    return token


def user(token):
    with db() as c:
        row = c.execute("""SELECT id,name,admin,CASE WHEN day=? THEN used ELSE 0 END used
            FROM sessions JOIN users ON uid=id WHERE token=? AND expires>? AND NOT banned""",
            (now()//86400,digest(token),now())).fetchone()
    return dict(row, limit=LIMIT) if row else None


def charge(uid):
    day = now()//86400
    with db() as c:
        result = c.execute("""UPDATE users SET used=CASE WHEN day=? THEN used+1 ELSE 1 END, day=?
            WHERE id=? AND NOT banned AND (day<>? OR used<?) RETURNING used""",
            (day,day,uid,day,LIMIT)).fetchone()
    if not result:
        record("quota")
        raise HTTPException(429, "今日解析次数已用完，UTC 零点恢复")
    return result["used"]


def dashboard(page):
    with db() as c:
        rows = c.execute("""SELECT id,name,admin,banned,CASE WHEN day=? THEN used ELSE 0 END used
            FROM users ORDER BY id DESC LIMIT 51 OFFSET ?""", (now()//86400,50*page)).fetchall()
        events = dict(c.execute("SELECT event,n FROM stats WHERE day=?", (now()//86400,)))
        return {"users":[dict(r) for r in rows[:50]],"more":len(rows)>50,"events":events}


def block(uid, banned):
    with db() as c:
        if not c.execute("UPDATE users SET banned=? WHERE id=? AND NOT admin", (banned,uid)).rowcount:
            raise HTTPException(404, "找不到可操作的用户")
        c.execute("DELETE FROM sessions WHERE uid=?", (uid,))
    record("ban" if banned else "unban")


if __name__ == "__main__":
    init()
    if len(sys.argv) != 2:
        sys.exit("用法：python accounts.py 管理员用户名")
    password = getpass.getpass("管理员密码（至少 12 位）：")
    if password != getpass.getpass("再次输入："):
        sys.exit("两次输入不一致")
    try:
        credentials(sys.argv[1].lower(), password, create=True, admin=True)
    except HTTPException as exc:
        sys.exit(exc.detail)
    print("已建立独立管理员账号")
