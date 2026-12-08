#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "============================================================"
echo "  Gemini Web Commander — Local MCP Code Bridge (:3006)"
echo "  QQ 交流群：950916664（AI交流群）"
echo "============================================================"

if ! command -v node >/dev/null 2>&1; then
  echo "[Error] Node.js 18+ is required." >&2
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "[Error] Python 3.10+ is required." >&2
  exit 1
fi

[ -f package.json ] || echo '{"name":"gemini-web-commander-runtime","private":true}' > package.json
if [ ! -x "node_modules/.bin/mcp-superassistant-proxy" ]; then
  npm install @srbhptl39/mcp-superassistant-proxy@latest --no-audit --no-fund
fi

python3 -c '
import json, pathlib, sys
root = pathlib.Path.cwd()
cfg = {"mcpServers": {"local-dev": {"command": sys.executable, "args": ["-u", str((root / "src" / "local_dev_mcp.py").resolve())], "env": {"PYTHONUTF8": "1"}}}}
(root / "mcp_config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
'

export NO_PROXY="127.0.0.1,localhost"
exec ./node_modules/.bin/mcp-superassistant-proxy --config "$(pwd)/mcp_config.json" --host 127.0.0.1 --port 3006
