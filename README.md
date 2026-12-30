# llm-proxy

一个自带控制台的 **多租户 OpenAI 兼容模型网关**：把多家厂商的 key 排成一条按优先级调用的链，对外只暴露一个 `base_url`、一组模型别名和每位用户自己的 API Key。

> 单文件 FastAPI + SQLite，无 Redis、无 Postgres、无前端构建。一台 1C1G 的小机器就能跑。

```
下游（OpenAI SDK / Cursor / 自己的服务）
        │  Authorization: Bearer sk-llm-xxxx        ← 用户自己的 key
        ▼
   llm-proxy ── 查 SQLite：这把 key 属于谁
        │        查别名：用户给的 model 名 → 一条上游链
        ▼
   provider 1 (priority 1) ──失败/超时──▶ provider 2 ──▶ provider 3 …
```

## 特性

- **多租户**：`client_key → 用户 → 该用户的别名 → 该用户的上游链`，四层隔离，互相看不见对方的厂商、模型和密钥。
- **故障转移**：按 `priority` 依次尝试；只在「换源有意义」的状态码上换（401/403/404/408/409/429/5xx 与网络错误），400/413/422 原样回传。
- **流式正确性**：拿到上游第一块数据前可以安静换源；之后失败只回一个 error 帧，绝不把两段内容拼在一起。
- **冷却**：连续失败的上游进入 `cooldown_seconds` 冷却，冷却期内直接跳过，不占超时预算。
- **控制台**：左侧菜单分区（概览 / 模型与上游 / 用量统计 / 调用密钥）；别名增删改、上游上下移动调优先级、一键探活、成功率与首 token 耗时、密钥签发/取回/停用。
- **用量统计**：今日 / 近 7 天 / 近 30 天，按通道、别名、用户三个维度拆解，含每日 tokens 趋势与最近调用明细；流式上游没回 `usage` 时按字数估算并标注 `≈`。
- **登录**：接任意符合 [SSO 契约](docs/sso-contract.md) 的统一登录；仓库里带一个 80 行的 [最小实现](examples/mini-auth) 供本地试用。
- **不把网关变跳板**：用户填的上游 `base_url` 会做内网/保留地址校验（写时 + 转发时各一次），自建内网模型可用环境变量显式放开。

## 快速开始

### 1. 起服务

```bash
git clone https://github.com/yinchuanqi/llm-proxy.git && cd llm-proxy
cp config.example.yaml config.yaml
mkdir -p data
docker compose up -d --build
curl http://127.0.0.1:8910/healthz      # {"ok":true}
```

### 2. 准备一个统一登录

控制台需要 SSO，契约只有两个接口，见 [docs/sso-contract.md](docs/sso-contract.md)。没有现成的就先用仓库里的演示实现：

```bash
pip install fastapi uvicorn
ADMIN_USER=admin ADMIN_PASSWORD=changeme python examples/mini-auth/app.py   # 监听 8891
```

然后让 llm-proxy 指向它：

```yaml
# docker-compose.yml
- AUTHD_BASE_URL=http://127.0.0.1:8891
- AUTHD_PUBLIC_BASE=http://127.0.0.1:8891
- LLM_PROXY_PUBLIC_BASE=http://127.0.0.1:8910
```

> 演示实现只用于本机验证，**不要**直接暴露到公网。

### 3. 登录、配上游、拿 key

浏览器打开 `http://127.0.0.1:8910/console` → 登录 → 新建别名 `default` → 添加上游（Base URL、模型名、上游 key）→ 在「调用密钥」里拿一把 `sk-llm-…`。

```bash
curl http://127.0.0.1:8910/v1/chat/completions \
  -H "Authorization: Bearer sk-llm-你的key" \
  -H "Content-Type: application/json" \
  -d '{"model":"default","messages":[{"role":"user","content":"你好"}]}'
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8910/v1", api_key="sk-llm-你的key")
print(client.chat.completions.create(model="default",
      messages=[{"role": "user", "content": "你好"}]).choices[0].message.content)
```

## 接口

