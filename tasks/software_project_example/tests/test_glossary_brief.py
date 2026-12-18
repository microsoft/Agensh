"""Tests for the opt-in shared glossary (glossary_brief.py). From the repository root:

    python3 -m unittest tasks.software_project_example.tests.test_glossary_brief
"""

from __future__ import annotations

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from skills.infra.host import SkillError
from tasks.software_project_example.glossary_brief import glossary_brief, load_glossary, render_glossary


EXAMPLE = 'tasks/software_project_example/example-glossary.toml'

ONE_TERM = '''
[[term]]
name = "Returned units"
definition = "Units received back."
'''


def with_param(value: str) -> SimpleNamespace:
    """What the brief reads from a config: its `glossary` param."""
    return SimpleNamespace(get=lambda name, default=None: value if name == 'glossary' else default)


class GlossaryFile(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'glossary.toml'

    def load(self, text: str) -> list:
        self.path.write_text(text, encoding='utf-8')
        return load_glossary(self.path)

    def refused(self, text: str, *expected: str) -> None:
        with self.assertRaises(SkillError) as raised:
            self.load(text)
        for part in expected:
            self.assertIn(part, str(raised.exception))


class Rendering(GlossaryFile):
    def test_example_renders_each_term_and_the_words_it_replaces(self) -> None:
        section = render_glossary(load_glossary(EXAMPLE))
        self.assertTrue(section.startswith('## Shared glossary\n'))
        self.assertIn('**Returned units**: The quantity in returns.received_units', section)
        self.assertIn('Write this where you would write "returned items" or "refunds".', section)
        self.assertIn('**Received return**: A return whose status is received. '
                      'Write this where you would write "completed return".', section)
        self.assertIn('**In-transit return**:', section)
        self.assertIn('post a `SUGGESTION` on the board', section)

    def test_term_without_replaced_words_has_no_replacement_sentence(self) -> None:
        section = render_glossary(self.load(ONE_TERM))
        self.assertIn('**Returned units**: Units received back.\n', section)
        self.assertNotIn('Write this where', section)

    def test_three_replaced_words_are_listed_with_commas(self) -> None:
        section = render_glossary(self.load(ONE_TERM + 'replaces = ["a", "b", "c"]\n'))
        self.assertIn('Write this where you would write "a", "b" or "c".', section)

    def test_definition_over_several_lines_becomes_one_line(self) -> None:
        terms = self.load('[[term]]\nname = "Returned units"\ndefinition = """\nUnits\n  received back.\n"""\n')
        self.assertEqual(terms[0].definition, 'Units received back.')


class Brief(GlossaryFile):
    def test_empty_param_adds_nothing(self) -> None:
        self.assertIsNone(glossary_brief(with_param('')))

    def test_param_names_the_file_to_render(self) -> None:
        self.path.write_text(ONE_TERM, encoding='utf-8')
        self.assertIn('**Returned units**', glossary_brief(with_param(str(self.path))))

    def test_relative_path_is_taken_from_the_repository_root(self) -> None:
        self.assertIn('**Returned units**', glossary_brief(with_param(EXAMPLE)))


class Refusals(GlossaryFile):
    def test_missing_file(self) -> None:
        with self.assertRaises(SkillError) as raised:
            load_glossary(self.path)
        self.assertIn(str(self.path), str(raised.exception))

    def test_invalid_toml(self) -> None:
        self.refused('[[term]\nname = ', 'could not read')

    def test_no_entries(self) -> None:
        self.refused('', 'no [[term]] entries')

    def test_unknown_top_level_key(self) -> None:
        self.refused(ONE_TERM + '[extra]\nkey = 1\n', 'unknown key(s) extra')

    def test_unknown_entry_key_names_the_entry(self) -> None:
        self.refused('[[term]]\nname = "Returned units"\ndefintion = "Units received back."\n',
                     "'Returned units'", 'defintion')

    def test_empty_name(self) -> None:
        self.refused('[[term]]\nname = " "\ndefinition = "Units received back."\n', 'entry 1 name')

    def test_empty_definition_names_the_entry(self) -> None:
        self.refused('[[term]]\nname = "Returned units"\ndefinition = ""\n', "'Returned units' definition")

    def test_replaces_must_be_a_list(self) -> None:
        self.refused(ONE_TERM + 'replaces = "refunds"\n', "'Returned units' replaces must be a list")

    def test_same_name_twice_whatever_its_case(self) -> None:
        self.refused(ONE_TERM + '[[term]]\nname = "returned UNITS"\ndefinition = "Again."\n',
                     "'returned UNITS' is defined more than once")

    def test_replaced_word_that_is_another_term(self) -> None:
        self.refused(ONE_TERM + '[[term]]\nname = "Received return"\ndefinition = "A return."\n'
                     'replaces = ["returned units"]\n',
                     "'Received return' replaces 'returned units', which is a term of its own")

    def test_word_replaced_by_two_terms(self) -> None:
        self.refused(ONE_TERM + 'replaces = ["refunds"]\n'
                     '[[term]]\nname = "Received return"\ndefinition = "A return."\nreplaces = ["Refunds"]\n',
                     "'Refunds' is replaced by both 'Returned units' and 'Received return'")


class RoleVariables(GlossaryFile):
    """A worker's start fills these in wherever they stand in the role, so a glossary may not hold them."""

    def test_braced_variable_in_a_definition(self) -> None:
        self.refused('[[term]]\nname = "Board"\ndefinition = "Call ${MCP_BOARD}board_write."\n',
                     "'Board' definition", '${MCP_BOARD}')

    def test_unbraced_variable_in_a_definition(self) -> None:
        self.refused('[[term]]\nname = "Worker"\ndefinition = "The agent named $AGENT_NAME."\n', '$AGENT_NAME')

    def test_variable_filled_in_at_session_start(self) -> None:
        self.refused('[[term]]\nname = "Team"\ndefinition = "The team ${MM_TEAM_ID}."\n', '${MM_TEAM_ID}')

    def test_unbraced_session_variable_is_kept(self) -> None:
        terms = self.load('[[term]]\nname = "Team"\ndefinition = "The team $MM_TEAM_ID in $TASK_CHANNEL_ID."\n')
        self.assertEqual(terms[0].definition, 'The team $MM_TEAM_ID in $TASK_CHANNEL_ID.')

    def test_variable_in_a_name_or_a_replaced_word(self) -> None:
        self.refused('[[term]]\nname = "${GITEA_ORG}"\ndefinition = "The organization."\n', 'entry 1 name')
        self.refused(ONE_TERM + 'replaces = ["$TEAM_WORKERS"]\n', "'Returned units' replaces")

    def test_other_dollar_text_is_kept(self) -> None:
        terms = self.load('[[term]]\nname = "Fee"\n'
                          'definition = "Costs $5, read from ${OTHER} or $MCP_BOARDS."\n')
        self.assertEqual(terms[0].definition, 'Costs $5, read from ${OTHER} or $MCP_BOARDS.')


if __name__ == '__main__':
    unittest.main()
