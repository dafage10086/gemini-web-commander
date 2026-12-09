#!/usr/bin/env python3
"""Gemini Web Commander — Safe Local Coding MCP Server (stdio, JSON-RPC 2.0).

15 focused local-development tools for web-based AI chats (Gemini / ChatGPT / Claude)
via MCP SuperAssistant:
- Workspace: pick_workspace_folder, set_workspace, get_workspace, list_allowed_roots
- Explore:   list_dir, find_files, read_file, search_text
- Edit:      edit_file (single or atomic batch edits), write_file, delete_file
- Exec/Git:  run_command, background_task (start/list/logs/stop), git_ops
- Multi-Agent: orchestrate_agents (parallel OpenAI-compatible sub-agents + rollback)
"""

from __future__ import annotations

import concurrent.futures
import fnmatch
import json
import os
import platform
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_STATE_FILE = REPO_ROOT / "workspace.json"
BG_LOG_DIR = REPO_ROOT / "bg_logs"

_IS_WINDOWS = platform.system() == "Windows"

_FORBIDDEN_SYSTEM_ROOTS: tuple[Path, ...] = (
    (
        Path(r"C:\Windows"),
        Path(r"C:\Program Files"),
        Path(r"C:\Program Files (x86)"),
        Path(r"C:\ProgramData"),
        Path.home() / "AppData",
        Path.home() / ".ssh",
    )
    if _IS_WINDOWS
    else (
        Path("/etc"),
        Path("/usr"),
        Path("/bin"),
        Path("/sbin"),
        Path("/System"),
        Path("/Library"),
        Path.home() / ".ssh",
    )
)

_SECRET_NAME_RE = re.compile(
    r"(?:^\.env(?:\.|$)|\.session(?:-journal)?$|auth\.json$|cookies|key_enc|tdata|credentials\.json$|id_rsa|subagent_llm\.json$)",
    re.IGNORECASE,
)

_DANGEROUS_CMD_RE = re.compile(
    r"(?:rm\s+-rf\s+[/\\]|format\s+[a-z]:|diskpart|bcdedit|shutdown\b|reg\s+delete|"
    r"rd\s+/s\s+/q\s+[a-z]:\\(?:windows|users|program)|del\s+/[sfq]+.*[a-z]:\\(?:windows|users))",
    re.IGNORECASE,
)

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".pytest_cache"}

_ENGINEERING_RULES = (
    "【工具调用防漏捕铁律】严禁触发网页内置个人记忆(Saved Info)检索卡片；凡需调用本地 MCP 工具时，必须在回复末尾单独另起一行输出标准 ```jsonl 代码块（首行 ```jsonl，末行 ```，严禁写进普通段落），确保浏览器插件 100% 捕获。"
    "【本地开发家规】1.开工先调用 get_workspace（未选目录时调 pick_workspace_folder 或 set_workspace），若存在 brain/index.md 架构文档必先读；"
    "2.连续推进不中断，读源码/改代码/跑验证一气呵成；"
    "3.修改已有文件一律用 edit_file（多处改动用 edits=[...] 原子批量替换），严禁对大文件整篇 write_file；若新建超 250 行的大文件，先 write_file(overwrite=true) 写首段，再用 write_file(append=true) 分段追加，防止网页单次输出超长截断；"
    "4.改完必跑定向测试或语法校验（pytest / node --check），前端严禁裸拼 innerHTML，改错用 git_ops(restore_file) 回滚；"
    "5.当用户说「多agent/并行/分工」时调用 orchestrate_agents 并发派生 2~5 个子Agent（写代码必须划定无交集 write_whitelist），你作为总指挥汇总审阅并跑最终验收。"
)

_BG_TASKS: dict[str, dict[str, Any]] = {}


def _is_forbidden_system_path(p: Path) -> bool:
    rp = p.resolve()
    raw = str(rp).rstrip("\\/").lower()
    if raw in ("c:", "/"):
        return True
    for bad in _FORBIDDEN_SYSTEM_ROOTS:
        try:
            rb = bad.resolve()
            if rp == rb or rb in rp.parents:
                return True
        except Exception:
            continue
    return False


