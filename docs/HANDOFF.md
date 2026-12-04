# 交接文档 — genai 反代（proxy.py）

> 旧会话历史过长（500+ 条 / 45 万字符），频繁空流、截断、进入收尾请求，
> 无法稳定完成最后一步。新会话读这份文件即可接上，不需要旧会话历史。

## 项目位置

- 工作目录：`E:\agents\opencode\反代genAI`
- 主体：`proxy.py`（FastAPI，监听 `127.0.0.1:8787`）
- 重启：`python -X utf8 重启代理.pyw`
- 健康检查：`http://127.0.0.1:8787/health`
- 当前版本：`2026-12-04.45`

## 要解决的问题

OpenCode 通过这个代理接入学校 GenAI，反复出现“模型说一句就停住 / 任务悄悄中断”。
原则：

1. 绝不把半截内容、计划句、裸 JSON 当最终答复交给客户端；
2. 拿不到正常输出时优先自动续跑、减负重来、收尾兜底；
3. 只有确实拿不到任何内容才报明确错误，不静默停住。

## 已修好并验证过的（不要回退）

- 非流式工具请求 500 回归：返回 dict 时先包成 `JSONResponse` 再设 `background`
- 空流：重试 + `_slim_context` 减负 + `recover_answer` 收尾兜底
- 只说不做（计划句）：`looks_unfinished` 自动补「继续」续跑
- 复读同一句：`same_gist` + `_drop_repeated_lines` + 强制收尾
- 工具调用格式错或截断：`FIX_PROMPT` 纠错重发
- 流中途断开：按空流处理
- 限流与 5xx：退避重试
- 跨请求原地打转：`_history_stuck_streak`
- WebChat 历史自动清理：`delete_chat_groups` + 周期清扫，当前 total=0
- 解析器已支持：标准 `<tool_call>`、DSML、属性式 `<tool_call name=...>`、
  伪调用 `name({...})`、转义字符串调用、`content` 为对象的嵌套调用
- **裸 JSON 里内层引号未转义：已修好**（版本 2026-12-03.42 起）
- 44 个 `test_*.py` 全绿；`_live_stop_check.py`、`_live_stress.py` 真实场景 PASS（2026-12-04）

## 裸 JSON 修复的关键实现（勿回退）

真实坏样本：模型调用 `write` 时 `content` 里含 `open("proxy.py", encoding="utf-8")`，
值内部裸引号让整段 JSON 不是合法 JSON，被当正文交给客户端 → 任务停住。

`_repair_unescaped_json(raw)` + 以下辅助函数构成修复链：

- `_scan_json_str_end(s, start)`：在“已正确转义”假设下找配对引号。
- `_rest_looks_like_json_continuation(s, k, in_array)`：从 k 起判断剩余文本
  能否作为合法 JSON 续写（括号、逗号后接键名/值等）。
- `_value_can_end_here(s, quote_idx, stack)`：值字符串里某引号是否真结束。
  判据：紧跟普通字符 → 内容引号；后接冒号且对象层 → 键名；
  后接 `}`/`]` 时先连续吞掉所有 `}`/`]` 再跳过空白：
  其后若是 `,` 再接 `{`/`[` → 代码里的中间结构（返回 False）；
  其后若是引号（含换行后引号）→ 代码收尾（返回 False）；
  后接逗号 → 交给续写检查，并排除“代码字典内部”的逗号。
  例：rows = [{"k": "v"}, {"k": "w"}] 换行引号 }} 中，引号后是 }]
  再换行再引号，必须把连续括号一起吞掉才能正确判为内容。
- 已覆盖“列表里放多个字典”形态（2026-12-04.44 起）；
  `test_ambig_comma.py` 现有 6 组用例，含 `dict_in_list`。
- `_repair_unescaped_json` 本体：容器栈 `obj`/`arr` + `want_key` + `in_str`，
  只转义值内部的裸引号，键名不动；`in_str` 残留在结尾则返回 `None`。
- `_json_after` 最后一级兜底调用它，修复后再过 `_fix_json_backslashes`
  （Windows 路径单反斜杠是非法转义），并用 `raw_decode` 解码。

覆盖的测试：`test_bare_json.py`（基础 A/B/C）与 `test_ambig_comma.py`
（内容里含 `open("a.txt", "w")`、`f(1, k="v", z=2)`、`items = ["a", "b"]`、
`d = {"k": "v", "n": 2}`、`url = "http://x:8080/a"`、
`rows = [{"k": "v"}, {"k": "w"}]` 共六种易误判形态，合计 8 项断言）。

## 上游连不上 / 全部请求 ConnectError（2026-12-04.45 修好）

现象：客户端提示“工具请求在 180 秒内未完成”，日志里全是
`连接上游失败：ConnectError`，所有请求一起挂。

根因：本机开着 TUN 模式的代理（Clash 之类），把学校域名解析成
`198.18.x.x` 的 fake-IP；一旦分流规则把这个域名指到远程节点，
校内 `10.x` 地址在节点那头根本不通。

修法（`proxy.py` 顶部，勿回退）：

- `_dns_a_lookup`：自带极简 UDP DNS A 查询，无第三方依赖；
- `_resolve_upstream_ip`：依次尝试 `UPSTREAM_IP` 环境变量、系统解析、
  多个公共 DNS，再用 `TCP 443` 探活挑出真正能连的 IP；
- `_pinned_getaddrinfo`：只在 `socket.getaddrinfo` 这一层把上游域名换成
  真实 IP，URL / SNI / 证书校验仍用原域名，TLS 安全性不降级；
- `invalidate_upstream_pin`：连接失败时清缓存，下次请求重新解析；
- 可用环境变量覆盖：`UPSTREAM_IP`、`UPSTREAM_DNS`。

另外 `TOOL_REQUEST_TIMEOUT` 默认从 180 秒提到 600 秒，超时提示会带上
最后一条上游错误，便于区分“网络不通”和“生成太慢”。

`test_ratelimit.py` 是按 15 秒间隔跑 6 次的真实限流测试，正常要 150 秒以上，
不是卡死。

## 新会话要做的事

1. 改动前先读本节与上面“勿回退”部分。
2. 改完解析器：`python -X utf8 -m pytest test_bare_json.py test_ambig_comma.py -q`。
3. 升版本号 → `python -X utf8 -m py_compile proxy.py` → `python -X utf8 重启代理.pyw`
   → 检查 health 版本与 pid。
4. 全量回归：
   `Get-ChildItem -Filter test_*.py | Sort-Object Name | ForEach-Object { python -X utf8 $_.Name }`
   逐个看 `$LASTEXITCODE`（`pytest -q` 收集阶段会被部分脚本的
   `SystemExit` 干扰，不用它跑全量）。
5. 真实复测：`python -X utf8 _live_stop_check.py` 与 `python -X utf8 _live_stress.py`。
   `_live_stress` 第 4 步起会摘掉 tools 逼模型收尾，这是故意的：
   它验证“能给出结论、不停住”，不是“无限调工具”。

## 注意事项

- Windows + PowerShell，命令里别用 `&&`；中文输出乱码属正常，看 PASS/FAIL。
- 重启脚本会优雅退出，15 秒没退会强杀。
- 别装东西到 C 盘。
- 新会话若也空流，代理会自动减负重来；卡住就重读本文档接着做。
- 完成后如实说明 A/B/C 是否真的解析成功，不含糊。
