"""
Check what a learner can still do, and has already done, in a list of subsections.

The check reads the submissions, ORA workflow, and edx-proctoring tables directly, because those packages'
public APIs write as they read and the check must change nothing. It copies these upstream rules, and the code
that uses each rule notes what it follows:

- the problem close date, from ``ProblemBlock.closed()``;
- ORA's step windows and self-reset, from ``OpenAssessmentBlock.is_closed`` and ``allow_resubmission``;
- the current exam attempt and practice-exam reset, from edx-proctoring's ``get_current_exam_attempt`` and
  ``reset_practice_exam``;
- the exam time-out, which edx-proctoring records only when it reads an attempt.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum

from django.contrib.auth import get_user_model
from edx_proctoring.models import ProctoredExamStudentAttempt
from edx_proctoring.statuses import ProctoredExamStudentAttemptStatus
from edx_proctoring.utils import get_time_remaining_for_attempt
from opaque_keys.edx.keys import CourseKey, UsageKey
from openassessment.workflow.models import AssessmentWorkflow
from openassessment.xblock.utils.defaults import DATE_CONFIG_COURSE_END, DATE_CONFIG_MANUAL, DATE_CONFIG_SUBSECTION
from openassessment.xblock.utils.resolve_dates import resolve_dates
from submissions.models import Score, Submission

from common.djangoapps.student.models import AnonymousUserId
from lms.djangoapps.course_api.blocks.transformers.milestones import MilestonesAndSpecialExamsTransformer
from lms.djangoapps.course_blocks.api import get_course_blocks
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.grades.transformer import GradesTransformer
from openedx.core.djangoapps.content.block_structure.block_structure import BlockStructureBlockData
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangoapps.course_apps.toggles import exams_ida_enabled
from xmodule.modulestore.django import modulestore

log = logging.getLogger(__name__)
User = get_user_model()

# The XBlock types the check has its own rules for. A subsection is a "sequential" block, and an ORA (Open
# Response Assessment) is an "openassessment" block.
_SUBSECTION_BLOCK_TYPE = 'sequential'
_PROBLEM_BLOCK_TYPE = 'problem'
_ORA_BLOCK_TYPE = 'openassessment'


@dataclass(frozen=True)
class SubsectionSubmissionState:
    """
    What a learner can still do, and has already done, in one subsection.

    Each field is ``True``, ``False``, or ``None`` when the answer is unknown, so
    compare with ``is True`` and ``is False`` instead of by truthiness.

    .. attribute:: accepts_learner_work

        At least one counting component accepts work from the learner now: a new submission, or an ORA step
        the learner owes.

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
class _ComponentSubmissionState:
    """
    What a learner can still do, and has already done, on one counting component.

    This is the component-level counterpart of ``SubsectionSubmissionState``, with
    the same tri-state values. Its four fields answer for this one component what
    that class's ``accepts_learner_work``, ``attempted``, ``all_learner_work_done``,
    and ``all_scored`` answer for a subsection. A subsection's state is combined
    from the states of its counting components.
    """

    accepts_learner_work: bool | None
    attempted: bool | None
    learner_work_done: bool | None
    scored: bool | None


_UNKNOWN_COMPONENT_STATE = _ComponentSubmissionState(
    accepts_learner_work=None, attempted=None, learner_work_done=None, scored=None
)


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
    # False when the course has no CourseOverview row, so its start and end can't be read.
    course_dates_known: bool = True
    # The learner's StudentModule row for each counting component that has one.
    student_modules: dict[UsageKey, StudentModule] = field(default_factory=dict)
    # Field values read from the modulestore, keyed by block and then by field name.
    modulestore_fields: dict[UsageKey, dict] = field(default_factory=dict)
    # The learner's active submission for each ORA that has one.
    submissions: dict[UsageKey, Submission] = field(default_factory=dict)
    # ORA workflow status by submission uuid.
    workflow_status: dict[str, str] = field(default_factory=dict)
    # Ids of the active submissions that have a score.
    scored_submission_ids: set[int] = field(default_factory=set)
    # The listed subsections that are timed or proctored exams.
    exam_subsection_keys: frozenset[UsageKey] = frozenset()
    # Whether the course's exams run on the edx-exams service, which keeps attempts where they can't be read.
    exams_ida: bool = False
    # The learner's newest edx-proctoring attempt for each exam subsection that has one.
    exam_attempts: dict[UsageKey, ProctoredExamStudentAttempt] = field(default_factory=dict)


