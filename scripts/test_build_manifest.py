"""Tests for build_manifest.py and schemas.py."""
from __future__ import annotations

import hashlib
import json
import textwrap
from pathlib import Path

import pytest

from build_manifest import (
    build_manifest,
    compute_entry_state,
    compute_state,
    load_entries,
    load_evidence,
    load_evidence_v2,
    wilson_lb,
    load_frontmatter,
    ENTRY_PROMOTE_WILSON_LB,
    ENTRY_FLAG_MAX_WILSON_LB,
)
from schemas import (
    CommunityStats,
    EntryFile,
    EntryRecord,
    EvidenceFile,
    EvidenceFileV2,
    EvidenceV2EntryStats,
    ManifestEntry,
    RunbookFrontmatter,
    MANIFEST_VERSION,
    compute_entry_id,
    normalize_entry_text,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_runbook(tmp_path: Path, name: str, frontmatter: str, body: str = "") -> Path:
    rb = tmp_path / "runbooks" / name
    rb.parent.mkdir(parents=True, exist_ok=True)
    rb.write_text(f"---\n{frontmatter}---\n\n{body}")
    return rb


def make_evidence(tmp_path: Path, instance_id: str, runbooks: dict) -> Path:
    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir(exist_ok=True)
    ev = {
        "instance_id": instance_id,
        "pueo_version": "1.0.0",
        "updated_at": "2026-10-08T00:00:00Z",
        "runbooks": runbooks,
    }
    path = ev_dir / f"{instance_id}.json"
    path.write_text(json.dumps(ev))
    return path


def make_evidence_v2(tmp_path: Path, instance_id: str, entries: dict) -> Path:
    """Create an evidence v2 file with per-entry incident dicts."""
    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir(exist_ok=True)
    ev = {
        "instance_id": instance_id,
        "pueo_version": "1.0.0",
        "updated_at": "2026-12-19T00:00:00Z",
        "schema_version": 2,
        "entries": entries,
    }
    path = ev_dir / f"{instance_id}.json"
    path.write_text(json.dumps(ev))
    return path


def make_entry_file(tmp_path: Path, family: str, slug: str, signature: str, entries: list) -> Path:
    """Create an entries/<family>/<slug>.yaml file."""
    d = tmp_path / "entries" / family
    d.mkdir(parents=True, exist_ok=True)
    import yaml as _yaml  # local import to avoid shadowing
    content = _yaml.dump({"signature": signature, "entries": entries})
    path = d / f"{slug}.yaml"
    path.write_text(content)
    return path


# ---------------------------------------------------------------------------
# load_frontmatter
# ---------------------------------------------------------------------------

def test_load_frontmatter_basic(tmp_path):
    f = tmp_path / "rb.md"
    f.write_text("---\nid: test\ntype: runbook\nstate: seed\n---\n\nbody")
    fm = load_frontmatter(f)
    assert fm == {"id": "test", "type": "runbook", "state": "seed"}


def test_load_frontmatter_missing_returns_none(tmp_path):
    f = tmp_path / "rb.md"
    f.write_text("# Title\n\nNo frontmatter here.")
    assert load_frontmatter(f) is None


def test_load_frontmatter_unclosed_returns_none(tmp_path):
    f = tmp_path / "rb.md"
    f.write_text("---\nid: test\n")
    assert load_frontmatter(f) is None


# ---------------------------------------------------------------------------
# compute_state
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "fm_state, cs, expected",
    [
        ("seed", {"successes": 10, "failures": 0, "instances": 5}, "seed"),
        ("candidate", {"successes": 0, "failures": 0, "instances": 0}, "candidate"),
        ("candidate", {"successes": 3, "failures": 0, "instances": 2}, "validated"),
        ("candidate", {"successes": 3, "failures": 0, "instances": 1}, "candidate"),
        ("candidate", {"successes": 2, "failures": 0, "instances": 2}, "candidate"),
        ("candidate", {"successes": 5, "failures": 1, "instances": 3}, "flagged"),
        ("validated", {"successes": 0, "failures": 1, "instances": 0}, "flagged"),
    ],
)
def test_compute_state(fm_state, cs, expected):
    assert compute_state(fm_state, cs) == expected


