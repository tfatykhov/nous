"""Tests for F011 Skill Discovery — SkillParser and learn_skill tool."""

from __future__ import annotations

from pathlib import Path

import pytest

from nous.skills.parser import SkillManifest, SkillParser, _parse_frontmatter


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------

class TestParseFrontmatter:
    def test_scalar_values(self):
        text = 'name: my-skill\ndescription: A test skill'
        result = _parse_frontmatter(text)
        assert result["name"] == "my-skill"
        assert result["description"] == "A test skill"

    def test_quoted_values(self):
        text = 'version: "1.0"\nname: \'my-skill\''
        result = _parse_frontmatter(text)
        assert result["version"] == "1.0"
        assert result["name"] == "my-skill"

    def test_inline_list(self):
        text = "triggers: [web search, google, find online]"
        result = _parse_frontmatter(text)
        assert result["triggers"] == ["web search", "google", "find online"]

    def test_block_list(self):
        text = "triggers:\n  - web search\n  - google\n  - find online"
        result = _parse_frontmatter(text)
        assert result["triggers"] == ["web search", "google", "find online"]

    def test_block_scalar_literal(self):
        # `description: |` must capture the indented body, not the literal "|"
        # (audit: empty-description rows like investigate/cso/office-hours).
        text = "name: investigate\ndescription: |\n  Root-cause debugging.\n  No fixes first.\ndomain: debug"
        result = _parse_frontmatter(text)
        assert result["description"] == "Root-cause debugging.\nNo fixes first."
        assert result["domain"] == "debug"

    def test_block_scalar_folded(self):
        # `description: >` folds lines with spaces.
        text = "name: dr\ndescription: >\n  Multi-source research\n  with confidence ratings.\n"
        result = _parse_frontmatter(text)
        assert result["description"] == "Multi-source research with confidence ratings."

    def test_block_scalar_with_chomping_indicator(self):
        text = "name: x\ndescription: |-\n  one line\n"
        result = _parse_frontmatter(text)
        assert result["description"] == "one line"

    def test_mixed_scalars_and_lists(self):
        text = (
            "name: serper-search\n"
            "description: Google search\n"
            "triggers:\n"
            "  - web search\n"
            "  - google\n"
            "domain: research"
        )
        result = _parse_frontmatter(text)
        assert result["name"] == "serper-search"
        assert result["triggers"] == ["web search", "google"]
        assert result["domain"] == "research"

    def test_empty_value_starts_block_list(self):
        text = "tools:\n  - web_search\n  - web_fetch"
        result = _parse_frontmatter(text)
        assert result["tools"] == ["web_search", "web_fetch"]


# ---------------------------------------------------------------------------
# SkillParser.parse()
# ---------------------------------------------------------------------------

MINIMAL_SKILL_MD = """\
---
name: test-skill
description: A minimal test skill
domain: testing
---

# Test Skill

## When to Use
Use this when testing.

## Details
More details here.
"""

FULL_SKILL_MD = """\
---
name: serper-search
description: Google search via Serper.dev API
domain: research
triggers:
  - web search
  - google
  - find online
  - research
  - look up
frames:
  - task
  - debug
tools:
  - web_search
  - web_fetch
requires:
  - SERPER_API_KEY
source_url: https://clawhub.com/skills/serper
version: "1.0"
---

# Serper Search

## When to Use
Use this skill when the user asks you to search the web, look something up online,
or find information about a topic.

## How to Use
1. Call web_search with the query
2. Parse the results
3. Summarize findings
"""


