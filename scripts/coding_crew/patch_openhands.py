#!/usr/bin/env python3
"""Local post-install patch for the OpenHands CLI venv.

openhands 1.21 pins a conversation id as `prompt_cache_key` and sends it on
every chat-completions request.  The local megacook router rejects requests with
unknown top-level fields ("unsupported request fields: prompt_cache_key") so
every turn fails with LLMBadRequestError.  The field is an OpenAI-only caching
hint and is meaningless for our router, so drop it when building the request.

Re-run after `uv pip install --python venvs/openhands/bin/python openhands`.
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent / "venvs/openhands/lib/python3.12/site-packages/openhands/sdk/llm/options"

PATCHES = {
    "chat_options.py": (
        '    if llm._prompt_cache_key:\n        out["prompt_cache_key"] = llm._prompt_cache_key\n',
        '    # [openhands-crew patch] local megacook router rejects prompt_cache_key\n'
        '    if llm._prompt_cache_key and False:\n        out["prompt_cache_key"] = llm._prompt_cache_key\n',
    ),
    "responses_options.py": (
        '    if llm._prompt_cache_key:\n        out["prompt_cache_key"] = llm._prompt_cache_key\n',
        '    # [openhands-crew patch] local megacook router rejects prompt_cache_key\n'
        '    if llm._prompt_cache_key and False:\n        out["prompt_cache_key"] = llm._prompt_cache_key\n',
    ),
}


LLM_PY = Path(__file__).resolve().parent / "venvs/openhands/lib/python3.12/site-packages/openhands/sdk/llm/llm.py"
# openhands' LLM model declares `extra_headers` but never passes it to litellm,
# so an OpenAI-compatible relay that needs an affinity header (OpenCode Go wants
# x-opencode-session on every request) cannot be configured by env. Inject the
# headers from OPENHANDS_EXTRA_HEADERS (JSON) at both litellm_completion sites.
LLM_OLD = "drop_params=self.drop_params,"
LLM_NEW = (
    'drop_params=self.drop_params,\n'
    '                    # [openhands-crew patch] extra request headers from env\n'
    '                    extra_headers=(json.loads(os.environ.get("OPENHANDS_EXTRA_HEADERS") or "{}") or None),'
)


def patch_llm_py():
    if not LLM_PY.is_file():
        print("skip llm.py: not found"); return
    text = LLM_PY.read_text()
    if "[openhands-crew patch] extra request headers" in text:
        print("already patched llm.py"); return
    n = text.count(LLM_OLD)
    if n == 0:
        print("WARNING llm.py: anchor not found"); return
    LLM_PY.write_text(text.replace(LLM_OLD, LLM_NEW))
    print(f"patched llm.py ({n} sites)")


def main():
    changed = 0
    patch_llm_py()
    for name, (old, new) in PATCHES.items():
        p = BASE / name
        if not p.is_file():
            print(f"skip {name}: not found"); continue
        text = p.read_text()
        if new in text:
            print(f"already patched {name}"); continue
        if old not in text:
            print(f"WARNING {name}: anchor not found (version drift?)")
            continue
        p.write_text(text.replace(old, new, 1))
        changed += 1
        print(f"patched {name}")
    return 0 if changed or True else 1


if __name__ == "__main__":
    sys.exit(main())
