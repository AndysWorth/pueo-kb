#!/usr/bin/env python3
"""Scan runbooks/*.md, entries/**/*.yaml, and evidence/*.json -> write MANIFEST.json.

Run:
    python3 scripts/build_manifest.py [--root <repo-root>]

In CI (build-manifest.yml) this runs on every push to main and commits the result.
The output replaces MANIFEST.json wholesale — PRs must NOT hand-edit it.

MANIFEST.json format (v2):
  {
    "manifest_version": 2,
    "runbooks": [...],   // runbook-level entries (seeds, candidates, validated)
    "entries": [...]     // atomic entry-level promotion results
  }
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import yaml
except ImportError:
    print("ERROR: pyyaml is required. Run: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

from schemas import (
    CommunityStats,
    EntryFile,
    EvidenceFile,
    EvidenceFileV2,
    MANIFEST_VERSION,
    ManifestEntry,
    RunbookFrontmatter,
    VALID_STATES,
)

# Runbook-level promotion thresholds (unchanged)
MIN_SUCCESSES = 3
MIN_INSTANCES = 2

# Entry-level promotion/flagging thresholds (Wilson lower bound)
ENTRY_PROMOTE_MIN_INSTANCES = 2
ENTRY_PROMOTE_MIN_INCIDENTS = 3
ENTRY_PROMOTE_WILSON_LB = 0.4

ENTRY_FLAG_MIN_INSTANCES = 2
ENTRY_FLAG_MIN_INCIDENTS = 3
ENTRY_FLAG_MAX_WILSON_LB = 0.3


def compute_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Wilson lower bound and entry-level state
# ---------------------------------------------------------------------------

def wilson_lb(successes: int, total: int, z: float = 1.96) -> float:
    """Wilson score interval lower bound for a Bernoulli success proportion."""
    if total == 0:
        return 0.0
    p = successes / total
    z2 = z * z
    numerator = (
        p + z2 / (2 * total)
        - z * math.sqrt((p * (1 - p) + z2 / (4 * total)) / total)
    )
    denominator = 1 + z2 / total
    return max(0.0, numerator / denominator)


def compute_entry_state(
    successes: int, failures: int, instances: int, fm_state: str = "candidate"
) -> str:
    """Derive atomic entry state from aggregated evidence using Wilson lower bound.

    Requires ≥2 distinct instances for both promotion and flagging, so a single
    noisy instance cannot promote or flag an entry.
    """
    total = successes + failures
    lb = wilson_lb(successes, total)
    if (
        instances >= ENTRY_FLAG_MIN_INSTANCES
        and total >= ENTRY_FLAG_MIN_INCIDENTS
        and lb < ENTRY_FLAG_MAX_WILSON_LB
    ):
        return "flagged"
    if (
        instances >= ENTRY_PROMOTE_MIN_INSTANCES
        and total >= ENTRY_PROMOTE_MIN_INCIDENTS
        and lb >= ENTRY_PROMOTE_WILSON_LB
    ):
        return "validated"
    return fm_state


def load_frontmatter(path: Path) -> Optional[dict]:
    """Return YAML frontmatter dict or None if no frontmatter block."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return None
    try:
        end = text.index("---\n", 4)
    except ValueError:
        return None
    fm_text = text[4:end]
    parsed = yaml.safe_load(fm_text)
    return parsed if isinstance(parsed, dict) else None