| 路径 | 说明 |
| --- | --- |
| `POST /v1/chat/completions` | 兼容 OpenAI，支持 `stream: true`（SSE） |
| `GET /v1/models` | 只列**你名下**启用的别名 |
| `GET /healthz` | 无 key 回 `{"ok":true}`；带 key 回该租户各上游的健康与冷却状态 |
| `GET /metrics` | 该租户各上游的成功率、TTFT、错误摘要（进程内存态） |
| `/` ` /console` | 首页 / 控制台 |
| `/sso/login` `/sso/callback` | 统一登录入口与回调 |
| `/api/*` | 控制台 API，需会话 cookie，写操作校验同源 |

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LLM_PROXY_DB` | `/data/llm-proxy.db` | SQLite 路径，**备份就备它** |
| `LLM_PROXY_SECRET` | `/data/.session_secret` | 会话签名密钥，首次启动自动生成；换了所有人重新登录 |
| `LLM_PROXY_CONFIG` | `/app/config.yaml` | 模板/老租户导入源，可缺省 |
| `AUTHD_BASE_URL` | `http://127.0.0.1:8890` | 服务端换票地址（内网） |
| `AUTHD_PUBLIC_BASE` | `http://127.0.0.1:8891` | 浏览器跳转地址（公网），**必须和上面分开** |
| `LLM_PROXY_APP` | `llm` | 在 SSO 侧注册的应用名 |
| `LLM_PROXY_PUBLIC_BASE` | `http://127.0.0.1:8910` | 本站公网地址，用于拼 `/v1` 与退出回跳 |
| `LLM_PROXY_OWNERS` | 空 | 逗号分隔的登录名，这些账号是 `owner`，可用「导入模板」 |
| `LLM_PROXY_SESSION_TTL` | `604800` | 会话有效期（秒） |
| `LLM_PROXY_COOKIE` | `llm_sid` | 会话 cookie 名 |
| `LLM_PROXY_KEY_PREFIX` | `sk-llm-` | 签发的 key 前缀 |
| `LLM_PROXY_OWNED_BY` | `llm-proxy` | `/v1/models` 里的 `owned_by` |
| `LLM_PROXY_ALLOW_PRIVATE_UPSTREAMS` | 关 | 设为 `1` 才允许上游指向内网/回环（自建 vLLM、Ollama） |
| `LLM_PROXY_BIND` / `LLM_PROXY_PORT` | `127.0.0.1` / `8910` | 容器内监听地址 |

## 数据模型

```
users(id, sub, login, name, role, created_at, last_login)
aliases(id, user_id, name, strategy, first_token_timeout, total_budget, cooldown_seconds, enabled)
providers(id, user_id, alias_id, name, base_url, model, api_key, priority, timeout, path_suffix, extra_headers, enabled)
client_keys(id, user_id, key, label, enabled, created_at, last_used_at)
usage(id, ts, day, user_id, alias_name, provider_name, model, stream, status,
      prompt_tokens, completion_tokens, total_tokens, latency_ms, estimated)
```

- 新用户首次登录只拿到一个**空别名** + 一把自己的 key，系统不会克隆别人的上游拓扑。
- `config.yaml` 里的固定 key 会导入成 `legacy:<tenant>` 用户，升级不断线；同一把 key 已有归属时跳过，重启不会复活孤儿租户。

## 部署到公网

见 [deploy/nginx.conf.example](deploy/nginx.conf.example)：反代 + 关缓冲（SSE 必须）+ 按 key/IP 限流 + HTTPS。

```bash
docker compose up -d --build          # 改了代码要 rebuild，restart 不会重新 COPY 静态文件
docker logs -f llm-proxy              # [out] 行是每次转发
```

## 安全须知

- **上游密钥明文存在 SQLite**（文件 0600）。控制台只回显打码值，本人可点「显示」取回。介意就自己加 KMS/信封加密。
- **会话只在本站**：在 SSO 侧退出不会联动，要联动就定期调 SSO 的校验接口。
- 已内置上游地址校验防 SSRF；但 DNS 可以在两次解析之间变化，生产上仍建议在容器/主机层限制出网。
- 多租户部署请务必在反代上限流；网关本身不设每 key 配额。

## 控制台布局

左侧固定菜单（概览 / 模型与上游 / 用量统计 / 调用密钥），右侧只渲染当前页；地址栏 `#/models` 这类 hash 可直达，窄屏下侧栏折叠成顶部横条。

概览页把接入信息、状态卡和调用示例放在一屏里：

![概览](docs/screenshot-overview.png)

模型与上游：左边选别名，右边管理这条链的上游优先级。

![模型与上游](docs/screenshot-models.png)

调用密钥：新建、显示完整值、复制、删除都在这一页。

![调用密钥](docs/screenshot-keys.png)

## 用量统计

`GET /api/usage?days=7`：

- 口径：每次调用结束按 **key 归属的用户** 记一行，带上别名、实际上游名、状态码、tokens、耗时。
- tokens 优先取上游返回的 `usage`；流式请求若上游不回 usage，按输出字符数估算，界面上标 `≈`。
- 失败调用（4xx/422、全上游不可用 503）也记一行，用于看错误率。
- 数据保留 180 天，启动时自动清理；超过这个窗口的历史请另接时序库。

![用量统计](docs/screenshot-usage.png)

owner 打开「只看全站」后多出「按用户」一列：

![全站用量](docs/screenshot-usage-global.png)

已知限制：`/metrics` 是进程内存态，重启清零（用量表是持久化的，不受影响）；单进程 + SQLite，不要开多副本。

## License

[MIT](LICENSE)
