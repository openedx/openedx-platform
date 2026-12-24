"""
Block rendering
"""

from __future__ import annotations

import json
import logging
import textwrap
from collections import OrderedDict
from functools import lru_cache, partial
from typing import TYPE_CHECKING, Callable  # noqa: UP035

from completion.services import CompletionService
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User  # pylint: disable=imported-auth-user
from django.core.cache import cache
from django.db import transaction
from django.http import Http404, HttpResponseForbidden
from django.middleware.csrf import CsrfViewMiddleware
from django.shortcuts import redirect
from django.template.context_processors import csrf
from django.urls import reverse
from django.utils.module_loading import import_string
from django.utils.text import slugify
from django.utils.translation import gettext
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from edx_django_utils.cache import DEFAULT_REQUEST_CACHE, RequestCache
from edx_django_utils.monitoring import set_custom_attributes_for_course_key, set_monitoring_transaction_name
from edx_proctoring.api import get_attempt_status_summary
from edx_proctoring.services import ProctoringService
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from edx_rest_framework_extensions.permissions import JwtRestrictedApplication
from edx_when.field_data import DateLookupFieldData
from eventtracking import tracker
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey
from rest_framework.decorators import api_view
from rest_framework.exceptions import APIException, PermissionDenied
from web_fragments.fragment import Fragment
from xblock.django.request import django_to_webob_request, webob_to_django_response
from xblock.exceptions import NoSuchHandlerError, NoSuchViewError, NotFoundError, ProcessingError
from xblock.reference.plugins import FSService
from xblock.runtime import KvsFieldData
from xblock_video.exceptions import TranscriptNotFoundError

from common.djangoapps.edxmako.services import MakoService
from common.djangoapps.static_replace.services import ReplaceURLService
from common.djangoapps.static_replace.wrapper import replace_urls_wrapper
from common.djangoapps.student.models import anonymous_id_for_user
from common.djangoapps.student.roles import CourseBetaTesterRole
from common.djangoapps.util import milestones_helpers
from common.djangoapps.util.json_request import JsonResponse
from common.djangoapps.xblock_django.user_service import DjangoXBlockUserService
from lms.djangoapps.courseware.access import get_user_role, has_access
from lms.djangoapps.courseware.entrance_exams import user_can_skip_entrance_exam, user_has_passed_entrance_exam
from lms.djangoapps.courseware.field_overrides import OverrideFieldData
from lms.djangoapps.courseware.masquerade import (
    MasqueradingKeyValueStore,
    filter_displayed_blocks,
    is_masquerading_as_specific_student,
    setup_masquerade,
)
from lms.djangoapps.courseware.model_data import DjangoKeyValueStore, FieldDataCache
from lms.djangoapps.courseware.services import UserStateService
from lms.djangoapps.courseware.toggles import incremental_assessment_load_is_enabled
from lms.djangoapps.edxnotes.wrappers import wrap_with_edxnotes
from lms.djangoapps.grades.api import GradesUtilService
from lms.djangoapps.lms_xblock.field_data import LmsFieldData
from lms.djangoapps.lms_xblock.runtime import UserTagsService, lms_applicable_aside_types, lms_wrappers_aside
from lms.djangoapps.teams.services import TeamsService
from lms.djangoapps.verify_student.services import XBlockVerificationService
from openedx.core.djangoapps.bookmarks.api import BookmarksService
from openedx.core.djangoapps.crawlers.models import CrawlersConfig
from openedx.core.djangoapps.credit.services import CreditService
from openedx.core.djangoapps.discussions.services import DiscussionConfigService
from openedx.core.djangoapps.enrollments.services import EnrollmentsService
from openedx.core.djangoapps.util.user_utils import SystemUser
from openedx.core.djangoapps.video_config.services import VideoConfigService
from openedx.core.djangolib.markup import HTML
from openedx.core.lib.api.authentication import BearerAuthenticationAllowInactiveUser
from openedx.core.lib.api.view_utils import view_auth_classes
from openedx.core.lib.cache_utils import CacheService
from openedx.core.lib.gating.services import GatingService
from openedx.core.lib.jwt import unpack_jwt
from openedx.core.lib.license import wrap_with_license
from openedx.core.lib.mobile_utils import is_request_from_mobile_app
from openedx.core.lib.url_utils import quote_slashes, unquote_slashes
from openedx.core.lib.xblock_services.call_to_action import CallToActionService
from openedx.core.lib.xblock_utils import (
    add_staff_markup,
    get_aside_from_xblock,
    hash_resource,
    is_xblock_aside,
    wrap_xblock,
)
from openedx.core.lib.xblock_utils import request_token as xblock_request_token
from openedx.features.content_type_gating.services import ContentTypeGatingService
from openedx.features.course_duration_limits.access import course_expiration_wrapper
from openedx.features.discounts.utils import offer_banner_wrapper
from xmodule.contentstore.django import contentstore
from xmodule.exceptions import NotFoundError as XModuleNotFoundError
from xmodule.library_tools import LegacyLibraryToolsService
from xmodule.modulestore.django import XBlockI18nService, modulestore
from xmodule.modulestore.exceptions import ItemNotFoundError
from xmodule.partitions.partitions_service import PartitionService
from xmodule.services import (
    EventPublishingService,
    RebindUserService,
    SettingsService,
    TeamsConfigurationService,
    XQueueService,
)
from xmodule.util.sandboxing import SandboxService
from xmodule.vertical_block import VerticalBlock
from xmodule.x_module import STUDENT_VIEW

if TYPE_CHECKING:
    from rest_framework.request import Request
    from xblock.core import XBlock
    from xblock.runtime import Runtime

    from xmodule.course_block import CourseBlock

log = logging.getLogger(__name__)

# TODO: course_id and course_key are used interchangeably in this file, which is wrong.
# Some brave person should make the variable names consistently someday, but the code's
# coupled enough that it's kind of tricky--you've been warned!


class LmsModuleRenderError(Exception):
    """
    An exception class for exceptions thrown by block_render that don't fit well elsewhere
    """
    pass  # pylint: disable=unnecessary-pass


def make_track_function(request):
    '''
    Make a tracking function that logs what happened.
    For use in ModuleStoreRuntime.
    '''
    from common.djangoapps.track import views as track_views

    def function(event_type, event):
        return track_views.server_track(request, event_type, event, page='x_module')
    return function


