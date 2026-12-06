"""Request complexity classifier for dynamic model routing."""
from __future__ import annotations
import re
_COMPLEX_KEYWORDS_RE = re.compile(r"refactor|design|architect|security|vulnerability|audit", re.IGNORECASE,)
_CODE_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
def _append_text_blocks(content: object, all_parts: list[str], sys_parts: list[str] | None = None) -> None:
    if isinstance(content, str):
        all_parts.append(content)
        if sys_parts is not None:
            sys_parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                txt = block.get("text")
                if isinstance(txt, str):
                    all_parts.append(txt)
                    if sys_parts is not None:
                        sys_parts.append(txt)
def _extract_features(body: dict) -> tuple[list[str], list[str], str | None]:
    """Single-pass extraction of (all_text_parts, system_parts, last_user_message)."""
    all_parts: list[str] = []
    sys_parts: list[str] = []
    last_user_from_messages: str | None = None
    saw_user_in_messages = False
    last_user_from_contents: str | None = None
    contents = body.get("contents")
    if isinstance(contents, list):
        for content in contents:
            if not isinstance(content, dict):
                continue
            is_user = content.get("role") == "user"
            user_texts: list[str] | None = [] if is_user else None
            parts = content.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict):
                        txt = part.get("text")
                        if isinstance(txt, str):
                            all_parts.append(txt)
                            if user_texts is not None:
                                user_texts.append(txt)
            if user_texts is not None:
                last_user_from_contents = "\n".join(user_texts) if user_texts else None
    messages = body.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = msg.get("content")
            is_sys = role in ("system", "developer")
            target_sys = sys_parts if is_sys else None
            if isinstance(content, str):
                all_parts.append(content)
                if target_sys is not None:
                    target_sys.append(content)
                if role in ("user", "human"):
                    saw_user_in_messages = True
                    last_user_from_messages = content
            elif isinstance(content, list):
                is_user = role in ("user", "human")
                user_texts = [] if is_user else None
                for block in content:
                    if isinstance(block, dict):
                        txt = block.get("text")
                        if isinstance(txt, str):
                            all_parts.append(txt)
                            if target_sys is not None:
                                target_sys.append(txt)
                            if user_texts is not None:
                                user_texts.append(txt)
                if user_texts is not None:
                    saw_user_in_messages = True
                    last_user_from_messages = "\n".join(user_texts) if user_texts else None
    system = body.get("system") or body.get("systemPrompt", "")
    _append_text_blocks(system, all_parts, sys_parts)
    sys_instr = body.get("systemInstruction")
    if isinstance(sys_instr, dict):
        si_parts = sys_instr.get("parts")
        if isinstance(si_parts, list):
            for part in si_parts:
                if isinstance(part, dict):
                    txt = part.get("text")
                    if isinstance(txt, str):
                        all_parts.append(txt)
                        sys_parts.append(txt)
    elif isinstance(sys_instr, str):
        all_parts.append(sys_instr)
        sys_parts.append(sys_instr)
    last_user = last_user_from_messages if saw_user_in_messages else last_user_from_contents
    return all_parts, sys_parts, last_user
def classify_request(body: object) -> str:
    """Return "simple" | "standard" | "complex" for an LLM request body dict."""
    if not isinstance(body, dict):
        return "standard"
    if body.get("tools") or body.get("functions"):
        return "complex"
    all_parts, sys_parts, last_user = _extract_features(body)
    if all_parts:
        total_chars = sum(len(p) for p in all_parts) + (len(all_parts) - 1)
        if total_chars > 32000:
            return "complex"
    if sys_parts:
        for sp in sys_parts:
            if _COMPLEX_KEYWORDS_RE.search(sp):
                return "complex"
        if len(sys_parts) > 1 and _COMPLEX_KEYWORDS_RE.search("\n".join(sys_parts)):
            return "complex"
    if any("```" in p for p in all_parts):
        total_newlines = sum(p.count("\n") for p in all_parts) + len(all_parts) - 1
        if total_newlines > 100:
            all_text = "\n".join(all_parts)
            for match in _CODE_FENCE_RE.finditer(all_text):
                if match.group(1).count("\n") > 100:
                    return "standard"
    if last_user is not None and len(last_user) < 200 and "```" not in last_user:
        return "simple"
    return "standard"
