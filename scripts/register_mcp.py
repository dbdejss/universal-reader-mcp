"""Safely register universal-reader MCP server into a client JSON config file."""

from __future__ import annotations

import json
import os
import shutil
import sys


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit("Usage: register_mcp.py <config_path> <venv_python>")

    cfg_path = sys.argv[1]
    venv_python = sys.argv[2]

    parent = os.path.dirname(cfg_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    if os.path.exists(cfg_path):
        shutil.copy2(cfg_path, cfg_path + ".bak")
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
            data = json.loads(raw) if raw else {}
    else:
        data = {}

    if not isinstance(data.get("mcpServers"), dict):
        data["mcpServers"] = {}

    data["mcpServers"]["universal-reader"] = {
        "command": venv_python,
        "args": ["-m", "universal_reader.server"],
    }

    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"[OK] Registered universal-reader in {cfg_path}")


if __name__ == "__main__":
    main()