def toc_for_course(user, request, course, active_chapter, active_section, field_data_cache):
    '''
    Create a table of contents from the module store

    Return format:
    { 'chapters': [
            {'display_name': name, 'url_name': url_name, 'sections': SECTIONS, 'active': bool},
        ],
        'previous_of_active_section': {..},
        'next_of_active_section': {..}
    }

    where SECTIONS is a list
    [ {'display_name': name, 'url_name': url_name,
       'format': format, 'due': due, 'active' : bool, 'graded': bool}, ...]

    where previous_of_active_section and next_of_active_section have information on the
    next/previous sections of the active section.

    active is set for the section and chapter corresponding to the passed
    parameters, which are expected to be url_names of the chapter+section.
    Everything else comes from the xml, or defaults to "".

    chapters with name 'hidden' are skipped.

    NOTE: assumes that if we got this far, user has access to course.  Returns
    None if this is not the case.

    field_data_cache must include data from the course blocks and 2 levels of its descendants
    '''
    with modulestore().bulk_operations(course.id):
        course_block = get_block_for_descriptor(
            user, request, course, field_data_cache, course.id, course=course
        )
        if course_block is None:
            return None, None, None

        toc_chapters = []
        chapters = course_block.get_children()

        # Check for content which needs to be completed
        # before the rest of the content is made available
        required_content = milestones_helpers.get_required_content(course.id, user)

        # The user may not actually have to complete the entrance exam, if one is required
        if user_can_skip_entrance_exam(user, course):
            required_content = [content for content in required_content if not content == course.entrance_exam_id]

        previous_of_active_section, next_of_active_section = None, None
        last_processed_section, last_processed_chapter = None, None
        found_active_section = False
        for chapter in chapters:
            # Only show required content, if there is required content
            # chapter.hide_from_toc is read-only (bool)
            # xss-lint: disable=python-deprecated-display-name
            display_id = slugify(chapter.display_name_with_default_escaped)
            local_hide_from_toc = False
            if required_content:
                if str(chapter.location) not in required_content:
                    local_hide_from_toc = True

            # Skip the current chapter if a hide flag is tripped
            if chapter.hide_from_toc or local_hide_from_toc:
                continue

            sections = []
            for section in chapter.get_children():
                # skip the section if it is hidden from the user
                if section.hide_from_toc:
                    continue

                is_section_active = (chapter.url_name == active_chapter and section.url_name == active_section)
                if is_section_active:
                    found_active_section = True

                section_context = {
                    # xss-lint: disable=python-deprecated-display-name
                    'display_name': section.display_name_with_default_escaped,
                    'url_name': section.url_name,
                    'format': section.format if section.format is not None else '',
                    'due': section.due,
                    'active': is_section_active,
                    'graded': section.graded,
                }
                _add_timed_exam_info(user, course, section, section_context)

                # update next and previous of active section, if applicable
                if is_section_active:
                    if last_processed_section:
                        previous_of_active_section = last_processed_section.copy()
                        previous_of_active_section['chapter_url_name'] = last_processed_chapter.url_name
                elif found_active_section and not next_of_active_section:
                    next_of_active_section = section_context.copy()
                    next_of_active_section['chapter_url_name'] = chapter.url_name

                sections.append(section_context)
                last_processed_section = section_context
                last_processed_chapter = chapter

            toc_chapters.append({
                # xss-lint: disable=python-deprecated-display-name
                'display_name': chapter.display_name_with_default_escaped,
                'display_id': display_id,
                'url_name': chapter.url_name,
                'sections': sections,
                'active': chapter.url_name == active_chapter
            })
        return {
            'chapters': toc_chapters,
            'previous_of_active_section': previous_of_active_section,
            'next_of_active_section': next_of_active_section,
        }


def _add_timed_exam_info(user, course, section, section_context):
    """
    Add in rendering context if exam is a timed exam (which includes proctored)
    """
    section_is_time_limited = (
        getattr(section, 'is_time_limited', False) and
        settings.ENABLE_SPECIAL_EXAMS
    )
    if section_is_time_limited:
        # call into edx_proctoring subsystem
        # to get relevant proctoring information regarding this
        # level of the courseware
        #
        # This will return None, if (user, course_id, content_id)
        # is not applicable
        timed_exam_attempt_context = None
        try:
            timed_exam_attempt_context = get_attempt_status_summary(
                user.id,
                str(course.id),
                str(section.location)
            )
        except Exception as ex:  # pylint: disable=broad-except
            # safety net in case something blows up in edx_proctoring
            # as this is just informational descriptions, it is better
            # to log and continue (which is safe) than to have it be an
            # unhandled exception
            log.exception(ex)

        if timed_exam_attempt_context:
            # yes, user has proctoring context about
            # this level of the courseware
            # so add to the accordion data context
            section_context.update({
                'proctoring': timed_exam_attempt_context,
            })


def get_block(user, request, usage_key, field_data_cache, position=None, log_if_not_found=True,
              wrap_xblock_display=True, grade_bucket_type=None, depth=0, static_asset_path='', course=None,
              will_recheck_access=False):
    """
    Get an instance of the XBlock class identified by location,
    setting the state based on an existing StudentModule, or creating one if none
    exists.

    Arguments:
      - user                  : User for whom we're getting the block
      - request               : current django HTTPrequest.  Note: request.user isn't used for anything--all auth
                                and such works based on user.
      - usage_key             : A UsageKey object identifying the module to load
      - field_data_cache      : a FieldDataCache
      - position              : Extra information from URL for user-specified position within module.
                                It is used to determine the active tab within the `SequenceBlock`/subsection.
                                Once the legacy course experience is removed, it should be safe to remove this, too.
      - log_if_not_found      : If this is True, we log a debug message if we cannot find the requested xmodule.
      - wrap_xblock_display   : If this is True, wrap the output display in a single div to allow for the
                                XModule javascript to be bound correctly
      - depth                 : number of levels of descendents to cache when loading this module.
                                None means cache all descendents
      - static_asset_path     : static asset path to use (overrides block's value); needed
                                by get_course_info_section, because info section modules
                                do not have a course as the parent module, and thus do not
                                inherit this lms key value.
      - will_recheck_access   : If True, the caller commits to re-checking access on each child XBlock
                                before rendering the content in order to display access error messages
                                to the user.

    Returns: XBlock instance, or None if the user does not have access to the
    block.  If there's an error, will try to return an instance of ErrorBlock
    if possible.  If not possible, return None.
    """
    try:
        block = modulestore().get_item(usage_key, depth=depth)
        return get_block_for_descriptor(user, request, block, field_data_cache, usage_key.course_key,
                                        position=position,
                                        wrap_xblock_display=wrap_xblock_display,
                                        grade_bucket_type=grade_bucket_type,
                                        static_asset_path=static_asset_path,
                                        course=course, will_recheck_access=will_recheck_access)
    except ItemNotFoundError:
        if log_if_not_found:
            log.debug("Error in get_block: ItemNotFoundError")
        return None

    except:  # pylint: disable=W0702
        # Something has gone terribly wrong, but still not letting it turn into a 500.
        log.exception("Error in get_block")
        return None


def display_access_messages(user, block, view, frag, context):  # pylint: disable=W0613
    """
    An XBlock wrapper that replaces the content fragment with a fragment or message determined by
    the has_access check.
    """
    blocked_prior_sibling = RequestCache('display_access_messages_prior_sibling')

    load_access = has_access(user, 'load', block, block.scope_ids.usage_id.course_key)
    if load_access:
        blocked_prior_sibling.delete(block.parent)
        return frag

    prior_sibling = blocked_prior_sibling.get_cached_response(block.parent)

    if prior_sibling.is_found and prior_sibling.value.error_code == load_access.error_code:
        return Fragment("")
    else:
        blocked_prior_sibling.set(block.parent, load_access)

    if load_access.user_fragment:
        msg_fragment = load_access.user_fragment
    elif load_access.user_message:
        msg_fragment = Fragment(textwrap.dedent(HTML("""\
            <div>{}</div>
        """).format(load_access.user_message)))
    else:
        msg_fragment = Fragment("")

    if load_access.developer_message and has_access(user, 'staff', block, block.scope_ids.usage_id.course_key):
        msg_fragment.content += textwrap.dedent(HTML("""\
            <div>{}</div>
        """).format(load_access.developer_message))

    return msg_fragment