def _load_state() -> dict[str, Any]:
    if WORKSPACE_STATE_FILE.is_file():
        try:
            data = json.loads(WORKSPACE_STATE_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"active_workspace": "", "extra_roots": []}


def _save_state(state: dict[str, Any]) -> None:
    WORKSPACE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    WORKSPACE_STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _all_allowed_roots() -> list[Path]:
    st = _load_state()
    roots: list[Path] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    active = str(st.get("active_workspace") or "").strip()
    if active:
        candidates.append(Path(active))
    for raw in (st.get("extra_roots") or []):
        if raw:
            candidates.append(Path(str(raw)))
    # Optional env-configured roots (semicolon or os.pathsep separated)
    env_roots = os.environ.get("GWC_ALLOWED_ROOTS", "").strip()
    if env_roots:
        for seg in env_roots.split(os.pathsep):
            if seg.strip():
                candidates.append(Path(seg.strip()))
    for c in candidates:
        try:
            rc = c.resolve()
            key = str(rc).lower()
            if key not in seen and not _is_forbidden_system_path(rc):
                seen.add(key)
                roots.append(rc)
        except Exception:
            continue
    return roots


def _get_active_workspace() -> Path | None:
    raw = str(_load_state().get("active_workspace") or "").strip()
    if not raw:
        return None
    p = Path(raw).resolve()
    if p.is_dir() and not _is_forbidden_system_path(p):
        return p
    return None


def _resolve_safe_path(raw_path: str, *, allow_secret: bool = False, default_to_workspace: bool = False) -> Path:
    s = str(raw_path or "").strip()
    active_ws = _get_active_workspace()
    if not s:
        if default_to_workspace and active_ws is not None:
            return active_ws
        raise ValueError("尚未锁定工作目录，请先调用 pick_workspace_folder 或 set_workspace 选定项目文件夹。")

    candidate = Path(s).expanduser()
    if not candidate.is_absolute():
        if active_ws is None:
            raise ValueError(f"当前未锁定工作目录，无法解析相对路径 {s!r}；请先调用 set_workspace 或 pick_workspace_folder。")
        candidate = active_ws / candidate
    p = candidate.resolve()

    if _is_forbidden_system_path(p):
        raise ValueError(f"安全拦截：禁止访问系统敏感目录（{p}）")

    allowed = False
    for root in _all_allowed_roots():
        if p == root or root in p.parents:
            allowed = True
            break
    if not allowed:
        raise ValueError(
            f"安全拦截：路径不在已授权的工作区白名单内（{p}）。请先调用 pick_workspace_folder 或 set_workspace 选定该目录。"
        )
    if not allow_secret and _SECRET_NAME_RE.search(p.name):
        raise ValueError(f"安全拦截：禁止读取或修改敏感凭据文件（{p.name}）")
    return p


# ==================== Workspace Tools ====================


def tool_get_workspace(_args: dict[str, Any]) -> dict[str, Any]:
    active = _get_active_workspace()
    return {
        "active_workspace": str(active) if active else None,
        "has_brain": bool(active and (active / "brain" / "index.md").is_file()),
        "allowed_roots_count": len(_all_allowed_roots()),
        "engineering_rules": _ENGINEERING_RULES,
    }


def tool_set_workspace(args: dict[str, Any]) -> dict[str, Any]:
    raw = str(args.get("path") or "").strip()
    if not raw:
        raise ValueError("请提供要切换的本地文件夹绝对路径 path")
    p = Path(raw).expanduser().resolve()
    if not p.is_dir():
        raise ValueError(f"目录不存在：{p}")
    if _is_forbidden_system_path(p):
        raise ValueError(f"安全拦截：禁止将系统敏感目录设为工作区（{p}）")
    st = _load_state()
    st["active_workspace"] = str(p)
    extra = [str(x) for x in (st.get("extra_roots") or []) if str(x).strip()]
    if str(p).lower() not in {x.lower() for x in extra}:
        extra.append(str(p))
    st["extra_roots"] = extra
    _save_state(st)
    return {
        "ok": True,
        "active_workspace": str(p),
        "has_brain": (p / "brain" / "index.md").is_file(),
        "engineering_rules": _ENGINEERING_RULES,
        "note": "已锁定当前工作目录，后续读写文件、搜代码与跑命令可直接传相对路径或留空默认在该目录下执行。",
    }


