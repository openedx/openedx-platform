"""
Check what a learner can still do, and has already done, in a list of subsections.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from opaque_keys.edx.keys import CourseKey, UsageKey

from lms.djangoapps.course_blocks.api import get_course_blocks
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.grades.transformer import GradesTransformer
from openedx.core.djangoapps.content.block_structure.block_structure import BlockStructureBlockData
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from xmodule.modulestore.django import modulestore


@dataclass(frozen=True)
class SubsectionSubmissionState:
    """
    What a learner can still do, and has already done, in one subsection.

    Each field is ``True``, ``False``, or ``None`` when the answer is unknown, so
    compare with ``is True`` and ``is False`` instead of by truthiness.

    .. attribute:: accepts_learner_work

        At least one counting component lets the learner do graded work now.

    .. attribute:: attempted

        The learner has submitted to, or been scored on, at least one counting
        component, or has started an exam attempt.

    .. attribute:: all_learner_work_done

        The learner has done all of their own work on every counting component.

    .. attribute:: all_scored

        Every counting component has a score for the learner.
    """

    accepts_learner_work: bool | None
    attempted: bool | None
    all_learner_work_done: bool | None
    all_scored: bool | None


@dataclass(frozen=True)
class _ComponentFacts:
    """
    The same four answers for a single counting component.
    """

    accepts_work: bool | None
    attempted: bool | None
    work_done: bool | None
    scored: bool | None


_UNKNOWN_FACTS = _ComponentFacts(accepts_work=None, attempted=None, work_done=None, scored=None)


@dataclass(frozen=True)
class _CallData:
    """
    Everything the per-component rules read, loaded once per call.
    """

    course_key: CourseKey
    now: datetime
    # The learner's view of the course.
    block_structure: BlockStructureBlockData
    course_start: datetime | None = None
    course_end: datetime | None = None
    # The learner's StudentModule row for each counting component that has one.
    student_modules: dict[UsageKey, StudentModule] = field(default_factory=dict)
    # Settings the block structure does not collect, keyed by block.
    settings: dict[UsageKey, dict] = field(default_factory=dict)


def _any(values: Iterable[bool | None]) -> bool | None:
    """
    Return whether any value is true, or ``None`` when an unknown value could decide it.
    """
    values = list(values)
    if any(value is True for value in values):
        return True
    if any(value is None for value in values):
        return None
    return False


def _all(values: Iterable[bool | None]) -> bool | None:
    """
    Return whether every value is true, or ``None`` when an unknown value could decide it.
    """
    values = list(values)
    if any(value is False for value in values):
        return False
    if any(value is None for value in values):
        return None
    return True


def _combine(facts: list[_ComponentFacts]) -> SubsectionSubmissionState:
    """
    Combine the facts of a subsection's counting components into its answers.
    """
    return SubsectionSubmissionState(
        accepts_learner_work=_any(fact.accepts_work for fact in facts),
        attempted=_any(fact.attempted for fact in facts),
        all_learner_work_done=_all(fact.work_done for fact in facts),
        all_scored=_all(fact.scored for fact in facts),
    )


def _counting_components(block_structure: BlockStructureBlockData, subsection_key: UsageKey) -> list[UsageKey]:
    """
    Return the subsection's components that are scored, worth points, and visible to the learner.
    """
    if subsection_key.block_type != 'sequential' or subsection_key not in block_structure:
        return []
    components = []
    for block_key in block_structure.post_order_traversal(start_node=subsection_key):
        if not block_structure.get_xblock_field(block_key, 'has_score'):
            continue
        if block_structure.get_xblock_field(block_key, 'weight') == 0:
            continue
        if not block_structure.get_transformer_block_field(block_key, GradesTransformer, 'max_score'):
            continue
        components.append(block_key)
    return components


def _load_settings(course_key: CourseKey, components_by_subsection: dict[UsageKey, list[UsageKey]]) -> dict:
    """
    Read the settings the block structure does not collect, without binding any block to a user.
    """
    store = modulestore()
    settings = {}
    with store.bulk_operations(course_key, emit_signals=False):
        for subsection_key, components in components_by_subsection.items():
            if not components:
                continue
            settings[subsection_key] = {'graceperiod': store.get_item(subsection_key).graceperiod}
            for component_key in components:
                if component_key.block_type == 'problem':
                    settings[component_key] = {'max_attempts': store.get_item(component_key).max_attempts}
    return settings


def _load_call_data(
    user,
    course_key: CourseKey,
    block_structure: BlockStructureBlockData,
    components_by_subsection: dict[UsageKey, list[UsageKey]],
    now: datetime,
) -> _CallData:
    """
    Load the learner's state for every counting component, with one query per model.
    """
    all_components = [key for components in components_by_subsection.values() for key in components]
    student_modules = {}
    if all_components:
        rows = StudentModule.objects.filter(student=user, course_id=course_key, module_state_key__in=all_components)
        student_modules = {row.module_state_key.map_into_course(course_key): row for row in rows}
    overview = CourseOverview.objects.filter(id=course_key).values('start', 'end').first() or {}
    return _CallData(
        course_key=course_key,
        now=now,
        block_structure=block_structure,
        course_start=overview.get('start'),
        course_end=overview.get('end'),
        student_modules=student_modules,
        settings=_load_settings(course_key, components_by_subsection),
    )


def _close_date(subsection_key: UsageKey, data: _CallData) -> datetime | None:
    """
    Return when the subsection's problems close for the learner, or ``None`` when they never do.

    This is the learner's due date for the subsection, or the course end when it
    has none, plus the grace period.
    """
    close_date = data.block_structure.get_xblock_field(subsection_key, 'due') or data.course_end
    if close_date is None:
        return None
    graceperiod = data.settings[subsection_key]['graceperiod']
    return close_date + graceperiod if graceperiod else close_date


def _problem_facts(component_key: UsageKey, subsection_key: UsageKey, data: _CallData) -> _ComponentFacts:
    """
    Return the facts for a problem, following ``ProblemBlock.closed()``.
    """
    student_module = data.student_modules.get(component_key)
    attempts = 0
    if student_module is not None and student_module.state:
        attempts = json.loads(student_module.state).get('attempts') or 0
    max_attempts = data.settings[component_key]['max_attempts']
    close_date = _close_date(subsection_key, data)
    used_all_attempts = max_attempts is not None and attempts >= max_attempts
    past_close_date = close_date is not None and data.now > close_date
    submitted = attempts > 0
    return _ComponentFacts(
        accepts_work=not (used_all_attempts or past_close_date),
        attempted=submitted,
        work_done=submitted,
        scored=submitted,
    )


def _component_facts(component_key: UsageKey, subsection_key: UsageKey, data: _CallData) -> _ComponentFacts:
    """
    Return the facts for one counting component, using the rule for its kind.
    """
    if component_key.block_type == 'problem':
        return _problem_facts(component_key, subsection_key, data)
    raise NotImplementedError(f'No rule for {component_key.block_type} components yet')


def get_subsection_submission_states(
    user,
    subsection_keys: Iterable[UsageKey],
    collected_block_structure: BlockStructureBlockData | None = None,
) -> dict[UsageKey, SubsectionSubmissionState | None]:
    """
    Return what ``user`` can still do, and has already done, in each given subsection.

    The answers are for ``user``, whoever is making the current request. The
    check reads the learner's state and changes nothing.

    :param user: the learner to answer for.
    :param subsection_keys: usage keys of subsections, all in the same course run.
    :param collected_block_structure: the course's collected block structure, if
        the caller has already loaded it.
    :return: one entry per key. The value is ``None`` when there is nothing to
        evaluate, because the learner can't see the subsection or it has no
        scored content worth points.
    """
    subsection_keys = list(dict.fromkeys(subsection_keys))
    if not subsection_keys:
        return {}
    course_key = subsection_keys[0].course_key
    now = datetime.now(timezone.utc)
    block_structure = get_course_blocks(
        user,
        modulestore().make_course_usage_key(course_key),
        collected_block_structure=collected_block_structure,
    )
    components_by_subsection = {
        subsection_key: _counting_components(block_structure, subsection_key) for subsection_key in subsection_keys
    }
    data = _load_call_data(user, course_key, block_structure, components_by_subsection, now)

    states = {}
    for subsection_key, components in components_by_subsection.items():
        if not components:
            states[subsection_key] = None
            continue
        facts = [_component_facts(component_key, subsection_key, data) for component_key in components]
        states[subsection_key] = _combine(facts)
    return states
