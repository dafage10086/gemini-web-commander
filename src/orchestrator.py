#!/usr/bin/env python3
"""External Multi-Agent Orchestrator v2.0 (OpenAI-compatible).

Configured via `subagent_llm.json` in the repo root or environment variables:
  - SUBAGENT_BASE_URL (e.g. https://api.deepseek.com/v1 or http://127.0.0.1:11434/v1)
  - SUBAGENT_API_KEY
  - SUBAGENT_READER_MODEL / SUBAGENT_WRITER_MODEL
"""

from __future__ import annotations

import ast
import concurrent.futures
import fnmatch
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
LLM_CFG_PATH = REPO_ROOT / "subagent_llm.json"
BACKUP_ROOT = REPO_ROOT / "orch_backups"

_BACKUP_LOCK = threading.Lock()


def _load_subagent_llm_cfg() -> tuple[str, str, tuple[str, ...], tuple[str, ...]]:
    cfg: dict[str, Any] = {}
    if LLM_CFG_PATH.is_file():
        try:
            cfg = json.loads(LLM_CFG_PATH.read_text(encoding="utf-8-sig"))
        except Exception:
            cfg = {}
    base_url = str(
        os.environ.get("SUBAGENT_BASE_URL")
        or cfg.get("base_url")
        or "https://api.deepseek.com/v1"
    ).strip().rstrip("/")
    api_key = str(
        os.environ.get("SUBAGENT_API_KEY")
        or cfg.get("api_key")
        or ""
    ).strip()

    # Local Ollama doesn't require a real API key
    is_local = any(h in base_url.lower() for h in ("127.0.0.1", "localhost"))
    if not api_key and not is_local:
        raise RuntimeError(
            f"未配置多 Agent 子模型 API Key。请复制 subagent_llm.example.json 为 {LLM_CFG_PATH.name} 并填入 OpenAI 兼容 API Key（或设置环境变量 SUBAGENT_API_KEY）。"
        )
    if not api_key and is_local:
        api_key = "local"

    r_env = os.environ.get("SUBAGENT_READER_MODEL", "").strip()
    w_env = os.environ.get("SUBAGENT_WRITER_MODEL", "").strip()
    r_models = tuple(
        [r_env] if r_env else [str(x).strip() for x in (cfg.get("reader_models") or ["deepseek-chat"]) if str(x).strip()]
    ) or ("deepseek-chat",)
    w_models = tuple(
        [w_env] if w_env else [str(x).strip() for x in (cfg.get("writer_models") or list(r_models)) if str(x).strip()]
    ) or r_models
    return base_url, api_key, r_models, w_models


