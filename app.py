"""llm-proxy v2：多租户模型网关 + 可视化控制台。

对外仍然是一组固定的 base_url + model + api_key，内部按优先级在多上游之间故障转移；
区别是「哪把 key 属于谁」由 SQLite 决定，每个用户维护自己的模型别名与上游优先级。

设计要点（都是踩过的坑，别随手改）：
- 流式请求必须拿到上游第一块数据之后才能往下游 yield；在此之前失败可以安静换源，
  之后失败只能回一个 error 帧，否则下游会收到两段拼接的乱内容。
- 只在“换源有意义”的状态码上换：401/403/404/408/409/429/5xx 与网络错误；
  400/413/422 是调用方参数错，换了也一样错，直接回给下游，别白烧钱。
- 连续失败的 provider 进冷却，冷却期内直接跳过，不占超时预算。
- 登录走外部统一登录（SSO）的 federated 票据：/sso/login → /sso/callback?ticket=... 兑换断言，
  换成自己的 HMAC 会话 cookie（断言只有几分钟有效，不能当会话用）。契约见 docs/sso-contract.md。
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import socket
import hmac
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

import httpx
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import store

CONF_PATH = os.environ.get("LLM_PROXY_CONFIG", "/app/config.yaml")
WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
AUTH_BASE = os.environ.get("AUTHD_BASE_URL", "http://127.0.0.1:8890").rstrip("/")   # 服务端换票走回环
AUTH_PUBLIC = os.environ.get("AUTHD_PUBLIC_BASE", "http://127.0.0.1:8891").rstrip("/")  # 浏览器跳转走公网
APP_NAME = os.environ.get("LLM_PROXY_APP", "llm")
PUBLIC_BASE = os.environ.get("LLM_PROXY_PUBLIC_BASE", "http://127.0.0.1:8910").rstrip("/")
ALLOW_PRIVATE = os.environ.get("LLM_PROXY_ALLOW_PRIVATE_UPSTREAMS", "").lower() in {"1", "true", "yes"}
OWNERS = {x.strip() for x in (os.environ.get("LLM_PROXY_OWNERS") or "").split(",") if x.strip()}
SESSION_TTL = int(os.environ.get("LLM_PROXY_SESSION_TTL", str(7 * 24 * 3600)))
COOKIE_NAME = os.environ.get("LLM_PROXY_COOKIE", "llm_sid")
SECRET_PATH = os.environ.get("LLM_PROXY_SECRET", "/data/.session_secret")



# ---------------------------------------------------------------- 上游地址校验
def _is_public_host(host: str) -> bool:
    """把域名解析出的所有地址都过一遍，任一落在内网/保留段就拒绝。"""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return False
    return True


_url_ok_cache: dict[str, tuple[float, bool]] = {}


def upstream_ok_cached(base_url: str) -> bool:
    """转发时再校验一次（防 DNS rebinding）。解析失败时放行，避免 DNS 抖动误伤。"""
    if ALLOW_PRIVATE:
        return True
    host = base_url.split("://", 1)[-1].split("/", 1)[0].split(":")[0].lower()
    now = time.time()
    hit = _url_ok_cache.get(host)
    if hit and hit[0] > now:
        return hit[1]
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return True
    ok = True
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            ok = False
            break
    _url_ok_cache[host] = (now + 300, ok)
    return ok


def check_upstream_url(base_url: str) -> str:
    """返回空串表示通过，否则返回拒绝原因。

    多租户环境下 base_url 由用户填，不校验就是让人把网关当内网跳板
    （127.0.0.1、10/8、169.254.169.254 元数据都能打）。
    自建本地模型（vLLM/Ollama）确实可能需要内网地址，用
    LLM_PROXY_ALLOW_PRIVATE_UPSTREAMS=1 显式放开。
    """
    if ALLOW_PRIVATE:
        return ""
    from urllib.parse import urlparse
    u = urlparse(base_url)
    if u.scheme not in {"http", "https"}:
        return "Base URL 只支持 http/https"
    host = u.hostname or ""
    if not host:
        return "Base URL 缺少主机名"
    if not _is_public_host(host):
        return f"上游地址 {host} 解析到内网或保留地址，已拒绝；自建内网模型请设置 LLM_PROXY_ALLOW_PRIVATE_UPSTREAMS=1"
    return ""



# ---------------------------------------------------------------- 用量记录
def _usage_of(payload: dict) -> tuple[int, int, int]:
    u = (payload or {}).get("usage") or {}
    p = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    c = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    t = int(u.get("total_tokens") or 0) or (p + c)
    return p, c, t


def record_usage(user: dict, alias: dict, provider: dict, model: str, stream: bool,
                 status: int, usage: tuple[int, int, int] | None, latency_ms: int,
                 estimated: bool = False, prompt_hint: int = 0) -> None:
    """写统计，失败绝不影响业务。"""
    p, c, t = usage or (0, 0, 0)
    if not t and prompt_hint:
        p = prompt_hint
    try:
        store.add_usage(user["id"], alias.get("name") or "", provider.get("name") or "",
                        model or provider.get("model") or "", stream, status,
                        p, c, t, latency_ms, estimated)
    except Exception as e:
        print("[usage] record failed:", e, flush=True)


def approx_tokens(text: str) -> int:
    """没有 usage 时的兜底估算：中文按 ~1.5 字/token，英文按 ~4 字符/token。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk / 1.5 + other / 4) + 1