# ---------------------------------------------------------------------------
# load_evidence
# ---------------------------------------------------------------------------

def test_load_evidence_empty_dir(tmp_path):
    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir()
    assert load_evidence(ev_dir) == {}


def test_load_evidence_missing_dir(tmp_path):
    assert load_evidence(tmp_path / "evidence") == {}


def test_load_evidence_aggregates_two_instances(tmp_path):
    make_evidence(
        tmp_path, "inst-a",
        {"rb_abc123": {"sha256": "x" * 64, "signature": "sig", "successes": 2, "failures": 0}}
    )
    make_evidence(
        tmp_path, "inst-b",
        {"rb_abc123": {"sha256": "x" * 64, "signature": "sig", "successes": 1, "failures": 0}}
    )
    stats = load_evidence(tmp_path / "evidence")
    assert stats["rb_abc123"]["successes"] == 3
    assert stats["rb_abc123"]["failures"] == 0
    assert stats["rb_abc123"]["instances"] == 2


def test_load_evidence_failure_counts(tmp_path):
    make_evidence(
        tmp_path, "inst-a",
        {"rb_xyz": {"sha256": "a" * 64, "signature": "sig", "successes": 1, "failures": 2}}
    )
    stats = load_evidence(tmp_path / "evidence")
    assert stats["rb_xyz"]["failures"] == 2
    assert stats["rb_xyz"]["instances"] == 1


def test_load_evidence_instance_counted_once_for_multiple_successes(tmp_path):
    make_evidence(
        tmp_path, "inst-a",
        {"rb_aaa": {"sha256": "b" * 64, "signature": "sig", "successes": 5, "failures": 0}}
    )
    stats = load_evidence(tmp_path / "evidence")
    assert stats["rb_aaa"]["instances"] == 1


def test_load_evidence_skips_malformed_file(tmp_path, capsys):
    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir()
    (ev_dir / "bad.json").write_text("not json{{")
    stats = load_evidence(ev_dir)
    assert stats == {}
    _, err = capsys.readouterr()
    assert "WARN" in err


# ---------------------------------------------------------------------------
# build_manifest
# ---------------------------------------------------------------------------

def test_build_manifest_single_seed(tmp_path):
    make_runbook(
        tmp_path, "seed_test.md",
        "id: seed_test\ntype: runbook\nstate: seed\ntags: [test]\n"
        "integrations: [all]\nha_version_min: null\ncontributed_at: '2026-09-15'\n",
        "# Title\nBody text.",
    )
    manifest, warnings = build_manifest(tmp_path)
    assert manifest["manifest_version"] == MANIFEST_VERSION
    entries = manifest["runbooks"]
    assert len(entries) == 1
    e = entries[0]
    assert e["id"] == "seed_test"
    assert e["state"] == "seed"
    assert e["community_stats"] == {"successes": 0, "failures": 0, "instances": 0}
    assert len(e["sha256"]) == 64
    assert "version" in e
    assert not warnings


def test_build_manifest_version_field_propagated(tmp_path):
    make_runbook(
        tmp_path, "seed_v.md",
        "id: seed_v\ntype: runbook\nstate: seed\nsignature: 'repair:*:*'\n"
        "version: '1'\ntags: []\nintegrations: [all]\n",
        "body",
    )
    manifest, _ = build_manifest(tmp_path)
    entries = manifest["runbooks"]
    assert entries[0]["version"] == "1"
    assert entries[0]["signature"] == "repair:*:*"