def _any_tri_state(values: Iterable[bool | None]) -> bool | None:
    """
    Return whether any value is true, or ``None`` when an unknown value could decide it.
    """
    values = list(values)
    if any(value is True for value in values):
        return True
    if any(value is None for value in values):
        return None
    return False


def _all_tri_state(values: Iterable[bool | None]) -> bool | None:
    """
    Return whether every value is true, or ``None`` when an unknown value could decide it.
    """
    values = list(values)
    if any(value is False for value in values):
        return False
    if any(value is None for value in values):
        return None
    return True


def _combine_component_states(component_states: list[_ComponentSubmissionState]) -> SubsectionSubmissionState:
    """
    Combine the states of a subsection's counting components into the subsection's state.

    A subsection accepts work or is attempted when any component is, and is done
    or scored only when every component is.
    """
    return SubsectionSubmissionState(
        accepts_learner_work=_any_tri_state(
            component_state.accepts_learner_work for component_state in component_states
        ),
        attempted=_any_tri_state(component_state.attempted for component_state in component_states),
        all_learner_work_done=_all_tri_state(
            component_state.learner_work_done for component_state in component_states
        ),
        all_scored=_all_tri_state(component_state.scored for component_state in component_states),
    )


def _find_counting_components(block_structure: BlockStructureBlockData, subsection_key: UsageKey) -> list[UsageKey]:
    """
    Return the subsection's components that are scored, worth points, and visible to the learner.
    """
    if subsection_key.block_type != _SUBSECTION_BLOCK_TYPE or subsection_key not in block_structure:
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


# The XBlock fields to read from the modulestore for each type of block, because the block structure does not
# collect them. It is a table of field names like ``GradesTransformer.FIELDS_TO_COLLECT``, keyed by block type
# because each type has its own fields.
_MODULESTORE_FIELDS_BY_BLOCK_TYPE = {
    _SUBSECTION_BLOCK_TYPE: ('graceperiod',),
    _PROBLEM_BLOCK_TYPE: ('max_attempts',),
    _ORA_BLOCK_TYPE: ('allow_learner_resubmissions', 'resubmissions_grace_period'),
}


def _read_block_fields(store, course_key: CourseKey, block_key: UsageKey) -> dict | None:
    """
    Read the fields listed for the block's type, or return None when it has none or they can't be read.
    """
    names = _MODULESTORE_FIELDS_BY_BLOCK_TYPE.get(block_key.block_type)
    if not names:
        return None
    try:
        block = store.get_item(block_key)
        return {name: getattr(block, name) for name in names}
    except Exception:  # pylint: disable=broad-except
        log.exception('Could not read the fields of block %s in course %s', block_key, course_key)
        return None


def _load_modulestore_fields(
    course_key: CourseKey, components_by_subsection: dict[UsageKey, list[UsageKey]]
) -> dict[UsageKey, dict]:
    """
    Read the fields the block structure does not collect, without binding any block to a user.

    A block whose fields can't be read is logged and left out, which makes the
    components that need those fields report unknown.
    """
    block_keys = [
        block_key
        for subsection_key, components in components_by_subsection.items()
        if components
        for block_key in (subsection_key, *components)
    ]
    store = modulestore()
    with store.bulk_operations(course_key, emit_signals=False):
        fields_by_block = {block_key: _read_block_fields(store, course_key, block_key) for block_key in block_keys}
    return {block_key: fields for block_key, fields in fields_by_block.items() if fields is not None}


def _load_anonymous_user_ids(user: User, course_key: CourseKey) -> list[str]:
    """
    Read the learner's anonymous ids for the course.

    The model is read directly, because ``anonymous_id_for_user`` creates an id when the learner has none.
    """
    return list(
        AnonymousUserId.objects.filter(user=user, course_id=course_key).values_list('anonymous_user_id', flat=True)
    )


