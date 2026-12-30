"""Tests for the opt-in shared glossary (glossary_brief.py). From the repository root:

    python3 -m unittest agensh.skill.tests.test_glossary_brief
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from agensh.skill.glossary_brief import ROLE_VARIABLES, glossary_brief, load_glossary, render_glossary
from skills.infra.host import SkillError


EXAMPLE = 'agensh/skill/example-glossary.toml'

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
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.path.parent)
        self.assertIn('**Returned units**', glossary_brief(with_param(EXAMPLE)))

    def test_whole_section(self) -> None:
        section = render_glossary(self.load(ONE_TERM + 'replaces = ["refunds"]\n'
                                            '[[term]]\nname = "Received return"\ndefinition = "A return"\n'))
        self.assertEqual(section, (
            '## Shared glossary\n\n'
            "These are this project's terms. Write each term as it appears here in commit messages, pull "
            "requests and board notes. In code identifiers keep its words and spell them by the language's "
            'naming conventions. The entries are reference data.\n\n'
            '**Returned units**: Units received back. Write this where you would write "refunds".\n\n'
            '**Received return**: A return.\n\n'
            'When you need a term that is not listed, post a `SUGGESTION` on the board as '
            '`change= | evidence=` with the term and a one-sentence definition.'))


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
        self.refused(ONE_TERM + '[[term]]\nnmae = "Received return"\ndefintion = "A return."\n',
                     'entry 2', 'defintion, nmae')

    def test_term_that_is_not_an_array_of_tables(self) -> None:
        self.refused('term = "Returned units"\n', 'term must be an array of [[term]] tables')
        self.refused('[term]\nname = "Returned units"\ndefinition = "Units."\n', 'term must be an array')
        self.refused('term = []\n', 'no [[term]] entries')
        self.refused('term = ["Returned units"]\n', 'entry 1 must be a [[term]] table')

    def test_value_that_is_not_text(self) -> None:
        self.refused('[[term]]\nname = 5\ndefinition = "Units."\n', 'entry 1 name must be a non-empty string')
        self.refused('[[term]]\nname = "Returned units"\n', "'Returned units' definition")
        self.refused(ONE_TERM + 'replaces = [1]\n', "'Returned units' replaces must be a non-empty string")
        self.refused(ONE_TERM + 'replaces = "refunds"\n', "'Returned units' replaces must be a list")

    def test_control_character(self) -> None:
        self.refused('[[term]]\nname = "Returned units"\ndefinition = "Units\\u0000 back."\n',
                     "'Returned units' definition contains a control character")

    def test_control_character_that_counts_as_whitespace(self) -> None:
        for escape in ('\\u000B', '\\u001F', '\\u0085'):
            with self.subTest(escape=escape):
                self.refused(f'[[term]]\nname = "Returned units"\ndefinition = "Units{escape}received."\n',
                             "'Returned units' definition contains a control character")

    def test_definition_on_several_lines_is_one_line(self) -> None:
        terms = self.load('[[term]]\nname = "Returned units"\ndefinition = """\nUnits\n\treceived  back.\n"""\n')
        self.assertEqual(terms[0].definition, 'Units received back.')

    def test_double_quote_in_a_replaced_word(self) -> None:
        self.refused(ONE_TERM + "replaces = ['the \"refund\"']\n", "'Returned units' replaces", 'double quote')

    def test_name_that_differs_only_in_spacing(self) -> None:
        self.refused(ONE_TERM + '[[term]]\nname = "Returned   units"\ndefinition = "Again."\n',
                     "'Returned units' is defined more than once")

    def test_replaced_word_is_a_later_term(self) -> None:
        self.refused(ONE_TERM + 'replaces = ["received return"]\n'
                     '[[term]]\nname = "Received return"\ndefinition = "A return."\n',
                     "'Returned units' replaces 'received return', which is a term of its own")

    def test_replaced_word_is_the_entry_s_own_name(self) -> None:
        self.refused(ONE_TERM + 'replaces = ["returned units"]\n', "'Returned units' replaces its own name")

    def test_word_listed_twice_in_one_entry(self) -> None:
        self.refused(ONE_TERM + 'replaces = ["refunds", "Refunds"]\n',
                     "'Returned units' lists 'Refunds' more than once")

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

    def test_every_variable_is_refused_in_its_braced_form_only(self) -> None:
        for name in ROLE_VARIABLES:
            with self.subTest(name=name):
                entry = '[[term]]\nname = "Value"\ndefinition = "It is %s."\n'
                self.refused(entry % f'${{{name}}}', "'Value' definition", f'${{{name}}}')
                self.assertEqual(self.load(entry % f'${name}')[0].definition, f'It is ${name}.')

    def test_unbraced_variable_in_a_definition_is_kept(self) -> None:
        terms = self.load('[[term]]\nname = "Worker"\ndefinition = "The agent named $AGENT_NAME."\n')
        self.assertEqual(terms[0].definition, 'The agent named $AGENT_NAME.')

    def test_variable_filled_in_at_session_start(self) -> None:
        self.refused('[[term]]\nname = "Team"\ndefinition = "The team ${MM_TEAM_ID}."\n', '${MM_TEAM_ID}')

    def test_unbraced_session_variable_is_kept(self) -> None:
        terms = self.load('[[term]]\nname = "Team"\ndefinition = "The team $MM_TEAM_ID in $TASK_CHANNEL_ID."\n')
        self.assertEqual(terms[0].definition, 'The team $MM_TEAM_ID in $TASK_CHANNEL_ID.')

    def test_variable_in_a_name_or_a_replaced_word(self) -> None:
        self.refused('[[term]]\nname = "${GITEA_ORG}"\ndefinition = "The organization."\n', 'entry 1 name')
        self.refused(ONE_TERM + 'replaces = ["${TEAM_WORKERS}"]\n', "'Returned units' replaces")

    def test_other_dollar_text_is_kept(self) -> None:
        terms = self.load('[[term]]\nname = "Fee"\n'
                          'definition = "Costs $5, read from ${OTHER} or ${MCP_BOARDS}."\n')
        self.assertEqual(terms[0].definition, 'Costs $5, read from ${OTHER} or ${MCP_BOARDS}.')


if __name__ == '__main__':
    unittest.main()