# pylint: disable=too-many-statements
def get_block_for_descriptor(
    user: User | AnonymousUser,
    request: Request | None,
    block: XBlock,
    field_data_cache: FieldDataCache | None,
    course_key: CourseKey,
    position: int | None = None,
    wrap_xblock_display: bool = True,
    grade_bucket_type: str | None = None,
    static_asset_path: str = '',
    disable_staff_debug_info: bool = False,
    course: CourseBlock | None = None,
    will_recheck_access: bool = False,
    track_function: Callable[[str, dict], None] | None = None,
    student_data: KvsFieldData | None = None,
    request_token: str | None = None,
    user_location: str | None = None,
) -> XBlock | None:
    """
    Implements get_block, extracting out the request-specific functionality.

    disable_staff_debug_info : If this is True, exclude staff debug information in the rendering of the block.

    See get_block() docstring for further details.
    """
    if request:
        track_function = track_function or make_track_function(request)
        user_location = user_location or getattr(request, 'session', {}).get('country_code')
        request_token = request_token or xblock_request_token(request)

    if not student_data:
        student_kvs = DjangoKeyValueStore(field_data_cache)
        if is_masquerading_as_specific_student(user, course_key):
            student_kvs = MasqueradingKeyValueStore(student_kvs, request.session)
        student_data = KvsFieldData(student_kvs)

    # The runtime is already shared between XBlocks. If there are no wrappers, it is the first initialization.
    should_recreate_runtime = not block.runtime.wrappers

    # If the runtime was prepared for another user, it should be recreated.
    # This part can be removed if we remove all user-specific handling from the runtime services and pull this
    # information directly from XBlocks during the service initialization.
    if not should_recreate_runtime:
        # If the user service is absent (which should never happen), the runtime should be reinitialized.
        # We retrieve this service directly to bypass service declaration checks.
        if user_service := block.runtime._services.get('user'):  # pylint: disable=protected-access
            # Check the user ID bound to the runtime. This operation can run often for complex course structures, so we
            # are accessing the protected attribute of the user service to reduce the number of queries.
            should_recreate_runtime = user.id != user_service._django_user.id  # pylint: disable=protected-access
        else:
            should_recreate_runtime = True

    if should_recreate_runtime:
        prepare_runtime_for_user(
            user=user,
            student_data=student_data,  # These have implicit user bindings, the rest of args are considered not to
            runtime=block.runtime,
            course_id=course_key,
            track_function=track_function,
            wrap_xblock_display=wrap_xblock_display,
            grade_bucket_type=grade_bucket_type,
            static_asset_path=static_asset_path,
            user_location=user_location,
            request_token=request_token,
            disable_staff_debug_info=disable_staff_debug_info,
            course=course,
            will_recheck_access=will_recheck_access,
        )

    # Pass position specified in URL to runtime.
    if position is not None:
        try:
            position = int(position)
        except (ValueError, TypeError):
            log.exception('Non-integer %r passed as position.', position)
            position = None

    block.runtime.set('position', position)

    block.bind_for_student(
        user.id,
        [
            partial(DateLookupFieldData, course_id=course_key, user=user),
            partial(OverrideFieldData.wrap, user, course),
            partial(LmsFieldData, student_data=student_data),
        ],
    )

    # Do not check access when it's a noauth request.
    # Not that the access check needs to happen after the block is bound
    # for the student, since there may be field override data for the student
    # that affects xblock visibility.
    user_needs_access_check = getattr(user, 'known', True) and not isinstance(user, SystemUser)
    if user_needs_access_check:
        access = has_access(user, 'load', block, course_key)
        # A block should only be returned if either the user has access, or the user doesn't have access, but
        # the failed access has a message for the user and the caller of this function specifies it will check access
        # again. This allows blocks to show specific error message or upsells when access is denied.
        caller_will_handle_access_error = (
            not access
            and will_recheck_access
            and (access.user_message or access.user_fragment)
        )
        if access or caller_will_handle_access_error:
            block.has_access_error = bool(caller_will_handle_access_error)
            return block
        return None
    return block


def prepare_runtime_for_user(
        user: User | AnonymousUser,
        student_data: KvsFieldData,
        # Arguments preceding this comment have user binding, those following don't
        runtime: Runtime,
        course_id: CourseKey,
        track_function: Callable[[str, dict], None],
        request_token: str,
        position: int | None = None,
        wrap_xblock_display: bool = True,
        grade_bucket_type: str | None = None,
        static_asset_path: str = '',
        user_location: str | None = None,
        disable_staff_debug_info: bool = False,
        course: CourseBlock | None = None,
        will_recheck_access: bool = False,
):
    """
    Helper function that binds the given xblock to a user and student_data to a user and the block.

    The purpose of this function is to factor out everywhere a user is implicitly bound when creating a module,
    to allow an existing block to be re-bound to a user.

    The arguments fall into two categories: those that have explicit or implicit user binding, which are user
    and student_data, and those don't and are used to instantiate the service required in LMS, which
    are all the other arguments.

    Arguments:
        see arguments for get_block()
        request_token (str): A token unique to the request use by xblock initialization
    """

    def inner_get_block(block: XBlock) -> XBlock | None:
        """
        Delegate to get_block_for_descriptor() with all values except `block` set.

        Because it does an access check, it may return None.
        """
        return get_block_for_descriptor(
            user=user,
            request=None,
            field_data_cache=None,
            block=block,
            student_data=student_data,
            course_key=course_id,
            track_function=track_function,
            request_token=request_token,
            position=position,
            wrap_xblock_display=wrap_xblock_display,
            grade_bucket_type=grade_bucket_type,
            static_asset_path=static_asset_path,
            user_location=user_location,
            course=course,
            will_recheck_access=will_recheck_access,
        )

    # Build a list of wrapping functions that will be applied in order
    # to the Fragment content coming out of the xblocks that are about to be rendered.
    block_wrappers = []

    if is_masquerading_as_specific_student(user, course_id):
        block_wrappers.append(filter_displayed_blocks)

    mako_service = MakoService()
    if settings.LICENSING:
        block_wrappers.append(partial(wrap_with_license, mako_service=mako_service))

    # TEMPORARY HACK to keep edXNotes working. See the docstring of wrap_with_edxnotes.
    # This goes before wrap_xblock so that the edXNotes wrapper ends up inside of the XBlock's div.
    if settings.ENABLE_EDXNOTES:
        block_wrappers.append(partial(wrap_with_edxnotes, user, course))

    # Wrap the output display in a single div to allow for the XBlock
    # javascript to be bound correctly
    if wrap_xblock_display is True:
        block_wrappers.append(partial(
            wrap_xblock,
            'LmsRuntime',
            extra_data={'course-id': str(course_id)},
            usage_id_serializer=lambda usage_id: quote_slashes(str(usage_id)),
            request_token=request_token,
        ))

    replace_url_service = partial(
        ReplaceURLService,
        static_asset_path=static_asset_path,
        jump_to_id_base_url=reverse('jump_to_id', kwargs={'course_id': str(course_id), 'module_id': ''}),
    )

    # Rewrite static urls with course-specific absolute urls
    block_wrappers.append(partial(replace_urls_wrapper, replace_url_service=replace_url_service))

    block_wrappers.append(partial(display_access_messages, user))
    block_wrappers.append(partial(course_expiration_wrapper, user))
    block_wrappers.append(partial(offer_banner_wrapper, user))

    user_is_staff = bool(has_access(user, 'staff', course_id))

    if settings.DISPLAY_DEBUG_INFO_TO_STAFF:
        if user_is_staff or is_masquerading_as_specific_student(user, course_id):
            # When masquerading as a specific student, we want to show the debug button
            # unconditionally to enable resetting the state of the student we are masquerading as.
            # We already know the user has staff access when masquerading is active.
            block_wrappers.append(partial(add_staff_markup, user, disable_staff_debug_info))

    store = modulestore()

    services = {
        'fs': FSService(),
        'mako': mako_service,
        'user': DjangoXBlockUserService(
            user,
            user_is_beta_tester=CourseBetaTesterRole(course_id).has_user(user),
            user_is_staff=user_is_staff,
            user_is_global_staff=bool(has_access(user, 'staff', 'global')),
            user_role=get_user_role(user, course_id),
            anonymous_user_id=anonymous_id_for_user(user, course_id),
            # See the docstring of `DjangoXBlockUserService`.
            deprecated_anonymous_user_id=anonymous_id_for_user(user, None),
            request_country_code=user_location,
        ),
        'verification': XBlockVerificationService(),
        'proctoring': ProctoringService(),
        'milestones': milestones_helpers.get_service(),
        'credit': CreditService(),
        'bookmarks': BookmarksService(user=user),
        'gating': GatingService(),
        'grade_utils': GradesUtilService(course_id=course_id),
        'user_state': UserStateService(),
        'content_type_gating': ContentTypeGatingService(),
        'cache': CacheService(cache),
        'sandbox': SandboxService(contentstore=contentstore, course_id=course_id),
        'replace_urls': replace_url_service,
        # Rebind module service to deal with noauth modules getting attached to users.
        'rebind_user': RebindUserService(
            user,
            course_id,
            track_function=track_function,
            position=position,
            wrap_xblock_display=wrap_xblock_display,
            grade_bucket_type=grade_bucket_type,
            static_asset_path=static_asset_path,
            user_location=user_location,
            request_token=request_token,
            will_recheck_access=will_recheck_access,
        ),
        'completion': CompletionService(user=user, context_key=course_id) if user and user.is_authenticated else None,
        'i18n': XBlockI18nService,
        'library_tools': LegacyLibraryToolsService(store, user_id=user.id if user else None),
        'partitions': PartitionService(course_id=course_id, cache=DEFAULT_REQUEST_CACHE.data),
        'settings': SettingsService(),
        'user_tags': UserTagsService(user=user, course_id=course_id),
        'teams': TeamsService(),
        'teams_configuration': TeamsConfigurationService(),
        'call_to_action': CallToActionService(),
        'publish': EventPublishingService(user, course_id, track_function),
        'enrollments': EnrollmentsService(),
        'video_config': VideoConfigService(),
        'discussion_config_service': DiscussionConfigService(),
        'xqueue': XQueueService,
    }

    runtime.get_block_for_descriptor = inner_get_block

    runtime.wrappers = block_wrappers
    runtime._services.update(services)  # pylint: disable=protected-access
    runtime.request_token = request_token
    runtime.wrap_asides_override = lms_wrappers_aside
    runtime.applicable_aside_types_override = lms_applicable_aside_types


