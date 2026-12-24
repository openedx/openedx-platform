"""
XBlock service for managing files.
"""
from collections.abc import Callable

from django.core.files.uploadedfile import InMemoryUploadedFile
from opaque_keys.edx.locator import BlockUsageLocator, LibraryLocatorV2, LibraryUsageLocatorV2
from openedx_content.api import get_component_version_by_uuid
from xblock.core import XBlock

from common.djangoapps.static_replace import replace_static_urls
from openedx.core.djangoapps.content.file_utilities import update_course_run_asset
from openedx.core.djangoapps.content_libraries.api import add_library_block_static_asset_file
from openedx.core.djangoapps.contentserver.utils import load_asset_from_location
from openedx.core.djangoapps.xblock.api import get_component_from_usage_key
from xmodule.contentstore.content import StaticContent


class FileService:
    """
    Service that provides basic asset management functionality. Should be used
    in conjunction with StudioPermissionsService to ensure the user has the
    right to manage assets for this block and/or its context.

    Note, tests for this service are in cms/djangoapps/contentstore/tests/test_utils.py,
    as that module is properly initialized for the required tests.
    """

    def __init__(self, *, user, block: XBlock, lookup_asset_url: Callable[[XBlock, str], str] | None = None) -> None:
        self._user = user
        self._block = block
        self._lookup_asset_url = lookup_asset_url

    def add_asset_to_block(self, usage_key: LibraryUsageLocatorV2, asset: InMemoryUploadedFile) -> str:
        """
        Adds a file asset to a block, and returns the URL for the resulting asset.
        """

        if isinstance(usage_key, BlockUsageLocator):
            raise NotImplementedError("Association of files to individual blocks not yet supported in courses.")
        # Static assets with a /static/ prefix rendered by the backend have their paths
        # translated to the paths for loading library assets.
        path = f"static/{asset.name}"
        # The path must be stored without the leading slash.
        add_library_block_static_asset_file(usage_key, path, asset.read(), self._user)
        return "/" + path

    def add_asset_to_context(self, usage_key: BlockUsageLocator, asset: InMemoryUploadedFile) -> str:
        """
        Adds a file asset to a block, and returns the URL for the resulting asset.
        """
        if isinstance(usage_key, LibraryLocatorV2):
            raise NotImplementedError("Libraries do not currently allow context-wide files.")
        asset = update_course_run_asset(usage_key.course_key, asset)
        return asset.get_static_path_from_location(asset.location)

    def get_block_asset_content(self, usage_key: LibraryUsageLocatorV2, path: str) -> bytes:
        """
        Get file contents from a specific path on this block's static asset storage. Only works in libraries for now.
        """
        if isinstance(usage_key, BlockUsageLocator):
            raise NotImplementedError("Association of files to individual blocks not yet supported in courses.")
        version_uuid = get_component_from_usage_key(usage_key).versioning.draft.uuid
        component_version = get_component_version_by_uuid(version_uuid)
        media = component_version.componentversionmedia_set.get(path=path[1:]).media
        with media.read_file() as f:
            return f.read()

    def get_context_asset_content(self, usage_key: BlockUsageLocator, path: str) -> bytes:
        """
        Get file contents from a specific path in the larger context. Only works for courses.
        """
        if isinstance(usage_key, LibraryUsageLocatorV2):
            raise NotImplementedError("Libraries do not currently allow context-wide files.")
        asset_path = f'"{path}"'
        if self._lookup_asset_url:
            asset_path = replace_static_urls(asset_path, xblock=self._block, lookup_asset_url=self._lookup_asset_url)
        else:
            asset_path = replace_static_urls(
                asset_path,
                data_directory=getattr(self._block, "data_dir", None),
                course_id=self._block.scope_ids.usage_id.context_key,
                static_asset_path=self._block.static_asset_path,
            )
        asset_path = asset_path[1:-1]
        asset_path = asset_path.replace("block/", "block@", 1)
        _, asset_path = StaticContent.parse_versioned_asset_path(asset_path)
        location = StaticContent.get_location_from_path(asset_path)
        content = load_asset_from_location(location)
        return content.data

    # Listing and deleting not included for now, but welcome for future contribution,
    # especially once Learning Core's asset support is ready. See:
    # https://openedx-core--880.org.readthedocs.build/en/880/openedx_content/decisions/0013-shared-static-assets.html#openedx-content-adr-0013
