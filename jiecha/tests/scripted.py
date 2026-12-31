"""投递与线程测试用的本机协议替身。所有响应仍须通过真实解析器和出口。"""

import json


def respond(generate):
    def complete(messages, **kw):
        system = messages[0]["content"]
        if "仅判断用户要交付的成品" in system:
            return "IMAGE"
        if "独立审核微信群答复" in system:
            return "通过"
        if "PRIVATE" in system:
            return "PUBLIC"
        if "群助手的单步决策" in system:
            return json.dumps(dict(action="answer", sentences=[dict(text=generate(messages), refs=[])]))
        return generate(messages)

    return complete
