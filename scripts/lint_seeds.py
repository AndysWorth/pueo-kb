#!/usr/bin/env python3
"""Structural lint for pueo-kb seed runbooks (§7 B2).

Four checks for every *.md file under runbooks/:
1. Front matter schema  — id, type, state, signature all present and valid.
2. Signature grammar    — colon-separated lowercase segments or *, 2–3 parts.
3. Tool names           — backtick function-call spans checked against
                          registered_tools.json (bundled at scripts/registered_tools.json).
4. run_ha_command       — command strings checked against the Pueo allowlist
                          (ported from pueo/utils/agent/tool_executor.py).

Usage::

    python3 scripts/lint_seeds.py               # lint all runbooks/
    python3 scripts/lint_seeds.py path/to/f.md  # lint one file
    python3 scripts/lint_seeds.py --all         # explicit all-seeds mode
    python3 scripts/lint_seeds.py --tools-file /path/to/registered_tools.json
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set

try:
    import yaml
except ImportError:
    print("ERROR: pyyaml is required. Run: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ROOT = Path(__file__).parent.parent

# Every runbook in the KB must declare these fields.
REQUIRED_FIELDS: frozenset = frozenset({"id", "type", "state", "signature"})

# Signature grammar: 2–3 colon-separated segments.
#   First segment:      [a-z][a-z0-9_]*   (the type, e.g. "repair", "update")
#   Remaining segments: [a-z][a-z0-9_]*   or *  (literal or wildcard)
_SIG_SEG = r"(?:[a-z][a-z0-9_]*|\*)"
_SIG_RE = re.compile(r"^[a-z][a-z0-9_]*(?::" + _SIG_SEG + r"){1,2}$")

# Backtick function-call pattern: `identifier(   within a line
_BACKTICK_CALL_RE = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\s*\(")

# Extracts the command string from run_ha_command("...") or run_ha_command('...')
_HA_CMD_EXTRACT_RE = re.compile(r'run_ha_command\(\s*["\']([^"\']+)["\']\s*\)')

# Placeholder substitutions used in seeds instead of real values.
_PLACEHOLDERS: Dict[str, str] = {
    "<uuid>": "21716717e35942828286b9b45fe378cf",
    "<slug>": "core_mosquitto",
    "<entity>": "light.kitchen",
    "<domain>": "light",
}

# ---------------------------------------------------------------------------
# HA command allowlist (ported from pueo/utils/agent/tool_executor.py)
# Keep this in sync with _HA_COMMAND_ALLOWLIST in that file.
# ---------------------------------------------------------------------------

_HA_COMMAND_ALLOWLIST: frozenset = frozenset(
    {
        "ha core check",
        "ha core restart",
        "ha core stop",
        "ha core info",
        "ha core info --raw-json",
        "ha core stats",
        "ha core stats --raw-json",
        "ha supervisor stats",
        "ha supervisor stats --raw-json",
        "ha dns stats",
        "ha dns stats --raw-json",
        "ha audio stats",
        "ha audio stats --raw-json",
        "ha multicast stats",
        "ha multicast stats --raw-json",
        "ha observer stats",
        "ha observer stats --raw-json",
        "ha cli stats",
        "ha cli stats --raw-json",
        "ha host info",
        "ha host info --raw-json",
        "ha resolution info",
        "ha resolution info --raw-json",
        "ha resolution healthcheck",
        "ha backups list",
        "ha apps list",
        "ha apps list --raw-json",
        "ha os info",
        "ha os info --raw-json",
        "ha os boards rpi firmware",
        "ha os boards rpi firmware --raw-json",
        "ha os boards raspberrypi firmware",
        "ha os boards raspberrypi firmware --raw-json",
        "ha supervisor repair",
        "ha su repair",
        # Non-gated version-cache refresh (ADR 060).
        "ha refresh-updates",
    }
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]*\Z")
_UUID_RE = re.compile(
    r"^(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z"
)


def _is_ha_command_allowed(cmd: str) -> bool:
    """Return True if *cmd* is in the static allowlist or matches a parameterized pattern."""
    if cmd in _HA_COMMAND_ALLOWLIST:
        return True
    parts = cmd.split()
    if len(parts) == 4 and parts[:3] == ["ha", "apps", "info"]:
        return bool(_SLUG_RE.match(parts[3]))
    if len(parts) in (4, 5) and parts[:3] == ["ha", "apps", "stats"]:
        return bool(_SLUG_RE.match(parts[3])) and (
            len(parts) == 4 or parts[4] == "--raw-json"
        )
    if len(parts) == 5 and parts[:4] == ["ha", "resolution", "suggestion", "apply"]:
        return bool(_UUID_RE.match(parts[4]))
    if len(parts) == 5 and parts[:4] == ["ha", "resolution", "issue", "dismiss"]:
        return bool(_UUID_RE.match(parts[4]))
    if len(parts) == 4 and parts[:3] == ["ha", "apps", "restart"]:
        return bool(_SLUG_RE.match(parts[3]))
    return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_frontmatter(text: str) -> Optional[dict]:
    """Return parsed front matter dict, or None if not present / malformed."""
    if not text.startswith("---\n"):
        return None
    try:
        end = text.index("---\n", 4)
    except ValueError:
        return None
    fm = yaml.safe_load(text[4:end])
    return fm if isinstance(fm, dict) else None


def _split_body(text: str) -> str:
    """Return the markdown body — everything after the front matter block."""
    if not text.startswith("---\n"):
        return text
    try:
        end = text.index("---\n", 4)
        return text[end + 4:]
    except ValueError:
        return text


def _extract_tool_calls(body: str) -> List[str]:
    """Return tool names from backtick function-call spans in *body*.

    A span like `tool_name(...)` is an agent instruction.  Spans whose
    containing line has "the tool " before them are implementation-detail
    descriptions and are skipped (e.g. "the tool polls `get_about()`").
    """
    tools: List[str] = []
    for line in body.splitlines():
        for m in _BACKTICK_CALL_RE.finditer(line):
            before = line[: m.start()].lower()
            if "the tool" in before:
                continue
            tools.append(m.group(1))
    return tools


# ---------------------------------------------------------------------------
# Core lint function
# ---------------------------------------------------------------------------


def lint_runbook(path: Path, registered_tools: Optional[Set[str]]) -> List[str]:
    """Return a list of lint error strings for the runbook at *path*.

    Pass *registered_tools* = None to skip the tool-name check (e.g. when
    running without a registered_tools.json file).
    """
    errors: List[str] = []
    text = path.read_text(encoding="utf-8")

    # 1. Front matter presence
    fm = _parse_frontmatter(text)
    if fm is None:
        errors.append("missing or malformed YAML front matter block")
        return errors

    # 2. Required fields
    missing = REQUIRED_FIELDS - set(fm.keys())
    if missing:
        errors.append(
            f"missing required front matter fields: {sorted(missing)}"
        )

    # 3. Signature grammar
    sig = fm.get("signature")
    if sig is not None:
        if not isinstance(sig, str):
            errors.append(
                f"signature must be a string, got {type(sig).__name__}"
            )
        elif not _SIG_RE.match(sig):
            errors.append(
                f"invalid signature {sig!r} — expected colon-separated "
                "lowercase segments (or *), e.g. 'repair:*:restart_required'"
            )

    body = _split_body(text)

    # 4. Tool names
    if registered_tools is not None:
        for tool_name in _extract_tool_calls(body):
            if tool_name not in registered_tools:
                errors.append(
                    f"unknown tool name {tool_name!r} "
                    "(not in registered_tools.json)"
                )

    # 5. run_ha_command allowlist
    for m in _HA_CMD_EXTRACT_RE.finditer(text):
        raw_cmd = m.group(1)
        cmd = raw_cmd
        for placeholder, value in _PLACEHOLDERS.items():
            cmd = cmd.replace(placeholder, value)
        cmd = " ".join(cmd.split())
        if not _is_ha_command_allowed(cmd):
            errors.append(
                f"run_ha_command({raw_cmd!r}) is not in the HA command allowlist"
            )

    return errors


def lint_all(
    root: Path,
    tools_file: Optional[Path] = None,
) -> Dict[str, List[str]]:
    """Lint all *.md files under *root/runbooks/*.

    Returns a dict mapping relative-path strings to lists of error messages.
    Files with no errors are omitted from the dict.
    """
    registered_tools: Optional[Set[str]] = None

    # Resolve tools file: explicit arg → bundled snapshot → no tool check
    if tools_file is None:
        default = Path(__file__).parent / "registered_tools.json"
        if default.exists():
            tools_file = default

    if tools_file is not None and tools_file.exists():
        data = json.loads(tools_file.read_text(encoding="utf-8"))
        registered_tools = set(data.get("all_tools", []))

    runbooks_dir = root / "runbooks"
    if not runbooks_dir.is_dir():
        raise FileNotFoundError(
            f"runbooks/ directory not found under {root}"
        )

    results: Dict[str, List[str]] = {}
    for path in sorted(runbooks_dir.glob("*.md")):
        errs = lint_runbook(path, registered_tools)
        if errs:
            results[str(path.relative_to(root))] = errs
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Structural lint for pueo-kb seed runbooks"
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="Runbook files to lint (default: all runbooks/ files)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="all_files",
        help="Lint all runbooks/ files (default when no files are given)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Repository root (default: parent directory of scripts/)",
    )
    parser.add_argument(
        "--tools-file",
        type=Path,
        default=None,
        dest="tools_file",
        help="Path to registered_tools.json "
        "(default: scripts/registered_tools.json)",
    )
    args = parser.parse_args(argv)

    # Determine registered tools set
    registered_tools: Optional[Set[str]] = None
    tools_file: Optional[Path] = args.tools_file
    if tools_file is None:
        default = Path(__file__).parent / "registered_tools.json"
        if default.exists():
            tools_file = default
    if tools_file is not None and tools_file.exists():
        data = json.loads(tools_file.read_text(encoding="utf-8"))
        registered_tools = set(data.get("all_tools", []))

    # Lint individual files or all seeds
    if args.files and not args.all_files:
        total_errors = 0
        for f in args.files:
            path = Path(f)
            errs = lint_runbook(path, registered_tools)
            if errs:
                for err in errs:
                    print(f"ERROR: {path}: {err}", file=sys.stderr)
                total_errors += len(errs)
        if total_errors:
            return 1
        print(f"OK: {len(args.files)} file(s) linted, 0 errors")
        return 0

    try:
        results = lint_all(args.root, tools_file)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if results:
        for rel, errs in results.items():
            for err in errs:
                print(f"ERROR: {rel}: {err}", file=sys.stderr)
        total = sum(len(e) for e in results.values())
        print(
            f"\nFAIL: {total} error(s) in {len(results)} file(s)",
            file=sys.stderr,
        )
        return 1

    runbooks_dir = args.root / "runbooks"
    n = len(list(runbooks_dir.glob("*.md")))
    print(f"OK: {n} runbook(s) linted, 0 errors")
    return 0


if __name__ == "__main__":
    sys.exit(main())
