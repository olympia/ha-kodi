"""Check the test coverage of every module of the integration.

Run it after pytest wrote coverage.json, see the CI workflow. Every module
needs 95%, the config flow 100%, and a module missing from the report fails.
"""

import json
from pathlib import Path
import sys

DEFAULT_MINIMUM = 95.0
MINIMUM = {
    "custom_components/kodi/config_flow.py": 100.0,
}


def main() -> int:
    """Report every module below its minimum."""
    report = json.loads(Path("coverage.json").read_text(encoding="utf-8"))
    measured = {
        name: data["summary"]["percent_covered"]
        for name, data in report["files"].items()
    }
    modules = {path.as_posix() for path in Path("custom_components/kodi").glob("*.py")}
    failed = False
    for name in sorted(measured.keys() | modules):
        if name not in measured:
            print(f"{name}: no coverage measured")
            failed = True
            continue
        minimum = MINIMUM.get(name, DEFAULT_MINIMUM)
        if measured[name] < minimum:
            print(f"{name}: {measured[name]:.1f}% is below {minimum:.1f}%")
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
