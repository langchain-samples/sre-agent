"""Hard cap before Deep Agents offloads large tool results to scratch."""
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import Command

# Bound checkpoint growth as well as context. The old limit now controls the
# cheaper inline budget; ordinary large results are retained, not truncated.
MAX_TOOL_OUTPUT_BYTES = 128 * 1024


def cap_text(content: str, *, name: str, tail: bool) -> str:
    raw = content.encode()
    if len(raw) <= MAX_TOOL_OUTPUT_BYTES:
        return content
    side = "newest" if tail else "first"
    marker = (f"\n[TRUNCATED: {name} returned {len(raw):,} bytes; only the {side} bytes are shown "
              f"(hard cap: {MAX_TOOL_OUTPUT_BYTES:,} bytes). Narrow the request for more detail.]\n")
    budget = MAX_TOOL_OUTPUT_BYTES - len(marker.encode())
    if tail:
        return marker.lstrip() + raw[-budget:].decode(errors="ignore")
    return raw[:budget].decode(errors="ignore") + marker


def _cap_message(message, name):
    if not isinstance(message, ToolMessage):
        return message
    if isinstance(message.content, str):
        text = cap_text(message.content, name=name, tail=name == "kubectl_get_pod_logs")
        return message if text == message.content else message.model_copy(update={"content": text})
    # All Kubernetes tools return text. Keep non-text blocks intact for the
    # library's media offload and bound combined textual output in block results.
    blocks = message.content
    text = "\n".join(b if isinstance(b, str) else b.get("text", "") for b in blocks
                     if isinstance(b, str) or b.get("type") == "text")
    capped = cap_text(text, name=name, tail=False)
    if capped == text:
        return message
    non_text = [b for b in blocks if not isinstance(b, str) and b.get("type") != "text"]
    return message.model_copy(update={"content": [{"type": "text", "text": capped}, *non_text]})


def _cap_result(result, name):
    if isinstance(result, Command) and isinstance(result.update, dict):
        messages = result.update.get("messages")
        if isinstance(messages, list):
            result = Command(graph=result.graph, goto=result.goto, resume=result.resume,
                             update={**result.update, "messages": [_cap_message(m, name) for m in messages]})
        return result
    return _cap_message(result, name)


class ToolOutputCap(AgentMiddleware):
    # Runs *inside* FilesystemMiddleware: the tool returns -> cap -> offload.
    def wrap_tool_call(self, request, handler):
        return _cap_result(handler(request), request.tool_call["name"])

    async def awrap_tool_call(self, request, handler):
        return _cap_result(await handler(request), request.tool_call["name"])
