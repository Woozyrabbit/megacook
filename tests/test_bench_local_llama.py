"""Unit tests for scripts/bench_local_llama.py (no GPU, no server started)."""
import importlib.util
import pathlib

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "bench_local_llama.py"


def _load():
    spec = importlib.util.spec_from_file_location("bench_local_llama", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_prompts_are_deterministic_and_fixed_size():
    m = _load()
    a, b = m.make_prompts(), m.make_prompts()
    assert a == b
    assert len(a["short"]) == 2656
    assert a["long"].count("\nEntry ") == 189
    assert a["max_tokens"] == {"short": 256, "long": 64, "conc": 128}


def test_build_argv_overrides_base_flags_in_place():
    m = _load()
    argv = m.build_argv(8761, "/bin/llama-server", "/models/q.gguf", "/models/mm.gguf",
                        {"ubatch-size": "2048", "ctx-size": "98304", "parallel": "4"},
                        "--spec-type draft-mtp")
    assert argv[0] == "/bin/llama-server"
    assert argv[-2:] == ["--port", "8761"]
    for flag, val in (("--ubatch-size", "2048"), ("--ctx-size", "98304"),
                      ("--parallel", "4"), ("--spec-type", "draft-mtp"),
                      ("--model", "/models/q.gguf"), ("--mmproj", "/models/mm.gguf")):
        assert argv[argv.index(flag) + 1] == val
    assert argv.count("--ubatch-size") == 1 and argv.count("--parallel") == 1
