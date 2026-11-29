"""Verify direct dependency declarations; a lock check here is only structural."""

import argparse
import re
import tomllib
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--locked", action="store_true")
    parser.add_argument(
        "--export",
        action="store_true",
        help="Regenerate direct pin snapshots from pyproject.toml",
    )
    args = parser.parse_args()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    groups = {
        "base": project["project"]["dependencies"],
        **project["project"]["optional-dependencies"],
        **project["dependency-groups"],
    }
    pins = {}
    for group, entries in groups.items():
        path = ROOT / "requirements" / f"{group}.in"
        if args.export:
            path.write_text(
                "# Generated from pyproject.toml; not a lock file.\n"
                + "\n".join(entries)
                + "\n"
            )
        exported = path.read_text().splitlines()
        require(
            [line for line in exported if line and not line.startswith("#")] == entries,
            f"requirements/{group}.in does not match pyproject.toml",
        )
        for item in entries:
            match = re.fullmatch(r"([\w.-]+)(?:\[[\w.,-]+\])?==([0-9][\w.]*)", item)
            require(match is not None, f"Not an exact direct pin: {item}")
            name, version = match.groups()
            name = normalize(name)
            require(
                name not in pins or pins[name] == version,
                f"Conflicting direct pin: {name}",
            )
            pins[name] = version
    candidates = [
        path
        for path in (ROOT / "docs").iterdir()
        if unicodedata.normalize("NFC", path.name) == "해줘_기술스택_v1.9.md"
    ]
    require(len(candidates) == 1, "Missing or ambiguous technical stack file")
    stack = candidates[0].read_text(encoding="utf-8")
    selected = {}
    for name, version, ref in re.findall(
        r"\| `([^`]+)` \| \*\*([^*]+)\*\* \| (B\d+)\b", stack
    ):
        selected[normalize(name.split("[")[0])] = version
    require(
        len(selected) == 35,
        f"Expected 35 selected Python packages, got {len(selected)}",
    )
    require(
        all(pins.get(name) == version for name, version in selected.items()),
        "Selected package missing or version mismatch",
    )
    require(
        (ROOT / ".python-version").read_text().strip() == "3.14.10",
        "Python pin mismatch",
    )
    require(project["tool"]["uv"]["required-version"] == "==0.13.10", "uv pin mismatch")
    require(project["tool"]["uv"]["no-build"] is True, "no-build is required")
    additional = sorted(set(pins) - set(selected))
    print(
        f"PASS: {len(selected)}/35 selected packages, {len(pins)} direct pins, "
        f"exported groups match; additional existing pins: {', '.join(additional)}"
    )
    if args.locked:
        path = ROOT / "uv.lock"
        require(path.is_file(), "uv.lock absent; run actual uv resolver")
        lock = tomllib.loads(path.read_text())
        packages = lock.get("package", [])
        pairs = {(normalize(p["name"]), p["version"]) for p in packages}
        require(
            (project["project"]["name"], project["project"]["version"]) in pairs,
            "Root project absent from uv.lock",
        )
        require(
            all((name, version) in pairs for name, version in pins.items()),
            "Direct pin absent from uv.lock",
        )
        require(len(pairs) > len(pins) + 1, "No resolved transitive packages")
        print(
            "PASS: uv.lock structural check only; uv lock --check and "
            "uv sync --locked are still required"
        )
    elif not (ROOT / "uv.lock").exists():
        print("NOT LOCKED: uv.lock not available")


if __name__ == "__main__":
    main()