def load_single_xblock(request, user_id, course_id, usage_key_string, course=None, will_recheck_access=False):
    """
    Load a single XBlock identified by usage_key_string.

    Nothing in the platform calls this outside of tests since the xqueue_callback view
    was removed.  It stays for the feedback block in xblocks-extra until both callers
    move off it: https://github.com/openedx/openedx-platform/issues/39434
    """
    usage_key = UsageKey.from_string(usage_key_string)
    course_key = CourseKey.from_string(course_id)
    usage_key = usage_key.map_into_course(course_key)
    user = User.objects.get(id=user_id)
    field_data_cache = FieldDataCache.cache_for_block_descendents(
        course_key,
        user,
        modulestore().get_item(usage_key),
        depth=0,
    )
    instance = get_block(
        user,
        request,
        usage_key,
        field_data_cache,
        grade_bucket_type='xqueue',
        course=course,
        will_recheck_access=will_recheck_access
    )
    if instance is None:
        msg = f"No module {usage_key_string} for user {user}--access denied?"
        log.debug(msg)
        raise Http404
    return instance


@csrf_exempt
@xframe_options_exempt
@transaction.non_atomic_requests
def handle_xblock_callback_noauth(request, course_id, usage_id, handler, suffix=None):
    """
    Entry point for unauthenticated XBlock handlers.

    Only the handlers listed in ``settings.XBLOCK_NOAUTH_HANDLER_ALLOWLIST`` can be called here. This view is
    exempt from CSRF checks, so the handler always runs as an anonymous user, even if the request carries a
    session, and the block's access checks are skipped.
    """
    request.user = AnonymousUser()
    request.user.known = False

    course_key = CourseKey.from_string(course_id)
    with modulestore().bulk_operations(course_key):
        course = modulestore().get_course(course_key, depth=0)
        return _invoke_xblock_handler(request, course_id, usage_id, handler, suffix, course=course, noauth=True)


@csrf_exempt
@xframe_options_exempt
@transaction.non_atomic_requests
def handle_xblock_callback(request, course_id, usage_id, handler, suffix=None):
    """
    Generic view for extensions. This is where AJAX calls go.

    Arguments:
        request (Request): Django request.
        course_id (str): Course containing the block
        usage_id (str)
        handler (str)
        suffix (str)

    Raises:
        HttpResponseForbidden: If the request method is not `GET` and user is not authenticated.
        Http404: If the course is not found in the modulestore.
    """
    # In this case, we are using Session based authentication, so we need to check CSRF token.
    if request.user.is_authenticated:
        error = CsrfViewMiddleware(get_response=lambda request: None).process_view(request, None, (), {})
        if error:
            return error

    # We are reusing DRF logic to provide support for JWT and Oauth2. We abandoned the idea of using DRF view here
    # to avoid introducing backwards-incompatible changes.
    # You can see https://github.com/openedx/XBlock/pull/383 for more details.
    else:
        authentication_classes = (JwtAuthentication, BearerAuthenticationAllowInactiveUser)
        authenticators = [auth() for auth in authentication_classes]

        for authenticator in authenticators:
            try:
                user_auth_tuple = authenticator.authenticate(request)
            except APIException:
                log.exception(
                    "XBlock handler %r failed to authenticate with %s", handler, authenticator.__class__.__name__
                )
            else:
                if user_auth_tuple is not None:
                    # When using JWT authentication, the second element contains the JWT token. We need it to determine
                    # whether the application that issued the token is restricted.
                    request.user, request.auth = user_auth_tuple
                    # This is verified by the `JwtRestrictedApplication` before it decodes the token.
                    request.successful_authenticator = authenticator
                    break

    # NOTE (CCB): Allow anonymous GET calls (e.g. for transcripts). Modifying this view is simpler than updating
    # the XBlocks to use `handle_xblock_callback_noauth`. Anonymous GET calls still go through the block's
    # access checks, so they only reach blocks that an anonymous user is allowed to load.
    # Block all request types coming from restricted applications.
    if (
        request.method != 'GET' and not (request.user and request.user.is_authenticated)
    ) or JwtRestrictedApplication().has_permission(request, None):  # type: ignore
        return HttpResponseForbidden('Unauthenticated')

    try:
        course_key = CourseKey.from_string(course_id)
    except InvalidKeyError:
        raise Http404(f'{course_id} is not a valid course key')  # pylint: disable=raise-missing-from  # noqa: B904

    with modulestore().bulk_operations(course_key):
        try:
            course = modulestore().get_course(course_key)
        except ItemNotFoundError:
            raise Http404(f'{course_id} does not exist in the modulestore')  # pylint: disable=raise-missing-from  # noqa: B904

        return _invoke_xblock_handler(request, course_id, usage_id, handler, suffix, course=course)