def _load_active_ora_submissions(
    anonymous_ids: list[str], course_key: CourseKey, ora_keys: list[UsageKey]
) -> dict[UsageKey, Submission]:
    """
    Read the learner's newest active submission for each ORA that has one.

    The model is read directly, because the submissions API writes as it reads.
    """
    keys_by_item_id = {str(ora_key): ora_key for ora_key in ora_keys}
    # ``Submission.objects`` leaves out submissions that a staff or learner reset has soft-deleted.
    rows = Submission.objects.filter(
        student_item__student_id__in=anonymous_ids,
        student_item__course_id=str(course_key),
        student_item__item_id__in=list(keys_by_item_id),
    ).select_related('student_item').only(
        # Leave out the response itself, which can be large and is not needed.
        'id', 'uuid', 'created_at', 'student_item__item_id'
    ).order_by('created_at', 'id')
    # Rows are oldest first, so the newest submission for an ORA is the one kept.
    return {
        keys_by_item_id[row.student_item.item_id]: row
        for row in rows
        if row.student_item.item_id in keys_by_item_id
    }


def _load_ora_workflow_statuses(submissions: list[Submission]) -> dict[str, str]:
    """
    Read the stored ORA workflow status of each submission, keyed by submission uuid.

    The model is read directly, because the workflow API updates a workflow as it reads it.
    """
    return dict(
        AssessmentWorkflow.objects.filter(
            submission_uuid__in=[str(submission.uuid) for submission in submissions]
        ).values_list('submission_uuid', 'status')
    )


def _load_scored_submission_ids(submissions: list[Submission]) -> set[int]:
    return set(Score.objects.filter(submission__in=submissions).values_list('submission_id', flat=True))


def _load_ora_submissions(
    user: User, course_key: CourseKey, ora_keys: list[UsageKey]
) -> tuple[dict[UsageKey, Submission], dict[str, str], set[int]]:
    """
    Read the learner's active ORA submissions, their workflow statuses, and which of them have a score.

    Each lookup is skipped when the one before it found nothing.
    """
    if not ora_keys:
        return {}, {}, set()
    anonymous_ids = _load_anonymous_user_ids(user, course_key)
    if not anonymous_ids:
        return {}, {}, set()
    submissions = _load_active_ora_submissions(anonymous_ids, course_key, ora_keys)
    if not submissions:
        return {}, {}, set()
    active_submissions = list(submissions.values())
    return (
        submissions,
        _load_ora_workflow_statuses(active_submissions),
        _load_scored_submission_ids(active_submissions),
    )


def _load_exam_attempts(
    user: User, course_key: CourseKey, exam_subsection_keys: frozenset[UsageKey]
) -> dict[UsageKey, ProctoredExamStudentAttempt]:
    """
    Read the learner's newest edx-proctoring attempt for each exam subsection.

    The model is read directly, because edx-proctoring's API marks an expired
    attempt as timed out when it reads it. Keeping the newest attempt follows
    ``edx_proctoring.api.get_current_exam_attempt``, which takes ``latest('created')``.
    """
    if not exam_subsection_keys:
        return {}
    exam_keys_by_content_id = {str(subsection_key): subsection_key for subsection_key in exam_subsection_keys}
    rows = ProctoredExamStudentAttempt.objects.filter(
        user=user,
        proctored_exam__course_id=str(course_key),
        proctored_exam__content_id__in=list(exam_keys_by_content_id),
    ).select_related('proctored_exam').order_by('created', 'id')
    # Rows are oldest first, so the newest attempt for an exam is the one kept. A practice exam can have several.
    return {exam_keys_by_content_id[row.proctored_exam.content_id]: row for row in rows}


def _load_student_modules(
    user: User, course_key: CourseKey, component_keys: list[UsageKey]
) -> dict[UsageKey, StudentModule]:
    """
    Read the learner's StudentModule row for each of the components that has one.
    """
    if not component_keys:
        return {}
    rows = StudentModule.objects.filter(student=user, course_id=course_key, module_state_key__in=component_keys)
    return {row.module_state_key.map_into_course(course_key): row for row in rows}


def _load_course_dates(course_key: CourseKey) -> tuple[datetime | None, datetime | None, bool]:
    """
    Return the course's start and end, and whether they could be read.

    They are read with a filter, because ``CourseOverview.get_from_id`` can create or update the row.
    """
    overview = CourseOverview.objects.filter(id=course_key).values('start', 'end').first()
    if overview is None:
        return None, None, False
    return overview['start'], overview['end'], True


def _find_exam_subsection_keys(
    block_structure: BlockStructureBlockData, components_by_subsection: dict[UsageKey, list[UsageKey]]
) -> frozenset[UsageKey]:
    """
    Return the subsections with counting components that are timed or proctored exams.
    """
    return frozenset(
        subsection_key
        for subsection_key, components in components_by_subsection.items()
        if components and MilestonesAndSpecialExamsTransformer.is_special_exam(subsection_key, block_structure)
    )


