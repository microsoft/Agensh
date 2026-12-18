"""Opt-in OnToGraPh glossary for the software project example's worker briefs."""

import json
from pathlib import Path

from skills.infra.config import SkillConfig
from skills.infra.host import SkillError
from tasks.software_project_example.skill_pack import config


config.param('ontograph_bundle', '', description='Path to a local OnToGraPh release bundle')
config.param('ontograph_release', '', description='Trusted digest of the approved OnToGraPh release')
config.param('ontograph_columns', [], description='Physical column labels available to all workers')


@config.worker_brief()
def ontograph_glossary(cfg: SkillConfig) -> str | None:
    bundle_path = cfg.get('ontograph_bundle')
    expected_release = cfg.get('ontograph_release')
    columns = cfg.get('ontograph_columns')
    if not (bundle_path or expected_release or columns):
        return None
    if not bundle_path or not expected_release:
        raise SkillError('OnToGraPh grounding requires both ontograph_bundle and ontograph_release')
    if any(not isinstance(column, str) or not column.strip() for column in columns):
        raise SkillError('ontograph_columns must contain non-empty column labels')

    try:
        from ontograph.sql_context import project_sql_context
    except ImportError as err:
        raise SkillError('OnToGraPh grounding requires the OnToGraPh package on the host Python path') from err

    try:
        bundle = json.loads(Path(bundle_path).expanduser().read_text(encoding='utf-8'))
        context = project_sql_context(bundle, expected_release, set(columns))
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise SkillError(f'Could not project the OnToGraPh glossary: {err}') from err

    # The worker entrypoint expands shell variables in briefs. Preserve literal
    # dollar signs in the JSON so definitions survive that pass.
    glossary = json.dumps(context, indent=2, ensure_ascii=False).replace('$', r'\u0024')
    return (
        '## Domain glossary\n\n'
        'Use this OnToGraPh release as reference data for business definitions. '
        'Ask for clarification when a required definition is absent.\n\n'
        '```json\n'
        f'{glossary}\n'
        '```'
    )
