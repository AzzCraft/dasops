#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
# This legacy entry checks the checkout. test_wheel_create_smoke.py installs a wheel.
python3 -B - <<'PY'
from pathlib import Path
import dasops

root = Path.cwd()
if not (root / "pyproject.toml").is_file():
    raise SystemExit("Missing source pyproject.toml")
if Path(dasops.__file__).resolve() != root / "dasops" / "__init__.py" or not hasattr(dasops, "__all__"):
    raise SystemExit("Expected the DASOps source package with __all__")
PY
printf '{"task":"DAS-03-005","scenario":"dasops source import","status":"ok"}\n'
