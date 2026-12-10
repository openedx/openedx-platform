"""
Schema and use-case registrations for the Studio search indexes.

Studio content search runs on the openedx-search library. Each index is a
registered use case; the deployment picks the engine through
OPENEDX_SEARCH_BACKENDS. The course and library indexes share one schema
because their documents share one shape (see documents.Fields), which also
keeps both indexes on the same settings, as before.
"""
from django.conf import settings
from openedx_search.registry import UseCaseRegistration
from openedx_search.schema import Capabilities, Field, FieldType, IndexSchema, Searchable

from .documents import Fields

STUDIO_COURSE_USE_CASE = "studio_course"
STUDIO_LIBRARY_USE_CASE = "studio_library"
STUDIO_USE_CASES = (STUDIO_COURSE_USE_CASE, STUDIO_LIBRARY_USE_CASE)

# Course content and library content live in separate indexes. Library authoring waits synchronously on
# the search engine, and indexing cost grows with index size, so library content gets a small index of its own.
# The course index keeps the original "studio_content" name so existing course documents don't need reindexing.
STUDIO_COURSE_INDEX_SUFFIX = "studio_content"
STUDIO_LIBRARY_INDEX_SUFFIX = "studio_library_content"


def _tag_level(name: str, order: int) -> Field:
    """A hierarchical tag field, e.g. tags.level0 = ["Subject > Math"]."""
    return Field(
        f"{Fields.tags}.{name}",
        FieldType.STRING,
        array=True,
        capabilities=Capabilities(searchable=Searchable(order=order), filterable=True, facetable=True),
    )


def _string_list(name: str) -> Field:
    return Field(name, FieldType.STRING, array=True)


# Searchable orders 1-15 reproduce the ranking order of the former Meilisearch searchableAttributes list.
# Only "id" is required: documents of different types fill different fields, and a container or collection
# whose source row is missing is indexed with the fields its key provides.
STUDIO_CONTENT_SCHEMA = IndexSchema(
    name="studio_content",
    version=1,
    fields=(
        Field(Fields.id, FieldType.STRING, required=True),
        Field(Fields.usage_key, FieldType.STRING, capabilities=Capabilities(filterable=True)),
        Field(Fields.type, FieldType.STRING, capabilities=Capabilities(filterable=True, facetable=True)),
        Field(
            Fields.block_id,
            FieldType.STRING,
            capabilities=Capabilities(searchable=Searchable(order=2), filterable=True),
        ),
        Field(Fields.block_type, FieldType.STRING, capabilities=Capabilities(filterable=True, facetable=True)),
        Field(
            Fields.display_name,
            FieldType.STRING,
            capabilities=Capabilities(searchable=Searchable(order=1), sortable=True),
        ),
        Field(Fields.description, FieldType.STRING, capabilities=Capabilities(searchable=Searchable(order=4))),
        Field(Fields.created, FieldType.DATETIME, capabilities=Capabilities(sortable=True)),
        Field(Fields.modified, FieldType.DATETIME, capabilities=Capabilities(sortable=True)),
        Field(Fields.last_published, FieldType.DATETIME, capabilities=Capabilities(filterable=True, sortable=True)),
        Field(Fields.context_key, FieldType.STRING, capabilities=Capabilities(filterable=True, facetable=True)),
        Field(Fields.org, FieldType.STRING, capabilities=Capabilities(filterable=True, facetable=True)),
        Field(Fields.access_id, FieldType.INT64, capabilities=Capabilities(filterable=True)),
        Field(Fields.publish_status, FieldType.STRING, capabilities=Capabilities(filterable=True, facetable=True)),
        Field(Fields.num_children, FieldType.INT32),
        Field(Fields.breadcrumbs, FieldType.OBJECT, array=True),
        _string_list(f"{Fields.breadcrumbs}.display_name"),
        Field(
            f"{Fields.breadcrumbs}.{Fields.usage_key}",
            FieldType.STRING,
            array=True,
            capabilities=Capabilities(filterable=True),
        ),
        Field(
            Fields.tags,
            FieldType.OBJECT,
            capabilities=Capabilities(searchable=Searchable(order=5), filterable=True, facetable=True),
        ),
        _tag_level(Fields.tags_taxonomy, 7),
        _tag_level(Fields.tags_level0, 8),
        _tag_level(Fields.tags_level1, 9),
        _tag_level(Fields.tags_level2, 10),
        _tag_level(Fields.tags_level3, 11),
        Field(
            Fields.collections,
            FieldType.OBJECT,
            capabilities=Capabilities(searchable=Searchable(order=6), filterable=True, facetable=True),
        ),
        Field(
            f"{Fields.collections}.{Fields.collections_display_name}",
            FieldType.STRING,
            array=True,
            capabilities=Capabilities(searchable=Searchable(order=12), filterable=True, facetable=True),
        ),
        Field(
            f"{Fields.collections}.{Fields.collections_key}",
            FieldType.STRING,
            array=True,
            capabilities=Capabilities(searchable=Searchable(order=13), filterable=True, facetable=True),
        ),
        *(
            field
            for container in (Fields.units, Fields.subsections, Fields.sections)
            for field in (
                Field(container, FieldType.OBJECT),
                _string_list(f"{container}.{Fields.containers_display_name}"),
                _string_list(f"{container}.{Fields.containers_key}"),
            )
        ),
        # "content" holds each XBlock's index_dictionary() output. Its keys vary by block type, so it is a
        # free-form object whose undeclared values must be strings; see prepare_document().
        Field(
            Fields.content,
            FieldType.OBJECT,
            additional_properties=True,
            capabilities=Capabilities(searchable=Searchable(order=3)),
        ),
        Field(
            f"{Fields.content}.{Fields.problem_types}",
            FieldType.STRING,
            array=True,
            capabilities=Capabilities(filterable=True, facetable=True),
        ),
        _string_list(f"{Fields.content}.{Fields.child_usage_keys}"),
        _string_list(f"{Fields.content}.{Fields.child_display_names}"),
        Field(Fields.published, FieldType.OBJECT),
        Field(
            f"{Fields.published}.{Fields.published_display_name}",
            FieldType.STRING,
            capabilities=Capabilities(searchable=Searchable(order=14)),
        ),
        Field(
            f"{Fields.published}.{Fields.published_description}",
            FieldType.STRING,
            capabilities=Capabilities(searchable=Searchable(order=15)),
        ),
        Field(f"{Fields.published}.{Fields.published_num_children}", FieldType.INT32),
        Field(f"{Fields.published}.{Fields.published_content}", FieldType.OBJECT, additional_properties=True),
        _string_list(f"{Fields.published}.{Fields.published_content}.{Fields.child_usage_keys}"),
        _string_list(f"{Fields.published}.{Fields.published_content}.{Fields.child_display_names}"),
    ),
)


