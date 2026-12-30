# SSO 契约

llm-proxy 不实现账号体系，只认一个「统一登录」服务。要接自己的认证中心，实现下面两个接口即可。

## 1. 浏览器入口

```
GET {AUTHD_PUBLIC_BASE}/sso/start?app=llm&next=/console
```

- 未登录时展示登录页，登录成功后 **302** 回 `next`，并带上一次性票据：`?ticket=<ticket>`。
- `next` 只允许相对路径；跨站地址一律回落到 `/`。
- 票据建议 60 秒过期、一次性使用。

llm-proxy 侧对应的路由是 `/sso/login?next=…`，它只负责把浏览器 302 到上面这个地址。

## 2. 服务端换票

```
POST {AUTHD_BASE_URL}/ticket/redeem
Content-Type: application/json
{"ticket": "<ticket>", "app": "llm"}
```

成功返回：

```json
{"ok": true, "sub": "sub_0001", "login": "13800000000", "name": "张三"}
```

失败返回非 200 或 `{"ok": false, "error": "ticket expired"}`。

- `sub` 是**稳定且不可猜测**的用户标识，换手机号也不能变；它是租户主键。
- `login` 用于匹配 `LLM_PROXY_OWNERS`，命中即把该账号标成 `owner`。
- `AUTHD_BASE_URL` 走内网回环，`AUTHD_PUBLIC_BASE` 走公网，**两个必须分开**：反代场景下用同一个值会把浏览器导向内网地址。

## 3. 退出登录（建议实现）

```
GET {AUTHD_PUBLIC_BASE}/logout?next=https://你的站点/console
```

llm-proxy 的 `POST /api/logout` 会清掉本地 `llm_sid`，然后返回这个地址让浏览器跳过去。只清本地 cookie 的话，SSO 会话还活着，下次访问会被自动签票登回来，看起来就是「退出不管用」。

`next` 必须是本站地址（白名单），否则存在开放重定向。

## 时序

```
浏览器        llm-proxy                 SSO
  │ GET /console │                      │
  │─────────────▶│ 无会话 → 跳 /sso/login
  │ GET /sso/login                 
  │─────────────▶│ 302 {AUTHD_PUBLIC}/sso/start?app=llm&next=/console
  │──────────────┼─────────────────────▶│ 登录页
  │◀─────────────┼──────────────────────│ 302 /sso/callback?ticket=…
  │ GET /sso/callback?ticket=…    
  │─────────────▶│ POST {AUTHD_BASE}/ticket/redeem
  │              │─────────────────────▶│ {ok, sub, login}
  │              │◀─────────────────────│
  │◀─────────────│ 302 /console + Set-Cookie llm_sid
```

## 最小实现

`examples/mini-auth/app.py` 是这个契约的 80 行演示：单账号、密码登录、内存票据。用来本地跑通，不要上生产。