def _load_call_data(
    user: User,
    course_key: CourseKey,
    block_structure: BlockStructureBlockData,
    components_by_subsection: dict[UsageKey, list[UsageKey]],
    now: datetime,
) -> _CallData:
    """
    Load the learner's state for every counting component, with one query per model.
    """
    all_components = [key for components in components_by_subsection.values() for key in components]
    ora_keys = [key for key in all_components if key.block_type == _ORA_BLOCK_TYPE]
    # An ORA keeps the learner's work in the submissions tables, not in its StudentModule row.
    other_keys = [key for key in all_components if key.block_type != _ORA_BLOCK_TYPE]
    course_start, course_end, course_dates_known = _load_course_dates(course_key)
    submissions, workflow_status, scored_submission_ids = _load_ora_submissions(user, course_key, ora_keys)
    exam_subsection_keys = _find_exam_subsection_keys(block_structure, components_by_subsection)
    exams_ida = bool(exam_subsection_keys) and exams_ida_enabled(course_key)
    return _CallData(
        course_key=course_key,
        now=now,
        block_structure=block_structure,
        course_start=course_start,
        course_end=course_end,
        course_dates_known=course_dates_known,
        student_modules=_load_student_modules(user, course_key, other_keys),
        modulestore_fields=_load_modulestore_fields(course_key, components_by_subsection),
        submissions=submissions,
        workflow_status=workflow_status,
        scored_submission_ids=scored_submission_ids,
        exam_subsection_keys=exam_subsection_keys,
        exams_ida=exams_ida,
        # The edx-exams service keeps attempts in its own system, so there are none to read locally.
        exam_attempts={} if exams_ida else _load_exam_attempts(user, course_key, exam_subsection_keys),
    )


def _require_course_dates(data: _CallData) -> None:
    """
    Raise when the course's start and end can't be read, so that the component being checked reports unknown.
    """
    if not data.course_dates_known:
        raise LookupError(f'Course {data.course_key} has no CourseOverview row to read its dates from')


def _get_problem_close_date(subsection_key: UsageKey, data: _CallData) -> datetime | None:
    """
    Return when the subsection's problems close for the learner, or ``None`` when they never do.

    This is the learner's due date for the subsection, or the course end when it
    has none, plus the grace period.
    """
    close_date = data.block_structure.get_xblock_field(subsection_key, 'due')
    if close_date is None:
        _require_course_dates(data)
        close_date = data.course_end
    if close_date is None:
        return None
    grace_period = data.modulestore_fields[subsection_key]['graceperiod']
    return close_date + grace_period if grace_period else close_date


def _is_problem_open(attempts: int, component_key: UsageKey, subsection_key: UsageKey, data: _CallData) -> bool:
    """
    Return whether a problem accepts a submission from a learner who has used ``attempts`` attempts.

    This follows ``ProblemBlock.closed()``.
    """
    max_attempts = data.modulestore_fields[component_key]['max_attempts']
    close_date = _get_problem_close_date(subsection_key, data)
    used_all_attempts = max_attempts is not None and attempts >= max_attempts
    past_close_date = close_date is not None and data.now > close_date
    return not (used_all_attempts or past_close_date)


def _evaluate_problem_submission_state(
    component_key: UsageKey, subsection_key: UsageKey, data: _CallData
) -> _ComponentSubmissionState:
    """
    Return the learner's submission state for a problem.

    A problem is scored on submission, so one submitted answer makes it attempted,
    done, and scored.
    """
    student_module = data.student_modules.get(component_key)
    attempts = 0
    if student_module is not None and student_module.state:
        attempts = json.loads(student_module.state).get('attempts') or 0
    submitted = attempts > 0
    return _ComponentSubmissionState(
        accepts_learner_work=_is_problem_open(attempts, component_key, subsection_key, data),
        attempted=submitted,
        learner_work_done=submitted,
        scored=submitted,
    )


# The check's own name for an ORA's response step, which is not one of the ORA's assessment steps.
_ORA_SUBMISSION_STEP = 'submission'
# The name of the peer step in an ORA's ``valid_assessments``.
_ORA_PEER_STEP_NAME = 'peer-assessment'

