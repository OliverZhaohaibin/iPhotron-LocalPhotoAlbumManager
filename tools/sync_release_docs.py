"""Synchronize current README release references from pyproject.toml.

Only marked current-release blocks are updated. Published asset prefixes,
extension/model versions, and historical migration notes retain their identity.
"""

from __future__ import annotations

import argparse
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README_PATHS = ("README.md", "docs/readme/README_zh-CN.md", "docs/readme/README_de.md")
START = "<!-- project-release:start -->"
END = "<!-- project-release:end -->"
VERSION_PATTERN = r"\d+(?:\.\d+){1,3}"
INSTALLER = re.compile(
    rf"(?P<prefix>iPhotron-|iphotron_|(?:com\.github\.OliverZhaohaibin|"
    rf"io\.github\.oliverzhaohaibin)\.iPhotron-){VERSION_PATTERN}"
    r"(?P<suffix>-windows-x64-setup\.exe|_amd64\.deb|-x86_64\.(?:AppImage|flatpak))"
)
DOWNLOAD = re.compile(rf"(?P<base>/releases/download/)v{VERSION_PATTERN}/(?={INSTALLER.pattern})")
PROSE_VERSION = re.compile(rf"(?<![\w/])v{VERSION_PATTERN}\b")


def project_version(root: Path) -> str:
    with (root / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)["project"]["version"]


def render_readme(contents: str, version: str) -> str:
    if contents.count(START) != 1 or contents.count(END) != 1:
        raise ValueError("Expected one project-release block")
    before, remainder = contents.split(START, 1)
    block, after = remainder.split(END, 1)
    block = DOWNLOAD.sub(lambda match: f"{match['base']}v{version}/", block)
    block = INSTALLER.sub(lambda match: f"{match['prefix']}{version}{match['suffix']}", block)
    block = PROSE_VERSION.sub(lambda _match: f"v{version}", block)
    return before + START + block + END + after


def sync_readmes(root: Path, *, check: bool) -> list[Path]:
    version = project_version(root)
    updates: list[tuple[Path, str]] = []
    for relative in README_PATHS:
        path = root / relative
        contents = path.read_text(encoding="utf-8")
        rendered = render_readme(contents, version)
        if rendered != contents:
            updates.append((path, rendered))
    if not check:
        for path, rendered in updates:
            path.write_text(rendered, encoding="utf-8")
    return [path for path, _rendered in updates]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true", help="Report drift without writing files")
    args = parser.parse_args()
    try:
        changed = sync_readmes(args.root, check=args.check)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Release documentation check failed: {error}\n")
    for path in changed:
        print(f"{'Out of date' if args.check else 'Updated'}: {path}")
    if args.check and changed:
        print("Run python tools/sync_release_docs.py to sync with pyproject.toml.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
