"""Guard model-initiated persistent writes before they reach the store."""
from __future__ import annotations

from datetime import datetime, timezone
import re

from deepagents.backends.utils import validate_path
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from memory_store import MAX_RUNBOOK_BYTES, RUNBOOK_PATH

_HEADINGS = ("Meaning", "Checks", "Usual cause", "Fix")
_PROVENANCE_PREFIX = "<!-- sre-provenance: "


class RunbookGuard(AgentMiddleware):
    def __init__(self, backend, *, allow_runbooks=False):
        self.backend = backend
        self.allow_runbooks = allow_runbooks

    def _request(self, request):
        call = request.tool_call
        if call["name"] not in {"write_file", "edit_file", "delete"}:
            return None
        args = call.get("args", {})
        raw_path = args.get("file_path")
        if not isinstance(raw_path, str):
            return None  # standard schema validation handles it
        try:
            path = validate_path(raw_path)
        except ValueError:
            return self._error(request, "Invalid virtual filesystem path.")
        if path == "/":
            return self._error(request, "The virtual root cannot be modified.")
        if path != "/memories" and not path.startswith("/memories/"):
            return None  # ephemeral scratch (skills have their own read-only permission)
        if not self.allow_runbooks or call["name"] == "delete" or not RUNBOOK_PATH.fullmatch(path):
            return self._error(request, "Only the orchestrator can write or edit a runbook at "
                               "/memories/runbooks/<namespace>/<kind>/<name>/<reason>.md.")
        return path

    @staticmethod
    def _error(request, text):
        return ToolMessage(content=text, tool_call_id=request.tool_call["id"], status="error")

    def _update(self, request, path, file):
        call = request.tool_call
        args = call["args"]
        if file.error not in (None, "file_not_found"):
            return self._error(request, "Could not read the existing runbook safely.")
        try:
            existing = file.content.decode() if file.content is not None else None
        except UnicodeDecodeError:
            return self._error(request, "Runbooks must be UTF-8 text.")
        if call["name"] == "write_file":
            if existing is not None:
                return self._error(request, "Runbook already exists; use edit_file to preserve provenance.")
            body = args.get("content")
            provenance = []
        else:
            if existing is None:
                return self._error(request, "Runbook not found; use write_file to create it.")
            lines = existing.splitlines()
            body = "\n".join(line for line in lines if not line.startswith(_PROVENANCE_PREFIX))
            provenance = [line for line in lines if line.startswith(_PROVENANCE_PREFIX)]
            old, new = args.get("old_string"), args.get("new_string")
            count = body.count(old) if isinstance(old, str) and old else 0
            if not isinstance(new, str) or not count or (count != 1 and not args.get("replace_all")):
                return self._error(request, "Edit must match existing runbook text uniquely (or use replace_all).")
            # Check growth before allocating the replacement.
            if len(body) + count * (len(new) - len(old)) > MAX_RUNBOOK_BYTES:
                return self._error(request, "Edit exceeds the runbook size cap.")
            body = body.replace(old, new)
        if not isinstance(body, str) or _PROVENANCE_PREFIX in body or "\x00" in body:
            return self._error(request, "Runbook must be plain text without forged provenance.")
        if not all(re.search(rf"^## {heading}\s*$", body, re.MULTILINE) for heading in _HEADINGS):
            return self._error(request, "Use the headings: Meaning, Checks, Usual cause, Fix (## level).")
        thread_id = request.runtime.config.get("configurable", {}).get("thread_id", "unknown")
        thread_id = re.sub(r"[^a-zA-Z0-9_.:]", "_", str(thread_id))[:100]
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        provenance.append(f"{_PROVENANCE_PREFIX}{stamp} orchestrator {call['name']} thread={thread_id} -->")
        updated = f"{body.rstrip()}\n\n" + "\n".join(provenance) + "\n"
        if len(updated.encode()) > MAX_RUNBOOK_BYTES:
            return self._error(request, f"Runbook including provenance exceeds {MAX_RUNBOOK_BYTES} bytes.")
        arguments = {"file_path": path}
        if existing is None:
            arguments["content"] = updated
        else:
            arguments.update(old_string=existing, new_string=updated, replace_all=False)
        return request.override(tool_call={**call, "args": arguments})

    def wrap_tool_call(self, request, handler):
        path = self._request(request)
        if path is None:
            return handler(request)
        if isinstance(path, ToolMessage):
            return path
        update = self._update(request, path, self.backend.download_files([path])[0])
        return update if isinstance(update, ToolMessage) else handler(update)

    async def awrap_tool_call(self, request, handler):
        path = self._request(request)
        if path is None:
            return await handler(request)
        if isinstance(path, ToolMessage):
            return path
        update = self._update(request, path, (await self.backend.adownload_files([path]))[0])
        return update if isinstance(update, ToolMessage) else await handler(update)
