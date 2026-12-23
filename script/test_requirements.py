"""Print the requirements of the Home Assistant integrations the tests load.

Home Assistant pins the requirements of its integrations in their manifests,
and they change with every release. The tests set up our dependencies for real,
so this reads the manifests of the installed Home Assistant and prints the
requirements of our dependencies and theirs, one per line, for pip or uv.
"""

from importlib.util import find_spec
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "custom_components" / "hypernoesis" / "manifest.json"
# Loaded by the tests but not listed as dependencies in our manifest. Alexa
# and Google Home import the camera integration.
EXTRA_DOMAINS = ("camera", "diagnostics", "repairs", "sensor")


def main() -> None:
    """Print the requirements."""
    spec = find_spec("homeassistant")
    if spec is None or not spec.submodule_search_locations:
        sys.exit("Home Assistant is not installed in this environment")
    components = Path(spec.submodule_search_locations[0]) / "components"
    own = json.loads(MANIFEST.read_text(encoding="utf-8"))

    seen: set[str] = set()
    requirements: set[str] = set()
    # Our after_dependencies are imported, so their requirements count too.
    pending = [
        *own.get("dependencies", []),
        *own.get("after_dependencies", []),
        *EXTRA_DOMAINS,
    ]
    while pending:
        domain = pending.pop()
        if domain in seen:
            continue
        seen.add(domain)
        manifest = json.loads(
            (components / domain / "manifest.json").read_text(encoding="utf-8")
        )
        requirements.update(manifest.get("requirements", []))
        pending.extend(manifest.get("dependencies", []))

    print("\n".join(sorted(requirements)))


if __name__ == "__main__":
    main()
