# -*- coding: utf-8 -*-
"""单元测试：looks_unfinished 判定（不联网）。"""
import os
import sys

os.environ.setdefault("GENAI_TOKEN", "x")

import proxy

CASES = [
    ("我改用 edit 工具直接修改，避免 shell 引号问题。", True),
    ("我先看一下测试目录。", True),
    ("接下来我会检查配置。", True),
    ("让我确认一下。", True),
    ("我来看看：", True),
    ("需要读取的配置项如下：", True),
    ("正在分析", True),
    ("好的", True),
    ("继续", True),
    ("嗯，明白了", True),
    ("我将重写这一部分。", True),
    ("接下来", True),
    ("Python 的浅拷贝只复制第一层，深拷贝递归复制所有层。", False),
    ("好的，已完成修改并保存。", False),
    ("结论：配置正确，无需修改。", False),
    ("代码如下：\n```python\nprint(1)\n```", False),
    ("结果：\n- 第一项\n- 第二项\n", False),
    ("为什么？", False),
    ("可以这样理解。", False),
]

fails = 0
for text, want in CASES:
    got = proxy.looks_unfinished(text)
    ok = (got == want)
    if not ok:
        fails += 1
    print(("PASS" if ok else "FAIL"), "want=%-5s got=%-5s %r" % (want, got, text[:40]))

print("\n%d/%d passed" % (len(CASES) - fails, len(CASES)))
sys.exit(1 if fails else 0)