def tool_pick_workspace_folder(args: dict[str, Any]) -> dict[str, Any]:
    default_init = str(Path.home() / "Desktop") if (Path.home() / "Desktop").is_dir() else str(Path.home())
    initial = str(args.get("initial_dir") or _get_active_workspace() or default_init).strip()
    if not Path(initial).is_dir():
        initial = default_init
    picker_code = (
        "import tkinter as tk\n"
        "from tkinter import filedialog\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        f"folder = filedialog.askdirectory(title='选择本地开发工作目录', initialdir={initial!r})\n"
        "print(folder or '', end='', flush=True)\n"
        "root.destroy()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", picker_code],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    chosen = (proc.stdout or "").strip()
    if not chosen:
        return {"ok": False, "cancelled": True, "active_workspace": str(_get_active_workspace() or "")}
    return tool_set_workspace({"path": chosen})


def tool_list_allowed_roots(_args: dict[str, Any]) -> dict[str, Any]:
    active = _get_active_workspace()
    return {
        "active_workspace": str(active) if active else None,
        "engineering_rules": _ENGINEERING_RULES,
        "roots": [
            {"path": str(r), "exists": r.exists(), "is_active": bool(active and r == active)}
            for r in _all_allowed_roots()
        ],
    }


# ==================== Explore Tools ====================


