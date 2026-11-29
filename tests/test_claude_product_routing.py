from __future__ import annotations

import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLAUDE_RULES = PROJECT_ROOT / "CLAUDE.md"
CLAUDE_SKILL = (
    PROJECT_ROOT / ".claude" / "skills" / "resolve-agent-editor" / "SKILL.md"
)
PROFILES = (
    PROJECT_ROOT
    / ".agents"
    / "skills"
    / "resolve-agent-editor"
    / "references"
    / "profiles.md"
)
CANONICAL_SKILL = PROJECT_ROOT / ".agents" / "skills" / "resolve-agent-editor" / "SKILL.md"
README_DOC = PROJECT_ROOT / "README.md"
USER_GUIDE_DOC = PROJECT_ROOT / "项目通用使用指南.md"

FOUR_ENTRIES = ("create", "discover", "remake", "hybrid")
PRODUCTION_PROFILES = ("story_montage", "talking_head", "clip_factory")
PLANNING_ONLY_PROFILES = (
    "podcast_repurpose",
    "source_plus_support",
    "localization",
    "screen_demo",
    "explainer_animation",
)
OLD_TWO_CHOICE_FRAGMENTS = (
    "present exactly two workflow choices",
    "1. `基于目录素材剪辑`",
    "2. `仅建立素材语义索引`",
    "After the user chooses a mode, ask for the input directory",
    "For both modes, build or update the index",
    "For mode 1",
)


def normalized(text: str) -> str:
    return " ".join(text.split())


class ClaudeProductRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.claude_rules = CLAUDE_RULES.read_text(encoding="utf-8")
        self.claude_skill = CLAUDE_SKILL.read_text(encoding="utf-8")
        self.profiles = PROFILES.read_text(encoding="utf-8")
        self.canonical = CANONICAL_SKILL.read_text(encoding="utf-8")

    def test_old_two_choice_default_routing_is_gone(self) -> None:
        flat = normalized(self.claude_rules)
        for fragment in OLD_TWO_CHOICE_FRAGMENTS:
            self.assertNotIn(fragment, flat)

    def test_four_montage_entries_are_documented(self) -> None:
        for entry in FOUR_ENTRIES:
            self.assertIn(f"- `{entry}`", self.claude_rules)
            self.assertIn(entry, self.claude_skill)
        self.assertIn("four Montage Agent entries", self.claude_rules)

    def test_no_silent_mode_or_profile_change(self) -> None:
        self.assertIn("Do not silently change mode", self.claude_rules)
        self.assertIn("Do not silently change mode", self.canonical)

    def test_only_three_production_open_profiles(self) -> None:
        for profile in PRODUCTION_PROFILES:
            self.assertIn(profile, self.claude_rules)
            self.assertIn(profile, self.claude_skill)
            self.assertIn(f"- `{profile}`", self.profiles)
        for profile in PLANNING_ONLY_PROFILES:
            self.assertIn(f"- `{profile}`", self.profiles)
        for text in (self.claude_rules, self.claude_skill, self.profiles):
            self.assertIn("production-open", text)
            self.assertIn("planning-only/future", text)
        self.assertIn(
            "production execution must never be promised", self.profiles
        )

    def test_windows_read_only_and_mac_primary_edit_side(self) -> None:
        for text in (self.claude_rules, self.claude_skill):
            self.assertIn("read-only producer of semantic evidence", text)
        self.assertIn("primary editing side", normalized(self.claude_rules))
        self.assertIn("Do not rebuild or mutate this database on the Mac", self.claude_rules)

    def test_local_index_is_explicit_maintenance_not_default_entry(self) -> None:
        flat = normalized(self.claude_rules)
        self.assertIn(
            "When the user explicitly asks to build or maintain a local semantic index",
            flat,
        )
        self.assertIn(
            "not a default entry for ambiguous editing requests", flat
        )

    def test_qwen_gemma_and_cloud_safety_requirements_are_retained(self) -> None:
        flat = normalized(self.claude_rules)
        for fragment in (
            "mlx-community/Qwen3.5-9B-MLX-4bit",
            "mlx-community/gemma-4-12B-it-4bit",
            "Never send media to DaVinci Cloud",
        ):
            self.assertIn(fragment, flat)

    def test_canonical_skill_remains_the_routing_authority(self) -> None:
        for entry in FOUR_ENTRIES:
            self.assertIn(f"- `{entry}`", self.canonical)
        self.assertIn("Windows as a read-only producer", self.canonical)
        self.assertIn("Resolve as the\nonly production timeline", self.canonical)

    def test_four_entries_have_exact_typed_engine_routes(self) -> None:
        for text in (self.claude_rules, self.canonical):
            for tool in (
                "montage_create_idea_run",
                "montage_list_discover_directions",
                "montage_create_discover_run",
                "montage_create_reference_run",
            ):
                self.assertIn(tool, text)
            self.assertIn('mode="remake"', text)
            self.assertIn('mode="hybrid"', text)
            self.assertIn("await_approval:intake", text)
            self.assertIn("cross-run", text)

    def test_user_documents_have_no_legacy_two_choice_routing(self) -> None:
        for path in (README_DOC,):
            text = normalized(path.read_text(encoding="utf-8"))
            for fragment in (
                "基于目录素材剪辑",
                "仅建立素材语义索引",
                "只显示两个选项",
            ):
                self.assertNotIn(fragment, text)
            for label in (
                "创建剪辑（create）",
                "素材发现（discover）",
                "参考复刻（remake）",
                "混合剪辑（hybrid）",
            ):
                self.assertIn(label, text, path)
            for profile in PRODUCTION_PROFILES:
                self.assertIn(profile, text, path)
            self.assertIn("Windows 只读索引提供语义证据", text, path)
            self.assertIn("Mac 是主剪辑端", text, path)
            self.assertIn("显式要求维护本地语义索引", text, path)


if __name__ == "__main__":
    unittest.main()