@lru_cache
def _get_noauth_handlers(handler_paths: tuple[str, ...]) -> frozenset[Callable]:
    """
    Import the handler methods named by dotted paths in ``settings.XBLOCK_NOAUTH_HANDLER_ALLOWLIST``.

    Paths that cannot be imported (for example, from an XBlock package that isn't installed) are skipped.
    """
    handlers = set()
    for handler_path in handler_paths:
        class_path, _, method_name = handler_path.rpartition('.')
        try:
            handlers.add(getattr(import_string(class_path), method_name))
        except (ImportError, AttributeError):
            log.warning("Skipping XBLOCK_NOAUTH_HANDLER_ALLOWLIST entry %r: it could not be imported", handler_path)
    return frozenset(handlers)


def _is_noauth_handler_allowed(handler_instance, handler: str) -> bool:
    """
    Return True if ``handler`` on ``handler_instance`` may be called through the noauth handler URL.

    The method is looked up on the instance's class, so a subclass that overrides an allowed handler
    has to be allowed separately.
    """
    handler_method = getattr(type(handler_instance), handler, None)
    allowed = _get_noauth_handlers(tuple(settings.XBLOCK_NOAUTH_HANDLER_ALLOWLIST))
    return handler_method is not None and handler_method in allowed


def _get_usage_key_for_course(course_key, usage_id) -> UsageKey:
    """
    Returns UsageKey mapped into the course for a given usage_id string
    """
    try:
        return UsageKey.from_string(unquote_slashes(usage_id)).map_into_course(course_key)
    except InvalidKeyError as exc:
        raise Http404("Invalid location") from exc


def _get_block_by_usage_key(usage_key):
    """
    Gets a block instance based on a mapped-to-course usage_key

    Returns (instance, tracking_context)
    """
    try:
        block = modulestore().get_item(usage_key)
        block_orig_usage_key, block_orig_version = modulestore().get_block_original_usage(usage_key)
    except ItemNotFoundError as exc:
        log.warning(
            "Invalid location for course id %s: %s",
            usage_key.course_key,
            usage_key
        )
        raise Http404 from exc

    tracking_context = {
        'module': {
            # xss-lint: disable=python-deprecated-display-name
            'display_name': block.display_name_with_default_escaped,
            'usage_key': str(block.location),
        }
    }

    # For blocks that are inherited from a content library, we add some additional metadata:
    if block_orig_usage_key is not None:
        tracking_context['module']['original_usage_key'] = str(block_orig_usage_key)
        tracking_context['module']['original_usage_version'] = str(block_orig_version)

    return block, tracking_context


def get_block_by_usage_id(request, course_id, usage_id, disable_staff_debug_info=False, course=None,
                          will_recheck_access=False, field_data_cache_depth=None, field_data_cache=None):
    """
    Gets a block instance based on its `usage_id` in a course, for a given request/user

    Arguments:
        field_data_cache_depth: depth passed through to
            FieldDataCache.cache_for_block_descendents. None (the default) prefetches every
            descendant, matching historical behavior. Used by the incremental assessment load
            (see render_xblock_children) so a batch of children only prefetches state for
            themselves, not their own descendants.
        field_data_cache: optional FieldDataCache to populate and bind the block with,
            instead of building a new one. The runtime binding the block is shared with
            every block loaded through it later in the request, so a caller that adds more
            state to this cache afterwards makes that state visible to those blocks too.

    Returns (instance, tracking_context)
    """
    course_key = CourseKey.from_string(course_id)
    usage_key = _get_usage_key_for_course(course_key, usage_id)
    block, tracking_context = _get_block_by_usage_key(usage_key)

    _, user = setup_masquerade(request, course_key, has_access(request.user, 'staff', block, course_key))
    if field_data_cache is None:
        field_data_cache = FieldDataCache.cache_for_block_descendents(
            course_key,
            user,
            block,
            depth=field_data_cache_depth,
            read_only=CrawlersConfig.is_crawler(request),
        )
    else:
        field_data_cache.add_block_descendents(block, depth=field_data_cache_depth)
    instance = get_block_for_descriptor(
        user,
        request,
        block,
        field_data_cache,
        usage_key.course_key,
        disable_staff_debug_info=disable_staff_debug_info,
        course=course,
        will_recheck_access=will_recheck_access,
    )
    if instance is None:
        # Either permissions just changed, or someone is trying to be clever
        # and load something they shouldn't have access to.
        log.debug("No module %s for user %s -- access denied?", usage_key, user)
        raise Http404

    return instance, tracking_context


def _invoke_xblock_handler(request, course_id, usage_id, handler, suffix, course=None, noauth=False):
    """
    Invoke an XBlock handler, either authenticated or not.

    Arguments:
        request (HttpRequest): the current request
        course_id (str): A string of the form org/course/run
        usage_id (str): A string of the form i4x://org/course/category/name@revision
        handler (str): The name of the handler to invoke
        suffix (str): The suffix to pass to the handler when invoked
        noauth (bool): True for the unauthenticated handler URL, which only allows the handlers in
            ``settings.XBLOCK_NOAUTH_HANDLER_ALLOWLIST``
    """

    # Check submitted files
    files = request.FILES or {}
    error_msg = _check_files_limits(files)
    if error_msg:
        return JsonResponse({'success': error_msg}, status=413)

    # Make a CourseKey from the course_id, raising a 404 upon parse error.
    try:
        course_key = CourseKey.from_string(course_id)
    except InvalidKeyError as exc:
        raise Http404 from exc

    set_custom_attributes_for_course_key(course_key)

    with modulestore().bulk_operations(course_key):
        usage_key = _get_usage_key_for_course(course_key, usage_id)
        if is_xblock_aside(usage_key):
            # Get the usage key for the block being wrapped by the aside (not the aside itself)
            block_usage_key = usage_key.usage_key
        else:
            block_usage_key = usage_key

        # Peek at the handler method to see if it actually wants to check access itself. (The handler may not want
        # inaccessible blocks stripped from the tree.) This ends up doing two modulestore lookups for the block,
        # but the blocks should be available in the request cache the second time.
        # At the time of writing, this is only used by one handler. If this usage grows, we may want to re-evaluate
        # how we do this to something more elegant. If you are the author of a third party block that decides it wants
        # to set this too, please let us know so we can consider making this easier / better-documented.
        block, _ = _get_block_by_usage_key(block_usage_key)
        handler_method = getattr(block, handler, False)
        will_recheck_access = handler_method and getattr(handler_method, 'will_recheck_access', False)

        instance, tracking_context = get_block_by_usage_id(
            request, course_id, str(block_usage_key), course=course, will_recheck_access=will_recheck_access,
        )

        # Name the transaction so that we can view XBlock handlers separately in
        # New Relic. The suffix is necessary for XBlock handlers because the
        # "handler" in those cases is always just "xmodule_handler".
        nr_tx_name = f"{instance.__class__.__name__}.{handler}"
        nr_tx_name += f"/{suffix}" if (suffix and handler == "xmodule_handler") else ""
        set_monitoring_transaction_name(nr_tx_name, group="Python/XBlock/Handler")

        if is_xblock_aside(usage_key):
            # In this case, 'instance' is the XBlock being wrapped by the aside, so
            # the actual aside instance needs to be retrieved in order to invoke its
            # handler method.
            handler_instance = get_aside_from_xblock(instance, usage_key.aside_type)
        else:
            handler_instance = instance

        if noauth and not _is_noauth_handler_allowed(handler_instance, handler):
            log.info("XBlock handler %r on %s is not allowed on the noauth handler URL", handler, usage_key)
            raise Http404

        tracking_context_name = 'module_callback_handler'
        req = django_to_webob_request(request)
        try:
            with tracker.get_tracker().context(tracking_context_name, tracking_context):
                resp = handler_instance.handle(handler, req, suffix)
                if suffix == 'problem_check' \
                        and course \
                        and getattr(course, 'entrance_exam_enabled', False) \
                        and getattr(instance, 'in_entrance_exam', False):
                    ee_data = {'entrance_exam_passed': user_has_passed_entrance_exam(request.user, course)}
                    resp = append_data_to_webob_response(resp, ee_data)

        except NoSuchHandlerError:
            log.exception("XBlock %s attempted to access missing handler %r", instance, handler)
            raise Http404  # pylint: disable=raise-missing-from  # noqa: B904

        # If we can't find the block, respond with a 404
        except (XModuleNotFoundError, NotFoundError, TranscriptNotFoundError):
            log.exception("Module indicating to user that request doesn't exist")
            raise Http404  # pylint: disable=raise-missing-from  # noqa: B904

        # For XBlock-specific errors, we log the error and respond with an error message
        except ProcessingError as err:
            log.warning("Module encountered an error while processing AJAX call",
                        exc_info=True)
            return JsonResponse({'success': err.args[0]}, status=200)

        # If any other error occurred, re-raise it to trigger a 500 response
        except Exception:
            log.exception("error executing xblock handler")
            raise

    return webob_to_django_response(resp)


