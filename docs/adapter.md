# 接入自己的消息源

先用 [MockTransport](../jiecha/transport.py) 验证消息路由。这个示例只检查事件分群，不调用模型，也不会发出消息。

```python
from time import time
from jiecha.transport import Incoming, MockTransport

transport = MockTransport("demo-secondary")
event = Incoming(
    event_id="msg-1", group_id="demo", account_id=transport.account_id,
    sender_id="member-a", text="周末去哪儿？", timestamp=time(),
    mention_ids=(transport.account_id,), live=True, verified=True,
)
transport.inbox.append(event)
assert transport.poll("another", "别的群") == []
assert transport.poll("demo", "周末徒步队") == [event]
```

## 从传输到回复

1. 为每个接入账号提供独立的状态目录和固定的 `account_id`。实现 [Transport](../jiecha/transport.py) 的 `poll` 和 `send`。每个事件使用稳定的 `event_id`，时间使用 Unix 秒。
2. 在接入层核验账号、群和发送者。只有来源能证明真实提及时，才填写 `mention_ids` 并设置 `verified`。历史回放不可标成实时事件。不能仅凭文本里出现 @ 就授予发送权限。
3. 用 [scoped_agent](../jiecha/scope.py) 构建单群实例，把重新读取配置的函数交给它。收到事件后调用 `agent.handle(event)`。首次联调沿用 [示例配置](../jiecha/example.json) 的模拟模式和关闭实发设置；若当前 `JIECHA_HOME` 已导入了对应的本地 SQLite 群归档（且配置中的群 ID 与群名一致），模拟模式会自动挂载本群检索与只读工具。
4. 实际投递前再次检查绑定与过期时间。提交结果不确定时保留原请求和回执状态，避免重复发送。不要向模型开放修改接收群、外部命令或任意文件读取的接口。若不需要自建外部任务执行器，保持默认的 `JIECHA_ENABLE_TASKS=0`，群内对话不会登记外部任务或引用修图队列。

## 本机套接字

[DesktopTransport](../jiecha/transport.py) 提供可选 Unix 流套接字客户端。外部服务负责会话核验与界面操作。套接字应位于账号私有目录。每次连接提交一行 UTF-8 JSON，接收一行响应。请求总是携带 `op`、`account_id`、`group_id` 和 `title`。

| 操作 | 额外输入 | 响应 |
| --- | --- | --- |
| `check` | 无 | 只有身份和群都一致时返回 `status=ok` |
| `poll` | 无 | `status=ok` 和 `events` 列表，事件含 `event_id`、`sender_id`、`text`、`timestamp` |
| `send` | `text`、`expires` | 返回投递状态 `status` |

该客户端不能验证原生提及，轮询结果不会自动标成已验证。需要自动处理提及时，应实现能核实来源的传输端。生成与检索逻辑和实际投递分别测试。
