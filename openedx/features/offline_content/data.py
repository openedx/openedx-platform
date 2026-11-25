"""
Public data classes of the offline content application, which ``api.py`` returns.

They are frozen and hold no logic, and this module imports nothing from the application: only the standard
library, attrs and opaque keys.
"""
from datetime import datetime

from attrs import frozen
from opaque_keys.edx.keys import UsageKey


@frozen
class GeneratedArchive:
    """
    The offline archive of one block: its name in the offline content storage, its size in bytes, and its
    generation time, which the mobile applications compare as an opaque ``last_modified``.
    """
    usage_key: UsageKey
    path: str
    size: int
    last_modified: datetime