FAILOVER_STATUS = {401, 403, 404, 408, 409, 429, 500, 502, 503, 504}
PASS_STATUS = {400, 413, 422}          # 调用方的问题，不换源

app = FastAPI(title="llm-proxy", docs_url=None, redoc_url=None)

_cfg_cache: dict[str, Any] = {"mtime": 0.0, "cfg": {}}
_state: dict[str, dict] = {}           # provider id -> {"fails": n, "until": ts, "ok":..,"err":..}
_stats: dict[str, dict] = {}           # provider id -> 计数


# ---------------------------------------------------------------- 配置 / 密钥
def load_cfg() -> dict:
    """config.yaml 只用于模板与老租户导入，运行期路由走库。"""
    try:
        mt = os.path.getmtime(CONF_PATH)
    except OSError:
        return _cfg_cache["cfg"]
    if mt != _cfg_cache["mtime"]:
        try:
            with open(CONF_PATH, encoding="utf-8") as f:
                _cfg_cache["cfg"] = yaml.safe_load(f) or {}
            _cfg_cache["mtime"] = mt
        except (OSError, yaml.YAMLError):
            pass
    return _cfg_cache["cfg"]


def session_secret() -> bytes:
    try:
        with open(SECRET_PATH, "rb") as f:
            raw = f.read().strip()
        if len(raw) >= 32:
            return raw
    except OSError:
        pass
    os.makedirs(os.path.dirname(SECRET_PATH) or ".", exist_ok=True)
    raw = secrets.token_bytes(32)
    with open(SECRET_PATH, "wb") as f:
        f.write(raw)
    try:
        os.chmod(SECRET_PATH, 0o600)
    except OSError:
        pass
    return raw


SECRET = session_secret()


# ---------------------------------------------------------------- 会话
def sign_session(data: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()).rstrip(b"=")
    sig = hmac.new(SECRET, body, hashlib.sha256).digest()
    return body.decode() + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()


def parse_session(tok: str) -> dict | None:
    if not tok or len(tok) > 4096 or "." not in tok:
        return None
    body_b64, sig_b64 = tok.split(".", 1)
    body = body_b64.encode()
    expect = hmac.new(SECRET, body, hashlib.sha256).digest()
    try:
        got = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
    except Exception:
        return None
    if not hmac.compare_digest(expect, got):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body_b64 + "=" * (-len(body_b64) % 4)))
    except Exception:
        return None
    if int(data.get("exp") or 0) < time.time():
        return None
    return data


def current_user(request: Request) -> dict | None:
    data = parse_session(request.cookies.get(COOKIE_NAME) or "")
    if not data:
        return None
    user = store.get_user_by_sub(str(data.get("sub") or ""))
    if not user:
        return None
    return user


def set_cookie(resp, value: str, request: Request) -> None:
    host = (request.headers.get("host") or "").split(":")[0]
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    secure = https and host not in {"localhost", "127.0.0.1"}
    resp.set_cookie(COOKIE_NAME, value, max_age=SESSION_TTL, path="/", httponly=True,
                    samesite="lax", secure=secure)


def clear_cookie(resp, request: Request) -> None:
    resp.delete_cookie(COOKIE_NAME, path="/", domain=None)


def need_user(request: Request) -> tuple[dict | None, JSONResponse | None]:
    user = current_user(request)
    if not user:
        return None, JSONResponse({"error": "未登录或会话已过期", "code": "login_required"}, 401)
    return user, None


def same_origin_ok(request: Request) -> bool:
    """写操作简单防 CSRF：有 Origin 就必须和 Host 同源。"""
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = (request.headers.get("host") or "").split(":")[0]
    try:
        ohost = origin.split("//", 1)[-1].split(":")[0]
    except Exception:
        return False
    return ohost == host


# ---------------------------------------------------------------- 健康 / 统计
def stat(pid: Any) -> dict:
    return _stats.setdefault(str(pid), {"req": 0, "ok": 0, "fail": 0, "last_error": "",
                                        "last_ttft_ms": 0, "last_total_ms": 0, "last_at": 0})


def health(pid: Any) -> dict:
    return _state.setdefault(str(pid), {"fails": 0, "until": 0.0, "ok": None, "err": ""})


def in_cooldown(pid: Any) -> bool:
    h = health(pid)
    if h["until"] and h["until"] > time.time():
        return True
    if h["until"] and h["until"] <= time.time():
        h["until"] = 0.0          # 冷却结束，放一个探测请求
    return False


def mark_fail(p: dict, err: str, cooldown_s: int) -> None:
    h = health(p["id"])
    h["fails"] += 1
    h["ok"] = False
    h["err"] = err[:300]
    h["last_fail_at"] = time.time()
    if h["fails"] >= 3:
        h["until"] = time.time() + cooldown_s
        h["fails"] = 0
    st = stat(p["id"])
    st["fail"] += 1
    st["last_error"] = err[:300]
    st["last_at"] = int(time.time())