@api_view(['GET'])
@view_auth_classes(is_authenticated=True)
def xblock_view(request, course_id, usage_id, view_name):
    """
    Returns the rendered view of a given XBlock, with related resources

    Returns a json object containing two keys:
        html: The rendered html of the view
        resources: A list of tuples where the first element is the resource hash, and
            the second is the resource description
    """
    if not settings.ENABLE_XBLOCK_VIEW_ENDPOINT:
        log.warning("Attempt to use deactivated XBlock view endpoint -"
                    " see ENABLE_XBLOCK_VIEW_ENDPOINT")
        raise Http404

    try:
        course_key = CourseKey.from_string(course_id)
    except InvalidKeyError:
        raise Http404("Invalid location")  # pylint: disable=raise-missing-from  # noqa: B904

    with modulestore().bulk_operations(course_key):
        course = modulestore().get_course(course_key)
        instance, _ = get_block_by_usage_id(request, course_id, usage_id, course=course)

        try:
            fragment = instance.render(view_name, context=request.GET)
        except NoSuchViewError:
            log.exception("Attempt to render missing view on %s: %s", instance, view_name)
            raise Http404  # pylint: disable=raise-missing-from  # noqa: B904

        hashed_resources = OrderedDict()
        for resource in fragment.resources:
            hashed_resources[hash_resource(resource)] = resource

        return JsonResponse({
            'html': fragment.content,
            'resources': list(hashed_resources.items()),
            'csrf_token': str(csrf(request)['csrf_token']),
        })


def _check_files_limits(files):
    """
    Check if the files in a request are under the limits defined by
    `settings.MAX_FILEUPLOADS_PER_INPUT` and
    `settings.STUDENT_FILEUPLOAD_MAX_SIZE`.

    Returns None if files are correct or an error messages otherwise.
    """
    for fileinput_id in files.keys():
        inputfiles = files.getlist(fileinput_id)

        # Check number of files submitted
        if len(inputfiles) > settings.MAX_FILEUPLOADS_PER_INPUT:
            msg = 'Submission aborted! Maximum %d files may be submitted at once' % \
                  settings.MAX_FILEUPLOADS_PER_INPUT  # noqa: UP031
            return msg

        # Check file sizes
        for inputfile in inputfiles:
            if inputfile.size > settings.STUDENT_FILEUPLOAD_MAX_SIZE:  # Bytes
                msg = 'Submission aborted! Your file "%s" is too large (max size: %d MB)' % \
                      (inputfile.name, settings.STUDENT_FILEUPLOAD_MAX_SIZE / (1000 ** 2))  # noqa: UP031
                return msg

    return None


def append_data_to_webob_response(response, data):
    """
    Appends data to a JSON webob response.

    Arguments:
        response (webob response object):  the webob response object that needs to be modified
        data (dict):  dictionary containing data that needs to be appended to response body

    Returns:
        (webob response object):  webob response with updated body.

    """
    if getattr(response, 'content_type', None) == 'application/json':
        json_input = response.body.decode('utf-8') if isinstance(response.body, bytes) else response.body
        response_data = json.loads(json_input)
        response_data.update(data)
        response.body = json.dumps(response_data).encode('utf-8')
    return response


def get_student_view_context(request, is_learning_mfe):
    """
    Return the context render_xblock renders a block with, built from `request`.

    The page that shows the block passes its display settings as query parameters, and
    they all go into the context. render_xblock_children uses this too, so the children it
    renders get the same context as those the unit page rendered itself.

    Arguments:
        is_learning_mfe (bool): whether the block is shown in the Learning MFE. Callers
            pass it in because only the request for the unit page itself can tell, from
            its Referer (see is_request_from_learning_mfe).
    """
    student_view_context = request.GET.dict()
    student_view_context['show_bookmark_button'] = request.GET.get('show_bookmark_button', '0') == '1'
    student_view_context['show_title'] = request.GET.get('show_title', '1') == '1'
    student_view_context['is_learning_mfe'] = is_learning_mfe
    # Right now, we only care about this in regards to the Learning MFE because it results
    # in a bad UX if we display blocks with access errors (repeated upgrade messaging).
    # If other use cases appear, consider removing the is_learning_mfe check or switching this
    # to be its own query parameter that can toggle the behavior.
    student_view_context['hide_access_error_blocks'] = is_learning_mfe and request.GET.get('recheck_access') == '1'
    student_view_context['is_mobile_app'] = is_request_from_mobile_app(request)
    return student_view_context


def enclosing_sequence_for_gating_checks(block):
    """
    Return the first ancestor of this block that is a SequenceDescriptor.

    Returns None if there is no such ancestor. Returns None if you call it on a
    SequenceDescriptor directly.

    We explicitly test against the three known tag types that map to sequences
    (even though two of them have been long since deprecated and are never
    used). We _don't_ test against SequentialDescriptor directly because:

    1. A direct comparison on the type fails because we magically mix it into a
       SequenceDescriptorWithMixins object.
    2. An isinstance check doesn't give us the right behavior because Courses
       and Sections both subclass SequenceDescriptor. >_<

    Also important to note that some content isn't contained in Sequences at
    all. LabXchange uses learning pathways, but even content inside courses like
    `static_tab`, `book`, and `about` live outside the sequence hierarchy.
    """
    seq_tags = ['sequential']

    # If it's being called on a Sequence itself, then don't bother crawling the
    # ancestor tree, because all the sequence metadata we need for gating checks
    # will happen automatically when rendering the render_xblock view anyway,
    # and we don't want weird, weird edge cases where you have nested Sequences
    # (which would probably "work" in terms of OLX import).
    if block.location.block_type in seq_tags:
        return None

    ancestor = block
    while ancestor and ancestor.location.block_type not in seq_tags:
        ancestor = ancestor.get_parent()  # Note: CourseBlock's parent is None

    if ancestor:
        # get_parent() returns a parent block instance cached on the block which does not
        # have user data bound to it so we need to get it again with get_block() which will set up everything.
        return block.runtime.get_block(ancestor.location)
    return None