# The ORA workflow statuses that mean the learner owes one of their own steps, with each step's name in the
# ORA's ``valid_assessments``.
_ORA_STEP_NAME_BY_WORKFLOW_STATUS = {
    'peer': _ORA_PEER_STEP_NAME,
    'self': 'self-assessment',
    'training': 'student-training',
}


def _get_ora_manual_step_window(
    component_key: UsageKey, learner_due: datetime | None, step: str, block_structure: BlockStructureBlockData
) -> tuple[datetime, datetime]:
    """
    Return when a step opens and closes for an ORA that uses its own dates.

    ORA's ``resolve_dates`` fills a blank date from the neighboring steps, then from the ORA's start and the
    learner's due date.
    """
    assessments = block_structure.get_xblock_field(component_key, 'valid_assessments') or []
    date_ranges = [(
        block_structure.get_xblock_field(component_key, 'submission_start'),
        block_structure.get_xblock_field(component_key, 'submission_due'),
    )]
    date_ranges += [(assessment.get('start'), assessment.get('due')) for assessment in assessments]
    _start, _due, resolved_ranges = resolve_dates(
        block_structure.get_xblock_field(component_key, 'start'), learner_due, date_ranges, lambda text: text
    )
    if step == _ORA_SUBMISSION_STEP:
        return resolved_ranges[0]
    step_names = [assessment.get('name') for assessment in assessments]
    return resolved_ranges[1 + step_names.index(_ORA_STEP_NAME_BY_WORKFLOW_STATUS[step])]


def _get_ora_step_window(
    component_key: UsageKey, subsection_key: UsageKey, step: str, data: _CallData
) -> tuple[datetime | None, datetime | None]:
    """
    Return when an ORA step opens and closes for the learner. ``None`` means no limit on that side.

    ``step`` is ``_ORA_SUBMISSION_STEP`` or a key of ``_ORA_STEP_NAME_BY_WORKFLOW_STATUS``. This follows
    ``OpenAssessmentBlock.is_closed``, using the learner's due date for the subsection.
    """
    block_structure = data.block_structure
    learner_due = block_structure.get_xblock_field(subsection_key, 'due')
    date_config_type = block_structure.get_xblock_field(component_key, 'date_config_type') or DATE_CONFIG_MANUAL
    if date_config_type == DATE_CONFIG_SUBSECTION:
        return block_structure.get_xblock_field(subsection_key, 'start'), learner_due
    if date_config_type == DATE_CONFIG_COURSE_END:
        _require_course_dates(data)
        return data.course_start, data.course_end
    return _get_ora_manual_step_window(component_key, learner_due, step, block_structure)


def _is_ora_step_open(component_key: UsageKey, subsection_key: UsageKey, step: str, data: _CallData) -> bool:
    start, due = _get_ora_step_window(component_key, subsection_key, step, data)
    return (start is None or data.now >= start) and (due is None or data.now < due)


def _can_learner_reset_ora_response(
    component_key: UsageKey, subsection_key: UsageKey, submission: Submission, status: str | None, data: _CallData
) -> bool:
    """
    Return whether the learner can still reset their own response, following ORA's ``allow_resubmission``.

    ORA also refuses a reset while staff hold its grading lock. That lock is short-lived and is not checked.
    """
    ora_fields = data.modulestore_fields[component_key]
    graded_or_cancelled = status in (AssessmentWorkflow.STATUS.done, AssessmentWorkflow.STATUS.cancelled)
    if not ora_fields['allow_learner_resubmissions'] or graded_or_cancelled:
        return False
    assessments = data.block_structure.get_xblock_field(component_key, 'valid_assessments') or []
    if any(assessment.get('name') == _ORA_PEER_STEP_NAME for assessment in assessments):
        return False
    # ORA itself refuses a self-reset only once the submission step is past due. Before the window opens, a reset
    # would leave the learner nothing to submit yet, so the check doesn't count it as accepting work.
    if not _is_ora_step_open(component_key, subsection_key, _ORA_SUBMISSION_STEP, data):
        return False
    grace_period = ora_fields['resubmissions_grace_period']
    if grace_period:
        days, hours, minutes = (int(part) for part in grace_period.split(':'))
        if data.now > submission.created_at + timedelta(days=days, hours=hours, minutes=minutes):
            return False
    return True


