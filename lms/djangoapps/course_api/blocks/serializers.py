"""
Serializers for Course Blocks related return objects.
"""

from functools import cached_property
from urllib.parse import quote

from django.conf import settings
from django.utils.http import RFC3986_SUBDELIMS
from rest_framework import serializers
from rest_framework.reverse import reverse

from lms.djangoapps.course_blocks.transformers.hidden_content import HiddenContentTransformer
from lms.djangoapps.course_blocks.transformers.visibility import VisibilityTransformer
from openedx.core.djangoapps.discussions.transformers import DiscussionsTopicLinkTransformer

from .transformers.block_completion import BlockCompletionTransformer
from .transformers.block_counts import BlockCountsTransformer
from .transformers.extra_fields import ExtraFieldsTransformer
from .transformers.milestones import MilestonesAndSpecialExamsTransformer
from .transformers.navigation import BlockNavigationTransformer
from .transformers.student_view import StudentViewTransformer


class SupportedFieldType:
    """
    Metadata about fields supported by different transformers
    """

    def __init__(
        self,
        block_field_name,
        transformer=None,
        requested_field_name=None,
        serializer_field_name=None,
        default_value=None
    ):
        self.transformer = transformer
        self.block_field_name = block_field_name
        self.requested_field_name = requested_field_name or block_field_name
        self.serializer_field_name = serializer_field_name or self.requested_field_name
        self.default_value = default_value


# A list of metadata for additional requested fields to be used by the
# BlockSerializer` class.  Each entry provides information on how that field can
# be requested (`requested_field_name`), can be found (`transformer` and
# `block_field_name`), and should be serialized (`serializer_field_name` and
# `default_value`).

SUPPORTED_FIELDS = [
    SupportedFieldType('category', requested_field_name='type'),
    SupportedFieldType('display_name', default_value=''),
    SupportedFieldType('effort_activities'),
    SupportedFieldType('effort_time'),
    SupportedFieldType('graded'),
    SupportedFieldType('format'),
    SupportedFieldType('start'),
    SupportedFieldType('due'),
    SupportedFieldType('contains_gated_content'),
    SupportedFieldType('has_score'),
    SupportedFieldType('has_scheduled_content'),
    SupportedFieldType('weight'),
    SupportedFieldType('show_correctness'),
    SupportedFieldType('hide_from_toc'),
    SupportedFieldType('icon_class'),
    # 'student_view_data'
    SupportedFieldType(StudentViewTransformer.STUDENT_VIEW_DATA, StudentViewTransformer),
    # 'student_view_multi_device'
    SupportedFieldType(StudentViewTransformer.STUDENT_VIEW_MULTI_DEVICE, StudentViewTransformer),

    SupportedFieldType('special_exam_info', MilestonesAndSpecialExamsTransformer),

    # set the block_field_name to None so the entire data for the transformer is serialized
    SupportedFieldType(None, BlockCountsTransformer, BlockCountsTransformer.BLOCK_COUNTS),

    SupportedFieldType(
        BlockNavigationTransformer.BLOCK_NAVIGATION,
        BlockNavigationTransformer,
        requested_field_name='nav_depth',
        serializer_field_name='descendants',
    ),

    # Provide the staff visibility info stored when VisibilityTransformer ran previously
    SupportedFieldType(
        'merged_visible_to_staff_only',
        VisibilityTransformer,
        requested_field_name='visible_to_staff_only',
    ),

    SupportedFieldType(
        'merged_hide_after_due',
        HiddenContentTransformer,
        requested_field_name='hide_after_due'
    ),

    SupportedFieldType(BlockCompletionTransformer.COMPLETION, BlockCompletionTransformer),
    SupportedFieldType(BlockCompletionTransformer.COMPLETE),
    SupportedFieldType(BlockCompletionTransformer.RESUME_BLOCK),
    SupportedFieldType(DiscussionsTopicLinkTransformer.EXTERNAL_ID),
    SupportedFieldType(DiscussionsTopicLinkTransformer.EMBED_URL),

    *[SupportedFieldType(field_name) for field_name in ExtraFieldsTransformer.get_requested_extra_fields()],
]