def _check_sequence_exam_access(request, location, leeway=0):
    """
    Checks the client request for an exam access token for a sequence.
    Exam access is always granted at the sequence block. This method of gating is
    only used by the edx-exams system and NOT edx-proctoring.

    A token that expired at most `leeway` seconds ago is still accepted.
    """
    if request.user.is_staff or is_masquerading_as_specific_student(request.user, location.course_key):
        return True

    exam_access_token = request.GET.get('exam_access')
    if exam_access_token:
        try:
            # unpack will validate both expiration (with the leeway) and the requesting user
            # matches the token user
            exam_access_unpacked = unpack_jwt(exam_access_token, request.user.id, leeway=leeway)
        except:  # pylint: disable=bare-except
            log.exception(f"Failed to validate exam access token. user_id={request.user.id} location={location}")
            return False

        return str(location) == exam_access_unpacked.get('content_id')

    return False


def get_sequence_gating_response(request, block, course, exam_access_leeway=0):
    """
    Return the response to send instead of `block` when its sequence is gated for this
    learner, or None when the block may be rendered.

    render_xblock sends this response. render_xblock_children refuses the whole batch
    instead, so the incremental assessment load can't be used to read gated content.

    `exam_access_leeway` is how many seconds after it expires an edx-exams access token is
    still accepted.
    """
    # Some content gating happens only at the Sequence level (e.g. "has this
    # timed exam started?").
    ancestor_sequence_block = enclosing_sequence_for_gating_checks(block)
    if ancestor_sequence_block:
        context = {'specific_masquerade': is_masquerading_as_specific_student(request.user, course.id)}
        # If the SequenceModule feels that gating is necessary, redirect
        # there so we can have some kind of error message at any rate.
        if ancestor_sequence_block.descendants_are_gated(context):
            return redirect(
                reverse(
                    'render_xblock',
                    kwargs={'usage_key_string': str(ancestor_sequence_block.location)}
                )
            )

    # For courses using an LTI provider managed by edx-exams:
    # Access to exam content is determined by edx-exams and passed to the LMS using a
    # JWT url param. There is no longer a need for exam gating or logic inside the
    # sequence block or its render call. descendants_are_gated shoule not return true
    # for these timed exams. Instead, sequences are assumed gated by default and we look for
    # an access token on the request to allow rendering to continue.
    if course.proctoring_provider == 'lti_external':
        seq_block = ancestor_sequence_block if ancestor_sequence_block else block
        if getattr(seq_block, 'is_time_limited', None):
            if not _check_sequence_exam_access(request, seq_block.location, leeway=exam_access_leeway):
                return HttpResponseForbidden("Access to exam content is restricted")

    return None


# Leaf block types counted by count_renderable_descendants. Only types whose render cost
# is significant are counted -- a unit with fifty short HTML blocks renders quickly and
# gains nothing from being split up.
INCREMENTAL_LOAD_COUNTED_BLOCK_TYPES = frozenset(['problem'])


def count_renderable_descendants(block, depth=4):
    """
    Estimate how many leaf blocks a learner will actually be shown under `block`.

    Used only to decide whether a unit is large enough to be worth loading incrementally.
    For randomized banks (blocks whose has_dynamic_children() is True, such as
    library_content / item_bank) this counts what the learner will see -- `max_count`, or
    the whole pool when it is unset or -1 -- rather than the full candidate pool.
    """
    if block is None or depth < 0:
        return 0

    has_dynamic_children = getattr(block, 'has_dynamic_children', None)
    if callable(has_dynamic_children) and has_dynamic_children():
        max_count = getattr(block, 'max_count', None)
        pool_size = len(getattr(block, 'children', None) or [])
        if isinstance(max_count, int) and max_count > 0:
            return min(max_count, pool_size) if pool_size else max_count
        # max_count of -1 (or unset) means "show all of them".
        # Dynamic blocks without max_count (e.g. split_test, randomize) are estimated
        # by their number of children, which can under- or over-count. This shifts the count
        # compared to the threshold, and may skip this enhancement where it might be
        # warranted. This could be improved in the future.
        return pool_size

    block_type = getattr(getattr(block, 'location', None), 'block_type', None)
    get_children = getattr(block, 'get_children', None)
    if not callable(get_children):
        return 1 if block_type in INCREMENTAL_LOAD_COUNTED_BLOCK_TYPES else 0

    children = get_children()
    if not children:
        return 1 if block_type in INCREMENTAL_LOAD_COUNTED_BLOCK_TYPES else 0

    return sum(count_renderable_descendants(child, depth=depth - 1) for child in children)


def should_use_incremental_load(request, block):
    """
    Return True when `block` should be rendered as a shell -- the first
    settings.INCREMENTAL_LOAD_EAGER_COUNT children rendered inline and the rest left as
    placeholders for XBlockChildren to fill in batches -- instead of rendering every
    child in one response.

    All of the following must hold:
    1. courseware.incremental_assessment_load is enabled for the course (kill switch,
       off by default).
    2. `block` is a vertical -- the only block the courseware iframe renders as a unit,
       and the only place a shell makes sense.
    3. The unit is big enough that a single render risks the upstream request timeout.
    4. The request is not from a mobile app -- mobile webviews have not been validated
       against the incremental-load bootstrap.
    """
    block_type = getattr(getattr(block, 'location', None), 'block_type', None)
    if block_type not in ('vertical', 'unit'):
        return False

    if is_request_from_mobile_app(request):
        return False

    course_key = block.location.course_key
    if not incremental_assessment_load_is_enabled(course_key):
        return False

    return count_renderable_descendants(block) > settings.INCREMENTAL_LOAD_PROBLEM_THRESHOLD


def _allowed_child_usage_keys(parent):
    """
    Return the set of usage keys the current learner is allowed to load under `parent`.

    This is the batch endpoint's security boundary: without it, a learner could ask for
    any usage key under a randomized bank, including problems it never assigned them.
    Dynamic blocks (has_dynamic_children() is True, such as library_content / item_bank)
    expose only the learner's persisted selection via get_child_blocks(); everything else
    exposes its ordinary children.
    """
    has_dynamic_children = getattr(parent, 'has_dynamic_children', None)
    get_child_blocks = getattr(parent, 'get_child_blocks', None)
    if callable(has_dynamic_children) and has_dynamic_children() and callable(get_child_blocks):
        children = get_child_blocks()
        return {child.location for child in children if child is not None}

    # ``children`` is a content-scoped field containing UsageKeys. Reading it does not
    # instantiate/bind the child blocks. Calling ``parent.get_children()`` here would
    # create child instances through the parent's shallow field-data cache; those
    # instances must not later be rendered with a different learner-state cache.
    child_usage_keys = getattr(parent, 'children', None)
    if isinstance(child_usage_keys, (list, tuple)):
        return {child_usage_key for child_usage_key in child_usage_keys if child_usage_key is not None}

    # Keep compatibility with XBlocks that do not expose their children as a normal
    # UsageKey list (and with older test doubles). This fallback is only an access check;
    # the endpoint still resolves the objects it renders from the modulestore below.
    children = parent.get_children()
    return {child.location for child in children if child is not None}