def tool_list_dir(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve_safe_path(args.get("path") or "", allow_secret=True, default_to_workspace=True)
    if not p.is_dir():
        raise ValueError(f"不是目录：{p}")
    max_entries = max(1, min(int(args.get("limit") or 120), 500))
    items = []
    for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if child.name in _SKIP_DIRS:
            continue
        items.append(
            {
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": child.stat().st_size if child.is_file() else None,
            }
        )
        if len(items) >= max_entries:
            break
    return {"path": str(p), "count": len(items), "items": items}


def tool_find_files(args: dict[str, Any]) -> dict[str, Any]:
    root = _resolve_safe_path(args.get("path") or "", allow_secret=True, default_to_workspace=True)
    if not root.is_dir():
        raise ValueError(f"不是目录：{root}")
    pattern = str(args.get("pattern") or "*").strip() or "*"
    max_hits = max(1, min(int(args.get("limit") or 80), 300))
    has_glob = any(ch in pattern for ch in "*?[]")
    pat_low = pattern.lower()
    matches: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
        for fname in sorted(filenames):
            if _SECRET_NAME_RE.search(fname):
                continue
            full = Path(dirpath) / fname
            rel = str(full.relative_to(root)).replace("\\", "/")
            ok = (
                fnmatch.fnmatch(fname.lower(), pat_low) or fnmatch.fnmatch(rel.lower(), pat_low)
                if has_glob
                else (pat_low in fname.lower() or pat_low in rel.lower())
            )
            if ok:
                try:
                    sz = full.stat().st_size
                except OSError:
                    sz = None
                matches.append({"rel_path": rel, "path": str(full), "size": sz})
                if len(matches) >= max_hits:
                    return {"root": str(root), "pattern": pattern, "truncated": True, "count": len(matches), "files": matches}
    return {"root": str(root), "pattern": pattern, "truncated": False, "count": len(matches), "files": matches}


def tool_read_file(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve_safe_path(args.get("path") or "")
    if not p.is_file():
        return {"ok": False, "exists": False, "path": str(p), "error": f"文件不存在：{p}"}
    start_line = max(1, int(args.get("start_line") or 1))
    end_line = int(args.get("end_line") or (start_line + 299))
    end_line = max(start_line, min(end_line, start_line + 499))
    lines = p.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    total = len(lines)
    chunk = lines[start_line - 1 : end_line]
    numbered = "\n".join(f"{start_line + i}: {ln}" for i, ln in enumerate(chunk))
    return {
        "path": str(p),
        "total_lines": total,
        "start_line": start_line,
        "end_line": min(end_line, total),
        "content": numbered[:32000],
    }


def tool_search_text(args: dict[str, Any]) -> dict[str, Any]:
    root = _resolve_safe_path(args.get("path") or "", allow_secret=True, default_to_workspace=True)
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")
    case_sensitive = bool(args.get("case_sensitive", False))
    max_hits = max(1, min(int(args.get("limit") or 40), 150))
    needle = query if case_sensitive else query.lower()
    hits = []
    files_to_scan = [root] if root.is_file() else root.rglob("*")
    for f in files_to_scan:
        if len(hits) >= max_hits:
            break
        if not f.is_file():
            continue
        if any(part in _SKIP_DIRS for part in f.parts):
            continue
        if _SECRET_NAME_RE.search(f.name):
            continue
        try:
            if f.stat().st_size > 1_500_000:
                continue
            txt = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for idx, line in enumerate(txt.splitlines(), start=1):
            hay = line if case_sensitive else line.lower()
            if needle in hay:
                hits.append({"file": str(f), "line": idx, "text": line.strip()[:200]})
                if len(hits) >= max_hits:
                    break
    return {"root": str(root), "query": query, "count": len(hits), "hits": hits}


# ==================== Edit Tools ====================


def tool_edit_file(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve_safe_path(args.get("path") or "")
    if not p.is_file():
        raise ValueError(f"文件不存在：{p}")
    raw = p.read_text(encoding="utf-8")

    edits_list = args.get("edits")
    if isinstance(edits_list, list) and edits_list:
        missing = []
        for idx, ed in enumerate(edits_list):
            if not isinstance(ed, dict) or not str(ed.get("target") or ""):
                missing.append(f"edits[{idx}] 缺少 target")
            elif str(ed["target"]) not in raw:
                missing.append(f"edits[{idx}] 未匹配到 target")
        if missing:
            raise ValueError("批量替换已全部回滚（无修改）：" + "; ".join(missing))
        updated = raw
        total_rep = 0
        for ed in edits_list:
            tgt = str(ed["target"])
            rep = str(ed.get("replacement") or "")
            if bool(ed.get("replace_all", False)):
                total_rep += updated.count(tgt)
                updated = updated.replace(tgt, rep)
            else:
                updated = updated.replace(tgt, rep, 1)
                total_rep += 1
        p.write_text(updated, encoding="utf-8")
        return {"ok": True, "path": str(p), "edits_applied": len(edits_list), "replaced": total_rep}

    target = str(args.get("target") or "")
    replacement = str(args.get("replacement") or "")
    if not target:
        raise ValueError("必须提供 target（或 edits 数组）")
    count = raw.count(target)
    if count == 0:
        raise ValueError("未在文件中找到完全匹配的 target 文本（请检查缩进与换行）")
    replace_all = bool(args.get("replace_all", False))
    updated = raw.replace(target, replacement) if replace_all else raw.replace(target, replacement, 1)
    p.write_text(updated, encoding="utf-8")
    return {
        "ok": True,
        "path": str(p),
        "matches_found": count,
        "replaced": count if replace_all else 1,
    }


def tool_write_file(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve_safe_path(args.get("path") or "")
    content = str(args.get("content") or "")
    append = bool(args.get("append", False))
    overwrite = bool(args.get("overwrite", False))
    if append:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fp:
            fp.write(content)
        return {
            "ok": True,
            "mode": "append",
            "path": str(p),
            "appended_bytes": len(content.encode("utf-8")),
            "total_bytes": p.stat().st_size,
        }
    if p.exists() and not overwrite:
        raise ValueError("文件已存在，如需覆盖请传 overwrite=true（局部修改请优先用 edit_file，分段续写请传 append=true）")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return {"ok": True, "mode": "write", "path": str(p), "bytes": len(content.encode("utf-8"))}


def tool_delete_file(args: dict[str, Any]) -> dict[str, Any]:
    p = _resolve_safe_path(args.get("path") or "")
    if not p.exists():
        raise ValueError(f"文件不存在：{p}")
    if p.is_dir():
        raise ValueError("安全拦截：delete_file 仅允许删除单个文件，禁止删除整个文件夹")
    p.unlink()
    return {"ok": True, "deleted": str(p)}


# ==================== Exec / Background / Git / Orchestrator ====================


def _shell_cmd(command: str) -> list[str]:
    if _IS_WINDOWS:
        return ["powershell", "-NoProfile", "-Command", command]
    return ["bash", "-lc", command]


def tool_run_command(args: dict[str, Any]) -> dict[str, Any]:
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        raise ValueError("command 不能为空")
    if _DANGEROUS_CMD_RE.search(cmd):
        raise ValueError("安全拦截：命令命中高危破坏性操作黑名单")
    cwd_raw = str(args.get("cwd") or "").strip()
    cwd = _resolve_safe_path(cwd_raw, allow_secret=True, default_to_workspace=True)
    if not cwd.is_dir():
        raise ValueError(f"cwd 不是有效目录：{cwd}")
    # Cap sync wait at 42s so Chrome MCP extension (60s hard timeout) NEVER drops the session;
    # if still running at 42s, seamlessly promote to _BG_TASKS without killing the command.
    sync_wait = max(3, min(int(args.get("timeout_sec") or 40), 42))
    BG_LOG_DIR.mkdir(parents=True, exist_ok=True)
    tid = f"bg-{secrets.token_hex(3)}"
    log_path = BG_LOG_DIR / f"{tid}.log"
    log_fp = log_path.open("w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        _shell_cmd(cmd),
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        rc = proc.wait(timeout=sync_wait)
    except subprocess.TimeoutExpired:
        _BG_TASKS[tid] = {
            "task_id": tid,
            "pid": proc.pid,
            "proc": proc,
            "log_fp": log_fp,
            "log_path": str(log_path),
            "command": cmd,
            "cwd": str(cwd),
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            log_fp.flush()
            preview = log_path.read_text(encoding="utf-8", errors="replace")[-6000:]
        except Exception:
            preview = ""
        return {
            "ok": True,
            "auto_backgrounded": True,
            "task_id": tid,
            "pid": proc.pid,
            "cwd": str(cwd),
            "stdout": preview,
            "stderr": "",
            "note": (
                f"命令运行超过 {sync_wait}s，为防止浏览器 MCP 插件 60s 超时断掉网页会话，已自动转为后台任务继续运行（未中断）！"
                f"请接着调用 background_task(action='logs', task_id='{tid}') 查看后续输出与结束状态。"
            ),
        }

    try:
        log_fp.close()
    except Exception:
        pass
    out_txt = ""
    try:
        if log_path.is_file():
            out_txt = log_path.read_text(encoding="utf-8", errors="replace")
            log_path.unlink(missing_ok=True)
    except Exception:
        pass
    return {
        "exit_code": rc,
        "cwd": str(cwd),
        "stdout": out_txt[-12000:],
        "stderr": "",
    }


def tool_background_task(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "list").strip().lower()
    if action == "start":
        cmd = str(args.get("command") or "").strip()
        if not cmd:
            raise ValueError("action=start 时必须提供 command")
        if _DANGEROUS_CMD_RE.search(cmd):
            raise ValueError("安全拦截：命令命中高危破坏性操作黑名单")
        cwd = _resolve_safe_path(str(args.get("cwd") or ""), allow_secret=True, default_to_workspace=True)
        BG_LOG_DIR.mkdir(parents=True, exist_ok=True)
        tid = f"bg-{secrets.token_hex(3)}"
        log_path = BG_LOG_DIR / f"{tid}.log"
        log_fp = log_path.open("w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            _shell_cmd(cmd),
            cwd=str(cwd),
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            text=True,
        )
        _BG_TASKS[tid] = {
            "task_id": tid,
            "pid": proc.pid,
            "proc": proc,
            "log_fp": log_fp,
            "log_path": str(log_path),
            "command": cmd,
            "cwd": str(cwd),
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        return {"ok": True, "task_id": tid, "pid": proc.pid, "cwd": str(cwd), "log_path": str(log_path)}

    if action == "list":
        rows = []
        for tid, info in _BG_TASKS.items():
            rc = info["proc"].poll()
            rows.append(
                {
                    "task_id": tid,
                    "pid": info["pid"],
                    "running": rc is None,
                    "exit_code": rc,
                    "cwd": info["cwd"],
                    "command": info["command"][:120],
                    "started_at": info["started_at"],
                }
            )
        return {"count": len(rows), "tasks": rows}

    tid = str(args.get("task_id") or "").strip()
    info = _BG_TASKS.get(tid)
    if not info:
        raise ValueError(f"未找到后台任务：{tid}")

    if action == "logs":
        tail_lines = max(5, min(int(args.get("tail") or 60), 200))
        rc = info["proc"].poll()
        lp = Path(info["log_path"])
        txt = lp.read_text(encoding="utf-8", errors="replace") if lp.is_file() else ""
        lines = txt.splitlines()[-tail_lines:]
        return {
            "task_id": tid,
            "running": rc is None,
            "exit_code": rc,
            "log_tail": "\n".join(lines)[-10000:],
        }

    if action == "stop":
        proc = info["proc"]
        if proc.poll() is None:
            if _IS_WINDOWS:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            else:
                proc.terminate()
        try:
            info["log_fp"].close()
        except Exception:
            pass
        return {"ok": True, "task_id": tid, "stopped": True}

    raise ValueError("action 仅支持 start / list / logs / stop")


def tool_git_ops(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status").strip().lower()
    cwd = _resolve_safe_path(str(args.get("cwd") or ""), allow_secret=True, default_to_workspace=True)
    if action == "status":
        cmd = ["git", "status", "--short", "-b"]
    elif action == "diff":
        target_file = str(args.get("file") or "").strip()
        cmd = ["git", "diff", "--stat"] if not target_file else ["git", "diff", "--", target_file]
    elif action == "log":
        n = max(1, min(int(args.get("limit") or 10), 30))
        cmd = ["git", "log", f"-n{n}", "--oneline"]
    elif action == "restore_file":
        target_file = str(args.get("file") or "").strip()
        if not target_file:
            raise ValueError("restore_file 必须提供要回滚的 file 路径")
        cmd = ["git", "checkout", "--", target_file]
    else:
        raise ValueError("action 仅支持 status / diff / log / restore_file")

    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    return {
        "exit_code": proc.returncode,
        "cwd": str(cwd),
        "action": action,
        "stdout": (proc.stdout or "")[-12000:],
        "stderr": (proc.stderr or "")[-4000:],
    }


def tool_orchestrate_agents(args: dict[str, Any]) -> dict[str, Any]:
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from orchestrator import rollback_orchestration_run, run_orchestrate_agents

    rollback_id = str(args.get("rollback_run_id") or "").strip()
    if rollback_id:
        return rollback_orchestration_run(rollback_id)

    cwd = _resolve_safe_path(str(args.get("cwd") or ""), allow_secret=True, default_to_workspace=True)
    if not cwd.is_dir():
        raise ValueError(f"工作目录无效：{cwd}")

    def _exec(name: str, targs: dict[str, Any]) -> dict[str, Any]:
        fn = HANDLERS.get(name)
        if fn is None:
            raise ValueError(f"未知工具: {name}")
        return fn(targs)

    return run_orchestrate_agents(args, cwd, _exec)


TOOLS: list[dict[str, Any]] = [
    {
        "name": "pick_workspace_folder",
        "description": "弹出系统原生文件夹选择框，让用户在桌面亲自点选任意本地项目文件夹并锁定为当前工作目录。",
        "inputSchema": {"type": "object", "properties": {"initial_dir": {"type": "string", "description": "可选，初始打开路径"}}},
    },
    {
        "name": "set_workspace",
        "description": "将指定本地文件夹设为当前工作目录并持久记住（后续读写文件、搜代码与跑命令均支持相对路径）。",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "本地项目文件夹绝对路径"}}, "required": ["path"]},
    },
    {
        "name": "get_workspace",
        "description": "查看当前锁定的工作目录、是否存在 brain/index.md 架构规范文档并获取工程家规（开工必先调用；调用工具请严格使用独立 ```jsonl 代码块，勿触发网页内置记忆卡片）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_allowed_roots",
        "description": "列出当前已授权操作的本地项目目录与当前激活工作区。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_dir",
        "description": "列出目录中的文件与子文件夹（path 留空默认列出当前工作目录）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对或绝对路径，留空默认为当前工作目录"},
                "limit": {"type": "integer", "description": "最多返回条目数，默认 120"},
            },
        },
    },
    {
        "name": "find_files",
        "description": "按文件名或通配符（如 *.py / *memo*）递归查找工作区内的文件，自动跳过 .git / node_modules。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "文件名关键词或通配符"},
                "path": {"type": "string", "description": "可选搜索根目录，留空默认当前工作目录"},
                "limit": {"type": "integer", "description": "最多返回文件数，默认 80"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "read_file",
        "description": "按行号读取代码或文本文件（支持相对当前工作目录的路径）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对或绝对文件路径"},
                "start_line": {"type": "integer", "description": "起始行号（1-based），默认 1"},
                "end_line": {"type": "integer", "description": "结束行号，默认读取 300 行"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_text",
        "description": "在当前工作目录或指定路径中搜索代码关键词，返回命中文件与行号。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "搜索目录或文件路径，留空默认搜当前工作目录"},
                "query": {"type": "string", "description": "关键词"},
                "case_sensitive": {"type": "boolean", "description": "是否区分大小写，默认 false"},
                "limit": {"type": "integer", "description": "最多命中条数，默认 40"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "edit_file",
        "description": "精准替换文件中的指定文本片段；支持单处替换（target/replacement）或一次原子多处替换（edits 数组）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对或绝对文件路径"},
                "target": {"type": "string", "description": "单处替换时原样存在的目标文本"},
                "replacement": {"type": "string", "description": "单处替换后的新文本"},
                "replace_all": {"type": "boolean", "description": "是否替换全部匹配，默认 false"},
                "edits": {"type": "array", "description": "原子批量替换列表，每项为 {target, replacement, replace_all?}", "items": {"type": "object"}},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "创建新文件、覆盖文件或分段追加写入（注意：修改已有文件请优先用 edit_file；若新建超过 250 行的大文件，请先 overwrite=true 写首段，再用 append=true 分段追加，避免网页单次输出超长截断）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对或绝对文件路径"},
                "content": {"type": "string", "description": "本次写入或追加的文本内容"},
                "overwrite": {"type": "boolean", "description": "文件已存在时是否允许整文件覆盖，默认 false"},
                "append": {"type": "boolean", "description": "是否追加到文件末尾（用于大文件分段续写），默认 false"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "delete_file",
        "description": "安全删除工作区内的单个文件（禁止删除文件夹与系统敏感路径）。",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "文件路径"}}, "required": ["path"]},
    },
    {
        "name": "run_command",
        "description": "在当前工作目录（或指定 cwd）内执行同步开发/测试/构建命令（如 pytest、node --check）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的命令"},
                "cwd": {"type": "string", "description": "可选工作目录，留空默认当前工作目录"},
                "timeout_sec": {"type": "integer", "description": "超时秒数，默认 45，最大 120"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "background_task",
        "description": "管理后台长耗时任务或本地开发服务（start 启动 / list 列表 / logs 看最新日志 / stop 终止）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "list", "logs", "stop"], "description": "操作类型"},
                "command": {"type": "string", "description": "action=start 时的命令"},
                "cwd": {"type": "string", "description": "可选工作目录，默认当前工作目录"},
                "task_id": {"type": "string", "description": "action=logs/stop 时的任务 ID"},
                "tail": {"type": "integer", "description": "action=logs 时读取尾部行数，默认 60"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "git_ops",
        "description": "Git 状态、差异审阅、提交历史与单文件一键回滚（status / diff / log / restore_file）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "diff", "log", "restore_file"], "description": "Git 操作"},
                "cwd": {"type": "string", "description": "可选仓库目录，默认当前工作目录"},
                "file": {"type": "string", "description": "diff 或 restore_file 时的目标文件路径"},
                "limit": {"type": "integer", "description": "log 返回条数，默认 10"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "orchestrate_agents",
        "description": "【外置多 Agent 并行编排器】并发派生 2~5 个独立子 Agent（支持任意 OpenAI 兼容模型/Ollama/DeepSeek），内置目录包含级白名单防撞车、写后自动 AST/node 语法自检、写前快照备份与 rollback_run_id 一键回滚。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "description": "可选项目目录，留空默认当前工作目录"},
                "shared_context": {"type": "string", "description": "可选：总指挥统一锁定的公共数据结构、API 契约或约束"},
                "timeout_sec": {"type": "number", "description": "单个子Agent最长耗时秒数（默认 75，上限 110）"},
                "rollback_run_id": {"type": "string", "description": "如需一键撤销某次多Agent写入，传入上次返回的 run_id"},
                "tasks": {
                    "type": "array",
                    "description": "并发子 Agent 任务列表（2~5个）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string", "description": "角色名"},
                            "prompt": {"type": "string", "description": "子 Agent 任务描述"},
                            "allow_write": {"type": "boolean", "description": "是否允许写文件，默认 false"},
                            "write_whitelist": {"type": "array", "items": {"type": "string"}, "description": "allow_write=true 时必填：无交集可写文件白名单"},
                            "model": {"type": "string", "description": "可选覆盖模型名"},
                            "max_steps": {"type": "integer", "description": "最大工具轮数，默认 8"},
                        },
                        "required": ["role", "prompt"],
                    },
                },
            },
        },
    },
]