def _evaluate_ora_submission_state(
    component_key: UsageKey, subsection_key: UsageKey, data: _CallData
) -> _ComponentSubmissionState:
    """
    Return the learner's submission state for an ORA.

    It accepts work when the learner has no active submission and the
    submission window is open, when they owe their own peer, self, or training
    step and that step is open, or when they can still reset their own response.
    """
    submission = data.submissions.get(component_key)
    if submission is None:
        return _ComponentSubmissionState(
            accepts_learner_work=_is_ora_step_open(component_key, subsection_key, _ORA_SUBMISSION_STEP, data),
            attempted=False,
            learner_work_done=False,
            scored=False,
        )
    # A missing workflow row means the learner owes no step.
    status = data.workflow_status.get(str(submission.uuid))
    scored = submission.id in data.scored_submission_ids
    if status in _ORA_STEP_NAME_BY_WORKFLOW_STATUS:
        return _ComponentSubmissionState(
            accepts_learner_work=_is_ora_step_open(component_key, subsection_key, status, data),
            attempted=True,
            learner_work_done=False,
            scored=scored,
        )
    return _ComponentSubmissionState(
        accepts_learner_work=_can_learner_reset_ora_response(component_key, subsection_key, submission, status, data),
        attempted=True,
        learner_work_done=True,
        scored=scored,
    )


def _evaluate_other_submission_state(component_key: UsageKey, data: _CallData) -> _ComponentSubmissionState:
    """
    Return the learner's submission state for scored content the check can't evaluate, such as an LTI component.

    Whether it accepts work is unknown. A recorded score is the only sign of
    what the learner has done.
    """
    student_module = data.student_modules.get(component_key)
    has_score = student_module is not None and student_module.grade is not None
    return _ComponentSubmissionState(
        accepts_learner_work=None, attempted=has_score, learner_work_done=has_score, scored=has_score
    )


def _evaluate_component_submission_state(
    component_key: UsageKey, subsection_key: UsageKey, data: _CallData
) -> _ComponentSubmissionState:
    """
    Return the learner's submission state for one counting component, using the rule for its kind.

    A component whose check fails is logged and reported as unknown, so that one
    broken component can't stop the check for the rest.
    """
    try:
        if component_key.block_type == _PROBLEM_BLOCK_TYPE:
            return _evaluate_problem_submission_state(component_key, subsection_key, data)
        if component_key.block_type == _ORA_BLOCK_TYPE:
            return _evaluate_ora_submission_state(component_key, subsection_key, data)
        return _evaluate_other_submission_state(component_key, data)
    except Exception:  # pylint: disable=broad-except
        log.exception(
            'Could not check the submission state of component %s in course %s', component_key, data.course_key
        )
        return _UNKNOWN_COMPONENT_STATE


class _ExamAttemptOutcome(Enum):
    """
    What the learner's exam attempt means for the exam's components.
    """

    # Not an exam, no attempt, or an attempt that has not ended: each component decides for itself.
    JUDGE_BY_COMPONENTS = 'judge_by_components'
    # The attempt has ended, and the exam accepts no work.
    ENDED = 'ended'
    # A submitted practice attempt. The learner can reset it, which also clears their state in the exam.
    ENDED_RESET_WIPES = 'ended_reset_wipes'
    # Any other ended practice attempt the learner can reset. The reset keeps their problem state.
    ENDED_RESET_KEEPS = 'ended_reset_keeps'


_EXAM_NOT_STARTED_STATUSES = (
    ProctoredExamStudentAttemptStatus.eligible,
    ProctoredExamStudentAttemptStatus.created,
    ProctoredExamStudentAttemptStatus.download_software_clicked,
    ProctoredExamStudentAttemptStatus.ready_to_start,
    ProctoredExamStudentAttemptStatus.declined,
)


def _has_exam_time_run_out(attempt: ProctoredExamStudentAttempt) -> bool:
    """
    Return whether an attempt the learner is still taking has used up its time limit.

    edx-proctoring records a time-out only when its API next reads the attempt, so the stored status can
    still say the attempt is in progress.
    """
    in_progress = attempt.status in (
        ProctoredExamStudentAttemptStatus.started,
        ProctoredExamStudentAttemptStatus.ready_to_submit,
    )
    has_time_limit = attempt.started_at is not None and attempt.allowed_time_limit_mins is not None
    if not (in_progress and has_time_limit):
        return False
    time_remaining = get_time_remaining_for_attempt({
        'started_at': attempt.started_at,
        'allowed_time_limit_mins': attempt.allowed_time_limit_mins,
    })
    return time_remaining == 0


