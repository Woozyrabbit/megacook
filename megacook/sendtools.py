from __future__ import annotations

# Tool names that look like outbound send actions. Matching is case-insensitive
# and treats hyphens as underscores.
DEFAULT_SEND_TOOL_NAMES = (
    "send_email", "send_mail", "email_send", "smtp_send", "mail_send",
    "send_message", "post_message", "send_sms", "publish_post",
)


def _norm(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def is_send_tool(name, configured=None) -> bool:
    if not isinstance(name, str) or not name.strip():
        return False
    allowed = {_norm(x) for x in (configured or DEFAULT_SEND_TOOL_NAMES) if isinstance(x, str)}
    n = _norm(name)
    if n in allowed:
        return True
    return any(token in n for token in ("send_email", "send_mail", "send_message"))


def tool_names_from_message(message) -> list[str]:
    names = []
    if not isinstance(message, dict):
        return names
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if isinstance(call, dict):
                fn = call.get("function") if isinstance(call.get("function"), dict) else call
                name = fn.get("name") if isinstance(fn, dict) else None
                if isinstance(name, str):
                    names.append(name)
    fn = message.get("function_call")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
        names.append(fn["name"])
    return names


def find_send_tools(obj, configured=None) -> list[str]:
    found = []
    if not isinstance(obj, dict):
        return found
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            for key in ("message", "delta"):
                for name in tool_names_from_message(choice.get(key)):
                    if is_send_tool(name, configured):
                        found.append(name)
    return found
