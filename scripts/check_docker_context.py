"""Build and inspect the runtime image with fake catalog-local credentials."""

import json
import subprocess
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DIRECTORY = ROOT / "app/data/default_catalog/public"
NATIVE_DIRECTORY = ROOT / "docs/approved_report_templates"
NATIVE_DEFINITIONS = NATIVE_DIRECTORY / "definitions"
PROBE_NAMES = (
    ".env.context-probe-{token}",
    "client_secret_context_probe_{token}.json",
    "context_probe_{token}.pem",
    "context_probe_{token}.key",
)


def main() -> None:
    token = uuid4().hex
    probe_paths = [
        directory / name.format(token=token)
        for directory in (PUBLIC_DIRECTORY, NATIVE_DEFINITIONS)
        for name in PROBE_NAMES
    ]
    created = []
    try:
        for path in probe_paths:
            with path.open("x", encoding="utf-8") as file:
                file.write("fake docker context credential")
            path.chmod(0o600)
            created.append(path)

        image = "haejwo-be:ci"
        subprocess.run(
            [
                "docker",
                "build",
                "--platform",
                "linux/amd64",
                "--build-arg",
                "INSTALL_DEV=1",
                "--build-arg",
                "INSTALL_MODELS=0",
                "--build-arg",
                "INSTALL_OBSERVABILITY=1",
                "--tag",
                image,
                str(ROOT),
            ],
            check=True,
        )
        relative_paths = [path.relative_to(ROOT).as_posix() for path in probe_paths]
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--platform",
                "linux/amd64",
                "--network",
                "none",
                "--env",
                "HAEJWO_DOCKER_CONTEXT_PROBES=" + json.dumps(relative_paths),
                image,
                "python",
                "scripts/check_catalog_image.py",
            ],
            check=True,
        )
    finally:
        for path in created:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
