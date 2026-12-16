"""API Serializers for checking which files an upload would replace."""

from rest_framework import serializers

from cms.djangoapps.contentstore.rest_api.serializers.common import StrictSerializer


class FileUploadCheckRequestSerializer(StrictSerializer):  # pylint: disable=abstract-method
    """Request body for checking file names before uploading the files."""

    file_names = serializers.ListField(
        # Don't trim whitespace, because uploading a file doesn't either.
        child=serializers.CharField(trim_whitespace=False),
        allow_empty=False,
        help_text="Names of the files to be uploaded, exactly as they will be sent in the upload requests.",
    )


class FileUploadCheckSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """What would happen if one file was uploaded."""

    file_name = serializers.CharField(
        help_text="Name of the file, echoed from the request.",
    )
    asset_key = serializers.CharField(
        help_text=(
            "Key that the file will have once it's uploaded. Different file names can have the same key, "
            "in which case each upload replaces the previous one."
        ),
    )
    existing_display_name = serializers.CharField(
        allow_null=True,
        help_text=(
            "Display name of the existing file that the upload would replace, which may differ from "
            "`file_name`; null if the upload would not replace anything."
        ),
    )


class FileUploadCheckResponseSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Response body for checking file names before uploading the files."""

    files = FileUploadCheckSerializer(
        many=True,
        help_text="Results, one per requested file name, in request order.",
    )
