# ！仅供校内学习研究，请遵守学校使用条款！

> 本项目仅用于上科大师生学习与研究，请遵守学校相关使用规定，不要用于商业用途或滥用。使用产生的任何后果由使用者自行承担。
>
> 直接使用请以 `main` 分支最新版本为准。开发过程按功能分多次提交，中间提交的 `proxy.py` 可能不完整，只有最新版本才可直接运行。

# 反代上科大GenAI_让你有用不完的token（）

把学校 GenAI 网页版的接口，翻译成一个本地 OpenAI 兼容接口。

网页版本身只能点按钮聊天，没有 API。这个项目在中间加一层代理：你本地任何支持 OpenAI 接口的工具，把地址填成 `http://127.0.0.1:8787/v1`，就能直接用上学校的模型。

## 它能做什么

- 把 `/v1/chat/completions` 的请求翻译成学校接口的格式，再把流翻译回去
- 支持流式与非流式输出
- 支持工具调用（把工具清单写进提示词，再把结果解析成标准 `tool_calls`）
- 支持图片输入：客户端按 OpenAI `image_url` 格式发图，代理会把图片抽出来，透传到上游的 `imageUrls` 字段
- 另外提供 `/v1/responses` 兼容层，供只支持 Responses 协议的工具（例如 Codex CLI）使用
- token 过期后自动续期（可选）
- 自动清理上游会话记录（可选）

## 环境要求

- Windows（脚本按 Windows 写的，其他系统可以只跑 `proxy.py`）
- Python 3.10 及以上
- 能访问学校 GenAI 网页版

## 安装

```bash
pip install -r requirements.txt
```

## 第一步：拿到 token

1. 用浏览器登录学校 GenAI 网页版
2. 按 `F12` 打开开发者工具，切到 `Application`（应用）标签
3. 左侧找到 `Local Storage`，点开学校网站那一条
4. 找到键 `pro__Access-Token`，复制它的 `value`
5. 在项目根目录**新建一个 `token.txt`**（仓库里不带这个文件，需要自己创建），把这一整串粘进去，只放这一行，不要有空格和换行

这个 token 大约一天后过期。过期后所有请求会报鉴权错误，重新按上面步骤取一次即可，或者用下面的自动续期。

## 第二步：启动代理

双击 `scripts/launch.pyw`，或者命令行运行：

```bash
python proxy.py
```

看到监听 `127.0.0.1:8787` 就说明起来了。

## 第三步：客户端配置

在你用的工具里填：

- Base URL：`http://127.0.0.1:8787/v1`
- API Key：随便填，比如 `sk-xxx`
- 模型名：从 `proxy.py` 的 `MODELS` 里选一个，比如 `DeepSeek-V4.1-Flash`

## 多模态输入（图片）

客户端按 OpenAI 的 `image_url` 格式发图即可，代理会把图片从 `content` 数组里抽出来，转成 DataURL 放进上游请求的 `imageUrls` 字段，消息本身只保留文字。

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "Qwen-3.8",
    "messages": [{
      "role": "user",
      "content": [
        {"type": "text", "text": "这张图里写了什么？"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,<BASE64>"}}
      ]
    }]
  }'
```

`image_url` 里也接受 http(s) 图片地址；传裸 base64（不带 `data:` 前缀）时，代理会按 PNG 自动补全。

## 可选：自动续期与自动登录

如果不想每天手动取 token：

1. 运行 `scripts/set-autologin.pyw`，按提示保存账号密码（用 Windows DPAPI 加密）
2. 运行 `scripts/auto-refresh.pyw`，让它后台定时检测并刷新
3. 运行 `scripts/install-autostart.pyw` 可设置开机自启，`disable-autostart.pyw` 取消


## 其他脚本

| 脚本 | 作用 |
|---|---|
| `scripts/launch.pyw` | 启动代理 |
| `scripts/restart-proxy.pyw` | 重启代理 |
| `scripts/check-connection.pyw` | 检查本地代理与上游连通性 |
| `scripts/login-once.pyw` | 手动登录一次并抓取 token |
| `scripts/auto-refresh.pyw` | 后台自动续期 |
| `scripts/set-autologin.pyw` | 保存/更新自动登录信息 |
| `scripts/install-autostart.pyw` | 安装开机自启 |
| `scripts/disable-autostart.pyw` | 取消开机自启 |

## 常见问题

### 所有请求突然都报连接失败

多半是本地开着代理软件（Clash 之类），把学校域名解析成了 `198.18.x.x` 的假 IP，然后按分流规则把流量送到远程节点。学校服务是内网地址，节点那头连不上。

项目里已经做了处理：自己解析真实 IP、用 TCP 探活挑一个能连的，只在建立连接时替换目标地址。如果仍然失败，可以手动指定：

```bash
set UPSTREAM_IP=<真实 IP>
python proxy.py
```

### token 过期报 401

重新按第一步取一次 token，或者配置自动续期。

### 工具调用没反应

确认你在请求里带了 `tools`，并且用的客户端支持标准 `tool_calls` 返回格式。模型偶尔会忘记写工具名，代理会自动从参数推断，但仍可能失败，看日志里的解析记录。

## 目录结构

```
proxy.py                 主程序：HTTP 服务、格式翻译、流处理
tokenutil.py             token 读取与校验
token_refresh.py         token 自动续期
auto_login.py            SSO 自动登录
secretstore.py           账号密码加密存储（DPAPI）
clean_webchat_history.py 上游会话清理
requirements.txt         依赖
scripts/                 便捷启动脚本
tests/                   测试
tools/                   压测与审计工具
```

## 免责声明

本项目仅用于学习研究。请遵守学校的使用规定，不要高频请求、不要用于商业用途、不要把接口转给他人使用。
