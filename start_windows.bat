@echo off
chcp 65001 >nul
title Gemini Web Commander — Local MCP Code Bridge (:3006)
cd /d "%~dp0"

echo ============================================================
echo   Gemini Web Commander — 本地安全代码桥 + 多 Agent 编排器
echo   QQ 交流群：950916664（AI交流群）
echo ============================================================
echo.

where node >nul 2>nul
if errorlevel 1 (
  echo [错误] 未检测到 Node.js，请先安装 Node.js 18+：https://nodejs.org/
  pause
  exit /b 1
)

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 未检测到 Python，请先安装 Python 3.10+：https://www.python.org/
  pause
  exit /b 1
)

if not exist "package.json" (
  echo {"name":"gemini-web-commander-runtime","private":true}> package.json
)

if not exist "node_modules\.bin\mcp-superassistant-proxy.cmd" (
  echo [1/3] 首次运行，正在安装 mcp-superassistant-proxy ...
  call npm install @srbhptl39/mcp-superassistant-proxy@latest --no-audit --no-fund
  if errorlevel 1 (
    echo [提示] 官方源较慢，正在自动切换 npmmirror 国内镜像重试...
    call npm install @srbhptl39/mcp-superassistant-proxy@latest --registry=https://registry.npmmirror.com --no-audit --no-fund
  )
)

echo [2/3] 生成本地 mcp_config.json ...
python -c "import json, pathlib, sys; root=pathlib.Path.cwd(); cfg={'mcpServers':{'local-dev':{'command':sys.executable,'args':['-u',str((root/'src'/'local_dev_mcp.py').resolve())],'env':{'PYTHONUTF8':'1'}}}}; (root/'mcp_config.json').write_text(json.dumps(cfg,ensure_ascii=False,indent=2),encoding='utf-8')"

echo [3/3] 启动本地安全代码桥：http://127.0.0.1:3006/sse
echo       请在 Chrome 安装 MCP SuperAssistant 扩展并连接 http://127.0.0.1:3006/sse
echo.
set NO_PROXY=127.0.0.1,localhost
call "node_modules\.bin\mcp-superassistant-proxy.cmd" --config "%~dp0mcp_config.json" --host 127.0.0.1 --port 3006
pause