def _chat_completion(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout: float = 35.0,
) -> dict[str, Any]:
    is_local = any(h in base_url.lower() for h in ("127.0.0.1", "localhost"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if is_local else urllib.request.build_opener()
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=raw,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with opener.open(req, timeout=max(5.0, timeout)) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _normalize_whitelist_entry(raw: str, workspace: Path) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return ""
    p = Path(s)
    if p.is_absolute():
        try:
            return str(p.resolve().relative_to(workspace.resolve())).replace("\\", "/").lower()
        except Exception:
            return str(p.resolve()).replace("\\", "/").lower()
    return s.lstrip("./").rstrip("/").lower()


def _patterns_overlap(a: str, b: str) -> bool:
    a_clean = a.strip("/").lower()
    b_clean = b.strip("/").lower()
    if not a_clean or not b_clean:
        return True
    if a_clean in ("*", "**", ".") or b_clean in ("*", "**", "."):
        return True
    if a_clean == b_clean:
        return True
    if fnmatch.fnmatch(a_clean, b_clean) or fnmatch.fnmatch(b_clean, a_clean):
        return True
    if a_clean.startswith(b_clean + "/") or b_clean.startswith(a_clean + "/"):
        return True
    a_base = a_clean.split("*", 1)[0].rstrip("/")
    b_base = b_clean.split("*", 1)[0].rstrip("/")
    if ("*" in a_clean and a_base and (b_clean == a_base or b_clean.startswith(a_base + "/"))) or (
        "*" in b_clean and b_base and (a_clean == b_base or a_clean.startswith(b_base + "/"))
    ):
        return True
    return False


def _path_matches_whitelist(target_path: str, whitelist: list[str], workspace: Path) -> bool:
    if not whitelist:
        return False
    norm = _normalize_whitelist_entry(target_path, workspace)
    if not norm:
        return False
    for pat in whitelist:
        p = pat.lower().strip().rstrip("/")
        if not p:
            continue
        if norm == p or fnmatch.fnmatch(norm, p) or norm.startswith(p + "/"):
            return True
    return False


def _check_disjoint_whitelists(tasks: list[dict[str, Any]], workspace: Path) -> None:
    writers = [t for t in tasks if t.get("allow_write")]
    claimed: list[tuple[str, str]] = []
    for idx, t in enumerate(tasks):
        if not t.get("allow_write"):
            continue
        role = str(t.get("role") or f"agent-{idx+1}")
        wl = [_normalize_whitelist_entry(x, workspace) for x in (t.get("write_whitelist") or []) if str(x).strip()]
        if not wl:
            raise ValueError(f"子 Agent「{role}」开启了 allow_write=true，必须提供明确的 write_whitelist 文件白名单")
        if len(writers) > 1 and any(p in ("*", "**", ".") for p in wl):
            raise ValueError(f"子 Agent「{role}」在多写者并行模式下禁止使用全通配白名单 {wl}")
        for pat in wl:
            for prev_pat, prev_role in claimed:
                if _patterns_overlap(pat, prev_pat):
                    raise ValueError(
                        f"安全拦截：子 Agent「{role}」与「{prev_role}」的可写白名单存在交集或目录包含关系（{pat} vs {prev_pat}）"
                    )
            claimed.append((pat, role))


def _resolve_subagent_path_arg(raw_path: Any, workspace: Path, *, default_root: bool = False) -> str:
    s = str(raw_path or "").strip()
    if not s:
        return str(workspace) if default_root else ""
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = workspace / p
    return str(p.resolve())


def check_file_syntax(file_path: Path) -> dict[str, Any]:
    if not file_path.is_file():
        return {"checked": False, "ok": True}
    ext = file_path.suffix.lower()
    try:
        if ext == ".py":
            ast.parse(file_path.read_text(encoding="utf-8-sig"), filename=str(file_path))
            return {"checked": True, "ok": True, "checker": "python_ast"}
        if ext == ".json":
            json.loads(file_path.read_text(encoding="utf-8-sig"))
            return {"checked": True, "ok": True, "checker": "json_parse"}
        if ext in (".js", ".mjs", ".cjs"):
            node_bin = shutil.which("node")
            if not node_bin:
                return {"checked": False, "ok": True}
            proc = subprocess.run(
                [node_bin, "--check", str(file_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if proc.returncode != 0:
                err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[:600]
                return {"checked": True, "ok": False, "checker": "node_check", "error": err}
            return {"checked": True, "ok": True, "checker": "node_check"}
    except SyntaxError as exc:
        return {
            "checked": True,
            "ok": False,
            "checker": "python_ast",
            "error": f"Line {exc.lineno}: {exc.msg} ({(exc.text or '').strip()})",
        }
    except Exception as exc:
        return {"checked": True, "ok": False, "checker": ext.lstrip("."), "error": str(exc)[:400]}
    return {"checked": False, "ok": True}


def _snapshot_before_first_write(run_id: str, target: Path, workspace: Path, manifest: dict[str, Any]) -> None:
    with _BACKUP_LOCK:
        key = str(target.resolve())
        files_map: dict[str, Any] = manifest.setdefault("files", {})
        if key in files_map:
            return
        run_dir = BACKUP_ROOT / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            safe_name = f"{len(files_map)}_{target.name}.bak"
            bak_path = run_dir / safe_name
            shutil.copy2(target, bak_path)
            files_map[key] = {"existed": True, "backup_file": str(bak_path), "target": key}
        else:
            files_map[key] = {"existed": False, "backup_file": "", "target": key}
        manifest["workspace"] = str(workspace)
        manifest["created_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        (run_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def _prune_old_backups(keep: int = 15) -> None:
    if not BACKUP_ROOT.is_dir():
        return
    dirs = sorted([d for d in BACKUP_ROOT.iterdir() if d.is_dir()], key=lambda d: d.stat().st_mtime, reverse=True)
    for old in dirs[keep:]:
        shutil.rmtree(old, ignore_errors=True)


def rollback_orchestration_run(run_id: str) -> dict[str, Any]:
    rid = str(run_id or "").strip()
    if not rid or "/" in rid or "\\" in rid or ".." in rid:
        raise ValueError("无效的 rollback_run_id")
    manifest_path = BACKUP_ROOT / rid / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"未找到编排备份记录：{rid}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    restored = []
    removed_new = []
    for target_str, info in (manifest.get("files") or {}).items():
        tp = Path(target_str)
        if info.get("existed"):
            bp = Path(info["backup_file"])
            if bp.is_file():
                tp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bp, tp)
                restored.append(target_str)
        else:
            if tp.is_file():
                tp.unlink()
                removed_new.append(target_str)
    return {
        "ok": True,
        "rollback_run_id": rid,
        "restored_files": restored,
        "removed_created_files": removed_new,
    }


def _build_subagent_tool_schemas(allow_write: bool) -> list[dict[str, Any]]:
    base = [
        {
            "type": "function",
            "function": {
                "name": "list_dir",
                "description": "列出工作区目录中的文件与子目录。",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "find_files",
                "description": "按通配符或文件名关键词递归查找文件。",
                "parameters": {
                    "type": "object",
                    "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}, "limit": {"type": "integer"}},
                    "required": ["pattern"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "按行号读取工作区文件。",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_text",
                "description": "在工作区代码里搜索关键词并返回文件与行号。",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}, "path": {"type": "string"}, "limit": {"type": "integer"}},
                    "required": ["query"],
                },
            },
        },
    ]
    if allow_write:
        base.extend(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "edit_file",
                        "description": "精准替换白名单文件内的文本片段（保存后自动做语法检查）。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "target": {"type": "string"},
                                "replacement": {"type": "string"},
                                "edits": {"type": "array", "items": {"type": "object"}},
                            },
                            "required": ["path"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "description": "在白名单路径内创建或覆盖文件（保存后自动做语法检查）。",
                        "parameters": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "overwrite": {"type": "boolean"}},
                            "required": ["path", "content"],
                        },
                    },
                },
            ]
        )
    return base


