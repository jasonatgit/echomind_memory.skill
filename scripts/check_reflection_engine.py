#!/usr/bin/env python3
"""Deployment preflight for the reflection engine contract.

Run from (or pass --path to) the installed EchoMind plugin directory:

    ~/.hermes/plugins/echomind/venv314/bin/python3 \
        scripts/check_reflection_engine.py --path ~/.hermes/plugins/echomind

If a compiled native engine is installed, require its
``_REFLECTION_ENGINE_FEATURES`` marker to contain the current contract. A
missing marker would make reflective_agent silently fall back to the built-in
engine, so this check fails before deployment. A pure-OSS install without a
native engine is allowed to use the built-in fallback.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path


def _find_native_candidate(root: Path) -> Path | None:
    core_dir = root / "core"
    for pattern in ("_native_engine*.so", "_native_engine*.pyd"):
        matches = sorted(core_dir.glob(pattern))
        if matches:
            return matches[0]
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", default=".", help="EchoMind install/repo directory")
    args = parser.parse_args()
    root = Path(args.path).expanduser().resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    required = {
        "trace_context",
        "reflection_gate",
        "reflection_meta",
    }
    native = _find_native_candidate(root)
    if native is None:
        print("no native reflection engine installed; built-in fallback is acceptable")
        return 0

    try:
        spec = importlib.util.spec_from_file_location("core._native_engine", native)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot build module spec for {native}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as exc:
        print(f"native reflection engine load failed: {exc}")
        return 1

    features = getattr(mod, "_REFLECTION_ENGINE_FEATURES", None)
    try:
        present = set(features or ())
    except TypeError:
        present = set()
    missing = sorted(required - present)
    if missing:
        print(
            "native reflection engine lacks required contract markers: "
            + ", ".join(missing)
        )
        print("update the engine artifact before deployment; refusing fallback")
        return 1
    print("native reflection engine contract markers: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