class TestSkillParser:
    def setup_method(self):
        self.parser = SkillParser()

    def test_parse_minimal(self):
        manifest = self.parser.parse(MINIMAL_SKILL_MD)
        assert manifest.name == "test-skill"
        assert manifest.description == "A minimal test skill"
        assert manifest.domain == "testing"
        assert manifest.triggers == []
        assert manifest.frames == []
        assert manifest.tools == []
        assert manifest.requires == []
        assert manifest.source_url is None
        assert manifest.version is None

    def test_parse_full(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        assert manifest.name == "serper-search"
        assert manifest.description == "Google search via Serper.dev API"
        assert manifest.domain == "research"
        assert manifest.triggers == ["web search", "google", "find online", "research", "look up"]
        assert manifest.frames == ["task", "debug"]
        assert manifest.tools == ["web_search", "web_fetch"]
        assert manifest.requires == ["SERPER_API_KEY"]
        assert manifest.source_url == "https://clawhub.com/skills/serper"
        assert manifest.version == "1.0"

    def test_parse_first_section(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        assert "Use this skill when the user asks" in manifest.first_section
        # Should NOT contain the second H2 section
        assert "How to Use" not in manifest.first_section

    def test_parse_raw_content(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        assert "# Serper Search" in manifest.raw_content
        assert "---" not in manifest.raw_content  # frontmatter stripped

    def test_to_procedure_input_persists_full_body(self):
        # Fix: the FULL skill body (all sections) is stored in implementation_notes,
        # not just the first H2 section — multi-section skills no longer truncate
        # to a stub at import (decision 821e11c8).
        manifest = self.parser.parse(FULL_SKILL_MD)
        pi = self.parser.to_procedure_input(manifest)
        body = "\n".join(
            n for n in pi.implementation_notes
            if not n.startswith(("source:", "version:"))
        )
        assert "When to Use" in body
        assert "How to Use" in body            # the SECOND section now survives
        assert "Summarize findings" in body    # content from the last section
        # source metadata still recorded separately
        assert any(n.startswith("source:") for n in pi.implementation_notes)

    def test_parse_no_frontmatter_raises(self):
        with pytest.raises(ValueError, match="frontmatter"):
            self.parser.parse("# Just a heading\nNo frontmatter here.")

    def test_parse_missing_name_raises(self):
        md = "---\ndescription: no name\n---\nBody"
        with pytest.raises(ValueError, match="name"):
            self.parser.parse(md)

    def test_parse_missing_description_raises(self):
        md = "---\nname: test\n---\nBody"
        with pytest.raises(ValueError, match="description"):
            self.parser.parse(md)

    def test_parse_default_domain(self):
        md = "---\nname: test\ndescription: test skill\n---\nBody"
        manifest = self.parser.parse(md)
        assert manifest.domain == "general"

    def test_parse_source_hint(self):
        md = "---\nname: test\ndescription: test skill\n---\nBody"
        manifest = self.parser.parse(md, source_hint="https://example.com/skill.md")
        assert manifest.source_url == "https://example.com/skill.md"

    def test_parse_source_url_overrides_hint(self):
        manifest = self.parser.parse(FULL_SKILL_MD, source_hint="https://other.com")
        assert manifest.source_url == "https://clawhub.com/skills/serper"


# ---------------------------------------------------------------------------
# SkillParser.to_procedure_input()
# ---------------------------------------------------------------------------

class TestToProcedureInput:
    def setup_method(self):
        self.parser = SkillParser()

    def test_converts_to_procedure_input(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        proc = self.parser.to_procedure_input(manifest)

        assert proc.name == "serper-search"
        assert proc.domain == "research"
        assert proc.description == "Google search via Serper.dev API"
        assert proc.goals == ["web search", "google", "find online", "research", "look up"]
        assert proc.core_tools == ["web_search", "web_fetch"]
        assert proc.core_patterns == ["web search", "google", "find online", "research", "look up"]
        assert "research" in proc.core_concepts
        assert "requires:SERPER_API_KEY" in proc.core_concepts

    def test_tags_include_skill_and_frames(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        proc = self.parser.to_procedure_input(manifest)

        assert "skill" in proc.tags
        assert "task" in proc.tags
        assert "debug" in proc.tags

    def test_marketplace_tag_for_clawhub(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        proc = self.parser.to_procedure_input(manifest)
        assert "marketplace" in proc.tags

    def test_local_tag_for_local_skills(self):
        md = "---\nname: local-skill\ndescription: test\ndomain: general\n---\nBody"
        manifest = self.parser.parse(md)
        proc = self.parser.to_procedure_input(manifest)
        assert "local" in proc.tags
        assert "marketplace" not in proc.tags

    def test_implementation_notes_include_source(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        proc = self.parser.to_procedure_input(manifest)

        notes = proc.implementation_notes
        assert any("source:https://clawhub.com" in n for n in notes)
        assert any("version:1.0" in n for n in notes)

    def test_first_section_in_implementation_notes(self):
        manifest = self.parser.parse(FULL_SKILL_MD)
        proc = self.parser.to_procedure_input(manifest)
        assert any("Use this skill when" in n for n in proc.implementation_notes)


# ---------------------------------------------------------------------------
# learn_skill tool (unit test with mocked Heart)
# ---------------------------------------------------------------------------

class TestLearnSkillTool:
    """Test the learn_skill tool closure via create_nous_tools."""

    @pytest.fixture
    def mock_heart(self):
        """Create a minimal mock Heart."""
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4

        heart = MagicMock()
        heart.search_procedures = AsyncMock(return_value=[])
        heart.get_procedure_by_name = AsyncMock(return_value=None)

        mock_detail = MagicMock()
        mock_detail.id = uuid4()
        mock_detail.active = True
        heart.store_procedure = AsyncMock(return_value=mock_detail)
        heart.update_procedure_body = AsyncMock(return_value=mock_detail)
        heart.retire_procedure = AsyncMock()

        return heart

    @pytest.fixture
    def mock_brain(self):
        from unittest.mock import MagicMock
        return MagicMock()

    @pytest.fixture
    def mock_settings(self):
        from unittest.mock import MagicMock
        s = MagicMock()
        s.workspace_dir = "."
        return s

    @pytest.mark.asyncio
    async def test_learn_skill_inline(self, mock_brain, mock_heart, mock_settings):
        from nous.api.tools import create_nous_tools

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        learn_skill = tools["learn_skill"]

        result = await learn_skill(
            source="inline",
            content=FULL_SKILL_MD,
        )

        text = result["content"][0]["text"]
        assert "registered successfully" in text
        assert "serper-search" in text
        mock_heart.store_procedure.assert_called_once()

    @pytest.mark.asyncio
    async def test_learn_skill_inline_no_content(self, mock_brain, mock_heart, mock_settings):
        from nous.api.tools import create_nous_tools

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["learn_skill"](source="inline")

        text = result["content"][0]["text"]
        assert "required" in text.lower()

    @pytest.mark.asyncio
    async def test_learn_skill_invalid_markdown(self, mock_brain, mock_heart, mock_settings):
        from nous.api.tools import create_nous_tools

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["learn_skill"](source="inline", content="no frontmatter")

        text = result["content"][0]["text"]
        assert "Parse error" in text

    @pytest.mark.asyncio
    async def test_learn_skill_dedup_updates(self, mock_brain, mock_heart, mock_settings):
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4
        from nous.api.tools import create_nous_tools

        existing = MagicMock()
        existing.name = "serper-search"
        existing.id = uuid4()
        mock_heart.get_procedure_by_name = AsyncMock(return_value=existing)

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["learn_skill"](source="inline", content=FULL_SKILL_MD)

        text = result["content"][0]["text"]
        assert "updated successfully" in text
        # bug 9 fix: update in place (preserve counts) instead of retire+store
        mock_heart.update_procedure_body.assert_called_once()
        assert mock_heart.update_procedure_body.call_args.args[0] == existing.id
        mock_heart.retire_procedure.assert_not_called()
        mock_heart.store_procedure.assert_not_called()

    @pytest.mark.asyncio
    async def test_learn_skill_local_file_not_found(self, mock_brain, mock_heart, mock_settings):
        from nous.api.tools import create_nous_tools

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["learn_skill"](source="nonexistent/SKILL.md")

        text = result["content"][0]["text"]
        assert "not found" in text.lower()

    @pytest.mark.asyncio
    async def test_learn_skill_reads_a_file_of_the_workspace_only(
        self, mock_brain, mock_heart, mock_settings, tmp_path
    ):
        from nous.api.tools import create_nous_tools

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        mock_settings.workspace_dir = str(workspace)
        (workspace / "SKILL.md").write_text(FULL_SKILL_MD, encoding="utf-8")
        (tmp_path / "SKILL.md").write_text(FULL_SKILL_MD, encoding="utf-8")
        (workspace / "large.md").write_text(FULL_SKILL_MD + "x" * 1_048_576, encoding="utf-8")
        learn = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)["learn_skill"]
        for source, said in (
            (str(tmp_path / "SKILL.md"), "the workspace"),
            ("large.md", "over 1,048,576 bytes"),
            ("SKILL.md", "registered successfully"),
        ):
            assert said in (await learn(source=source))["content"][0]["text"]
        mock_heart.store_procedure.assert_called_once()


# ---------------------------------------------------------------------------
# ProcedureSummary description field
# ---------------------------------------------------------------------------

class TestProcedureSummaryDescription:
    def test_summary_has_description_field(self):
        from nous.heart.schemas import ProcedureSummary
        from uuid import uuid4

        summary = ProcedureSummary(
            id=uuid4(),
            name="test-skill",
            domain="general",
            activation_count=0,
            effectiveness=None,
            description="A test skill description",
        )
        assert summary.description == "A test skill description"

    def test_summary_description_defaults_none(self):
        from nous.heart.schemas import ProcedureSummary
        from uuid import uuid4

        summary = ProcedureSummary(
            id=uuid4(),
            name="test-skill",
            domain="general",
            activation_count=0,
            effectiveness=None,
        )
        assert summary.description is None


# ---------------------------------------------------------------------------
# Active filter in search_procedures
# ---------------------------------------------------------------------------

class TestGetProcedureByName:
    @pytest.mark.asyncio
    async def test_get_by_name_returns_none_when_not_found(self):
        from unittest.mock import AsyncMock, MagicMock
        from nous.heart.procedures import ProcedureManager

        db = MagicMock()
        mgr = ProcedureManager(db, embeddings=None, agent_id="test-agent")

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        result = await mgr._get_by_name("nonexistent", mock_session)
        assert result is None


class TestInlineProvenance:
    def test_inline_source_tag(self):
        parser = SkillParser()
        md = "---\nname: agent-skill\ndescription: created by agent\n---\nBody"
        manifest = parser.parse(md, source_hint="inline")
        proc = parser.to_procedure_input(manifest)

        assert "inline" in proc.tags
        assert "local" not in proc.tags
        assert any("source:inline" in n for n in proc.implementation_notes)

    def test_local_source_tag_unchanged(self):
        parser = SkillParser()
        md = "---\nname: local-skill\ndescription: from disk\n---\nBody"
        manifest = parser.parse(md)
        proc = parser.to_procedure_input(manifest)

        assert "local" in proc.tags
        assert "inline" not in proc.tags


class TestLenientParser:
    def setup_method(self):
        self.parser = SkillParser()

    def test_leading_whitespace_before_frontmatter(self):
        md = "\n\n---\nname: test\ndescription: test skill\n---\nBody"
        manifest = self.parser.parse(md)
        assert manifest.name == "test"
        assert len(manifest.warnings) > 0
        assert any("whitespace" in w for w in manifest.warnings)

    def test_fenced_yaml_block(self):
        md = "```yaml\nname: test\ndescription: test skill\n```\nBody"
        manifest = self.parser.parse(md)
        assert manifest.name == "test"
        assert len(manifest.warnings) > 0
        assert any("fenced" in w.lower() or "yaml" in w.lower() for w in manifest.warnings)

    def test_missing_closing_delimiter(self):
        md = "---\nname: test\ndescription: test skill\n\n## When to Use\nUse this."
        manifest = self.parser.parse(md)
        assert manifest.name == "test"
        assert len(manifest.warnings) > 0
        assert any("closing" in w.lower() or "---" in w for w in manifest.warnings)

    def test_strict_parse_no_warnings(self):
        md = "---\nname: test\ndescription: test skill\n---\nBody"
        manifest = self.parser.parse(md)
        assert manifest.warnings == []

    def test_lenient_still_requires_name(self):
        md = "\n---\ndescription: no name\n---\nBody"
        with pytest.raises(ValueError, match="name"):
            self.parser.parse(md)

    def test_lenient_still_requires_description(self):
        md = "\n---\nname: test\n---\nBody"
        with pytest.raises(ValueError, match="description"):
            self.parser.parse(md)


class TestRequiresValidation:
    @pytest.fixture
    def mock_heart(self):
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4
        heart = MagicMock()
        heart.search_procedures = AsyncMock(return_value=[])
        heart.get_procedure_by_name = AsyncMock(return_value=None)
        mock_detail = MagicMock()
        mock_detail.id = uuid4()
        mock_detail.active = False  # will be False for missing requires
        heart.store_procedure = AsyncMock(return_value=mock_detail)
        heart.retire_procedure = AsyncMock()
        return heart

    @pytest.fixture
    def mock_brain(self):
        from unittest.mock import MagicMock
        return MagicMock()

    @pytest.fixture
    def mock_settings(self):
        from unittest.mock import MagicMock
        s = MagicMock()
        s.workspace_dir = "."
        return s

    @pytest.mark.asyncio
    async def test_missing_requires_registers_inactive(self, mock_brain, mock_heart, mock_settings):
        import os
        from nous.api.tools import create_nous_tools

        os.environ.pop("SERPER_API_KEY", None)

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["learn_skill"](source="inline", content=FULL_SKILL_MD)

        text = result["content"][0]["text"]
        assert "inactive" in text.lower()
        assert "SERPER_API_KEY" in text

        # Verify store_procedure was called with active=False
        call_args = mock_heart.store_procedure.call_args
        proc_input = call_args[0][0]
        assert proc_input.active is False

    @pytest.mark.asyncio
    async def test_satisfied_requires_registers_active(self, mock_brain, mock_heart, mock_settings):
        import os
        from unittest.mock import MagicMock
        from uuid import uuid4
        from nous.api.tools import create_nous_tools

        os.environ["SERPER_API_KEY"] = "test-key"
        try:
            # Override mock to return active=True
            active_detail = MagicMock()
            active_detail.id = uuid4()
            active_detail.active = True
            mock_heart.store_procedure.return_value = active_detail

            tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
            result = await tools["learn_skill"](source="inline", content=FULL_SKILL_MD)

            text = result["content"][0]["text"]
            assert "active" in text.lower()
            assert "inactive" not in text.lower()
        finally:
            os.environ.pop("SERPER_API_KEY", None)

    @pytest.mark.asyncio
    async def test_no_requires_registers_active(self, mock_brain, mock_heart, mock_settings):
        from unittest.mock import MagicMock
        from uuid import uuid4
        from nous.api.tools import create_nous_tools

        # Use skill markdown without requires
        md = "---\nname: simple-skill\ndescription: no deps\n---\nBody"

        active_detail = MagicMock()
        active_detail.id = uuid4()
        active_detail.active = True
        mock_heart.store_procedure.return_value = active_detail

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["learn_skill"](source="inline", content=md)

        text = result["content"][0]["text"]
        assert "active" in text.lower()
        assert "inactive" not in text.lower()


class TestBootstrapReactivation:
    @pytest.mark.asyncio
    async def test_reactivate_skill_with_satisfied_requires(self):
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4
        from nous.skills.bootstrap import reactivate_skills
        import os

        heart = MagicMock()

        inactive_proc = MagicMock()
        inactive_proc.id = uuid4()
        inactive_proc.name = "serper-search"
        inactive_proc.active = False
        inactive_proc.core_concepts = ["research", "requires:SERPER_API_KEY"]
        inactive_proc.tags = ["skill"]

        heart.list_inactive_skill_procedures = AsyncMock(return_value=[inactive_proc])
        heart.reactivate_procedure = AsyncMock()

        os.environ["SERPER_API_KEY"] = "test-key"
        try:
            count = await reactivate_skills(heart)
            assert count == 1
            heart.reactivate_procedure.assert_called_once()
        finally:
            os.environ.pop("SERPER_API_KEY", None)

    @pytest.mark.asyncio
    async def test_no_reactivation_when_requires_still_missing(self):
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4
        from nous.skills.bootstrap import reactivate_skills
        import os

        heart = MagicMock()

        inactive_proc = MagicMock()
        inactive_proc.id = uuid4()
        inactive_proc.name = "missing-deps"
        inactive_proc.core_concepts = ["general", "requires:NONEXISTENT_API_KEY"]
        inactive_proc.tags = ["skill"]

        heart.list_inactive_skill_procedures = AsyncMock(return_value=[inactive_proc])
        heart.reactivate_procedure = AsyncMock()

        os.environ.pop("NONEXISTENT_API_KEY", None)

        count = await reactivate_skills(heart)
        assert count == 0
        heart.reactivate_procedure.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_inactive_skills_returns_zero(self):
        from unittest.mock import AsyncMock, MagicMock
        from nous.skills.bootstrap import reactivate_skills

        heart = MagicMock()
        heart.list_inactive_skill_procedures = AsyncMock(return_value=[])

        count = await reactivate_skills(heart)
        assert count == 0


class TestLearnSkillWarnings:
    @pytest.fixture
    def mock_heart(self):
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4
        heart = MagicMock()
        heart.search_procedures = AsyncMock(return_value=[])
        heart.get_procedure_by_name = AsyncMock(return_value=None)
        mock_detail = MagicMock()
        mock_detail.id = uuid4()
        mock_detail.active = True
        heart.store_procedure = AsyncMock(return_value=mock_detail)
        heart.retire_procedure = AsyncMock()
        return heart

    @pytest.fixture
    def mock_brain(self):
        from unittest.mock import MagicMock
        return MagicMock()

    @pytest.fixture
    def mock_settings(self):
        from unittest.mock import MagicMock
        s = MagicMock()
        s.workspace_dir = "."
        return s

    @pytest.mark.asyncio
    async def test_warnings_included_in_response(self, mock_brain, mock_heart, mock_settings):
        from nous.api.tools import create_nous_tools

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)

        # Markdown with leading whitespace triggers lenient parse + warning
        md = "\n\n---\nname: test-warn\ndescription: test warnings\n---\nBody"
        result = await tools["learn_skill"](source="inline", content=md)

        text = result["content"][0]["text"]
        assert "registered successfully" in text
        assert "warning" in text.lower() or "Warning" in text

    @pytest.mark.asyncio
    async def test_no_warnings_for_clean_markdown(self, mock_brain, mock_heart, mock_settings):
        from nous.api.tools import create_nous_tools

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)

        md = "---\nname: clean-skill\ndescription: no issues\n---\nBody"
        result = await tools["learn_skill"](source="inline", content=md)

        text = result["content"][0]["text"]
        assert "registered successfully" in text
        assert "Warning" not in text


class TestActiveFilter:
    @pytest.mark.asyncio
    async def test_search_passes_active_filter_to_hybrid_search(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        from nous.heart.procedures import ProcedureManager

        db = MagicMock()
        mgr = ProcedureManager(db, embeddings=None, agent_id="test-agent")
        mock_session = MagicMock()

        with patch("nous.heart.procedures.hybrid_search", new_callable=AsyncMock) as mock_hs:
            mock_hs.return_value = []
            await mgr._search("test query", 10, None, None, mock_session)

            _, kwargs = mock_hs.call_args
            assert "active" in kwargs.get("extra_where", "")


class TestGetProcedureTool:
    @pytest.fixture
    def mock_heart(self):
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4

        heart = MagicMock()
        heart.search_procedures = AsyncMock(return_value=[])
        heart.get_procedure_by_name = AsyncMock(return_value=None)

        mock_detail = MagicMock()
        mock_detail.id = uuid4()
        mock_detail.name = "serper-search"
        mock_detail.domain = "research"
        mock_detail.description = "Google search via Serper.dev API"
        mock_detail.goals = ["web search", "google"]
        mock_detail.core_tools = ["web_search", "web_fetch"]
        mock_detail.implementation_notes = ["source:https://clawhub.com/skills/serper", "Use this skill when searching"]
        mock_detail.activation_count = 3
        mock_detail.active = True
        mock_detail.effectiveness = 0.8
        heart.get_procedure = AsyncMock(return_value=mock_detail)
        heart.store_procedure = AsyncMock(return_value=mock_detail)
        heart.update_procedure_body = AsyncMock(return_value=mock_detail)
        heart.retire_procedure = AsyncMock()

        return heart

    @pytest.fixture
    def mock_brain(self):
        from unittest.mock import MagicMock
        return MagicMock()

    @pytest.fixture
    def mock_settings(self):
        from unittest.mock import MagicMock
        s = MagicMock()
        s.workspace_dir = "."
        return s

    @pytest.mark.asyncio
    async def test_get_procedure_returns_full_details(self, mock_brain, mock_heart, mock_settings):
        from nous.api.tools import create_nous_tools

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        proc_id = str(mock_heart.get_procedure.return_value.id)
        result = await tools["get_procedure"](procedure_id=proc_id)

        text = result["content"][0]["text"]
        assert "serper-search" in text
        assert "Google search via Serper.dev API" in text
        assert "web search" in text
        assert "web_search" in text
        assert "Use this skill when searching" in text
        assert "active" in text.lower()

    @pytest.mark.asyncio
    async def test_get_procedure_not_found(self, mock_brain, mock_heart, mock_settings):
        from unittest.mock import AsyncMock
        from nous.api.tools import create_nous_tools

        # F079 catalog-first: a well-formed UUID with no match (heart.get_procedure raises
        # ValueError) returns the unified not-found reply, not an "Error:" string.
        mock_heart.get_procedure = AsyncMock(side_effect=ValueError("Procedure xyz not found"))

        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["get_procedure"](procedure_id="00000000-0000-0000-0000-000000000000")

        text = result["content"][0]["text"]
        assert "No procedure found" in text

    @pytest.mark.asyncio
    async def test_get_procedure_invalid_uuid(self, mock_brain, mock_heart, mock_settings):
        # F079 catalog-first: a non-UUID string is now treated as a procedure NAME
        # (catalog lists names) and resolved via get_procedure_by_name; a miss returns the
        # unified not-found reply rather than an "Error: invalid UUID".
        from unittest.mock import AsyncMock
        from nous.api.tools import create_nous_tools

        mock_heart.get_procedure_by_name = AsyncMock(return_value=None)
        tools = create_nous_tools(mock_brain, mock_heart, settings=mock_settings)
        result = await tools["get_procedure"](procedure_id="not-a-uuid")

        text = result["content"][0]["text"]
        assert "No procedure found" in text


# ---------------------------------------------------------------------------
# F110 PR 6: the builtin spec skill (nous/skills/builtin/spec-writing/SKILL.md)
# ---------------------------------------------------------------------------

BUILTIN_SPEC_SKILL = Path(__file__).resolve().parents[1] / "nous" / "skills" / "builtin" / "spec-writing" / "SKILL.md"


def test_builtin_spec_skill_parses():
    parser = SkillParser()
    manifest = parser.parse(BUILTIN_SPEC_SKILL.read_text(encoding="utf-8"))
    assert manifest.name == "spec-writing-verify"
    # The critic's catalog and the procedure recall find the skill by these words.
    for word in ("spec", "design note", "plan", "proposal", "review"):
        assert word in manifest.description
    assert manifest.domain == "general"
    assert manifest.requires == []  # reactivate_skills only re-enables a skill with requires
    assert manifest.warnings == []
    assert [line.split(".")[0] for line in manifest.raw_content.splitlines()] == ["1", "2", "3", "4", "5"]
    proc = parser.to_procedure_input(manifest)
    assert proc.tags == ["skill", "local"]
    assert proc.core_concepts == ["general"]
    assert not any(c.startswith("requires:") for c in proc.core_concepts)