def studio_registrations() -> tuple[UseCaseRegistration, UseCaseRegistration]:
    """
    Return the course and library use cases.

    openedx-search has no index prefix, so the deployment's prefix is part of the logical index name. That
    keeps the existing Meilisearch indexes in place (the Meilisearch adapter uses the logical name as the
    index uid) and keeps rebuild targets inside a key scoped to "<prefix>*".
    """
    prefix = settings.CONTENT_SEARCH_INDEX_PREFIX
    return (
        UseCaseRegistration(
            use_case=STUDIO_COURSE_USE_CASE,
            index=prefix + STUDIO_COURSE_INDEX_SUFFIX,
            schema=STUDIO_CONTENT_SCHEMA,
        ),
        UseCaseRegistration(
            use_case=STUDIO_LIBRARY_USE_CASE,
            index=prefix + STUDIO_LIBRARY_INDEX_SUFFIX,
            schema=STUDIO_CONTENT_SCHEMA,
        ),
    )

# Meilisearch index settings, used until the index code moves to openedx-search.
# The Meilisearch primary key for all documents in the index.
INDEX_PRIMARY_KEY = Fields.id

INDEX_DISTINCT_ATTRIBUTE = "usage_key"

# Mark which attributes can be used for filtering/faceted search:
INDEX_FILTERABLE_ATTRIBUTES = [
    # Get specific block/collection using combination of block_id and context_key
    Fields.block_id,
    Fields.block_type,
    Fields.context_key,
    Fields.usage_key,
    Fields.org,
    Fields.tags,
    Fields.tags + "." + Fields.tags_taxonomy,
    Fields.tags + "." + Fields.tags_level0,
    Fields.tags + "." + Fields.tags_level1,
    Fields.tags + "." + Fields.tags_level2,
    Fields.tags + "." + Fields.tags_level3,
    Fields.collections,
    Fields.collections + "." + Fields.collections_display_name,
    Fields.collections + "." + Fields.collections_key,
    Fields.type,
    Fields.access_id,
    Fields.last_published,
    Fields.content + "." + Fields.problem_types,
    Fields.publish_status,
    Fields.breadcrumbs + "." + Fields.usage_key,
]

# Mark which attributes are used for keyword search, in order of importance:
INDEX_SEARCHABLE_ATTRIBUTES = [
    # Keyword search does _not_ search the course name, course ID, breadcrumbs, block type, or other fields.
    Fields.display_name,
    Fields.block_id,
    Fields.content,
    Fields.description,
    Fields.tags,
    Fields.collections,
    # If we don't list the following sub-fields _explicitly_, they're only sometimes searchable - that is, they
    # are searchable only if at least one document in the index has a value. If we didn't list them here and,
    # say, there were no tags.level3 tags in the index, the client would get an error if trying to search for
    # these sub-fields: "Attribute `tags.level3` is not searchable."
    Fields.tags + "." + Fields.tags_taxonomy,
    Fields.tags + "." + Fields.tags_level0,
    Fields.tags + "." + Fields.tags_level1,
    Fields.tags + "." + Fields.tags_level2,
    Fields.tags + "." + Fields.tags_level3,
    Fields.collections + "." + Fields.collections_display_name,
    Fields.collections + "." + Fields.collections_key,
    Fields.published + "." + Fields.display_name,
    Fields.published + "." + Fields.published_description,
]

# Mark which attributes can be used for sorting search results:
INDEX_SORTABLE_ATTRIBUTES = [
    Fields.display_name,
    Fields.created,
    Fields.modified,
    Fields.last_published,
]

# Update the search ranking rules to let the (optional) "sort" parameter take precedence over keyword relevance.
INDEX_RANKING_RULES = [
    "sort",
    "words",
    "typo",
    "proximity",
    "attribute",
    "exactness",
]