# This lists the names of all fields that are allowed
# to be show to users who do not have access to a particular piece
# of content
FIELDS_ALLOWED_IN_AUTH_DENIED_CONTENT = [
    "display_name",
    "block_id",
    "student_view_url",
    "student_view_multi_device",
    "lms_web_url",
    "legacy_web_url",
    "type",
    "id",
    "block_counts",
    "graded",
    "descendants",
    "authorization_denial_reason",
    "authorization_denial_message",
    'contains_gated_content',
]


class JumpToUrlBuilder:
    """
    Build the absolute ``jump_to`` URL for many blocks with a single ``reverse()`` call.

    ``reverse('jump_to', ..., request=request)`` matches the URL pattern and builds an
    absolute URI on every call, which adds up when serializing every block in a large
    course. This reverses ``jump_to`` once with placeholder keys, then fills in each
    block's course and usage keys, quoted the same way Django's ``reverse()`` quotes them.
    """

    # The placeholders must match the jump_to URL pattern, and must contain only
    # characters that reverse() leaves unquoted, so they appear verbatim in its result.
    COURSE_ID_PLACEHOLDER = 'COURSE+ID+PLACEHOLDER'
    LOCATION_PLACEHOLDER = 'LOCATION-PLACEHOLDER'

    # The characters that Django's reverse() leaves unquoted in URL arguments.
    SAFE_CHARS = RFC3986_SUBDELIMS + '/~:@'

    def __init__(self, request):
        url = reverse(
            'jump_to',
            kwargs={'course_id': self.COURSE_ID_PLACEHOLDER, 'location': self.LOCATION_PLACEHOLDER},
            request=request,
        )
        self._before_course_id, rest = url.split(self.COURSE_ID_PLACEHOLDER, 1)
        self._before_location, self._after_location = rest.split(self.LOCATION_PLACEHOLDER, 1)

    def url(self, block_key):
        """
        Return the same URL as ``reverse('jump_to', ...)`` for the given usage key.
        """
        return (
            self._before_course_id
            + quote(str(block_key.course_key), safe=self.SAFE_CHARS)
            + self._before_location
            + quote(str(block_key), safe=self.SAFE_CHARS)
            + self._after_location
        )


def _get_blocks_outside_units(block_structure):
    """
    Return the set of keys of the blocks in block_structure that are not inside a unit.

    A block is inside a unit if every path to it from the root of the structure passes
    through both a subsection (sequential) and a unit (vertical) above it. So a block is
    outside units if the root can reach it without passing through a subsection, or
    without passing through a unit. In a course with the usual structure, these are the
    course, its sections, subsections and units.
    """
    outside_units = set()
    for container_type in ('sequential', 'vertical'):
        # Collect the blocks that the root reaches without passing through this type.
        reached = set()
        to_visit = [block_structure.root_block_usage_key]
        while to_visit:
            block_key = to_visit.pop()
            if block_key not in reached:
                reached.add(block_key)
                if block_key.block_type != container_type:
                    to_visit.extend(block_structure.get_children(block_key))
        outside_units |= reached
    return outside_units


class _BlockSerializerOptions:
    """
    The parts of a BlockSerializer's context that are the same for every block.

    One BlockSerializer serializes every block in a course, so it reads these from its
    context once, when it serializes the first block, rather than once per block.
    """

    def __init__(self, context):
        requested_fields = context['requested_fields']
        self.request = context['request']
        self.block_structure = context['block_structure']
        self.jump_to_url_builder = context.get('jump_to_url_builder')
        self.only_lms_web_url = context.get('only_lms_web_url')
        self.include_lti_url = settings.ENABLE_LTI_PROVIDER and 'lti_url' in requested_fields
        self.include_children = 'children' in requested_fields
        # The requested fields from SUPPORTED_FIELDS, in SUPPORTED_FIELDS order.
        self.supported_fields = [
            supported_field for supported_field in SUPPORTED_FIELDS
            if supported_field.requested_field_name in requested_fields
        ]

        # If unit_content_fields is given, blocks inside units get only those of the
        # requested fields (see get_blocks()).
        unit_content_fields = context.get('unit_content_fields')
        if unit_content_fields is None:
            self.blocks_outside_units = None
        else:
            self.blocks_outside_units = _get_blocks_outside_units(self.block_structure)
            self.unit_content_include_children = self.include_children and 'children' in unit_content_fields
            self.unit_content_supported_fields = [
                supported_field for supported_field in self.supported_fields
                if supported_field.requested_field_name in unit_content_fields
            ]


class BlockSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Serializer for single course block
    """

    @cached_property
    def _options(self):
        """
        The options from this serializer's context that apply to every block.
        """
        return _BlockSerializerOptions(self.context)

    def to_representation(self, block_key):  # pylint: disable=arguments-differ
        """
        Return a serializable representation of the requested block
        """
        # create response data dict for basic fields

        options = self._options
        block_structure = options.block_structure
        authorization_denial_reason = block_structure.get_xblock_field(block_key, 'authorization_denial_reason')
        authorization_denial_message = block_structure.get_xblock_field(block_key, 'authorization_denial_message')

        if options.jump_to_url_builder:
            jump_to_courseware_url = options.jump_to_url_builder.url(block_key)
        else:
            jump_to_courseware_url = reverse(
                'jump_to',
                kwargs={
                    'course_id': str(block_key.course_key),
                    'location': str(block_key),
                },
                request=options.request,
            )

        data = {
            'id': str(block_key),
            'block_id': str(block_key.block_id),
            'lms_web_url': jump_to_courseware_url,
        }
        if not options.only_lms_web_url:
            data['legacy_web_url'] = jump_to_courseware_url + '?experience=legacy'
            data['student_view_url'] = reverse(
                'render_xblock',
                kwargs={'usage_key_string': str(block_key)},
                request=options.request,
            )

        if options.include_lti_url:
            data['lti_url'] = reverse(
                'lti_provider_launch',
                kwargs={'course_id': str(block_key.course_key), 'usage_id': str(block_key)},
                request=options.request,
            )

        supported_fields = options.supported_fields
        include_children = options.include_children
        if options.blocks_outside_units is not None and block_key not in options.blocks_outside_units:
            supported_fields = options.unit_content_supported_fields
            include_children = options.unit_content_include_children

        # add additional requested fields that are supported by the various transformers
        for supported_field in supported_fields:
            # The field may be an XBlock field, a transformer block field, or an
            # entire transformer block data dict.
            transformer = supported_field.transformer
            field_name = supported_field.block_field_name
            if transformer is None:
                field_value = block_structure.get_xblock_field(block_key, field_name)
            elif field_name is None:
                try:
                    field_value = block_structure.get_transformer_block_data(block_key, transformer).fields
                except KeyError:
                    field_value = None
            else:
                field_value = block_structure.get_transformer_block_field(block_key, transformer, field_name)
            if field_value is None:
                field_value = supported_field.default_value
            if field_value is not None:
                # only return fields that have data
                data[supported_field.serializer_field_name] = field_value

        if include_children:
            children = block_structure.get_children(block_key)
            if children:
                data['children'] = [str(child) for child in children]

        if authorization_denial_reason and authorization_denial_message:
            data['authorization_denial_reason'] = authorization_denial_reason
            data['authorization_denial_message'] = authorization_denial_message
            cleaned_data = data.copy()
            for field in data.keys():  # pylint: disable=consider-iterating-dictionary
                if field not in FIELDS_ALLOWED_IN_AUTH_DENIED_CONTENT:
                    del cleaned_data[field]
            data = cleaned_data

        return data


class BlockDictSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Serializer that formats a BlockStructure object to a dictionary, rather
    than a list, of blocks
    """
    root = serializers.CharField(source='root_block_usage_key')
    blocks = serializers.SerializerMethodField()

    def get_blocks(self, structure):
        """
        Serialize to a dictionary of blocks keyed by the block's usage_key.
        """
        # One BlockSerializer serializes every block, so that it reads the context once
        # rather than once per block. Like BlockSerializer(many=True), this makes each
        # block a plain dict rather than a ReturnDict; both render as the same JSON.
        block_serializer = BlockSerializer(context=self.context)
        return {
            str(block_key): block_serializer.to_representation(block_key)
            for block_key in structure
        }
