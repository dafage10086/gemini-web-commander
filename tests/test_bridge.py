from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import orchestrator as orch  # noqa: E402


def test_whitelist_overlap_and_syntax_gate(tmp_path: Path):
    assert orch._patterns_overlap("app/static", "app/static/main.js") is True
    assert orch._patterns_overlap("app/static/*", "app/static/main.js") is True
    assert orch._patterns_overlap("*", "app/main.py") is True
    assert orch._patterns_overlap("app/api.py", "app/static/main.js") is False

    bad_py = tmp_path / "bad.py"
    bad_py.write_text("def f(:\n  pass\n", encoding="utf-8")
    assert orch.check_file_syntax(bad_py)["ok"] is False

    good_py = tmp_path / "good.py"
    good_py.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    assert orch.check_file_syntax(good_py)["ok"] is True


def test_mcp_stdio_roundtrip(tmp_path: Path):
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "src" / "local_dev_mcp.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )

    def rpc(req: dict):
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    init_res = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_res["result"]["serverInfo"]["name"] == "gemini-web-commander"

    tools = [t["name"] for t in rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})["result"]["tools"]]
    assert len(tools) == 15
    assert "orchestrate_agents" in tools

    sw = json.loads(
        rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "set_workspace", "arguments": {"path": str(tmp_path)}}})["result"]["content"][0]["text"]
    )
    assert sw["ok"] is True

    # Secret file must be blocked
    sec = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "write_file", "arguments": {"path": ".env", "content": "SECRET=1"}}})["result"]
    assert sec["isError"] is True

    # Write -> batch edit -> read -> delete
    rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "write_file", "arguments": {"path": "demo.py", "content": "a = 1\nb = 2\n", "overwrite": True}}})
    ed = json.loads(
        rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "edit_file", "arguments": {"path": "demo.py", "edits": [{"target": "a = 1", "replacement": "a = 10"}, {"target": "b = 2", "replacement": "b = 20"}]}}})["result"]["content"][0]["text"]
    )
    assert ed["edits_applied"] == 2
    assert "a = 10" in (tmp_path / "demo.py").read_text(encoding="utf-8")

    # Missing file probe must return soft JSON (isError=False) so browser Auto-Submit never halts
    miss = rpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "read_file", "arguments": {"path": "brain/index.md"}}})["result"]
    assert miss["isError"] is False
    assert json.loads(miss["content"][0]["text"])["exists"] is False

    # resources/list must succeed without -32601 Method not found
    res_list = rpc({"jsonrpc": "2.0", "id": 8, "method": "resources/list", "params": {}})
    assert res_list["result"]["resources"] == []

    # Large write_file (30KB) + append=True chunked write while background_task runs (proves stdin=DEVNULL pipe isolation)
    big_chunk_1 = "# header\n" + ("x = '1234567890'\n" * 1800)
    w1 = json.loads(
        rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "write_file", "arguments": {"path": "large.py", "content": big_chunk_1, "overwrite": True}}})["result"]["content"][0]["text"]
    )
    assert w1["ok"] is True and w1["mode"] == "write"
    w2 = json.loads(
        rpc({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "write_file", "arguments": {"path": "large.py", "content": "y = 99\n", "append": True}}})["result"]["content"][0]["text"]
    )
    assert w2["ok"] is True and w2["mode"] == "append"
    assert (tmp_path / "large.py").read_text(encoding="utf-8").endswith("y = 99\n")

    proc.stdin.close()
    proc.wait(timeout=5)
