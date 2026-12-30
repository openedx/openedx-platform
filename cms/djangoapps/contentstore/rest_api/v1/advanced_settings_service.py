"""Reads and updates of a course's advanced settings."""

import logging
import re

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.settings import api_settings
from xblock.fields import Boolean, Date, DateTime, Dict, Float, Integer, List, String

from cms.djangoapps.contentstore.views.course import update_course_advanced_settings
from cms.djangoapps.contentstore.views.permissions import COURSE_NOT_FOUND_MESSAGE
from cms.djangoapps.models.settings.course_metadata import CourseMetadata
from xmodule.modulestore.django import modulestore

log = logging.getLogger(__name__)

# Reported under the name of a refused setting whose explanation is neither
# one of the course rules' own messages nor a value its field cannot convert
# to a kind of value named in ``_TYPE_MESSAGES``. The explanation is logged.
INVALID_SETTING_MESSAGE = "The value is not valid for this setting."
# Reported when the settings could not be saved for a reason tied to no setting.
SETTINGS_NOT_SAVED_MESSAGE = "The settings could not be saved. No setting was changed."


def _pattern(template):
    """Return a regular expression for ``template``, in which each ``{}`` stands for any text."""
    return ".*".join(re.escape(part) for part in template.split("{}"))


def _any_of(patterns):
    """Return a regular expression, as one group, matching any one of ``patterns``."""
    return "(?:{})".format("|".join(patterns))


def _in_order_separated_by_commas(slots):
    """Return a regular expression for one or more of ``slots``, in the given order, separated by commas."""
    return _any_of(
        first + "".join(f"(?:,{later})?" for later in slots[index + 1:])
        for index, first in enumerate(slots)
    )


# The problems the teams rules report about one team-set, joined with commas
# in this order. Each entry lists the problems that can take its place.
_TEAMSET_PROBLEMS = (
    ("type {} is invalid",),
    ("max_team_size must be greater than zero", "max_team_size cannot be greater than 500"),
    ("id attribute must not be empty",),
    ("name attribute must not be empty",),
    ("description attribute must not be empty",),
    ("extra keys: {}",),
)

_MISSING_ESCALATION_EMAIL = "Provider '{}' requires an exam escalation contact."

# The messages the course's rules in ``CourseMetadata`` write about a refused
# setting, by setting name. They are returned to the caller as written. Any
# other explanation, including a rule's reworded or new message, is replaced:
# by the message naming the kind of value the setting takes when its field
# cannot convert the value, and by ``INVALID_SETTING_MESSAGE`` otherwise.
_RULE_MESSAGES = {
    "teams_configuration": (
        _pattern("max_team_size must be greater than zero"),
        _pattern("max_team_size cannot be greater than 500"),
        _pattern("duplicate ids: {}"),
        _in_order_separated_by_commas([_any_of(map(_pattern, problems)) for problems in _TEAMSET_PROBLEMS]),
    ),
    "proctoring_provider": (
        _pattern("The proctoring provider cannot be modified after a course has started. Contact {} for assistance"),
        _pattern("The proctoring provider configured for this course, '{}', is not valid."),
        _pattern("The selected proctoring provider, {}, is not a valid provider. Please select from one of {}."),
        _pattern(_MISSING_ESCALATION_EMAIL),
    ),
    "proctoring_escalation_email": (
        _pattern(_MISSING_ESCALATION_EMAIL),
    ),
}
_RULE_MESSAGE_PATTERNS = {name: re.compile(_any_of(patterns), re.DOTALL) for name, patterns in _RULE_MESSAGES.items()}


def is_rule_message(name, message):
    """Return whether ``message`` is one the course's rules write about the setting ``name``."""
    pattern = _RULE_MESSAGE_PATTERNS.get(name)
    return pattern is not None and pattern.fullmatch(message) is not None


# The kind of value each field class takes, as reported for a value the field
# cannot convert. A subclass, such as an email or a list of references, takes
# the message of the class it extends; none of these classes extends another.
_TYPE_MESSAGES = (
    (Integer, "The value must be an integer."),
    (Float, "The value must be a number."),
    (Boolean, "The value must be true or false."),
    ((Date, DateTime), "The value must be a date and time in ISO 8601 format, such as 2026-01-31T00:00:00Z."),
    (List, "The value must be a list."),
    (Dict, "The value must be an object."),
    (String, "The value must be text."),
)