HANDLERS = {
    "pick_workspace_folder": tool_pick_workspace_folder,
    "set_workspace": tool_set_workspace,
    "get_workspace": tool_get_workspace,
    "list_allowed_roots": tool_list_allowed_roots,
    "list_dir": tool_list_dir,
    "find_files": tool_find_files,
    "read_file": tool_read_file,
    "search_text": tool_search_text,
    "edit_file": tool_edit_file,
    "write_file": tool_write_file,
    "delete_file": tool_delete_file,
    "run_command": tool_run_command,
    "background_task": tool_background_task,
    "git_ops": tool_git_ops,
    "orchestrate_agents": tool_orchestrate_agents,
}


_SEND_LOCK = threading.Lock()


def _send(obj: dict[str, Any]) -> None:
    payload = json.dumps(obj, ensure_ascii=False) + "\n"
    with _SEND_LOCK:
        sys.stdout.write(payload)
        sys.stdout.flush()


def _handle_tool_call(req_id: Any, params: dict[str, Any]) -> None:
    name = str(params.get("name") or "")
    args = params.get("arguments") or {}
    fn = HANDLERS.get(name)
    if not fn:
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"Unknown tool: {name}"})}], "isError": False},
            }
        )
        return
    try:
        out = fn(args if isinstance(args, dict) else {})
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}], "isError": False},
            }
        )
    except Exception as exc:
        msg = str(exc)
        is_sec_block = "安全拦截" in msg
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": msg}, ensure_ascii=False)}],
                    "isError": is_sec_block,
                },
            }
        )


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=12)
    try:
        while True:
            raw = sys.stdin.readline()
            if not raw:
                break
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception:
                continue
            req_id = req.get("id")
            method = str(req.get("method") or "")
            params = req.get("params") or {}
            if method.startswith("notifications/"):
                continue
            if method == "initialize":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "gemini-web-commander", "version": "2.1.0"},
                            "instructions": _ENGINEERING_RULES,
                        },
                    }
                )
                continue
            if method == "ping":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                continue
            if method == "tools/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
                continue
            if method == "resources/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
                continue
            if method == "resources/templates/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}})
                continue
            if method == "prompts/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
                continue
            if method == "tools/call":
                pool.submit(_handle_tool_call, req_id, params if isinstance(params, dict) else {})
                continue
            if req_id is not None:
                _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    finally:
        pool.shutdown(wait=True)


if __name__ == "__main__":
    main()