def mark_ok(p: dict) -> None:
    h = health(p["id"])
    h["fails"] = 0
    h["ok"] = True
    h["err"] = ""


# ---------------------------------------------------------------- 上游工具
def upstream_key_ok(req: Request) -> tuple[dict | None, str]:
    auth = req.headers.get("authorization") or ""
    tok = ""
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
    tok = tok or (req.headers.get("x-api-key") or "").strip()
    user = store.key_owner(tok)
    return (user, tok) if user else (None, "")


def upstream_url(p: dict, path: str) -> str:
    """base_url 里已经带了版本段（…/v1、…/api/coding/v3），把入站的 v1/ 前缀去掉再拼。
    个别源路径不规整时，用 provider.path_suffix 覆盖（例如 v1/chat/completions）。"""
    if p.get("path_suffix"):
        suffix = str(p["path_suffix"]).lstrip("/")
    else:
        suffix = path[3:] if path.startswith("v1/") else path
        suffix = suffix.lstrip("/")
    return p["base_url"].rstrip("/") + "/" + suffix


def extra_headers_of(p: dict) -> dict:
    raw = p.get("extra_headers") or ""
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(raw or "{}")
        return val if isinstance(val, dict) else {}
    except ValueError:
        return {}


def upstream_headers(req: Request, p: dict) -> dict:
    """只带必要头。别整包转发 downstream 的头：火山 coding 端点在收到某些
    curl 默认头（User-Agent/Accept 组合）时会 400 说 missing messages。"""
    out = {"Authorization": "Bearer " + str(p.get("api_key") or ""),
           "Content-Type": "application/json"}
    if req.headers.get("accept"):
        out["Accept"] = req.headers["accept"]
    for k, v in extra_headers_of(p).items():
        out[str(k)] = str(v)
    return out


async def read_body(req: Request, p: dict) -> tuple[dict | None, JSONResponse | None]:
    raw = await req.body()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return None, JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request_error"}},
                                  status_code=400)
    body["model"] = p["model"]                       # 别名 → 上游真实模型名
    drop = p.get("drop_params")
    if isinstance(drop, list):
        for k in drop:
            body.pop(k, None)
    return body, None


def passthrough_headers(resp: httpx.Response, p: dict, attempt: int) -> dict:
    out = {k: v for k, v in resp.headers.items()
           if k.lower() not in {"content-length", "transfer-encoding", "connection", "content-encoding"}}
    out["X-Proxy-Provider"] = str(p.get("name"))
    out["X-Proxy-Attempt"] = str(attempt)
    return out


def ordered(alias: dict) -> list[dict]:
    provs = [p for p in (alias.get("providers") or [])
             if p.get("enabled") and p.get("base_url") and p.get("model")]
    provs.sort(key=lambda p: (p.get("priority", 99), p.get("id", 0)))
    return provs


async def asyncio_wait(coro, timeout: float):
    import asyncio
    return await asyncio.wait_for(coro, timeout=timeout)