def load_entries(entries_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Load atomic entry records from entries/<family>/*.yaml files.

    Returns {entry_id: {"record": EntryRecord, "signature": str}}.
    """
    result: Dict[str, Any] = {}
    if not entries_dir.exists():
        return result
    for yaml_file in sorted(entries_dir.glob("**/*.yaml")):
        try:
            raw = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            print(
                f"WARN: skipping malformed entry file {yaml_file.name}: {exc}",
                file=sys.stderr,
            )
            continue
        if not isinstance(raw, dict):
            continue
        ef = EntryFile.from_dict(raw)
        for entry in ef.entries:
            errs = entry.validate()
            if errs:
                print(
                    f"WARN: invalid entry {entry.id!r} in {yaml_file.name}: {errs}",
                    file=sys.stderr,
                )
                continue
            result[entry.id] = {"record": entry, "signature": ef.signature}
    return result


def load_evidence_v2(evidence_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Aggregate per-entry stats from evidence v2 files (schema_version == 2).

    Returns {entry_id: {"successes": int, "failures": int, "instances": int}}.
    v1 evidence files (schema_version != 2) are skipped.
    """
    stats: Dict[str, Any] = defaultdict(
        lambda: {"successes": 0, "failures": 0, "instances": set()}
    )
    if not evidence_dir.exists():
        return {}
    for f in sorted(evidence_dir.glob("*.json")):
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"WARN: skipping malformed evidence file {f.name}: {exc}", file=sys.stderr)
            continue
        if raw.get("schema_version") != 2:
            continue  # skip v1 evidence files; they feed the runbook-level stats
        try:
            ev = EvidenceFileV2.from_dict(raw)
        except (KeyError, TypeError, ValueError) as exc:
            print(
                f"WARN: skipping invalid v2 evidence file {f.name}: {exc}",
                file=sys.stderr,
            )
            continue
        for entry_id, entry_stats in ev.entries.items():
            s = stats[entry_id]
            s["successes"] += entry_stats.successes
            s["failures"] += entry_stats.failures
            if entry_stats.successes > 0:
                s["instances"].add(ev.instance_id)
    return {
        k: {
            "successes": v["successes"],
            "failures": v["failures"],
            "instances": len(v["instances"]),
        }
        for k, v in stats.items()
    }


def load_evidence(evidence_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Aggregate evidence across all instance files.

    Returns {kb_id: {"successes": int, "failures": int, "instances": set}}.
    """
    stats: Dict[str, Any] = defaultdict(
        lambda: {"successes": 0, "failures": 0, "instances": set()}
    )
    if not evidence_dir.exists():
        return {}
    for f in sorted(evidence_dir.glob("*.json")):
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
            ev = EvidenceFile.from_dict(raw)
        except (json.JSONDecodeError, KeyError) as exc:
            print(f"WARN: skipping malformed evidence file {f.name}: {exc}", file=sys.stderr)
            continue
        for kb_id, rb in ev.runbooks.items():
            s = stats[kb_id]
            s["successes"] += rb.successes
            s["failures"] += rb.failures
            if rb.successes > 0:
                s["instances"].add(ev.instance_id)
    return {
        k: {
            "successes": v["successes"],
            "failures": v["failures"],
            "instances": len(v["instances"]),
        }
        for k, v in stats.items()
    }


def compute_state(fm_state: str, cs: Dict[str, int]) -> str:
    """Derive manifest state from frontmatter state and community evidence.

    Seeds are immutable. Candidates can be promoted to validated or flagged.
    """
    if fm_state == "seed":
        return "seed"
    if cs["failures"] > 0:
        return "flagged"
    if cs["successes"] >= MIN_SUCCESSES and cs["instances"] >= MIN_INSTANCES:
        return "validated"
    return fm_state


def build_manifest(root: Path) -> Tuple[dict, List[str]]:
    """Scan runbooks/, entries/, evidence/ under root; return (manifest_dict, warnings).

    The returned dict has keys: manifest_version, runbooks, entries.
    """
    runbooks_dir = root / "runbooks"
    entries_dir = root / "entries"
    evidence_dir = root / "evidence"

    if not runbooks_dir.exists():
        raise FileNotFoundError(f"runbooks/ not found under {root}")

    # --- Runbook section (seed/candidate/validated at runbook level) ---
    evidence = load_evidence(evidence_dir)
    runbook_entries: List[dict] = []
    warnings: List[str] = []

    for path in sorted(runbooks_dir.glob("*.md")):
        fm_raw = load_frontmatter(path)
        if fm_raw is None:
            warnings.append(f"WARN: {path.name} has no frontmatter — skipping")
            continue

        missing = {"id", "type", "state"} - set(fm_raw.keys())
        if missing:
            warnings.append(
                f"WARN: {path.name} frontmatter missing {missing} — skipping"
            )
            continue

        fm = RunbookFrontmatter(
            id=fm_raw["id"],
            type=fm_raw["type"],
            state=fm_raw["state"],
            signature=fm_raw.get("signature"),
            version=fm_raw.get("version"),
            tags=fm_raw.get("tags") or [],
            integrations=fm_raw.get("integrations") or ["all"],
            ha_version_min=fm_raw.get("ha_version_min"),
            ha_version_max=fm_raw.get("ha_version_max"),
            contributed_at=fm_raw.get("contributed_at"),
        )
        errs = fm.validate()
        if errs:
            warnings.append(
                f"WARN: {path.name} frontmatter invalid ({'; '.join(errs)}) — skipping"
            )
            continue

        kb_id = fm_raw.get("kb_id") or fm.id
        raw_cs = evidence.get(kb_id, {"successes": 0, "failures": 0, "instances": 0})
        cs = CommunityStats(**raw_cs)
        derived_state = compute_state(fm.state, raw_cs)

        entry = ManifestEntry(
            id=fm.id,
            type=fm.type,
            path=f"runbooks/{path.name}",
            sha256=compute_sha256(path),
            state=derived_state,
            signature=fm.signature,
            version=fm.version,
            tags=fm.tags,
            integrations=fm.integrations,
            ha_version_min=fm.ha_version_min,
            ha_version_max=fm.ha_version_max,
            contributed_at=fm.contributed_at,
            community_stats=cs,
        )
        runbook_entries.append(entry.to_dict())

    # --- Atomic entry section (Wilson-LB per-entry promotion) ---
    all_entries = load_entries(entries_dir)
    entry_evidence = load_evidence_v2(evidence_dir)

    entry_manifest: List[dict] = []
    for entry_id, info in sorted(all_entries.items()):
        record = info["record"]
        signature = info["signature"]
        ev = entry_evidence.get(entry_id, {"successes": 0, "failures": 0, "instances": 0})
        state = compute_entry_state(ev["successes"], ev["failures"], ev["instances"])
        entry_manifest.append(
            {
                "id": entry_id,
                "kind": record.kind,
                "text": record.text,
                "tool": record.tool,
                "ha_version": record.ha_version,
                "signature": signature,
                "state": state,
                "community_stats": {
                    "successes": ev["successes"],
                    "failures": ev["failures"],
                    "instances": ev["instances"],
                },
            }
        )

    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "runbooks": runbook_entries,
        "entries": entry_manifest,
    }
    return manifest, warnings


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).parent.parent,
        help="Repo root (default: parent of scripts/)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the manifest without writing MANIFEST.json",
    )
    args = parser.parse_args(argv)

    try:
        manifest, warnings = build_manifest(args.root)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    for w in warnings:
        print(w, file=sys.stderr)

    manifest_json = json.dumps(manifest, indent=2, ensure_ascii=False)

    if args.dry_run:
        print(manifest_json)
        return 0

    manifest_path = args.root / "MANIFEST.json"
    manifest_path.write_text(manifest_json + "\n", encoding="utf-8")
    runbook_count = len(manifest["runbooks"])
    entry_count = len(manifest["entries"])
    print(
        f"OK: wrote {runbook_count} runbooks, {entry_count} atomic entries"
        f" to {manifest_path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