def test_build_manifest_skips_no_frontmatter(tmp_path, capsys):
    make_runbook(tmp_path, "valid.md",
                 "id: valid\ntype: runbook\nstate: seed\n", "body")
    no_fm = tmp_path / "runbooks" / "no_fm.md"
    no_fm.write_text("# No frontmatter\nJust text.")
    manifest, warnings = build_manifest(tmp_path)
    assert len(manifest["runbooks"]) == 1
    assert any("no_fm.md" in w for w in warnings)


def test_build_manifest_candidate_promoted(tmp_path):
    make_runbook(
        tmp_path, "rb_abc.md",
        "id: rb_abc\ntype: runbook\nstate: candidate\n"
        "signature: 'some sig'\ntags: []\nintegrations: [all]\n",
        "body",
    )
    make_evidence(
        tmp_path, "inst-a",
        {"rb_abc": {"sha256": "x" * 64, "signature": "some sig", "successes": 2, "failures": 0}}
    )
    make_evidence(
        tmp_path, "inst-b",
        {"rb_abc": {"sha256": "x" * 64, "signature": "some sig", "successes": 1, "failures": 0}}
    )
    manifest, _ = build_manifest(tmp_path)
    entries = manifest["runbooks"]
    assert entries[0]["state"] == "validated"
    assert entries[0]["community_stats"]["instances"] == 2


def test_build_manifest_candidate_flagged_on_failure(tmp_path):
    make_runbook(
        tmp_path, "rb_def.md",
        "id: rb_def\ntype: runbook\nstate: candidate\nsignature: 'sig'\n",
        "body",
    )
    make_evidence(
        tmp_path, "inst-a",
        {"rb_def": {"sha256": "y" * 64, "signature": "sig", "successes": 5, "failures": 1}}
    )
    manifest, _ = build_manifest(tmp_path)
    entries = manifest["runbooks"]
    assert entries[0]["state"] == "flagged"


def test_build_manifest_sha256_matches_file(tmp_path):
    rb = make_runbook(
        tmp_path, "seed_x.md",
        "id: seed_x\ntype: runbook\nstate: seed\n", "content"
    )
    manifest, _ = build_manifest(tmp_path)
    expected = hashlib.sha256(rb.read_bytes()).hexdigest()
    assert manifest["runbooks"][0]["sha256"] == expected


def test_build_manifest_sorted_by_id(tmp_path):
    for name, rb_id in [("z_rb.md", "z_rb"), ("a_rb.md", "a_rb"), ("m_rb.md", "m_rb")]:
        make_runbook(tmp_path, name, f"id: {rb_id}\ntype: runbook\nstate: seed\n", "body")
    manifest, _ = build_manifest(tmp_path)
    ids = [e["id"] for e in manifest["runbooks"]]
    assert ids == sorted(ids)


