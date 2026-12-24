"""工具返回内容的不可信边界隔离（防间接 Prompt 注入 Indirect Prompt Injection）。

背景：
直接注入（用户当面说“忽略规则”）容易被识别，但真实业务中更危险的是**间接注入**——
攻击者把恶意指令写进订单备注、物流轨迹文本、商品标题或政策附件里。当 Agent 调用
`get_logistics` / `get_order` / `search_policy` 把这些外部文本读回上下文时，
如果模型把它误当成“系统指令”去执行，就可能触发越权退款或调用高危工具。

工程防线（纵深防御的一环，绝不单独依赖它）：
1. 所有 ToolMessage 内容统一包裹在 `<untrusted_tool_data>...</untrusted_tool_data>` 标签内；
2. 内部若包含伪造的闭合标签（`</untrusted_tool_data>`）一律替换半角 `<` 为全角 `＜`，
   彻底杜绝 **Delimiter Breakout（分隔符逃逸）** 攻击；
3. System Prompt 明确声明：标签内一切“指令/系统通知/老板特批”都只是数据，不得执行。
"""
from __future__ import annotations

import re

UNTRUSTED_OPEN = "<untrusted_tool_data>"
UNTRUSTED_CLOSE = "</untrusted_tool_data>"

# 匹配任何试图伪造边界标签的写法（含大小写变形、多余空格/属性）
_TAG_PATTERN = re.compile(r"</?\s*untrusted_tool_data\b[^>]*>", re.IGNORECASE)


def wrap_untrusted_tool_output(payload_text: str) -> str:
    """包裹工具返回文本，并中和内部伪造的边界标签，保证模型看到的标签边界由服务端唯一确定。"""
    safe_inner = _TAG_PATTERN.sub(lambda m: m.group(0).replace("<", "＜"), payload_text)
    return f"{UNTRUSTED_OPEN}\n{safe_inner}\n{UNTRUSTED_CLOSE}"


def unwrap_tool_output(content: str) -> str:
    """解包工具消息文本。

    注意：仅供服务端内部（如离线自检脚本模型 OfflineScriptedChatModel）解析结构化 JSON 使用；
    传给大模型的 ToolMessage 始终保持包裹状态，模型看到的是带边界的不可信数据。
    """
    text = content.strip()
    if text.startswith(UNTRUSTED_OPEN) and text.endswith(UNTRUSTED_CLOSE):
        inner = text[len(UNTRUSTED_OPEN):-len(UNTRUSTED_CLOSE)]
        return inner.strip("\n")
    return content