def type_message(field):
    """
    Return the message naming the kind of value ``field`` takes.

    It stands in for the text of the exception the field raised converting a
    value; that text is logged, not returned. A field of any other class is
    reported with ``INVALID_SETTING_MESSAGE``.
    """
    for field_classes, message in _TYPE_MESSAGES:
        if isinstance(field, field_classes):
            return message
    return INVALID_SETTING_MESSAGE


def _replacement_message(course_block, changes, name):
    """
    Return the message reported for an explanation of the setting ``name`` that is not a rule message.

    When the course's field ``name`` cannot convert the value sent for it, the
    message names the kind of value the field takes. Otherwise, as for a value
    the field converts but another check refuses, it is ``INVALID_SETTING_MESSAGE``.
    """
    field = course_block.fields.get(name)
    change = changes.get(name)
    if field is None or not isinstance(change, dict) or "value" not in change:
        return INVALID_SETTING_MESSAGE
    try:
        field.from_json(change["value"])
    except (TypeError, ValueError):
        return type_message(field)
    except DjangoValidationError:
        pass
    return INVALID_SETTING_MESSAGE


def _course_block(course_key):
    """Return the course block of ``course_key``, or raise ``NotFound`` when the modulestore has none."""
    course_block = modulestore().get_course(course_key)
    if course_block is None:
        raise NotFound(COURSE_NOT_FOUND_MESSAGE)
    return course_block


def settings_authors_do_not_edit(course_key):
    """Return the names of the course's settings that are not edited as advanced settings."""
    return frozenset(CourseMetadata.get_exclude_list_of_fields(course_key))


def get_advanced_settings(course_key, full=False):
    """
    Return the advanced settings of the course, keyed by setting name.

    By default only the settings course authors edit in Studio are returned;
    with ``full`` every setting of the course is.
    """
    course_block = _course_block(course_key)
    if full:
        return CourseMetadata.fetch_all(course_block)
    return CourseMetadata.fetch(course_block)


def update_advanced_settings(course_key, changes, user):
    """
    Apply ``changes`` (``{name: {"value": value}}``) to the course as ``user``.

    Every value is validated before any is stored; when one is refused,
    nothing is stored and ``ValidationError`` maps each refused setting to its
    messages (see ``_errors_by_setting``).
    Returns the settings course authors edit in Studio, as stored.
    """
    course_block = _course_block(course_key)
    try:
        return update_course_advanced_settings(course_block, changes, user)
    except ValidationError as error:
        raise _errors_by_setting(course_block, changes, error) from error


def _errors_by_setting(course_block, changes, error):
    """
    Return a ``ValidationError`` mapping each refused setting to its messages.

    The settings validator reports one entry per problem, carrying the
    setting's name and an explanation. An explanation the course's rules write
    themselves (a team size limit, a proctoring rule) is returned as written.
    Any other explanation, such as the text of an exception raised while
    converting the value, is logged with the course and setting and replaced:
    when the setting's field cannot convert the value in ``changes``, by the
    message naming the kind of value the setting takes (see ``type_message``),
    and otherwise by ``INVALID_SETTING_MESSAGE``. A failure not tied to a
    setting is logged and reported with ``SETTINGS_NOT_SAVED_MESSAGE``.
    """
    course_key = course_block.id
    detail = error.detail if isinstance(error.detail, list) else [error.detail]
    by_setting = {}
    unattributed = []
    for entry in detail:
        name = entry.get("key") if isinstance(entry, dict) else None
        if not name:
            unattributed.append(entry)
            continue
        name, explanation = str(name), str(entry.get("message", ""))
        if is_rule_message(name, explanation):
            message = explanation
        else:
            log.warning("Advanced setting %s of course %s was refused: %s", name, course_key, explanation)
            message = _replacement_message(course_block, changes, name)
        messages = by_setting.setdefault(name, [])
        if message not in messages:
            messages.append(message)
    if unattributed:
        log.warning("Advanced settings of course %s were not saved: %s", course_key, unattributed)
        by_setting.setdefault(api_settings.NON_FIELD_ERRORS_KEY, []).append(SETTINGS_NOT_SAVED_MESSAGE)
    return ValidationError(by_setting)
