#!/usr/bin/env python3
"""Render portable systemd templates; never start services or collect data."""

import argparse
from pathlib import Path


UNIT_NAMES = (
    "jeonju-trends.service",
    "jeonju-trends-api.service",
    "jeonju-trends.timer",
)


def escape_systemd_path(path, exec_start=False):
    """Escape percent specifiers and the quoted ExecStart command token."""
    if "\r" in path or "\n" in path:
        raise ValueError("설치 경로에는 줄바꿈 문자를 사용할 수 없습니다.")
    escaped = path.replace("%", "%%")
    if exec_start:
        escaped = escaped.replace("\\", "\\\\").replace('"', '\\"')
        # The template's ':' prefix disables $ expansion. /usr/bin/env passes
        # this quoted argument as a path; systemd restricts executable tokens.
    # WorkingDirectory accepts the entire raw value, not a quoted command token.
    return escaped


def render_units(deploy_dir, output_dir):
    server_dir = str(deploy_dir.resolve().parent)
    working_path = escape_systemd_path(server_dir)
    exec_path = escape_systemd_path(server_dir, exec_start=True)
    if "\r" in str(output_dir) or "\n" in str(output_dir):
        raise ValueError("출력 경로에는 줄바꿈 문자를 사용할 수 없습니다.")
    output_dir.mkdir(parents=True, exist_ok=True)
    for name in UNIT_NAMES:
        template = (deploy_dir / name).read_text(encoding="utf-8")
        content = "".join(
            line.replace(
                "@SERVER_DIR@", exec_path if line.startswith("ExecStart=") else working_path
            )
            for line in template.splitlines(keepends=True)
        )
        destination = output_dir / name
        destination.write_text(content, encoding="utf-8")
        destination.chmod(0o644)
        print(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    try:
        render_units(Path(__file__).resolve().parent, args.output_dir)
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