def _get_exam_attempt_outcome(subsection_key: UsageKey, data: _CallData) -> tuple[_ExamAttemptOutcome, bool]:
    """
    Return what the learner's newest exam attempt means, and whether they have started it.
    """
    attempt = data.exam_attempts.get(subsection_key)
    if attempt is None:
        return _ExamAttemptOutcome.JUDGE_BY_COMPONENTS, False
    status = attempt.status
    started = status not in _EXAM_NOT_STARTED_STATUSES

    # A declined attempt shows the exam as ordinary content, and staff can mark an ended attempt ready to
    # resume. The flag stays set once the learner has resumed, so check that they have not.
    ready_to_resume = attempt.ready_to_resume and not attempt.resumed
    if ready_to_resume or status == ProctoredExamStudentAttemptStatus.declined:
        return _ExamAttemptOutcome.JUDGE_BY_COMPONENTS, started
    if ProctoredExamStudentAttemptStatus.is_incomplete_status(status):
        if _has_exam_time_run_out(attempt):
            return _ExamAttemptOutcome.ENDED, started
        return _ExamAttemptOutcome.JUDGE_BY_COMPONENTS, started

    # A learner can reset any ended practice attempt except a verified one, following
    # ``edx_proctoring.api.reset_practice_exam``.
    if attempt.proctored_exam.is_practice_exam and status != ProctoredExamStudentAttemptStatus.verified:
        if status == ProctoredExamStudentAttemptStatus.submitted:
            return _ExamAttemptOutcome.ENDED_RESET_WIPES, started
        return _ExamAttemptOutcome.ENDED_RESET_KEEPS, started
    return _ExamAttemptOutcome.ENDED, started


def _apply_exam_attempt_outcome(
    outcome: _ExamAttemptOutcome, started: bool, component_states: list[_ComponentSubmissionState]
) -> list[_ComponentSubmissionState]:
    """
    Adjust the states of an exam's components for the learner's exam attempt.

    Ending the exam is the learner's last step, so an ended attempt makes every
    component's work done even when they left problems unanswered.
    """
    changes = {}
    if outcome is _ExamAttemptOutcome.ENDED:
        changes['accepts_learner_work'] = False
    if outcome is not _ExamAttemptOutcome.JUDGE_BY_COMPONENTS:
        changes['learner_work_done'] = True
    if started:
        changes['attempted'] = True
    return [replace(component_state, **changes) for component_state in component_states]


def _accepts_work_after_practice_exam_reset(
    component_key: UsageKey, subsection_key: UsageKey, component_state: _ComponentSubmissionState, data: _CallData
) -> bool | None:
    """
    Return whether a component of a submitted practice exam would accept work once the learner reset the exam.

    The reset clears the learner's state on everything in the exam. A problem is judged as if no attempt had
    been used, and an ORA as if nothing had been submitted. Their dates and the problem's attempt limit still
    apply. A component whose own check failed stays unknown, and so does content the check can't evaluate.
    A failure in this check is logged and the component reports unknown.
    """
    if component_state.accepts_learner_work is None:
        return None
    try:
        if component_key.block_type == _PROBLEM_BLOCK_TYPE:
            return _is_problem_open(0, component_key, subsection_key, data)
        if component_key.block_type == _ORA_BLOCK_TYPE:
            return _is_ora_step_open(component_key, subsection_key, _ORA_SUBMISSION_STEP, data)
    except Exception:  # pylint: disable=broad-except
        log.exception(
            'Could not check component %s in course %s after a practice exam reset', component_key, data.course_key
        )
        return None
    return component_state.accepts_learner_work


def _apply_edx_exams_rule(component_states: list[_ComponentSubmissionState]) -> list[_ComponentSubmissionState]:
    """
    Adjust the states of an exam's components when the exam runs on the edx-exams service.

    The check can't tell an exam in progress from a submitted one. An exam stays
    in progress only for its time limit, so once the learner has answered
    anything the exam is taken to be submitted. Until then the answer is unknown.
    """
    any_attempted = any(component_state.attempted is True for component_state in component_states)
    accepts_learner_work = False if any_attempted else None
    return [replace(component_state, accepts_learner_work=accepts_learner_work) for component_state in component_states]


def _is_locked_for_enrollment_track(component_key: UsageKey, data: _CallData) -> bool:
    return bool(data.block_structure.get_xblock_field(component_key, 'authorization_denial_reason'))


