# mini-auth

llm-proxy 需要的统一登录的最小实现：一个账号、密码登录、60 秒一次性票据。

```bash
pip install fastapi uvicorn
ADMIN_USER=admin ADMIN_PASSWORD=changeme python app.py
# 浏览器打开 http://127.0.0.1:8910/console，会用 admin/changeme 登录
```

llm-proxy 侧对应配置：

```
AUTHD_BASE_URL=http://127.0.0.1:8891
AUTHD_PUBLIC_BASE=http://127.0.0.1:8891
```

**只用于本地验证**：没有注册、没有多用户、票据在内存里、重启即失效。