def _load_unbound_child_descriptors(child_usage_keys, parent=None):
    """
    Resolve child usage keys to fresh, unbound XBlock descriptors.

    The parent is intentionally not used for this lookup. A parent loaded with a shallow
    FieldDataCache can already have child instances bound to that cache. Reusing one of
    those instances and then passing a second cache to ``get_block_for_descriptor`` is
    unsafe because ``bind_for_student`` skips rebinding when the user id is unchanged.

    ``parent`` is optional and is used only to carry over the runtime's export filesystem
    setting, which ``XModuleMixin.get_child()`` normally copies to child instances.
    """
    descriptors = {}
    missing = []
    store = modulestore()
    for child_usage_key in child_usage_keys:
        try:
            descriptor = store.get_item(child_usage_key)
        except ItemNotFoundError:
            missing.append(child_usage_key)
            continue
        if descriptor is None:
            missing.append(child_usage_key)
            continue
        if parent is not None:
            descriptor.runtime.export_fs = parent.runtime.export_fs
        descriptors[child_usage_key] = descriptor
    return descriptors, missing


# edx-exams access tokens last a minute and the page forwards the one it was rendered with, so
# the batches accept it for a few minutes after it expires, so they can finish.
XBLOCK_CHILDREN_EXAM_ACCESS_LEEWAY = 5 * 60


def render_xblock_children(request, parent_usage_key, child_usage_keys, course=None):
    """
    Render a bounded batch of a unit's children and return their HTML and resources.

    Backs the XBlockChildren API that the incremental assessment load bootstrap calls
    repeatedly to fill in the placeholders VerticalBlock leaves for children past its
    eager-render window. One FieldDataCache is built for the whole batch, and the
    masquerade user is resolved once and reused for every child in it -- building a
    separate cache, or re-resolving masquerade, per child would multiply exactly the
    per-child render cost this feature exists to bound.

    The bootstrap forwards the unit page's query parameters (such as `recheck_access` and
    `exam_access`) and whether the page is in the Learning MFE (`is_learning_mfe`). With
    them, the batch gets the sequence gating render_xblock applies, and each child is
    rendered by the unit itself (VerticalBlock.render_child_blocks), with the context the
    unit page gave its own children.

    A child the unit would leave out (missing, not accessible to the learner, or skipped
    by a filter) comes back with empty HTML. A child that fails to render is reported in
    `errors` rather than failing the whole batch, so one bad problem doesn't cost the
    learner the rest of the batch.

    Returns:
        dict with `parent_usage_key`, `results` (list of `{usage_key, html}`), `errors`
        (list of `{usage_key, error, message}`) and `resources` (list of
        `[hash, {kind, data, mimetype, placement}]` for the JS and CSS the rendered
        children need).

    Raises:
        ValueError: the request is malformed, the batch is too large, or the parent is not
            a unit. Callers should map this to a 400.
        PermissionDenied: the unit's sequence is gated for this learner, for example a timed
            exam they haven't started.
    """
    if not child_usage_keys:
        raise ValueError('child_usage_keys is required')

    max_batch = settings.XBLOCK_CHILDREN_BATCH_MAX
    if len(child_usage_keys) > max_batch:
        raise ValueError(f'At most {max_batch} child_usage_keys are allowed per request')

    course_key = parent_usage_key.course_key
    staff_access = bool(has_access(request.user, 'staff', course_key))
    _, user = setup_masquerade(request, course_key, staff_access)
    recheck_access = request.GET.get('recheck_access') == '1'

    # One cache for the parent and the whole batch. Binding the parent prepares the shared
    # runtime around this cache, and blocks a child loads itself through that runtime --
    # e.g. the problem an item_bank / library_content child selected -- are bound with it
    # too, so they only see the learner's state if it is added to this same cache.
    field_data_cache = FieldDataCache([], course_key, user, read_only=CrawlersConfig.is_crawler(request))

    with modulestore().bulk_operations(course_key):
        parent, _ = get_block_by_usage_id(
            request,
            str(course_key),
            str(parent_usage_key),
            course=course,
            field_data_cache_depth=0,
            will_recheck_access=recheck_access,
            field_data_cache=field_data_cache,
        )
        if not isinstance(parent, VerticalBlock):
            raise ValueError('The parent must be a unit (vertical).')
        if get_sequence_gating_response(request, parent, course, XBLOCK_CHILDREN_EXAM_ACCESS_LEEWAY) is not None:
            raise PermissionDenied('The sequence this unit belongs to is gated for this learner.')

        requested = []
        errors = []
        allowed_keys = _allowed_child_usage_keys(parent)
        for child_key in child_usage_keys:
            if child_key in allowed_keys:
                requested.append(child_key)
            else:
                errors.append({
                    'usage_key': str(child_key),
                    'error': 'forbidden',
                    'message': "Block is not among this learner's children for that parent.",
                })

        results = []
        if not requested:
            return {'parent_usage_key': str(parent_usage_key), 'results': results, 'errors': errors, 'resources': []}

        # Resolve from the modulestore rather than reusing parent.get_children() instances.
        # The latter may already be bound to the parent's depth-0 cache for this same user.
        # Those instances would then skip rebinding when get_block_for_descriptor() is
        # called with the batch cache, causing a valid StudentModule row to look absent.
        children_by_key, _ = _load_unbound_child_descriptors(requested, parent=parent)

        renderable_children = [
            children_by_key[child_key] for child_key in requested if child_key in children_by_key
        ]

        # One state lookup for the whole batch, not one per child. Depth=1 also covers the
        # problems inside each library_content/item_bank child, without recursing further.
        field_data_cache.add_block_descendents_batch(renderable_children, depth=1)

        # The context the unit page gave its own children: the same query parameters, which
        # the bootstrap forwards, minus this API's own.
        context = get_student_view_context(request, request.GET.get('is_learning_mfe') == '1')
        context.pop('child_usage_keys', None)
        child_context = parent.get_child_context(context, STUDENT_VIEW)
        fragment = Fragment()

        for child_key in requested:
            descriptor = children_by_key.get(child_key)
            if descriptor is None:
                # A child that can't be loaded: the unit's own render leaves it out too.
                results.append({'usage_key': str(child_key), 'html': ''})
                continue
            try:
                # Bind each fresh descriptor exactly once, after the cache containing the
                # learner's state has been populated.
                child = get_block_for_descriptor(
                    user,
                    request,
                    descriptor,
                    field_data_cache,
                    course_key,
                    course=course,
                    will_recheck_access=recheck_access,
                )
                # One child at a time, so one that fails doesn't cost the learner the rest of
                # the batch. None is a child the learner can't access, which the unit leaves
                # out too.
                contents = [] if child is None else parent.render_child_blocks(
                    [child], child_context, STUDENT_VIEW, fragment
                )
            except Exception:  # pylint: disable=broad-except
                log.exception('Incremental load: child %s under %s failed to render', child_key, parent_usage_key)
                errors.append({
                    'usage_key': str(child_key),
                    'error': 'render_failed',
                    'message': gettext('This question could not be loaded.'),
                })
                continue
            # No content is a child the unit's own render skips (see render_child_blocks).
            results.append({'usage_key': str(child_key), 'html': contents[0]['content'] if contents else ''})

    hashed_resources = OrderedDict()
    for resource in fragment.resources:
        hashed_resources[hash_resource(resource)] = resource._asdict()

    return {
        'parent_usage_key': str(parent_usage_key),
        'results': results,
        'errors': errors,
        'resources': list(hashed_resources.items()),
    }