def _apply_practice_exam_reset(
    subsection_key: UsageKey,
    components: list[UsageKey],
    component_states: list[_ComponentSubmissionState],
    data: _CallData,
) -> list[_ComponentSubmissionState]:
    """
    Adjust the states of a submitted practice exam's components for what the learner could do after a reset.
    """
    return [
        replace(
            component_state,
            accepts_learner_work=_accepts_work_after_practice_exam_reset(
                component_key, subsection_key, component_state, data
            ),
        )
        for component_key, component_state in zip(components, component_states, strict=True)
    ]


def _apply_enrollment_track_lock(
    components: list[UsageKey], component_states: list[_ComponentSubmissionState], data: _CallData
) -> list[_ComponentSubmissionState]:
    """
    Make every component that is locked for the learner's enrollment track accept no work.

    What the learner has already done on a locked component is still reported.
    """
    return [
        (
            replace(component_state, accepts_learner_work=False)
            if _is_locked_for_enrollment_track(component_key, data)
            else component_state
        )
        for component_key, component_state in zip(components, component_states, strict=True)
    ]


def _evaluate_subsection_component_states(
    subsection_key: UsageKey, components: list[UsageKey], data: _CallData
) -> list[_ComponentSubmissionState]:
    """
    Return the state of each of a subsection's counting components, after the rules that span the subsection.
    """
    component_states = [
        _evaluate_component_submission_state(component_key, subsection_key, data) for component_key in components
    ]
    if data.exams_ida and subsection_key in data.exam_subsection_keys:
        component_states = _apply_edx_exams_rule(component_states)
    else:
        outcome, started = _get_exam_attempt_outcome(subsection_key, data)
        component_states = _apply_exam_attempt_outcome(outcome, started, component_states)
        if outcome is _ExamAttemptOutcome.ENDED_RESET_WIPES:
            component_states = _apply_practice_exam_reset(subsection_key, components, component_states, data)
    # The lock is applied last, so it holds whatever the component's kind and whatever the exam attempt allows.
    return _apply_enrollment_track_lock(components, component_states, data)


def get_subsection_submission_states(
    user: User,
    subsection_keys: Iterable[UsageKey],
    collected_block_structure: BlockStructureBlockData | None = None,
) -> dict[UsageKey, SubsectionSubmissionState | None]:
    """
    Return what ``user`` can still do, and has already done, in each given subsection.

    The answers are for ``user``, whoever is making the current request. The
    check reads the learner's state and changes nothing itself. Building the
    learner's view of the course can save their selection from a randomized
    content block and emit the tracking event that records it, the first time
    that view is built for them.

    A failure while checking one component or one subsection is logged and
    reported as unknown. A failure to build the learner's view of the course or
    to query the learner's state is raised.

    The check does not decide who may see a learner's answers. The caller must
    do that.

    :param user: the learner to answer for. It must be a saved user, not an
        anonymous one.
    :param subsection_keys: usage keys of subsections, all in the same course run.
        The first key sets the course run. A key from another course run, or one
        that is not a subsection, maps to ``None``.
    :param collected_block_structure: the collected block structure, if the
        caller has already loaded it. It must be the one for the keys' course run.
    :return: one entry per key. The value is ``None`` when there is nothing to
        evaluate, because the learner can't see the subsection or it has no
        scored content worth points.
    """
    subsection_keys = list(dict.fromkeys(subsection_keys))
    if not subsection_keys:
        return {}
    course_key = subsection_keys[0].course_key
    now = datetime.now(UTC)
    block_structure = get_course_blocks(
        user,
        modulestore().make_course_usage_key(course_key),
        collected_block_structure=collected_block_structure,
    )
    components_by_subsection = {
        subsection_key: _find_counting_components(block_structure, subsection_key) for subsection_key in subsection_keys
    }
    data = _load_call_data(user, course_key, block_structure, components_by_subsection, now)

    states = {}
    for subsection_key, components in components_by_subsection.items():
        if not components:
            states[subsection_key] = None
            continue
        try:
            component_states = _evaluate_subsection_component_states(subsection_key, components, data)
            states[subsection_key] = _combine_component_states(component_states)
        except Exception:  # pylint: disable=broad-except
            log.exception(
                'Could not check the submission state of subsection %s in course %s', subsection_key, course_key
            )
            states[subsection_key] = SubsectionSubmissionState(
                accepts_learner_work=None, attempted=None, all_learner_work_done=None, all_scored=None
            )
    return states
