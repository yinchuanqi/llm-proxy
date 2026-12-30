"""最小 SSO 实现，只为把 llm-proxy 在本地跑通。

    ADMIN_USER=admin ADMIN_PASSWORD=changeme python examples/mini-auth/app.py

实现两个接口（契约见 docs/sso-contract.md）：
  GET  /sso/start?app=llm&next=/console   登录页 / 302 带 ticket 回跳
  POST /ticket/redeem                     {ticket, app} -> {ok, sub, login, name}

生产别用：单账号、内存票据、没有限流和审计。
"""
from __future__ import annotations

import html
import os
import secrets
import time
from urllib.parse import urlencode

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")
PUBLIC_BASE = os.environ.get("MINI_AUTH_PUBLIC_BASE", "http://127.0.0.1:8891").rstrip("/")
TICKET_TTL = 60

app = FastAPI(title="mini-auth")
_tickets: dict[str, dict] = {}

PAGE = """<!doctype html><meta charset="utf-8"><title>统一登录（演示）</title>
<style>body{{font:15px/1.7 -apple-system,"PingFang SC",sans-serif;background:#f5f6f8;margin:0}}
.box{{max-width:360px;margin:16vh auto;background:#fff;border-radius:12px;padding:28px;
box-shadow:0 2px 12px rgba(0,0,0,.06)}}h1{{font-size:17px;margin:0 0 18px}}
input{{width:100%;box-sizing:border-box;padding:9px 12px;margin:0 0 12px;border:1px solid #e5e7eb;border-radius:8px}}
button{{width:100%;padding:10px;border:0;border-radius:8px;background:#1677ff;color:#fff;font-size:15px}}
p{{color:#ef4444;margin:0 0 12px}}</style>
<div class="box"><h1>统一登录（演示）</h1>{err}
<form method="post" action="/sso/login">
<input name="login" placeholder="账号" value="admin" autocomplete="username">
<input name="password" type="password" placeholder="密码" autocomplete="current-password">
<input type="hidden" name="next" value="{next}">
<input type="hidden" name="app" value="{app}">
<button>登录并继续</button></form></div>"""


def _safe_next(next_url: str) -> str:
    return next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"


@app.get("/sso/start")
async def start(app: str = "llm", next: str = "/"):
    return HTMLResponse(PAGE.format(err="", next=html.escape(_safe_next(next)), app=html.escape(app)))


@app.post("/sso/login")
async def login(login: str = Form(...), password: str = Form(...),
                next: str = Form("/"), app: str = Form("llm")):
    if login != ADMIN_USER or password != ADMIN_PASSWORD:
        return HTMLResponse(PAGE.format(err="<p>账号或密码不对</p>", next=html.escape(_safe_next(next)),
                                        app=html.escape(app)), status_code=401)
    ticket = secrets.token_urlsafe(18)
    _tickets[ticket] = {"sub": "u_" + login, "login": login, "name": login,
                        "app": app, "exp": time.time() + TICKET_TTL}
    target = _safe_next(next).split("?")[0]
    return RedirectResponse(target + "?" + urlencode({"ticket": ticket}), status_code=302)


@app.post("/ticket/redeem")
async def redeem(request: Request):
    body = await request.json()
    t = str(body.get("ticket") or "")
    item = _tickets.pop(t, None)          # 一次性
    if not item or item["exp"] < time.time() or item["app"] != str(body.get("app") or ""):
        return JSONResponse({"ok": False, "error": "ticket invalid or expired"}, status_code=400)
    return JSONResponse({"ok": True, "sub": item["sub"], "login": item["login"], "name": item["name"]})


@app.get("/logout")
async def logout(next: str = "/"):
    return RedirectResponse(_safe_next(next), status_code=302)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8891")))