def _run_single_subagent(
    task: dict[str, Any],
    idx: int,
    workspace: Path,
    base_url: str,
    api_key: str,
    reader_models: tuple[str, ...],
    writer_models: tuple[str, ...],
    tool_exec: Callable[[str, dict[str, Any]], dict[str, Any]],
    brain_snippet: str,
    shared_context: str,
    deadline_sec: float,
    run_id: str,
    backup_manifest: dict[str, Any],
) -> dict[str, Any]:
    if idx > 0:
        time.sleep(min(0.15 * idx, 0.6))

    t0 = time.time()
    deadline = t0 + deadline_sec
    role = str(task.get("role") or f"子Agent-{idx+1}").strip()[:40]
    prompt = str(task.get("prompt") or "").strip()
    if not prompt:
        return {"role": role, "ok": False, "error": "prompt 不能为空", "elapsed_sec": 0.0}

    allow_write = bool(task.get("allow_write", False))
    raw_wl = [_normalize_whitelist_entry(x, workspace) for x in (task.get("write_whitelist") or []) if str(x).strip()]
    default_pool = writer_models if allow_write else reader_models
    requested_model = str(task.get("model") or default_pool[0]).strip()
    max_steps = max(2, min(int(task.get("max_steps") or 8), 12))

    extra_ctx = ""
    if brain_snippet:
        extra_ctx += f"\n【项目 brain/index.md 摘要】\n{brain_snippet}\n"
    if shared_context:
        extra_ctx += f"\n【总指挥共享契约 / 公共约束】\n{shared_context}\n"

    sys_prompt = (
        f"你是外置多 Agent 编排器派出的独立子 Agent，角色：【{role}】。\n"
        f"当前项目工作目录：`{workspace}`（相对路径均基于此目录）。\n"
        + (
            f"你有写权限，但**仅限修改以下白名单路径**：{raw_wl}；严禁触碰白名单外文件，前端严禁裸拼 innerHTML；若工具返回 `syntax_check.ok == false` 必须当场修复再收工。\n"
            if allow_write
            else "你是只读研究/审计子 Agent，只查证、读源码、找根因并给出精准文件路径与行号证据，不改文件。\n"
        )
        + extra_ctx
        + "\n要求：拿到充分证据或完成修改后立刻停止调工具，用简洁中文输出：1) 核心发现/改动；2) 涉及文件与行号；3) 风险或下一步建议。"
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": prompt},
    ]
    tool_schemas = _build_subagent_tool_schemas(allow_write)
    changed_files: list[str] = []
    syntax_status: dict[str, Any] = {}
    tool_calls_used = 0
    used_model = requested_model
    final_text = ""
    timed_out = False

    for _step in range(max_steps):
        remaining = deadline - time.time()
        if remaining <= 4.0:
            timed_out = True
            break
        resp = None
        last_err = None
        model_chain = [requested_model] + [m for m in default_pool if m != requested_model]
        per_call_timeout = min(35.0, max(6.0, remaining - 2.0))
        for m in model_chain[:3]:
            try:
                resp = _chat_completion(base_url, api_key, m, messages, tool_schemas, timeout=per_call_timeout)
                used_model = m
                break
            except Exception as exc:
                last_err = exc
                if deadline - time.time() <= 4.0:
                    break
                continue
        if resp is None:
            return {
                "role": role,
                "ok": False,
                "error": f"子模型调用失败: {last_err}",
                "tool_calls": tool_calls_used,
                "changed_files": changed_files,
                "syntax_status": syntax_status,
                "elapsed_sec": round(time.time() - t0, 2),
            }

        choice = (resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tcalls = msg.get("tool_calls") or []
        content = str(msg.get("content") or "").strip()

        if not tcalls:
            final_text = content
            break

        messages.append({"role": "assistant", "content": content or None, "tool_calls": tcalls})
        for tc in tcalls:
            tool_calls_used += 1
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                targs = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                targs = {}

            if tname in ("edit_file", "write_file"):
                if not allow_write:
                    out = {"error": "当前子 Agent 为只读模式，禁止写文件"}
                else:
                    raw_target = str(targs.get("path") or "")
                    if not _path_matches_whitelist(raw_target, raw_wl, workspace):
                        out = {"error": f"越权拦截：{raw_target} 不在你的 write_whitelist ({raw_wl}) 内"}
                    else:
                        abs_target = _resolve_subagent_path_arg(raw_target, workspace)
                        targs_scoped = dict(targs, path=abs_target)
                        try:
                            _snapshot_before_first_write(run_id, Path(abs_target), workspace, backup_manifest)
                            out = tool_exec(tname, targs_scoped)
                            if out.get("ok") and out.get("path"):
                                p_str = str(out["path"])
                                if p_str not in changed_files:
                                    changed_files.append(p_str)
                                syn = check_file_syntax(Path(p_str))
                                out["syntax_check"] = syn
                                syntax_status[p_str] = syn
                        except Exception as exc:
                            out = {"error": str(exc)}
            elif tname in ("list_dir", "find_files", "search_text"):
                targs_scoped = dict(targs, path=_resolve_subagent_path_arg(targs.get("path"), workspace, default_root=True))
                try:
                    out = tool_exec(tname, targs_scoped)
                except Exception as exc:
                    out = {"error": str(exc)}
            elif tname == "read_file":
                targs_scoped = dict(targs, path=_resolve_subagent_path_arg(targs.get("path"), workspace, default_root=False))
                try:
                    out = tool_exec(tname, targs_scoped)
                except Exception as exc:
                    out = {"error": str(exc)}
            else:
                out = {"error": f"子 Agent 不支持工具: {tname}"}

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(tc.get("id") or f"call_{tool_calls_used}"),
                    "content": json.dumps(out, ensure_ascii=False)[:12000],
                }
            )
    else:
        timed_out = False

    if not final_text:
        reason_note = "已达单子Agent时间上限" if timed_out else "已达工具步数上限"
        messages.append({"role": "user", "content": f"{reason_note}，请立刻基于已有证据给出最终简洁中文结论。"})
        try:
            resp = _chat_completion(base_url, api_key, used_model, messages, [], timeout=8.0)
            final_text = str(((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        except Exception:
            final_text = f"({reason_note}，已完成 {tool_calls_used} 次工具调用)"

    syntax_all_ok = all(v.get("ok", True) for v in syntax_status.values())
    return {
        "role": role,
        "ok": syntax_all_ok,
        "model": used_model,
        "allow_write": allow_write,
        "tool_calls": tool_calls_used,
        "changed_files": changed_files,
        "syntax_status": syntax_status,
        "timed_out": timed_out,
        "elapsed_sec": round(time.time() - t0, 2),
        "report": final_text[:6000],
    }


def run_orchestrate_agents(
    args: dict[str, Any],
    workspace: Path,
    tool_exec: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    rollback_id = str(args.get("rollback_run_id") or "").strip()
    if rollback_id:
        return rollback_orchestration_run(rollback_id)

    tasks = args.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("必须提供非空 tasks 数组（或传 rollback_run_id 回滚某次多Agent写入）")
    if len(tasks) > 5:
        raise ValueError("单次最多并发派生 5 个子 Agent，请拆分任务")

    _check_disjoint_whitelists(tasks, workspace)
    base_url, api_key, reader_models, writer_models = _load_subagent_llm_cfg()
    shared_context = str(args.get("shared_context") or "").strip()[:3000]
    # Keep total wall time < 55s so Chrome MCP extension (60s hard timeout) never drops the call
    deadline_sec = max(12.0, min(float(args.get("timeout_sec") or 44.0), 46.0))

    brain_snippet = ""
    brain_idx = workspace / "brain" / "index.md"
    if brain_idx.is_file():
        try:
            brain_snippet = brain_idx.read_text(encoding="utf-8-sig", errors="replace").strip()[:2200]
        except Exception:
            brain_snippet = ""

    run_id = f"orch-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    backup_manifest: dict[str, Any] = {"run_id": run_id, "files": {}}
    t0 = time.time()

    results: list[dict[str, Any]] = [None] * len(tasks)  # type: ignore[list-item]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        fut_map = {
            pool.submit(
                _run_single_subagent,
                t,
                i,
                workspace,
                base_url,
                api_key,
                reader_models,
                writer_models,
                tool_exec,
                brain_snippet,
                shared_context,
                deadline_sec,
                run_id,
                backup_manifest,
            ): i
            for i, t in enumerate(tasks)
        }
        for fut in concurrent.futures.as_completed(fut_map):
            i = fut_map[fut]
            try:
                results[i] = fut.result()
            except Exception as exc:
                results[i] = {"role": str(tasks[i].get("role") or f"agent-{i+1}"), "ok": False, "error": str(exc)}

    all_changed: list[str] = []
    failed_syntax: dict[str, Any] = {}
    for r in results:
        for cf in (r.get("changed_files") or []):
            if cf not in all_changed:
                all_changed.append(cf)
        for fp, syn in (r.get("syntax_status") or {}).items():
            if not syn.get("ok", True):
                failed_syntax[fp] = syn

    has_backups = bool(backup_manifest.get("files"))
    if has_backups:
        _prune_old_backups(keep=15)

    return {
        "ok": all(bool(r.get("ok")) for r in results) and not failed_syntax,
        "run_id": run_id if has_backups else None,
        "rollback_hint": f"如需一键撤销本次多Agent全部文件改动，调用 orchestrate_agents(rollback_run_id='{run_id}')" if has_backups else None,
        "workspace": str(workspace),
        "brain_preloaded": bool(brain_snippet),
        "agent_count": len(results),
        "total_elapsed_sec": round(time.time() - t0, 2),
        "all_changed_files": all_changed,
        "syntax_errors": failed_syntax or None,
        "results": results,
    }
