"""SQLite 存储层：用户 / 模型别名 / 上游 / 客户端密钥。

设计：
- 每个登录用户（SSO 返回的 sub）拥有自己的一套别名与上游链，互不可见。
- config.yaml 仍然保留，只作为两件事的来源：① 老租户（gis 那把 key）的首次导入；
  ② 新用户首次登录时，默认克隆一套「系统模板」上游链，开箱即用。
- 运行期路由一律以库为准，改完即时生效，不再依赖配置文件的 mtime。
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from typing import Any

DB_PATH = os.environ.get("LLM_PROXY_DB", "/data/llm-proxy.db")

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sub TEXT UNIQUE NOT NULL,
  login TEXT,
  name TEXT,
  role TEXT NOT NULL DEFAULT 'user',
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  last_login TEXT
);

CREATE TABLE IF NOT EXISTS aliases(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  strategy TEXT NOT NULL DEFAULT 'priority',
  first_token_timeout REAL NOT NULL DEFAULT 15,
  total_budget REAL NOT NULL DEFAULT 180,
  cooldown_seconds INTEGER NOT NULL DEFAULT 60,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  UNIQUE(user_id, name)
);

CREATE TABLE IF NOT EXISTS providers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  alias_id INTEGER NOT NULL REFERENCES aliases(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  base_url TEXT NOT NULL,
  model TEXT NOT NULL,
  api_key TEXT NOT NULL DEFAULT '',
  priority INTEGER NOT NULL DEFAULT 99,
  timeout REAL NOT NULL DEFAULT 90,
  path_suffix TEXT NOT NULL DEFAULT '',
  extra_headers TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS client_keys(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  key TEXT UNIQUE NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  last_used_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_alias_user ON aliases(user_id);
CREATE INDEX IF NOT EXISTS idx_provider_alias ON providers(alias_id, priority);
CREATE INDEX IF NOT EXISTS idx_key_user ON client_keys(user_id);

-- 每次成功/失败的调用记一行；查询时按天聚合。量大就定期清理。
CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  day TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  alias_name TEXT NOT NULL DEFAULT '',
  provider_name TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  stream INTEGER NOT NULL DEFAULT 0,
  status INTEGER NOT NULL DEFAULT 200,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms INTEGER NOT NULL DEFAULT 0,
  estimated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_user_ts ON usage(user_id, ts);
CREATE INDEX IF NOT EXISTS idx_usage_prov_ts ON usage(provider_name, ts);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage(day);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with connect() as c:
        c.executescript(SCHEMA)
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


# ------------------------------------------------------------------ 用户
def get_user_by_sub(sub: str) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM users WHERE sub=?", (sub,)).fetchone()
    return dict(r) if r else None


def ensure_user(sub: str, login: str = "", name: str = "") -> dict:
    """登录回调里用：有就更新登录时间，没有就建。"""
    with connect() as c:
        r = c.execute("SELECT * FROM users WHERE sub=?", (sub,)).fetchone()
        if r:
            c.execute("UPDATE users SET login=COALESCE(NULLIF(?,''),login),"
                      " name=COALESCE(NULLIF(?,''),name), last_login=datetime('now','localtime')"
                      " WHERE id=?", (login, name, r["id"]))
            uid = r["id"]
        else:
            cur = c.execute("INSERT INTO users(sub,login,name,last_login) VALUES(?,?,?,datetime('now','localtime'))",
                            (sub, login, name))
            uid = cur.lastrowid
    return get_user(uid)


def get_user(uid: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return dict(r) if r else None


def set_role(uid: int, role: str) -> None:
    with connect() as c:
        c.execute("UPDATE users SET role=? WHERE id=?", (role, uid))


def touch_login(uid: int) -> None:
    with connect() as c:
        c.execute("UPDATE users SET last_login=datetime('now','localtime') WHERE id=?", (uid,))


def count_users() -> int:
    with connect() as c:
        return int(c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"])


# ------------------------------------------------------------------ 别名 / 上游
def list_aliases(uid: int) -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT * FROM aliases WHERE user_id=? ORDER BY id", (uid,)).fetchall()
        out = []
        for a in rows:
            d = dict(a)
            d["providers"] = [dict(p) for p in c.execute(
                "SELECT * FROM providers WHERE alias_id=? ORDER BY priority, id", (a["id"],)).fetchall()]
            out.append(d)
    return out


def get_alias(uid: int, name: str, only_enabled: bool = False) -> dict | None:
    sql = "SELECT * FROM aliases WHERE user_id=? AND name=?"
    if only_enabled:
        sql += " AND enabled=1"
    with connect() as c:
        a = c.execute(sql, (uid, name)).fetchone()
        if not a:
            return None
        d = dict(a)
        psql = "SELECT * FROM providers WHERE alias_id=?"
        if only_enabled:
            psql += " AND enabled=1"
        psql += " ORDER BY priority, id"
        d["providers"] = [dict(p) for p in c.execute(psql, (a["id"],)).fetchall()]
    return d


def get_alias_by_id(uid: int, aid: int) -> dict | None:
    with connect() as c:
        a = c.execute("SELECT * FROM aliases WHERE id=? AND user_id=?", (aid, uid)).fetchone()
    return dict(a) if a else None


def create_alias(uid: int, name: str, **kw) -> dict:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO aliases(user_id,name,strategy,first_token_timeout,total_budget,cooldown_seconds,enabled)"
            " VALUES(?,?,?,?,?,?,?)",
            (uid, name, kw.get("strategy") or "priority",
             float(kw.get("first_token_timeout") or 15),
             float(kw.get("total_budget") or 180),
             int(kw.get("cooldown_seconds") or 60),
             1 if kw.get("enabled", 1) else 0))
        aid = cur.lastrowid
    return get_alias_by_id(uid, aid)


def update_alias(uid: int, aid: int, **kw) -> dict | None:
    fields, vals = [], []
    for k in ("name", "strategy", "first_token_timeout", "total_budget", "cooldown_seconds", "enabled"):
        if k in kw and kw[k] is not None:
            fields.append(f"{k}=?")
            vals.append(kw[k])
    if fields:
        vals += [aid, uid]
        with connect() as c:
            c.execute(f"UPDATE aliases SET {', '.join(fields)} WHERE id=? AND user_id=?", vals)
    return get_alias_by_id(uid, aid)


def delete_alias(uid: int, aid: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM aliases WHERE id=? AND user_id=?", (aid, uid))


def add_provider(uid: int, alias: dict, **kw) -> dict:
    with connect() as c:
        nxt = c.execute("SELECT COALESCE(MAX(priority),0)+1 n FROM providers WHERE alias_id=?",
                        (alias["id"],)).fetchone()["n"]
        cur = c.execute(
            "INSERT INTO providers(user_id,alias_id,name,base_url,model,api_key,priority,timeout,"
            "path_suffix,extra_headers,enabled) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (uid, alias["id"], kw["name"], kw["base_url"].rstrip("/"), kw["model"],
             kw.get("api_key") or "", int(kw.get("priority") or nxt), float(kw.get("timeout") or 90),
             (kw.get("path_suffix") or "").strip("/"), kw.get("extra_headers") or "",
             1 if kw.get("enabled", 1) else 0))
        pid = cur.lastrowid
    return get_provider(uid, pid)


def get_provider(uid: int, pid: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM providers WHERE id=? AND user_id=?", (pid, uid)).fetchone()
    return dict(r) if r else None


def update_provider(uid: int, pid: int, **kw) -> dict | None:
    fields, vals = [], []
    for k in ("name", "base_url", "model", "api_key", "priority", "timeout",
              "path_suffix", "extra_headers", "enabled"):
        if k in kw and kw[k] is not None:
            v = kw[k]
            if k == "base_url":
                v = str(v).rstrip("/")
            if k == "path_suffix":
                v = str(v).strip("/")
            fields.append(f"{k}=?")
            vals.append(v)
    if fields:
        fields.append("updated_at=datetime('now','localtime')")
        vals += [pid, uid]
        with connect() as c:
            c.execute(f"UPDATE providers SET {', '.join(fields)} WHERE id=? AND user_id=?", vals)
    return get_provider(uid, pid)


def delete_provider(uid: int, pid: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM providers WHERE id=? AND user_id=?", (pid, uid))


def move_provider(uid: int, pid: int, direction: str) -> None:
    """和相邻一条交换 priority；priority 冲突时按 id 兜底，所以这里重排整条链。"""
    with connect() as c:
        row = c.execute("SELECT * FROM providers WHERE id=? AND user_id=?", (pid, uid)).fetchone()
        if not row:
            return
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM providers WHERE alias_id=? ORDER BY priority,id", (row["alias_id"],)).fetchall()]
        i = ids.index(pid)
        j = i - 1 if direction == "up" else i + 1
        if j < 0 or j >= len(ids):
            return
        ids[i], ids[j] = ids[j], ids[i]
        for n, x in enumerate(ids, 1):
            c.execute("UPDATE providers SET priority=? WHERE id=?", (n, x))


# ------------------------------------------------------------------ 客户端密钥
def new_key() -> str:
    prefix = os.environ.get("LLM_PROXY_KEY_PREFIX", "sk-llm-")
    return prefix + secrets.token_urlsafe(24).replace("-", "").replace("_", "")[:32]


def list_keys(uid: int) -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT * FROM client_keys WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    return [dict(r) for r in rows]


def add_key(uid: int, label: str = "") -> dict:
    for _ in range(5):
        k = new_key()
        try:
            with connect() as c:
                cur = c.execute("INSERT INTO client_keys(user_id,key,label) VALUES(?,?,?)", (uid, k, label))
                return dict(c.execute("SELECT * FROM client_keys WHERE id=?", (cur.lastrowid,)).fetchone())
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("生成密钥失败")


def delete_key(uid: int, kid: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM client_keys WHERE id=? AND user_id=?", (kid, uid))


def key_owner(key: str) -> dict | None:
    """客户端密钥 → 用户。停用的密钥、停用的用户都不算。"""
    if not key:
        return None
    with connect() as c:
        r = c.execute(
            "SELECT u.* FROM client_keys k JOIN users u ON u.id=k.user_id"
            " WHERE k.key=? AND k.enabled=1", (key,)).fetchone()
        if not r:
            return None
        # last_used_at 每把 key 最多每分钟打一次库
        c.execute("UPDATE client_keys SET last_used_at=datetime('now','localtime')"
                  " WHERE key=? AND (last_used_at IS NULL OR last_used_at < datetime('now','localtime','-1 minute'))",
                  (key,))
    return dict(r)


# ------------------------------------------------------------------ 模板 / 老租户导入
def seed_from_config(uid: int, aliases: list[dict], client_keys: list[dict] | None = None,
                     template: bool = False) -> None:
    """把 config.yaml 里的别名链克隆给某个用户（同名别名已存在则跳过）。

    template=True 用于新用户首次登录：只复制厂商、Base URL、模型名，不复制密钥，
    并且默认停用——SSO 若是开放注册的，绝不能把别人的 key 送给任何新账号。
    """
    existing = {a["name"] for a in list_aliases(uid)}
    for a in aliases or []:
        name = str(a.get("name") or "").strip()
        if not name or name in existing:
            continue
        new = create_alias(uid, name,
                           first_token_timeout=a.get("first_token_timeout"),
                           total_budget=a.get("total_budget"),
                           cooldown_seconds=a.get("cooldown_seconds"))
        for p in a.get("providers") or []:
            if not (p.get("base_url") and p.get("model")):
                continue
            add_provider(uid, new, name=str(p.get("name") or "upstream"),
                         base_url=str(p["base_url"]), model=str(p["model"]),
                         api_key="" if template else str(p.get("api_key") or ""),
                         priority=int(p.get("priority") or 99),
                         timeout=float(p.get("timeout") or 90),
                         path_suffix=p.get("path_suffix") or "",
                         extra_headers=json.dumps(p.get("extra_headers") or {}),
                         enabled=0 if template else 1)
    for k in client_keys or []:
        key = (k.get("key") if isinstance(k, dict) else k) or ""
        if not key:
            continue
        with connect() as c:
            if c.execute("SELECT 1 FROM client_keys WHERE key=?", (key,)).fetchone():
                continue
            label = (k.get("tenant") if isinstance(k, dict) else "") or "legacy"
            c.execute("INSERT INTO client_keys(user_id,key,label) VALUES(?,?,?)", (uid, key, label))


def import_legacy(cfg: dict) -> None:
    """老配置里的 client_keys 每把 key 都对应一个独立租户用户，保证升级不断线。"""
    keys = cfg.get("client_keys") or []
    aliases = cfg.get("aliases") or []
    if not keys:
        # 没有固定 key 的极简部署：留一个可登录后查看的系统用户
        return
    for k in keys:
        key = (k.get("key") if isinstance(k, dict) else k) or ""
        if not key:
            continue
        with connect() as c:
            if c.execute("SELECT 1 FROM client_keys WHERE key=?", (key,)).fetchone():
                # 这把 key 已经有归属（迁到登录账号了），别再复活一个 legacy 租户，
                # 否则每次重启都会多一份带密钥的孤儿链。
                continue
        tenant = (k.get("tenant") if isinstance(k, dict) else "") or "default"
        sub = f"legacy:{tenant}"
        user = get_user_by_sub(sub)
        if not user:
            with connect() as c:
                cur = c.execute("INSERT INTO users(sub,login,name,role) VALUES(?,?,?,'legacy')",
                                (sub, f"legacy-{tenant}", f"历史租户 {tenant}"))
                uid = cur.lastrowid
            seed_from_config(uid, aliases, [k])
            continue
        seed_from_config(user["id"], aliases, [k])


# ------------------------------------------------------------------ 用量统计
def add_usage(user_id: int, alias_name: str, provider_name: str, model: str,
              stream: bool, status: int, prompt: int = 0, completion: int = 0,
              total: int = 0, latency_ms: int = 0, estimated: bool = False) -> None:
    """记一条调用。任何异常都不能影响转发，调用方包在 try 里。"""
    now = int(time.time())
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    prompt, completion = max(0, int(prompt or 0)), max(0, int(completion or 0))
    total = max(0, int(total or 0)) or (prompt + completion)
    with connect() as c:
        c.execute("INSERT INTO usage(ts,day,user_id,alias_name,provider_name,model,stream,status,"
                  "prompt_tokens,completion_tokens,total_tokens,latency_ms,estimated)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (now, day, user_id, alias_name[:64], provider_name[:64], model[:80],
                   1 if stream else 0, int(status), prompt, completion, total,
                   int(latency_ms), 1 if estimated else 0))


def purge_usage(keep_days: int = 180) -> int:
    cutoff = int(time.time()) - keep_days * 86400
    with connect() as c:
        cur = c.execute("DELETE FROM usage WHERE ts<?", (cutoff,))
        return cur.rowcount


def _sum_row(row) -> dict:
    return {"requests": int(row["n"] or 0),
            "prompt": int(row["p"] or 0),
            "completion": int(row["c"] or 0),
            "tokens": int(row["t"] or 0),
            "errors": int(row["e"] or 0)}


def usage_summary(user_id: int, days: int = 7, global_view: bool = False) -> dict:
    """按天聚合的用量。start 取本地零点，避免“今日”只算半个自然日。"""
    days = max(1, min(int(days), 90))
    now = int(time.time())
    midnight = time.mktime(time.strptime(time.strftime("%Y-%m-%d", time.localtime(now)), "%Y-%m-%d"))
    start = int(midnight) - (days - 1) * 86400
    where = "ts>=?" + ("" if global_view else " AND user_id=?")
    args: list = [start] if global_view else [start, user_id]
    base = ("SELECT COUNT(*) n, SUM(prompt_tokens) p, SUM(completion_tokens) c, SUM(total_tokens) t,"
            " SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) e FROM usage WHERE " + where)
    with connect() as c:
        totals = _sum_row(c.execute(base, args).fetchone())

        daily_rows = c.execute(
            "SELECT day, COUNT(*) n, SUM(prompt_tokens) p, SUM(completion_tokens) c, SUM(total_tokens) t,"
            " SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) e FROM usage WHERE " + where +
            " GROUP BY day ORDER BY day", args).fetchall()
        by_day = {r["day"]: _sum_row(r) for r in daily_rows}

        by_provider = [dict(name=r["provider_name"] or "—", **_sum_row(r)) for r in c.execute(
            "SELECT provider_name, COUNT(*) n, SUM(prompt_tokens) p, SUM(completion_tokens) c,"
            " SUM(total_tokens) t, SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) e"
            " FROM usage WHERE " + where + " GROUP BY provider_name ORDER BY t DESC", args).fetchall()]

        by_alias = [dict(name=r["alias_name"] or "—", **_sum_row(r)) for r in c.execute(
            "SELECT alias_name, COUNT(*) n, SUM(prompt_tokens) p, SUM(completion_tokens) c,"
            " SUM(total_tokens) t, SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) e"
            " FROM usage WHERE " + where + " GROUP BY alias_name ORDER BY t DESC", args).fetchall()]

        by_user: list = []
        if global_view:
            by_user = [dict(name=(r["login"] or r["name"] or f"#{r['user_id']}"), user_id=r["user_id"],
                            **{k: int(v or 0) for k, v in zip(
                                ("requests", "prompt", "completion", "tokens", "errors"),
                                (r["n"], r["p"], r["c"], r["t"], r["e"]))})
                       for r in c.execute(
                "SELECT u.id user_id, u.login, u.name, COUNT(*) n, SUM(g.prompt_tokens) p,"
                " SUM(g.completion_tokens) c, SUM(g.total_tokens) t,"
                " SUM(CASE WHEN g.status>=400 THEN 1 ELSE 0 END) e"
                " FROM usage g LEFT JOIN users u ON u.id=g.user_id WHERE g.ts>=?"
                " GROUP BY u.id ORDER BY t DESC", (start,)).fetchall()]

        recent = [dict(ts=r["ts"], alias=r["alias_name"], provider=r["provider_name"],
                       status=r["status"], tokens=r["total_tokens"], latency_ms=r["latency_ms"],
                       stream=bool(r["stream"]), estimated=bool(r["estimated"]))
                  for r in c.execute(
            "SELECT * FROM usage WHERE " + where + " ORDER BY ts DESC LIMIT 20", args).fetchall()]

    daily = []
    for i in range(days):
        day = time.strftime("%Y-%m-%d", time.localtime(start + i * 86400))
        daily.append({"day": day, **by_day.get(day, {"requests": 0, "prompt": 0, "completion": 0,
                                                     "tokens": 0, "errors": 0})})
    return {"days": days, "totals": totals, "daily": daily,
            "by_provider": by_provider, "by_alias": by_alias, "by_user": by_user, "recent": recent}