# ================================================================ 页面
@app.get("/", response_class=HTMLResponse)
async def landing() -> Response:
    """首页只讲清楚这个代理是干什么的；真正的管理界面在 /console。"""
    path = os.path.join(WEB_DIR, "landing.html")
    if not os.path.exists(path):
        return RedirectResponse("/console")
    return FileResponse(path, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/console", response_class=HTMLResponse)
async def index() -> Response:
    path = os.path.join(WEB_DIR, "index.html")
    if not os.path.exists(path):
        return JSONResponse({"service": "llm-proxy", "console": "web 目录缺失"}, 500)
    return FileResponse(path, media_type="text/html", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/_info")
async def info() -> JSONResponse:
    return JSONResponse({"service": "llm-proxy", "version": "2.0", "app": APP_NAME,
                         "console": "/console", "auth": AUTH_BASE,
                         "docs": "POST /v1/chat/completions | GET /v1/models | /healthz | /api/overview"})


# ================================================================ 登录
@app.get("/sso/login")
async def sso_login(request: Request, next: str = "/console") -> Response:
    return RedirectResponse(f"{AUTH_PUBLIC}/sso/start?app={quote(APP_NAME)}&next={quote(next or '/console')}")


@app.get("/sso/callback")
async def sso_callback(request: Request, ticket: str = "", next: str = "/console") -> Response:
    if not ticket:
        return RedirectResponse("/sso/login")
    try:
        async with httpx.AsyncClient(timeout=12) as c:
            r = await c.post(f"{AUTH_BASE}/ticket/redeem", json={"ticket": ticket, "app": APP_NAME})
        data = r.json()
    except Exception as e:
        return HTMLResponse(_err_page("统一登录服务暂时不可达", f"{e}"), status_code=502)
    if r.status_code != 200 or not data.get("ok"):
        return HTMLResponse(_err_page("登录票据无效或已过期", str(data.get("error") or "")) , status_code=400)
    sub, login, name = str(data.get("sub") or ""), str(data.get("login") or ""), str(data.get("name") or "")
    if not sub:
        return HTMLResponse(_err_page("统一登录返回的账号为空", ""), status_code=400)
    user = store.get_user_by_sub(sub)
    is_new = user is None
    user = store.ensure_user(sub, login, name)
    _bootstrap_user(user["id"], is_new)
    if login in OWNERS and user.get("role") != "owner":
        store.set_role(user["id"], "owner")
        user = store.get_user(user["id"])
    tok = sign_session({"sub": sub, "uid": user["id"], "exp": int(time.time()) + SESSION_TTL})
    target = next if next.startswith("/") and not next.startswith("//") else "/console"
    resp = RedirectResponse(target, status_code=302)
    set_cookie(resp, tok, request)
    return resp


def _bootstrap_user(uid: int, is_new: bool) -> None:
    """新用户开通：一个空别名（不抄任何人的上游拓扑）+ 一把自己的 client key。"""
    if is_new and not store.list_aliases(uid):
        # 新账号只给一个空别名，不克隆任何人的上游拓扑：
        # auth 是开放注册的，别人没理由看到这台网关上跑了哪些厂商、哪些模型。
        store.create_alias(uid, "default")
    if not store.list_keys(uid):
        store.add_key(uid, "默认密钥")


def _err_page(title: str, detail: str) -> str:
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>body{{margin:0;background:#f5f6f8;font:14px/1.7 -apple-system,"PingFang SC",sans-serif;color:#333}}
.box{{max-width:420px;margin:15vh auto;background:#fff;border-radius:12px;padding:28px;box-shadow:0 2px 12px rgba(0,0,0,.06)}}
h1{{font-size:18px;margin:0 0 8px}}p{{color:#888;margin:0 0 18px;word-break:break-all}}
a{{display:inline-block;background:#1677ff;color:#fff;text-decoration:none;padding:9px 18px;border-radius:8px}}</style>
<div class="box"><h1>{title}</h1><p>{detail}</p><a href="/sso/login">重新登录</a></div></html>"""


@app.post("/api/logout")
async def logout(request: Request) -> Response:
    """本地会话 + auth 会话一起退：只清本地 cookie 的话，SSO 还活着，
    下一次访问 /sso/login 会被 auth 立刻重新签票，看起来就是“退出不管用”。"""
    resp = JSONResponse({"ok": True,
                         "redirect": f"{AUTH_PUBLIC}/logout?next={quote(PUBLIC_BASE + '/console')}"})
    clear_cookie(resp, request)
    return resp


@app.get("/api/me")
async def api_me(request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    return JSONResponse({"ok": True, "user": _user_view(user), "public_base": PUBLIC_BASE})


# ================================================================ 控制台 API
def _user_view(u: dict) -> dict:
    return {"sub": u["sub"], "login": u.get("login") or "", "name": u.get("name") or "",
            "role": u.get("role") or "user", "created_at": u.get("created_at"),
            "last_login": u.get("last_login"), "id": u["id"]}


def mask_key(k: str) -> str:
    k = k or ""
    if not k:
        return ""
    if len(k) <= 12:
        return k[:3] + "***"
    return k[:7] + "…" + k[-4:]


def _provider_view(p: dict) -> dict:
    h = health(p["id"])
    st = stat(p["id"])
    return {
        "id": p["id"], "alias_id": p["alias_id"], "name": p["name"],
        "base_url": p["base_url"], "model": p["model"],
        "api_key_hint": mask_key(p.get("api_key") or ""),
        "has_key": bool(p.get("api_key")),
        "priority": p["priority"], "timeout": p["timeout"],
        "path_suffix": p.get("path_suffix") or "",
        "extra_headers": p.get("extra_headers") or "",
        "enabled": bool(p["enabled"]),
        "health": {"ok": h.get("ok"), "cooldown": bool(h["until"] and h["until"] > time.time()),
                   "cooldown_until": int(h["until"] or 0), "last_error": (h.get("err") or "")[:200]},
        "stats": st,
    }


def _alias_view(a: dict) -> dict:
    return {"id": a["id"], "name": a["name"], "strategy": a["strategy"],
            "first_token_timeout": a["first_token_timeout"], "total_budget": a["total_budget"],
            "cooldown_seconds": a["cooldown_seconds"], "enabled": bool(a["enabled"]),
            "providers": [_provider_view(p) for p in a.get("providers") or []]}


@app.get("/api/overview")
async def overview(request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    aliases = store.list_aliases(user["id"])
    keys = [{"id": k["id"], "hint": mask_key(k["key"]), "label": k["label"],
             "created_at": k["created_at"], "last_used_at": k["last_used_at"]} for k in store.list_keys(user["id"])]
    return JSONResponse({
        "ok": True, "user": _user_view(user), "public_base": PUBLIC_BASE,
        "aliases": [_alias_view(a) for a in aliases], "keys": keys,
        "default_alias": (aliases[0]["name"] if aliases else ""),
    })


@app.get("/api/usage")
async def api_usage(request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    days = request.query_params.get("days") or "7"
    try:
        days = int(days)
    except ValueError:
        days = 7
    global_view = request.query_params.get("scope") == "global" and user.get("role") == "owner"
    data = store.usage_summary(user["id"], days, global_view)
    return JSONResponse({"ok": True, "role": user.get("role") or "user",
                         "scope": "global" if global_view else "self", **data})


@app.get("/api/state")
async def api_state(request: Request) -> Response:
    """轻量轮询：只回健康与计数，前端 8s 拉一次。"""
    user, err = need_user(request)
    if err:
        return err
    out = {}
    for a in store.list_aliases(user["id"]):
        for p in a["providers"]:
            h = health(p["id"])
            out[str(p["id"])] = {"ok": h.get("ok"),
                                 "cooldown": bool(h["until"] and h["until"] > time.time()),
                                 "last_error": (h.get("err") or "")[:200],
                                 "stats": stat(p["id"])}
    return JSONResponse({"ok": True, "providers": out})


def _require_write(request: Request) -> JSONResponse | None:
    if not same_origin_ok(request):
        return JSONResponse({"error": "跨站请求被拒绝"}, 403)
    return None


def _bad(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, code)


def _clean_alias_name(name: str) -> str:
    name = (name or "").strip()
    if not (1 <= len(name) <= 64):
        return ""
    if not all(ch.isalnum() or ch in "-_.:" for ch in name):
        return ""
    return name


@app.post("/api/aliases")
async def create_alias(request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    d = await request.json()
    name = _clean_alias_name(d.get("name") or "")
    if not name:
        return _bad("别名只能是字母、数字、- _ . :，长度 1–64")
    if any(a["name"] == name for a in store.list_aliases(user["id"])):
        return _bad("这个别名已经存在")
    a = store.create_alias(user["id"], name,
                           first_token_timeout=d.get("first_token_timeout"),
                           total_budget=d.get("total_budget"),
                           cooldown_seconds=d.get("cooldown_seconds"))
    return JSONResponse({"ok": True, "alias": _alias_view(store.get_alias(user["id"], name))})


@app.patch("/api/aliases/{aid}")
async def update_alias(aid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    d = await request.json()
    cur = store.get_alias_by_id(user["id"], aid)
    if not cur:
        return _bad("别名不存在", 404)
    if "name" in d and d["name"] is not None:
        new = _clean_alias_name(d["name"])
        if not new:
            return _bad("别名格式不对")
        if new != cur["name"] and any(a["name"] == new for a in store.list_aliases(user["id"])):
            return _bad("这个别名已经存在")
        d["name"] = new
    store.update_alias(user["id"], aid, **{k: d.get(k) for k in
                                           ("name", "first_token_timeout", "total_budget", "cooldown_seconds", "enabled")
                                           if k in d})
    a = store.get_alias_by_id(user["id"], aid)
    return JSONResponse({"ok": True, "alias": _alias_view(store.get_alias(user["id"], a["name"]))})


@app.delete("/api/aliases/{aid}")
async def delete_alias(aid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    store.delete_alias(user["id"], aid)
    return JSONResponse({"ok": True})


@app.post("/api/aliases/{aid}/providers")
async def add_provider(aid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    alias = store.get_alias_by_id(user["id"], aid)
    if not alias:
        return _bad("别名不存在", 404)
    d = await request.json()
    p, msg = _provider_payload(d)
    if msg:
        return _bad(msg)
    if not p.get("api_key"):
        return _bad("API Key 不能为空")
    row = store.add_provider(user["id"], alias, **p)
    return JSONResponse({"ok": True, "provider": _provider_view(row)})


def _provider_payload(d: dict, base: dict | None = None) -> tuple[dict, str]:
    """校验并归一化上游字段。base 给定时做 PATCH 合并，缺的字段沿用原值。"""
    base = base or {}
    base_url = str(d["base_url"] if "base_url" in d else base.get("base_url") or "").strip()
    model = str(d["model"] if "model" in d else base.get("model") or "").strip()
    name = str(d.get("name") if "name" in d else base.get("name") or "").strip()[:60]
    if not base_url.startswith("http"):
        return {}, "Base URL 要以 http(s):// 开头"
    why = check_upstream_url(base_url)
    if why:
        return {}, why
    if not model:
        return {}, "上游模型名不能为空"
    if not name:
        name = model
    out = {"name": name, "base_url": base_url, "model": model,
           "timeout": float(d.get("timeout") or base.get("timeout") or 90)}
    key = d.get("api_key")
    if key is not None and str(key).strip():
        out["api_key"] = str(key).strip()
    if d.get("priority") is not None:
        try:
            out["priority"] = int(d["priority"])
        except (TypeError, ValueError):
            return {}, "优先级要是整数"
    if "path_suffix" in d:
        out["path_suffix"] = str(d["path_suffix"] or "")
    if "extra_headers" in d:
        eh = d["extra_headers"]
        if isinstance(eh, dict):
            out["extra_headers"] = json.dumps(eh, ensure_ascii=False)
        else:
            try:
                json.loads(eh or "{}")
                out["extra_headers"] = eh or ""
            except ValueError:
                return {}, "额外请求头要写成 JSON 对象"
    if "enabled" in d:
        out["enabled"] = 1 if d.get("enabled") else 0
    return out, ""


@app.patch("/api/providers/{pid}")
async def update_provider(pid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    cur = store.get_provider(user["id"], pid)
    if not cur:
        return _bad("上游不存在", 404)
    d = await request.json()
    p, msg = _provider_payload(d, base=cur)
    if msg:
        return _bad(msg)
    row = store.update_provider(user["id"], pid, **p)
    return JSONResponse({"ok": True, "provider": _provider_view(row)})


@app.delete("/api/providers/{pid}")
async def delete_provider(pid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    store.delete_provider(user["id"], pid)
    return JSONResponse({"ok": True})


@app.post("/api/providers/{pid}/move")
async def move_provider(pid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    d = await request.json()
    direction = d.get("direction") or "up"
    if direction not in ("up", "down"):
        return _bad("direction 只能是 up/down")
    store.move_provider(user["id"], pid, direction)
    return JSONResponse({"ok": True})


@app.post("/api/providers/{pid}/reveal")
async def reveal_provider_key(pid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    p = store.get_provider(user["id"], pid)
    if not p:
        return _bad("上游不存在", 404)
    return JSONResponse({"ok": True, "api_key": p.get("api_key") or ""})


@app.post("/api/providers/{pid}/test")
async def test_provider(pid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    p = store.get_provider(user["id"], pid)
    if not p:
        return _bad("上游不存在", 404)
    why = check_upstream_url(p["base_url"])
    if why:
        return _bad(why, 400)
    body = {"model": p["model"], "messages": [{"role": "user", "content": "只回两个字：可用"}],
            "max_tokens": 24, "stream": False}
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=8, read=25, write=10, pool=5)) as c:
            r = await c.post(upstream_url(p, "v1/chat/completions"),
                             headers={"Authorization": "Bearer " + str(p.get("api_key") or ""),
                                      "Content-Type": "application/json",
                                      **{str(k): str(v) for k, v in extra_headers_of(p).items()}},
                             json=body)
        ms = int((time.time() - t0) * 1000)
        if r.status_code == 200:
            j = r.json()
            reply = ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            mark_ok(p)
            return JSONResponse({"ok": True, "ms": ms, "reply": str(reply)[:120]})
        txt = r.text[:300]
        mark_fail(p, f"test http {r.status_code}: {txt[:150]}", 30)
        return JSONResponse({"ok": False, "ms": ms, "status": r.status_code, "error": txt})
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        mark_fail(p, f"test connect: {e}", 30)
        return JSONResponse({"ok": False, "ms": ms, "error": f"{type(e).__name__}: {e}"})


@app.post("/api/aliases/import-template")
async def import_template(request: Request) -> Response:
    """只有 owner（LLM_PROXY_OWNERS 里的账号）能把 config.yaml 的完整模板含密钥导入自己名下。
    开放注册的账号一律不给，避免把上游密钥送出去。"""
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    if user.get("role") != "owner":
        return _bad("只有 owner 账号可以导入系统模板", 403)
    cfg = load_cfg()
    store.seed_from_config(user["id"], cfg.get("aliases") or [])
    return JSONResponse({"ok": True, "aliases": [a["name"] for a in store.list_aliases(user["id"])]})


@app.post("/api/keys")
async def create_key(request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    d = await request.json()
    k = store.add_key(user["id"], str(d.get("label") or "")[:60])
    return JSONResponse({"ok": True, "key": k["key"], "id": k["id"],
                         "label": k["label"], "created_at": k["created_at"]})


@app.get("/api/keys/{kid}/reveal")
async def reveal_key(kid: int, request: Request) -> Response:
    """取回自己的完整密钥：库里存的是明文，这里只对本人回显，且不缓存。"""
    user, err = need_user(request)
    if err:
        return err
    k = next((x for x in store.list_keys(user["id"]) if x["id"] == kid), None)
    if not k:
        return _bad("密钥不存在或不属于你", 404)
    return JSONResponse({"ok": True, "key": k["key"], "label": k["label"]},
                        headers={"Cache-Control": "no-store"})


@app.delete("/api/keys/{kid}")
async def delete_key(kid: int, request: Request) -> Response:
    user, err = need_user(request)
    if err:
        return err
    if (bad := _require_write(request)):
        return bad
    store.delete_key(user["id"], kid)
    return JSONResponse({"ok": True})


# ================================================================ OpenAI 兼容入口
@app.get("/healthz")
async def healthz(req: Request) -> JSONResponse:
    user, _ = upstream_key_ok(req)
    if not user:
        return JSONResponse({"ok": True})
    provs = []
    for a in store.list_aliases(user["id"]):
        for p in ordered(a):
            h = health(p["id"])
            provs.append({"alias": a["name"], "provider": p["name"], "priority": p["priority"],
                          "ok": h.get("ok"), "cooldown": bool(h["until"] and h["until"] > time.time()),
                          "last_error": h.get("err", "")[:120]})
    return JSONResponse({"ok": True, "aliases": [a["name"] for a in store.list_aliases(user["id"])],
                         "providers": provs})


@app.get("/metrics")
async def metrics(req: Request) -> Response:
    user, _ = upstream_key_ok(req)
    if not user:
        return JSONResponse({"error": {"message": "invalid api key"}}, 401)
    ids = {str(p["id"]) for a in store.list_aliases(user["id"]) for p in a["providers"]}
    return JSONResponse({"stats": {k: v for k, v in _stats.items() if k in ids},
                         "health": {k: v for k, v in _state.items() if k in ids}})


@app.get("/v1/models")
async def models(req: Request) -> Response:
    user, _ = upstream_key_ok(req)
    if not user:
        return JSONResponse({"error": {"message": "invalid api key", "type": "invalid_request_error"}}, 401)
    data = [{"id": a["name"], "object": "model", "owned_by": os.environ.get("LLM_PROXY_OWNED_BY", "llm-proxy"), "created": 0}
            for a in store.list_aliases(user["id"]) if a["enabled"]]
    return JSONResponse({"object": "list", "data": data})


async def _proxy_impl(req: Request, path: str) -> Response:
    user, _ = upstream_key_ok(req)
    if not user:
        return JSONResponse({"error": {"message": "invalid api key", "type": "invalid_request_error"}},
                            status_code=401)
    try:
        head = json.loads(await req.body() or b"{}")
        model = str(head.get("model") or "")
        stream = bool(head.get("stream"))
    except ValueError:
        return JSONResponse({"error": {"message": "请求体不是合法 JSON"}}, 400)
    alias = store.get_alias(user["id"], model, only_enabled=True)
    if alias is None:
        names = [a["name"] for a in store.list_aliases(user["id"]) if a["enabled"]]
        return JSONResponse({"error": {"message": f"未知模型别名 {model!r}，你名下可用：{', '.join(names) or '（无）'}",
                                       "type": "invalid_request_error"}}, 404)
    provs = ordered(alias)
    if not provs:
        return JSONResponse({"error": {"message": "这个别名没有启用任何上游"}}, 503)

    first_token_timeout = float(alias.get("first_token_timeout") or 15)
    budget = float(alias.get("total_budget") or 180)
    cooldown_s = int(alias.get("cooldown_seconds") or 60)
    deadline = time.time() + budget
    attempts: list[str] = []

    # ---- 流式 ----
    if stream:
        for attempt, p in enumerate(provs, 1):
            name = p["name"]
            t_req = time.time()
            if in_cooldown(p["id"]):
                attempts.append(f"{name}:cooldown")
                continue
            if not upstream_ok_cached(p["base_url"]):
                attempts.append(f"{name}:private-address")
                continue
            left = deadline - time.time()
            if left <= 5:
                break
            body, bad = await read_body(req, p)
            if bad:
                return bad
            print("[out]", name, upstream_url(p, path), json.dumps(body)[:200], flush=True)
            client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=min(float(p.get("timeout") or 90), left),
                                                             write=30, pool=10))
            try:
                sreq = client.build_request("POST", upstream_url(p, path),
                                            headers=upstream_headers(req, p), json=body)
                # 连上但迟迟不给响应头，也算“首包超时”，一样换源
                resp = await asyncio_wait(client.send(sreq, stream=True), first_token_timeout)
            except Exception as e:              # 连接失败 / DNS / TLS / 首包超时
                await client.aclose()
                mark_fail(p, f"connect: {e}", cooldown_s)
                attempts.append(f"{name}:connect_err")
                continue
            if resp.status_code != 200:
                txt = (await resp.aread())[:600].decode("utf-8", "ignore")
                await resp.aclose()
                await client.aclose()
                if resp.status_code in PASS_STATUS:
                    return JSONResponse(json.loads(txt) if txt.strip().startswith("{") else {"error": {"message": txt}},
                                        status_code=resp.status_code)
                mark_fail(p, f"http {resp.status_code}: {txt[:200]}", cooldown_s)
                attempts.append(f"{name}:{resp.status_code}")
                continue

            it = resp.aiter_raw()
            try:
                first = await asyncio_wait(it.__anext__(), first_token_timeout)
            except Exception as e:              # 没在 first_token_timeout 内吐第一个 token
                mark_fail(p, f"first_token_timeout: {e}", cooldown_s)
                attempts.append(f"{name}:ttft_timeout")
                try:
                    await resp.aclose()
                finally:
                    await client.aclose()
                continue

            mark_ok(p)
            st = stat(p["id"])
            st["req"] += 1
            st["ok"] += 1
            st["last_at"] = int(time.time())
            t0 = time.time()
            st["last_ttft_ms"] = int((t0 - t_req) * 1000)

            async def gen():
                buf = b""
                found: dict | None = None
                chars = 0

                def scan(chunk: bytes) -> None:
                    nonlocal buf, found, chars
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if not line.startswith(b"data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw or raw == b"[DONE]":
                            continue
                        try:
                            j = json.loads(raw)
                        except ValueError:
                            continue
                        u = j.get("usage")
                        if isinstance(u, dict) and (u.get("total_tokens") or u.get("prompt_tokens")):
                            found = u
                        for ch in j.get("choices") or []:
                            d = ch.get("delta") or ch.get("message") or {}
                            chars += len(str(d.get("content") or ""))

                try:
                    scan(first)
                    yield first
                    async for chunk in it:
                        scan(chunk)
                        yield chunk
                except Exception as e:          # 已经吐了数据，不能换源，只能报错收尾
                    payload = json.dumps({"error": {"message": f"上游流中断：{e}", "type": "upstream_error"}},
                                         ensure_ascii=False)
                    yield ("\n\ndata: " + payload + "\n\n").encode()
                finally:
                    st["last_total_ms"] = int((time.time() - t0) * 1000)
                    if found:
                        record_usage(user, alias, p, str(body.get("model") or ""), True, 200,
                                     _usage_of({"usage": found}), st["last_total_ms"])
                    else:
                        pt = approx_tokens(json.dumps(body.get("messages") or "", ensure_ascii=False))
                        record_usage(user, alias, p, str(body.get("model") or ""), True, 200,
                                     (pt, int(chars / 2.2) + 1, 0), st["last_total_ms"],
                                     estimated=True, prompt_hint=pt)
                    try:
                        await resp.aclose()
                    finally:
                        await client.aclose()

            return StreamingResponse(gen(), status_code=200,
                                     headers=passthrough_headers(resp, p, attempt),
                                     media_type=resp.headers.get("content-type", "text/event-stream"))

        record_usage(user, alias, provs[0] if provs else {}, "", True, 503, None,
                     int((time.time() - (deadline - budget)) * 1000))
        return JSONResponse({"error": {"message": "所有上游都不可用", "type": "upstream_unavailable",
                                       "attempts": attempts}}, status_code=503)

    # ---- 非流式 ----
    last: tuple[int, str] | None = None
    for attempt, p in enumerate(provs, 1):
        name = p["name"]
        if in_cooldown(p["id"]):
            attempts.append(f"{name}:cooldown")
            continue
        if not upstream_ok_cached(p["base_url"]):
            attempts.append(f"{name}:private-address")
            continue
        left = deadline - time.time()
        if left <= 2:
            break
        body, bad = await read_body(req, p)
        if bad:
            return bad
        print("[out]", name, upstream_url(p, path), json.dumps(body)[:200], flush=True)
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(
                    connect=10, read=min(float(p.get("timeout") or 90), left), write=30, pool=10)) as c:
                r = await c.post(upstream_url(p, path), headers=upstream_headers(req, p), json=body)
        except Exception as e:
            mark_fail(p, f"connect: {e}", cooldown_s)
            attempts.append(f"{name}:connect_err")
            continue
        if r.status_code == 200:
            mark_ok(p)
            st = stat(p["id"])
            st["req"] += 1
            st["ok"] += 1
            st["last_at"] = int(time.time())
            st["last_total_ms"] = int((time.time() - t0) * 1000)
            try:
                _payload = r.json()
            except ValueError:
                _payload = {}
            _u = _usage_of(_payload)
            if not _u[2]:
                _text = "".join(str((c.get("message") or {}).get("content") or "")
                                for c in (_payload.get("choices") or []))
                _u = (approx_tokens(json.dumps(body.get("messages") or "", ensure_ascii=False)),
                      approx_tokens(_text), 0)
            record_usage(user, alias, p, str(body.get("model") or ""), False, 200,
                         _u, st["last_total_ms"], estimated=not bool((_payload.get("usage") or {}).get("total_tokens")))
            return Response(content=r.content, status_code=200,
                            headers=passthrough_headers(r, p, attempt),
                            media_type=r.headers.get("content-type", "application/json"))
        if r.status_code in PASS_STATUS:
            record_usage(user, alias, p, str(body.get("model") or ""), False, r.status_code,
                         None, int((time.time() - t0) * 1000))
            return Response(content=r.content, status_code=r.status_code,
                            headers=passthrough_headers(r, p, attempt),
                            media_type=r.headers.get("content-type", "application/json"))
        mark_fail(p, f"http {r.status_code}: {r.text[:200]}", cooldown_s)
        last = (r.status_code, r.text[:600])
        attempts.append(f"{name}:{r.status_code}")
        continue
    return JSONResponse({"error": {"message": "所有上游都不可用", "type": "upstream_unavailable",
                                   "attempts": attempts, "last": last[1] if last else ""}}, status_code=503)


@app.post("/v1/{path:path}")
async def proxy_v1(request: Request, path: str) -> Response:
    return await _proxy_impl(request, "v1/" + path)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    store.init()
    cfg = load_cfg()
    store.import_legacy(cfg)
    print(f"[startup] db ready, users={store.count_users()}", flush=True)
    try:
        print(f"[startup] usage rows purged: {store.purge_usage(180)}", flush=True)
    except Exception as e:
        print("[startup] usage purge failed:", e, flush=True)
    yield


app.router.lifespan_context = _lifespan
