"""Dataclasses for pueo-kb manifest entries, runbook frontmatter, and evidence files."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional

VALID_STATES = {"seed", "candidate", "validated", "flagged"}
VALID_ENTRY_KINDS = {"decision_rule", "pitfall", "procedure"}

# Bump this when the manifest structure changes in a backward-incompatible way.
MANIFEST_VERSION = 2


# ---------------------------------------------------------------------------
# Entry ID helpers
# ---------------------------------------------------------------------------

def normalize_entry_text(text: str) -> str:
    """Normalize entry text for stable ID computation.

    Lowercases and collapses all whitespace to single spaces.  Any change to
    this function changes all entry IDs — this is intentional.  The hardcoded
    test in test_build_manifest.py detects normalization drift.
    """
    return " ".join(text.lower().split())


def compute_entry_id(text: str, signature: str) -> str:
    """Return a stable 16-char hex entry ID: sha256(normalize(text) + '|' + signature)."""
    payload = normalize_entry_text(text) + "|" + signature
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

REQUIRED_FRONTMATTER_FIELDS = {"id", "type", "state"}


@dataclass
class RunbookFrontmatter:
    id: str
    type: str
    state: str
    signature: Optional[str] = None
    version: Optional[str] = None
    tags: List[str] = field(default_factory=list)
    integrations: List[str] = field(default_factory=lambda: ["all"])
    ha_version_min: Optional[str] = None
    ha_version_max: Optional[str] = None
    contributed_at: Optional[str] = None

    def validate(self) -> List[str]:
        errors = []
        if not self.id:
            errors.append("id is required")
        if self.type != "runbook":
            errors.append(f"type must be 'runbook', got {self.type!r}")
        if self.state not in VALID_STATES:
            errors.append(f"state must be one of {VALID_STATES}, got {self.state!r}")
        return errors


@dataclass
class CommunityStats:
    successes: int = 0
    failures: int = 0
    instances: int = 0

    def validate(self) -> List[str]:
        errors = []
        for field_name in ("successes", "failures", "instances"):
            val = getattr(self, field_name)
            if not isinstance(val, int) or val < 0:
                errors.append(f"community_stats.{field_name} must be a non-negative int")
        return errors

    def to_dict(self) -> dict:
        return {
            "successes": self.successes,
            "failures": self.failures,
            "instances": self.instances,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CommunityStats":
        return cls(
            successes=d.get("successes", 0),
            failures=d.get("failures", 0),
            instances=d.get("instances", 0),
        )


@dataclass
class ManifestEntry:
    id: str
    type: str
    path: str
    sha256: str
    state: str
    signature: Optional[str]
    version: Optional[str]
    tags: List[str]
    integrations: List[str]
    ha_version_min: Optional[str]
    ha_version_max: Optional[str]
    contributed_at: Optional[str]
    community_stats: CommunityStats

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "path": self.path,
            "sha256": self.sha256,
            "state": self.state,
            "signature": self.signature,
            "version": self.version,
            "tags": self.tags,
            "integrations": self.integrations,
            "ha_version_min": self.ha_version_min,
            "ha_version_max": self.ha_version_max,
            "contributed_at": self.contributed_at,
            "community_stats": self.community_stats.to_dict(),
        }

    def validate(self) -> List[str]:
        errors = []
        if not self.id:
            errors.append("id is required")
        if self.state not in VALID_STATES:
            errors.append(f"state must be one of {VALID_STATES}, got {self.state!r}")
        if not self.sha256 or len(self.sha256) != 64:
            errors.append("sha256 must be a 64-character hex string")
        errors.extend(self.community_stats.validate())
        return errors


@dataclass
class EvidenceRunbookStats:
    sha256: str
    signature: str
    successes: int
    failures: int
    episodes: List[str] = field(default_factory=list)

    def validate(self) -> List[str]:
        errors = []
        if not self.sha256:
            errors.append("sha256 is required")
        if not self.signature:
            errors.append("signature is required")
        if not isinstance(self.successes, int) or self.successes < 0:
            errors.append("successes must be a non-negative int")
        if not isinstance(self.failures, int) or self.failures < 0:
            errors.append("failures must be a non-negative int")
        return errors

    @classmethod
    def from_dict(cls, d: dict) -> "EvidenceRunbookStats":
        return cls(
            sha256=d.get("sha256", ""),
            signature=d.get("signature", ""),
            successes=d.get("successes", 0),
            failures=d.get("failures", 0),
            episodes=d.get("episodes", []),
        )


@dataclass
class EvidenceFile:
    instance_id: str
    pueo_version: str
    updated_at: str
    runbooks: Dict[str, EvidenceRunbookStats]

    REQUIRED_FIELDS = {"instance_id", "pueo_version", "updated_at", "runbooks"}

    def validate(self) -> List[str]:
        errors = []
        if not self.instance_id:
            errors.append("instance_id is required")
        if not self.pueo_version:
            errors.append("pueo_version is required")
        if not self.updated_at:
            errors.append("updated_at is required")
        for kb_id, stats in self.runbooks.items():
            for err in stats.validate():
                errors.append(f"runbooks.{kb_id}: {err}")
        return errors

    @classmethod
    def from_dict(cls, d: dict) -> "EvidenceFile":
        runbooks = {
            kb_id: EvidenceRunbookStats.from_dict(rb)
            for kb_id, rb in d.get("runbooks", {}).items()
        }
        return cls(
            instance_id=d.get("instance_id", ""),
            pueo_version=d.get("pueo_version", ""),
            updated_at=d.get("updated_at", ""),
            runbooks=runbooks,
        )


# ---------------------------------------------------------------------------
# Atomic entry types (C1)
# ---------------------------------------------------------------------------

@dataclass
class EntryRecord:
    """One atomic knowledge entry (decision_rule, pitfall, or procedure)."""
    id: str
    kind: str
    text: str
    tool: Optional[str] = None
    ha_version: Optional[str] = None

    def validate(self) -> List[str]:
        errors = []
        if not self.id:
            errors.append("id is required")
        if len(self.id) != 16:
            errors.append(f"id must be 16 hex chars, got {len(self.id)}")
        if self.kind not in VALID_ENTRY_KINDS:
            errors.append(f"kind must be one of {VALID_ENTRY_KINDS}, got {self.kind!r}")
        if not self.text:
            errors.append("text is required")
        return errors

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "text": self.text,
            "tool": self.tool,
            "ha_version": self.ha_version,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EntryRecord":
        return cls(
            id=str(d.get("id", "")),
            kind=str(d.get("kind", "")),
            text=str(d.get("text", "")),
            tool=d.get("tool") or None,
            ha_version=d.get("ha_version") or None,
        )


@dataclass
class EntryFile:
    """Contents of an entries/<family>/<slug>.yaml file."""
    signature: str
    entries: List[EntryRecord] = field(default_factory=list)

    def validate(self) -> List[str]:
        errors = []
        if not self.signature:
            errors.append("signature is required")
        for i, e in enumerate(self.entries):
            for err in e.validate():
                errors.append(f"entries[{i}]: {err}")
        return errors

    @classmethod
    def from_dict(cls, d: dict) -> "EntryFile":
        entries = [EntryRecord.from_dict(e) for e in d.get("entries", [])]
        return cls(signature=str(d.get("signature", "")), entries=entries)


# ---------------------------------------------------------------------------
# Evidence v2 types (per-entry distinct incidents)
# ---------------------------------------------------------------------------

@dataclass
class EvidenceV2EntryStats:
    """Per-entry incident outcomes in an evidence v2 file."""

    incidents: Dict[str, str] = field(default_factory=dict)

    @property
    def successes(self) -> int:
        return sum(1 for v in self.incidents.values() if v == "success")

    @property
    def failures(self) -> int:
        return sum(1 for v in self.incidents.values() if v == "failure")

    def validate(self) -> List[str]:
        errors = []
        for k, v in self.incidents.items():
            if v not in ("success", "failure"):
                errors.append(
                    f"incidents[{k!r}] must be 'success' or 'failure', got {v!r}"
                )
        return errors

    def to_dict(self) -> dict:
        return {"incidents": dict(self.incidents)}

    @classmethod
    def from_dict(cls, d: dict) -> "EvidenceV2EntryStats":
        return cls(incidents=dict(d.get("incidents", {})))


@dataclass
class EvidenceFileV2:
    """Evidence file v2: per-entry distinct-incident successes and failures."""
    instance_id: str
    pueo_version: str
    updated_at: str
    schema_version: int
    entries: Dict[str, EvidenceV2EntryStats]

    def validate(self) -> List[str]:
        errors = []
        if not self.instance_id:
            errors.append("instance_id is required")
        if not self.pueo_version:
            errors.append("pueo_version is required")
        if not self.updated_at:
            errors.append("updated_at is required")
        if self.schema_version != 2:
            errors.append(f"schema_version must be 2, got {self.schema_version!r}")
        for entry_id, stats in self.entries.items():
            for err in stats.validate():
                errors.append(f"entries.{entry_id}: {err}")
        return errors

    def to_dict(self) -> dict:
        return {
            "instance_id": self.instance_id,
            "pueo_version": self.pueo_version,
            "updated_at": self.updated_at,
            "schema_version": self.schema_version,
            "entries": {k: v.to_dict() for k, v in self.entries.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EvidenceFileV2":
        entries = {
            eid: EvidenceV2EntryStats.from_dict(stats)
            for eid, stats in d.get("entries", {}).items()
        }
        return cls(
            instance_id=str(d.get("instance_id", "")),
            pueo_version=str(d.get("pueo_version", "")),
            updated_at=str(d.get("updated_at", "")),
            schema_version=int(d.get("schema_version", 2)),
            entries=entries,
        )
