"""Anthropic server-side search for registered long-tail client tools."""
from langchain.agents.middleware import AgentMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_anthropic.chat_models import convert_to_anthropic_tool


class AnthropicToolSearch(AgentMiddleware):
    def __init__(self, deferred_names):
        self.deferred_names = frozenset(deferred_names)

    def _defer(self, request):
        if not isinstance(request.model, ChatAnthropic):
            return request
        tools = []
        found = False
        for tool in request.tools:
            if getattr(tool, "name", None) in self.deferred_names:
                tools.append({**convert_to_anthropic_tool(tool), "defer_loading": True})
                found = True
            else:
                tools.append(tool)
        if not found:
            return request
        tools.append({"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"})
        return request.override(tools=tools)

    def wrap_model_call(self, request, handler):
        return handler(self._defer(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._defer(request))