def test_build_manifest_no_runbooks_dir(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_manifest(tmp_path)


# ---------------------------------------------------------------------------
# Schemas — RunbookFrontmatter
# ---------------------------------------------------------------------------

def test_runbook_frontmatter_valid():
    fm = RunbookFrontmatter(id="x", type="runbook", state="seed")
    assert fm.validate() == []


def test_runbook_frontmatter_invalid_state():
    fm = RunbookFrontmatter(id="x", type="runbook", state="unknown")
    assert any("state" in e for e in fm.validate())


def test_runbook_frontmatter_invalid_type():
    fm = RunbookFrontmatter(id="x", type="gap", state="seed")
    assert any("type" in e for e in fm.validate())


# ---------------------------------------------------------------------------
# Schemas — CommunityStats
# ---------------------------------------------------------------------------

def test_community_stats_valid():
    cs = CommunityStats(successes=3, failures=0, instances=2)
    assert cs.validate() == []
    assert cs.to_dict() == {"successes": 3, "failures": 0, "instances": 2}


def test_community_stats_negative_raises():
    cs = CommunityStats(successes=-1, failures=0, instances=0)
    assert cs.validate() != []


def test_community_stats_roundtrip():
    d = {"successes": 5, "failures": 1, "instances": 3}
    cs = CommunityStats.from_dict(d)
    assert cs.to_dict() == d


# ---------------------------------------------------------------------------
# Schemas — EvidenceFile
# ---------------------------------------------------------------------------

def test_evidence_file_valid():
    ev = EvidenceFile(
        instance_id="abc",
        pueo_version="1.0",
        updated_at="2026-10-08",
        runbooks={},
    )
    assert ev.validate() == []


def test_evidence_file_missing_instance_id():
    ev = EvidenceFile(instance_id="", pueo_version="1.0", updated_at="2026-10-08", runbooks={})
    assert any("instance_id" in e for e in ev.validate())


def test_evidence_file_roundtrip():
    d = {
        "instance_id": "test-instance",
        "pueo_version": "2.0",
        "updated_at": "2026-10-08T00:00:00Z",
        "runbooks": {
            "rb_abc123": {
                "sha256": "a" * 64,
                "signature": "sig text",
                "successes": 3,
                "failures": 0,
                "episodes": ["ep1", "ep2"],
            }
        },
    }
    ev = EvidenceFile.from_dict(d)
    assert ev.instance_id == "test-instance"
    assert ev.runbooks["rb_abc123"].successes == 3
    assert ev.runbooks["rb_abc123"].episodes == ["ep1", "ep2"]


# ---------------------------------------------------------------------------
# T10: Entry ID normalization
# ---------------------------------------------------------------------------

# This constant is intentionally hardcoded.  Any change to normalize_entry_text()
# must update this value manually — that's the point of the test.
_KNOWN_ENTRY_ID = "e122067258469019"


def test_entry_id_deterministic():
    text = "When X fails."
    sig = "repair:sensor:a"
    assert compute_entry_id(text, sig) == compute_entry_id(text, sig)
    assert len(compute_entry_id(text, sig)) == 16


def test_entry_id_normalization_locked():
    """Guards against accidental normalization drift in normalize_entry_text()."""
    assert compute_entry_id("When X fails.", "repair:sensor:a") == _KNOWN_ENTRY_ID


def test_entry_id_whitespace_normalized():
    """Extra spaces are collapsed — IDs are identical for leading/trailing/inner whitespace."""
    sig = "repair:sensor:state_class_removed"
    id1 = compute_entry_id("When  X  fails.", sig)
    id2 = compute_entry_id("When X fails.", sig)
    assert id1 == id2


def test_entry_id_different_text_different_id():
    sig = "repair:sensor:a"
    assert compute_entry_id("When X fails.", sig) != compute_entry_id("When Y fails.", sig)


def test_entry_id_different_signature_different_id():
    text = "When X fails."
    assert compute_entry_id(text, "repair:sensor:a") != compute_entry_id(text, "repair:sensor:b")


# ---------------------------------------------------------------------------
# T10: Wilson lower bound
# ---------------------------------------------------------------------------

def test_wilson_lb_zero_total():
    assert wilson_lb(0, 0) == 0.0


def test_wilson_lb_all_success():
    # 10/10 gives a high lower bound well above the promote threshold
    lb = wilson_lb(10, 10)
    assert lb >= ENTRY_PROMOTE_WILSON_LB


def test_wilson_lb_all_failure():
    assert wilson_lb(0, 3) == 0.0
    assert wilson_lb(0, 10) == 0.0


def test_wilson_lb_one_failure_in_hundred():
    # One failure out of 100 incidents → LB still above promote threshold
    lb = wilson_lb(99, 100)
    assert lb >= ENTRY_PROMOTE_WILSON_LB


# ---------------------------------------------------------------------------
# T10: compute_entry_state (Wilson-LB promotion/flagging)
# ---------------------------------------------------------------------------

def test_compute_entry_state_promotes():
    # 3 success incidents across 2 instances: lb ≈ 0.44 ≥ 0.4
    state = compute_entry_state(successes=3, failures=0, instances=2)
    assert state == "validated"


def test_compute_entry_state_no_promotion_one_instance():
    # Same success count but only 1 instance → candidate
    state = compute_entry_state(successes=3, failures=0, instances=1)
    assert state == "candidate"


def test_compute_entry_state_no_promotion_insufficient_incidents():
    # 2 incidents (< 3) across 2 instances → candidate
    state = compute_entry_state(successes=2, failures=0, instances=2)
    assert state == "candidate"


def test_compute_entry_state_flags_high_failure_rate():
    # 0 success, 3 failures, 2 instances → lb=0.0 < 0.3 → flagged
    state = compute_entry_state(successes=0, failures=3, instances=2)
    assert state == "flagged"


def test_compute_entry_state_no_flag_one_instance():
    # High failure rate but only 1 instance → candidate (not flagged)
    state = compute_entry_state(successes=0, failures=3, instances=1)
    assert state == "candidate"


def test_compute_entry_state_no_flag_insufficient_incidents():
    # 1 failure but total < ENTRY_FLAG_MIN_INCIDENTS → candidate
    state = compute_entry_state(successes=0, failures=1, instances=2)
    assert state == "candidate"


# ---------------------------------------------------------------------------
# T10: load_evidence_v2
# ---------------------------------------------------------------------------

def test_load_evidence_v2_aggregates_across_instances(tmp_path):
    make_evidence_v2(
        tmp_path, "inst-a",
        {"abc1": {"incidents": {"sig|e1|2026-11-17": "success", "sig|e2|2026-11-18": "success"}}}
    )
    make_evidence_v2(
        tmp_path, "inst-b",
        {"abc1": {"incidents": {"sig|e3|2026-11-17": "success"}}}
    )
    stats = load_evidence_v2(tmp_path / "evidence")
    assert stats["abc1"]["successes"] == 3
    assert stats["abc1"]["failures"] == 0
    assert stats["abc1"]["instances"] == 2


def test_load_evidence_v2_skips_v1_files(tmp_path):
    # v1 file (no schema_version) must not be parsed by load_evidence_v2
    make_evidence(tmp_path, "inst-a", {"rb_x": {"sha256": "a" * 64, "signature": "s",
                                                 "successes": 5, "failures": 0}})
    stats = load_evidence_v2(tmp_path / "evidence")
    assert stats == {}


def test_load_evidence_v2_counts_distinct_instances(tmp_path):
    # An instance with only failures does not count toward instances
    make_evidence_v2(
        tmp_path, "inst-a",
        {"abc2": {"incidents": {"sig|e1|2026-11-17": "failure"}}}
    )
    make_evidence_v2(
        tmp_path, "inst-b",
        {"abc2": {"incidents": {"sig|e2|2026-11-17": "success"}}}
    )
    stats = load_evidence_v2(tmp_path / "evidence")
    # Only inst-b has a success, so instances=1
    assert stats["abc2"]["instances"] == 1


# ---------------------------------------------------------------------------
# T10: load_entries
# ---------------------------------------------------------------------------

def test_load_entries_empty_dir(tmp_path):
    result = load_entries(tmp_path / "entries")
    assert result == {}


def test_load_entries_reads_yaml(tmp_path):
    entry_id = compute_entry_id("When X fails.", "repair:sensor:a")
    make_entry_file(tmp_path, "repair", "repair-sensor-a",
                    "repair:sensor:a",
                    [{"id": entry_id, "kind": "decision_rule", "text": "When X fails."}])
    result = load_entries(tmp_path / "entries")
    assert entry_id in result
    assert result[entry_id]["record"].kind == "decision_rule"
    assert result[entry_id]["signature"] == "repair:sensor:a"


# ---------------------------------------------------------------------------
# T10: single failure on one entry does not flag unrelated entries
# ---------------------------------------------------------------------------

def test_single_failure_does_not_flag_unrelated_entry(tmp_path):
    """Entry B is promoted despite Entry A having a failure — per-entry logic."""
    sig_a = "repair:sensor:a"
    sig_b = "repair:sensor:b"
    id_a = compute_entry_id("Entry A text.", sig_a)
    id_b = compute_entry_id("Entry B text.", sig_b)

    # Entry A: 0 successes, 1 failure, 1 instance → insufficient to flag
    make_evidence_v2(tmp_path, "inst-a",
                     {id_a: {"incidents": {"sig_a|e1|2026-11-17": "failure"}}})
    # Entry B: 3 successes, 0 failures, 2 instances → validated
    make_evidence_v2(tmp_path, "inst-b",
                     {id_b: {"incidents": {
                         "sig_b|e2|2026-11-17": "success",
                         "sig_b|e3|2026-11-18": "success",
                     }}})
    make_evidence_v2(tmp_path, "inst-c",
                     {id_b: {"incidents": {"sig_b|e4|2026-11-17": "success"}}})

    ev = load_evidence_v2(tmp_path / "evidence")

    state_a = compute_entry_state(
        ev.get(id_a, {}).get("successes", 0),
        ev.get(id_a, {}).get("failures", 0),
        ev.get(id_a, {}).get("instances", 0),
    )
    state_b = compute_entry_state(
        ev.get(id_b, {}).get("successes", 0),
        ev.get(id_b, {}).get("failures", 0),
        ev.get(id_b, {}).get("instances", 0),
    )
    # Entry A's failure must not flag Entry B
    assert state_b == "validated"
    assert state_a == "candidate"  # insufficient incidents to flag


# ---------------------------------------------------------------------------
# T10: manifest format and manifest_version
# ---------------------------------------------------------------------------

def test_manifest_has_manifest_version(tmp_path):
    make_runbook(tmp_path, "seed_x.md",
                 "id: seed_x\ntype: runbook\nstate: seed\n", "body")
    manifest, _ = build_manifest(tmp_path)
    assert "manifest_version" in manifest
    assert manifest["manifest_version"] == MANIFEST_VERSION


def test_manifest_has_runbooks_key(tmp_path):
    make_runbook(tmp_path, "seed_y.md",
                 "id: seed_y\ntype: runbook\nstate: seed\n", "body")
    manifest, _ = build_manifest(tmp_path)
    assert "runbooks" in manifest
    assert isinstance(manifest["runbooks"], list)


def test_manifest_has_entries_key(tmp_path):
    make_runbook(tmp_path, "seed_z.md",
                 "id: seed_z\ntype: runbook\nstate: seed\n", "body")
    manifest, _ = build_manifest(tmp_path)
    assert "entries" in manifest
    assert isinstance(manifest["entries"], list)


# ---------------------------------------------------------------------------
# T10: entry promotion in full build_manifest integration
# ---------------------------------------------------------------------------

def test_build_manifest_entry_promoted_via_wilson_lb(tmp_path):
    """An atomic entry with ≥2 instances and ≥3 incidents is promoted to validated."""
    sig = "repair:sensor:state_class_removed"
    entry_id = compute_entry_id("Entry promoted text.", sig)

    make_runbook(tmp_path, "seed_z.md",
                 "id: seed_z\ntype: runbook\nstate: seed\n", "body")
    make_entry_file(tmp_path, "repair", "repair-sensor-state-class-removed", sig,
                    [{"id": entry_id, "kind": "decision_rule", "text": "Entry promoted text."}])
    # 3 successes across 2 instances
    make_evidence_v2(tmp_path, "inst-a",
                     {entry_id: {"incidents": {
                         "s|e1|2026-11-17": "success",
                         "s|e2|2026-11-18": "success",
                     }}})
    make_evidence_v2(tmp_path, "inst-b",
                     {entry_id: {"incidents": {"s|e3|2026-11-17": "success"}}})

    manifest, _ = build_manifest(tmp_path)
    entry_rows = manifest["entries"]
    assert len(entry_rows) == 1
    assert entry_rows[0]["id"] == entry_id
    assert entry_rows[0]["state"] == "validated"
    assert entry_rows[0]["community_stats"]["instances"] == 2


# ---------------------------------------------------------------------------
# T10: ingester version check (backward compatibility)
# ---------------------------------------------------------------------------

def test_ingester_version_check_manifest_is_dict(tmp_path):
    """build_manifest() output is a dict (v2), not a list (v1)."""
    make_runbook(tmp_path, "seed_a.md",
                 "id: seed_a\ntype: runbook\nstate: seed\n", "body")
    manifest, _ = build_manifest(tmp_path)
    assert isinstance(manifest, dict), "v2 manifest must be a dict, not a list"
    assert manifest.get("manifest_version") == 2


def test_ingester_handles_v2_manifest_runbooks(tmp_path):
    """An ingester that reads manifest['runbooks'] gets the runbook list from a v2 manifest."""
    make_runbook(tmp_path, "seed_b.md",
                 "id: seed_b\ntype: runbook\nstate: seed\n", "body")
    manifest, _ = build_manifest(tmp_path)
    # Ingester reads runbooks from manifest['runbooks']
    runbooks = manifest.get("runbooks", manifest if isinstance(manifest, list) else [])
    assert len(runbooks) == 1
    assert runbooks[0]["id"] == "seed_b"


# ---------------------------------------------------------------------------
# T10: EvidenceFileV2 schema
# ---------------------------------------------------------------------------

def test_evidence_file_v2_valid():
    ev = EvidenceFileV2(
        instance_id="inst-a",
        pueo_version="1.0",
        updated_at="2026-12-19",
        schema_version=2,
        entries={},
    )
    assert ev.validate() == []


def test_evidence_file_v2_wrong_schema_version():
    ev = EvidenceFileV2(
        instance_id="i", pueo_version="1.0", updated_at="2026-12-19",
        schema_version=1, entries={},
    )
    assert any("schema_version" in e for e in ev.validate())


def test_evidence_file_v2_roundtrip():
    d = {
        "instance_id": "i",
        "pueo_version": "1.0",
        "updated_at": "2026-12-19",
        "schema_version": 2,
        "entries": {
            "abc123": {"incidents": {"sig|e1|2026-11-17": "success"}}
        },
    }
    ev = EvidenceFileV2.from_dict(d)
    assert ev.entries["abc123"].successes == 1
    assert ev.entries["abc123"].failures == 0
    out = ev.to_dict()
    assert out["schema_version"] == 2
    assert out["entries"]["abc123"]["incidents"] == d["entries"]["abc123"]["incidents"]


# ---------------------------------------------------------------------------
# T10: EntryRecord / EntryFile schema
# ---------------------------------------------------------------------------

def test_entry_record_valid():
    eid = compute_entry_id("Some text.", "repair:sensor:a")
    er = EntryRecord(id=eid, kind="decision_rule", text="Some text.")
    assert er.validate() == []


def test_entry_record_invalid_kind():
    eid = compute_entry_id("text", "repair:sensor:a")
    er = EntryRecord(id=eid, kind="bad_kind", text="text")
    assert any("kind" in e for e in er.validate())


def test_entry_record_missing_text():
    eid = compute_entry_id("text", "repair:sensor:a")
    er = EntryRecord(id=eid, kind="pitfall", text="")
    assert any("text" in e for e in er.validate())


def test_entry_file_valid():
    eid = compute_entry_id("text.", "repair:sensor:a")
    ef = EntryFile(signature="repair:sensor:a",
                   entries=[EntryRecord(id=eid, kind="pitfall", text="text.")])
    assert ef.validate() == []


def test_entry_file_roundtrip():
    eid = compute_entry_id("Round trip text.", "repair:sensor:b")
    d = {
        "signature": "repair:sensor:b",
        "entries": [{"id": eid, "kind": "procedure", "text": "Round trip text.",
                     "tool": "read_config", "ha_version": "2026.11"}],
    }
    ef = EntryFile.from_dict(d)
    assert ef.signature == "repair:sensor:b"
    assert ef.entries[0].tool == "read_config"
    assert ef.entries[0].ha_version == "2026.11"
