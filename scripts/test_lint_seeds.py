"""Tests for lint_seeds.py — B2 structural lint checks."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lint_seeds import (
    REQUIRED_FIELDS,
    _SIG_RE,
    _extract_tool_calls,
    _is_ha_command_allowed,
    lint_all,
    lint_runbook,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

MINIMAL_FM = "id: test\ntype: runbook\nstate: seed\nsignature: 'repair:*:*'\n"


def _write_seed(tmp_path: Path, frontmatter: str, body: str = "") -> Path:
    p = tmp_path / "runbooks" / "test_seed.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\n{frontmatter}---\n\n{body}")
    return p


def _make_tools_file(tmp_path: Path, tools: list) -> Path:
    f = tmp_path / "registered_tools.json"
    f.write_text(json.dumps({"all_tools": tools, "registries": {}}))
    return f


# ---------------------------------------------------------------------------
# Signature grammar
# ---------------------------------------------------------------------------


class TestSignatureGrammar:
    @pytest.mark.parametrize(
        "sig",
        [
            "repair:*:restart_required",
            "device:offline:*",
            "notification:http_login",
            "update:core:homeassistant",
            "host:health:*",
            "log:window:*",
            "repair:ai_agent_ha:*",
            "host:disk:*",
            "pueo:log:*",
            "repair:*:invalid_config",
        ],
    )
    def test_valid_signature(self, sig):
        assert _SIG_RE.match(sig), f"Expected {sig!r} to be valid"

    @pytest.mark.parametrize(
        "sig",
        [
            "REPAIR:sensor:*",        # uppercase
            "repair",                  # only one segment
            "repair:sensor state",    # space in segment
            "*:sensor:*",             # wildcard as first segment
            "repair::state",          # empty middle segment
            "repair:sensor:key:extra",  # too many segments
            "",                        # empty
            "repair:SENSOR:key",       # uppercase middle segment
        ],
    )
    def test_invalid_signature(self, sig):
        assert not _SIG_RE.match(sig), f"Expected {sig!r} to be invalid"

    def test_signature_grammar_error_reported(self, tmp_path):
        p = _write_seed(
            tmp_path,
            "id: t\ntype: runbook\nstate: seed\nsignature: 'INVALID GRAMMAR'\n",
        )
        errs = lint_runbook(p, None)
        assert any("invalid signature" in e for e in errs)

    def test_valid_signature_no_error(self, tmp_path):
        p = _write_seed(tmp_path, MINIMAL_FM)
        errs = lint_runbook(p, None)
        assert not any("signature" in e for e in errs)


# ---------------------------------------------------------------------------
# Front matter schema
# ---------------------------------------------------------------------------


class TestFrontmatterSchema:
    def test_missing_signature_field(self, tmp_path):
        p = _write_seed(
            tmp_path,
            "id: test\ntype: runbook\nstate: seed\n",  # no signature
        )
        errs = lint_runbook(p, None)
        assert any("signature" in e for e in errs)

    def test_missing_id_field(self, tmp_path):
        p = _write_seed(
            tmp_path,
            "type: runbook\nstate: seed\nsignature: 'repair:*:*'\n",
        )
        errs = lint_runbook(p, None)
        assert any("id" in e for e in errs)

    def test_missing_state_field(self, tmp_path):
        p = _write_seed(
            tmp_path,
            "id: test\ntype: runbook\nsignature: 'repair:*:*'\n",
        )
        errs = lint_runbook(p, None)
        assert any("state" in e for e in errs)

    def test_missing_frontmatter_entirely(self, tmp_path):
        p = tmp_path / "runbooks" / "no_fm.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# No frontmatter\nJust text.")
        errs = lint_runbook(p, None)
        assert any("front matter" in e for e in errs)

    def test_all_required_fields_present_no_error(self, tmp_path):
        p = _write_seed(tmp_path, MINIMAL_FM)
        errs = lint_runbook(p, None)
        assert errs == []


# ---------------------------------------------------------------------------
# Tool name extraction
# ---------------------------------------------------------------------------


class TestToolNameExtraction:
    def test_backtick_function_call_extracted(self):
        body = "Call `query_knowledge(query='what failed')` to look up runbooks."
        tools = _extract_tool_calls(body)
        assert "query_knowledge" in tools

    def test_the_tool_prefix_skipped(self):
        body = "After any `restart_netalertx` call, the tool polls `get_about()` for 2 min."
        tools = _extract_tool_calls(body)
        assert "get_about" not in tools

    def test_instruction_backtick_still_extracted(self):
        body = "1. `run_ha_command('ha core info')` — check the HA version."
        tools = _extract_tool_calls(body)
        assert "run_ha_command" in tools

    def test_non_tool_backtick_not_a_function_skipped(self):
        # No opening parenthesis — not a function call
        body = "Use `query_knowledge` as a tool name."
        tools = _extract_tool_calls(body)
        assert tools == []


# ---------------------------------------------------------------------------
# Tool name lint against registered_tools.json
# ---------------------------------------------------------------------------


class TestToolNameLint:
    def test_unknown_tool_flagged(self, tmp_path):
        body = "Call `save_runbook(type='gap')` to record the gap."
        p = _write_seed(tmp_path, MINIMAL_FM, body)
        tools_file = _make_tools_file(tmp_path, ["query_knowledge", "read_logs"])
        errs = lint_runbook(p, {"query_knowledge", "read_logs"})
        assert any("save_runbook" in e for e in errs)

    def test_known_tool_not_flagged(self, tmp_path):
        body = "Call `query_knowledge(query='test')` to search."
        p = _write_seed(tmp_path, MINIMAL_FM, body)
        errs = lint_runbook(p, {"query_knowledge", "read_logs"})
        assert not any("unknown tool" in e for e in errs)

    def test_no_tool_check_when_registered_tools_is_none(self, tmp_path):
        body = "Call `save_runbook(type='gap')` to record the gap."
        p = _write_seed(tmp_path, MINIMAL_FM, body)
        errs = lint_runbook(p, None)  # tool check skipped
        assert not any("unknown tool" in e for e in errs)

    def test_tool_check_uses_bundled_file(self, tmp_path):
        """lint_all uses scripts/registered_tools.json when no tools_file given."""
        body = "Call `save_runbook(type='gap')` to record the gap."
        p = tmp_path / "runbooks" / "bad.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"---\n{MINIMAL_FM}---\n\n{body}")
        # Bundled file has 83 tools and save_runbook is not among them
        default_tools_file = Path(__file__).parent / "registered_tools.json"
        if default_tools_file.exists():
            results = lint_all(tmp_path, default_tools_file)
            assert any(
                "save_runbook" in err
                for errs in results.values()
                for err in errs
            )


# ---------------------------------------------------------------------------
# HA command allowlist
# ---------------------------------------------------------------------------


class TestHACommandAllowlist:
    @pytest.mark.parametrize(
        "cmd",
        [
            "ha core check",
            "ha core info",
            "ha host info",
            "ha apps list",
            "ha apps list --raw-json",
            "ha os info",
            "ha os boards rpi firmware --raw-json",
            "ha supervisor repair",
            "ha refresh-updates",
        ],
    )
    def test_allowlisted_command_passes(self, cmd):
        assert _is_ha_command_allowed(cmd), f"Expected {cmd!r} to be allowed"

    @pytest.mark.parametrize(
        "cmd",
        [
            "ha apps info mosquitto",        # parameterized slug
            "ha apps info z-wave-js",
            "ha apps restart mosquitto",
        ],
    )
    def test_parameterized_command_passes(self, cmd):
        assert _is_ha_command_allowed(cmd)

    @pytest.mark.parametrize(
        "cmd",
        [
            "ha host shutdown",              # not in allowlist
            "ha core update",                # not in allowlist
            "rm -rf /config",               # obviously wrong
            "ha apps remove mosquitto",     # not in allowlist
        ],
    )
    def test_non_allowlisted_command_rejected(self, cmd):
        assert not _is_ha_command_allowed(cmd), f"Expected {cmd!r} to be rejected"

    def test_non_allowlisted_ha_command_in_seed_flagged(self, tmp_path):
        body = 'run_ha_command("ha host shutdown")'
        p = _write_seed(tmp_path, MINIMAL_FM, body)
        errs = lint_runbook(p, None)
        assert any("ha host shutdown" in e for e in errs)

    def test_allowlisted_ha_command_in_seed_passes(self, tmp_path):
        body = 'run_ha_command("ha core check")'
        p = _write_seed(tmp_path, MINIMAL_FM, body)
        errs = lint_runbook(p, None)
        assert not any("allowlist" in e for e in errs)

    def test_placeholder_slug_in_seed_passes(self, tmp_path):
        body = 'run_ha_command("ha apps info <slug>")'
        p = _write_seed(tmp_path, MINIMAL_FM, body)
        errs = lint_runbook(p, None)
        assert not any("allowlist" in e for e in errs)

    def test_placeholder_uuid_in_seed_passes(self, tmp_path):
        body = 'run_ha_command("ha resolution suggestion apply <uuid>")'
        p = _write_seed(tmp_path, MINIMAL_FM, body)
        errs = lint_runbook(p, None)
        assert not any("allowlist" in e for e in errs)


# ---------------------------------------------------------------------------
# Integration test: all seeds in the repo pass
# ---------------------------------------------------------------------------


class TestAllSeedsPass:
    def test_all_existing_seeds_pass_lint(self):
        """Every seed added in T7 must pass all four lint checks."""
        repo_root = Path(__file__).parent.parent
        runbooks_dir = repo_root / "runbooks"
        assert runbooks_dir.is_dir(), "runbooks/ directory not found"

        tools_file = Path(__file__).parent / "registered_tools.json"
        results = lint_all(repo_root, tools_file if tools_file.exists() else None)

        if results:
            msgs = [
                f"  {rel}: {err}"
                for rel, errs in results.items()
                for err in errs
            ]
            pytest.fail(
                "Some seeds failed lint:\n" + "\n".join(msgs)
            )

    def test_lint_covers_expected_number_of_seeds(self):
        """Guard: at least 35 seeds must be present (34 from T7 + 5 existing)."""
        repo_root = Path(__file__).parent.parent
        runbooks_dir = repo_root / "runbooks"
        seeds = list(runbooks_dir.glob("*.md"))
        assert len(seeds) >= 35, f"Expected ≥35 seeds, found {len(seeds)}"
