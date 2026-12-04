"""
mock_llm.py - Offline, deterministic stand-in for core/nova_inference.NovaLLM.

REVIEWER TOOLING: enabled with SAMARITAN_MOCK_LLM=1. It lets a reviewer run
the server, the agent loop, Guardian, RBAC, the skills and the audit log
without AWS credentials. It is not a language model:

  - chat():  picks at most ONE tool per turn with fixed keyword rules, then
             answers by quoting the tool results back. With no tools offered
             (e.g. the demo's synthesis step) it echoes the prompt's data.
  - embed(): a hashed bag-of-words vector, so ChromaDB still gets 1024-dim
             vectors and overlapping words retrieve each other.

The real model can plan multi-step tool chains; this stub cannot. Same input,
same output, every time.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import AsyncIterator, Optional

EMBED_DIM = 1024
MOCK_NOTICE = "[Offline mock mode: no language model was called.]"

# (keyword regex, tool name) — first match wins. Only tools the caller's
# role is allowed to use are ever offered, so RBAC still applies.
_TOOL_RULES = [
    (r"conflict", "conflict_check"),
    (r"motion|draft", "draft_motion"),
    (r"calendar|deadline|hearing|schedule", "calendar"),
    (r"document|evidence|record|report", "document_search"),
    (r"bill|invoice|hours", "billing"),
    (r"case", "case_lookup"),
]


def _text_of(content) -> str:
    """Flatten a message's content (str or list of blocks) to plain text."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and "text" in block:
            parts.append(block["text"])
        elif isinstance(block, dict) and "toolResult" in block:
            for inner in block["toolResult"].get("content", []):
                parts.append(inner.get("text", ""))
    return "\n".join(parts)


def _tool_results(message: dict) -> list[dict]:
    if isinstance(message.get("content"), list):
        return [b["toolResult"] for b in message["content"] if isinstance(b, dict) and "toolResult" in b]
    return []


class MockNovaLLM:
    """Drop-in replacement for NovaLLM's public interface (chat, chat_stream, embed)."""

    def __init__(self, region: str = "offline", chat_model_id: str = "mock-llm",
                 embed_model_id: str = "mock-embed", **_ignored):
        self.region = region
        self.chat_model_id = "mock-llm (offline)"
        self.embed_model_id = "mock-embed (offline)"
        self._calls = 0

    # ------------------------------------------------------------------ #
    #  Chat                                                                #
    # ------------------------------------------------------------------ #

    def chat(self, messages: list[dict], tools: Optional[list[dict]] = None,
             tool_choice: Optional[dict] = None) -> dict:
        self._calls += 1

        # Everything after the last plain-text user message is "this turn".
        last_user = max((i for i, m in enumerate(messages)
                         if m.get("role") == "user" and isinstance(m.get("content"), str)), default=-1)
        user_text = messages[last_user]["content"] if last_user >= 0 else ""
        this_turn = messages[last_user + 1:] if last_user >= 0 else []
        results = [r for m in this_turn for r in _tool_results(m)]

        # 1. Tools already ran this turn -> final answer quoting their output.
        if results:
            sections = []
            for r in results:
                name = r.get("toolUseId", "").split(":")[1] if ":" in r.get("toolUseId", "") else "tool"
                body = "\n".join(c.get("text", "") for c in r.get("content", []))
                sections.append(f"**{name}** returned:\n{body[:1500]}")
            return self._reply(MOCK_NOTICE + "\n\n" + "\n\n".join(sections))

        # 2. Tools offered -> call the first one whose keyword matches.
        offered = {t["toolSpec"]["name"] for t in (tools or [])}
        for pattern, name in _TOOL_RULES:
            if name in offered and re.search(pattern, user_text, re.IGNORECASE):
                tool_id = f"mock:{name}:{self._calls}"
                call = {"id": tool_id, "name": name, "input": self._tool_input(name, user_text, messages)}
                return {"text": "", "tool_calls": [call], "stop_reason": "tool_use", "usage": {}, "raw": {}}

        # 3. No tool fits -> echo the request (this is also the demo's synthesis step).
        return self._reply(f"{MOCK_NOTICE}\n\nRequest received:\n{user_text[:4000]}")

    async def chat_stream(self, messages: list[dict], tools: Optional[list[dict]] = None,
                          tool_choice: Optional[dict] = None) -> AsyncIterator[dict]:
        text = self.chat(messages, tools=None)["text"]
        for i in range(0, len(text), 40):
            yield {"type": "text_delta", "text": text[i:i + 40]}
        yield {"type": "done", "stop_reason": "end_turn", "usage": {}}

    @staticmethod
    def _reply(text: str) -> dict:
        return {"text": text, "tool_calls": [], "stop_reason": "end_turn", "usage": {}, "raw": {}}

    @staticmethod
    def _tool_input(name: str, user_text: str, messages: list[dict]) -> dict:
        # Case ID from the user's words, else from the agent's "Active case context" system line.
        everything = user_text + "\n" + "\n".join(_text_of(m.get("content")) for m in messages if m.get("role") == "system")
        match = re.search(r"CASE-\d{3}", everything, re.IGNORECASE)
        case_id = match.group(0).upper() if match else ""
        lowered = user_text.lower()

        if name == "draft_motion":
            motion = ("motion_for_summary_judgment" if "summary judgment" in lowered else
                      "motion_in_limine" if "limine" in lowered else
                      "motion_to_compel" if "compel" in lowered else "motion_to_dismiss")
            return {"motion_type": motion, "case_id": case_id, "moving_party": "Movant"}
        if name == "calendar":
            return {"action": "list", "case_id": case_id}
        if name == "billing":
            return {"action": "view_summary", "case_id": case_id}
        if name == "document_search":
            return {"query": user_text, "case_id": case_id}
        if name == "case_lookup" and not case_id:
            return {"search_term": user_text}
        return {"case_id": case_id}

    # ------------------------------------------------------------------ #
    #  Embeddings                                                          #
    # ------------------------------------------------------------------ #

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * EMBED_DIM
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            vec[int(hashlib.sha1(word.encode()).hexdigest()[:8], 16) % EMBED_DIM] += 1.0
        if not any(vec):
            vec[0] = 1.0  # cosine distance is undefined for an all-zero vector
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec]

    async def embed_async(self, text: str) -> list[float]:
        return self.embed(text)
