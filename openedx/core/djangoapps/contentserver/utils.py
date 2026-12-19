"""
Content store utility functions.
"""
from openedx.core.djangoapps.contentserver.caching import get_cached_content, set_cached_content
from xmodule.contentstore.django import contentstore


def load_asset_from_location(location):
    """
    Loads an asset based on its location, either retrieving it from a cache
    or loading it directly from the contentstore.
    """

    # See if we can load this item from cache.
    content = get_cached_content(location)
    if content is None:
        # Not in cache, so just try and load it from the asset manager.
        content = contentstore().find(location, as_stream=True)

        # Now that we fetched it, let's go ahead and try to cache it. We cap this at 1MB
        # because it's the default for memcached and also we don't want to do too much
        # buffering in memory when we're serving an actual request.
        if content.length is not None and content.length < 1048576:
            content = content.copy_to_in_mem()
            set_cached_content(content)

    return content
