"""Serializers for version 2 of the User API."""

from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from drf_spectacular.extensions import OpenApiSerializerExtension
from drf_spectacular.plumbing import build_object_type, get_doc
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.fields import ProhibitSurrogateCharactersValidator

from lms.djangoapps.verify_student.models import ManualVerification, SoftwareSecurePhotoVerification
from openedx.core.djangoapps.user_api.models import UserPreference
from openedx.core.djangoapps.user_authn.views.registration_form import contains_html, contains_url


class UserDirectorySerializer(serializers.ModelSerializer):
    """A directory entry: one user and their stored preferences."""

    id = serializers.IntegerField(
        read_only=True,
        help_text="Database identifier of the user. Addresses in this API use the username instead.",
    )
    url = serializers.HyperlinkedIdentityField(
        view_name="user_v2:user-detail",
        lookup_field="username",
        help_text="Address of this entry.",
    )
    email = serializers.EmailField(read_only=True, help_text="Registered email address of the user.")
    username = serializers.CharField(read_only=True, help_text="Unique name the user is addressed by.")
    name = serializers.SerializerMethodField(
        help_text="Full name on the user's profile, or null for a user without one.",
    )
    preferences = serializers.SerializerMethodField(
        help_text="The user's stored preferences, as a key-to-value mapping.",
    )

    class Meta:
        model = User
        fields = ("id", "url", "email", "name", "username", "preferences")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_name(self, user):
        """Return the profile name, or None for a user without a profile row."""
        profile = getattr(user, "profile", None)
        return profile.name if profile is not None else None

    @extend_schema_field(serializers.DictField(child=serializers.CharField()))
    def get_preferences(self, user):
        """Return the user's preferences as a key-to-value mapping."""
        return UserPreference.get_all_preferences(user)


class UserPreferenceRecordSerializer(serializers.ModelSerializer):
    """A stored preference, identified by its owner and its key together."""

    username = serializers.CharField(
        source="user.username",
        read_only=True,
        help_text="User the preference belongs to.",
    )
    key = serializers.CharField(read_only=True, help_text="Name of the preference.")
    value = serializers.CharField(read_only=True, help_text="Stored value of the preference.")

    class Meta:
        model = UserPreference
        fields = ("username", "key", "value")


class AccountProfileImageSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Where a user's profile image can be fetched, in each size the site renders."""

    has_image = serializers.BooleanField(
        help_text="Whether the user has uploaded an image. The URLs below are a default image when it is false.",
    )
    image_url_full = serializers.URLField(required=False, help_text="Address of the image at its largest size.")
    image_url_large = serializers.URLField(required=False, help_text="Address of the image at its large size.")
    image_url_medium = serializers.URLField(required=False, help_text="Address of the image at its medium size.")
    image_url_small = serializers.URLField(required=False, help_text="Address of the image at its smallest size.")


class AccountLanguageSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A language the user has told the site they speak."""

    code = serializers.CharField(help_text="Language code, for example ``en`` or ``pt-br``.")


class AccountSocialLinkSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A link to one of the user's profiles on another site."""

    platform = serializers.CharField(help_text="Name of the site, for example ``facebook`` or ``linkedin``.")
    social_link = serializers.CharField(allow_blank=True, help_text="Address of the user's profile on that site.")


class AccountExtendedFieldSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """One of the extra profile fields this site collects."""

    field_name = serializers.CharField(help_text="Name the site configured the field under.")
    field_value = serializers.JSONField(
        help_text="Value the user gave, in the shape the site stores it in; an empty string when unanswered.",
    )


class AccountSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    A user's account and profile.

    An account's owner and staff receive every property below; anyone else
    receives the ones the owner shares, which is why all but ``username``,
    ``profile_image`` and ``account_privacy`` are marked optional here.
    """

    username = serializers.CharField(help_text="Unique name the user is addressed by.")
    profile_image = AccountProfileImageSerializer(
        allow_null=True,
        help_text="Where the user's profile image can be fetched, null for an account without a profile.",
    )
    account_privacy = serializers.CharField(
        help_text=(
            "How much of this account other learners may see: `all_users`, `private`, or `custom` "
            "when the owner chose field by field."
        ),
    )
    email = serializers.EmailField(required=False, help_text="Address the site writes to the user at.")
    id = serializers.IntegerField(
        required=False,
        help_text="Numeric identifier of the user. Addresses in this API use the username instead.",
    )
    name = serializers.CharField(
        required=False, allow_null=True, help_text="Full name the user gave, as it appears on certificates.",
    )
    bio = serializers.CharField(required=False, allow_null=True, help_text="Short self-description.")
    country = serializers.CharField(
        required=False, allow_null=True, help_text="Two-letter ISO 3166-1 alpha-2 code of the user's country.",
    )
    state = serializers.CharField(
        required=False, allow_null=True, help_text="Code of the state or territory, recorded for the United States.",
    )
    date_joined = serializers.DateTimeField(required=False, help_text="When the account was created.")
    last_login = serializers.DateTimeField(
        required=False, allow_null=True, help_text="When the user last signed in, null if they never have.",
    )
    is_active = serializers.BooleanField(
        required=False, help_text="Whether the user has confirmed their email address.",
    )
    gender = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Gender the user selected: `m`, `f`, `o`, or null when unanswered.",
    )
    year_of_birth = serializers.IntegerField(
        required=False, allow_null=True, help_text="Year the user was born, null when unanswered.",
    )
    level_of_education = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Highest level of education the user selected: `p` for a doctorate, `m` for a master's "
            "or professional degree, `b` for a bachelor's degree, `a` for an associate degree, `hs` "
            "for secondary school, `jhs` for middle school, `el` for primary school, `none`, or "
            "`other`. Null when unanswered."
        ),
    )
    goals = serializers.CharField(
        required=False, allow_null=True, help_text="What the user said they want from the site.",
    )
    mailing_address = serializers.CharField(required=False, allow_null=True, help_text="Postal address the user gave.")
    phone_number = serializers.CharField(
        required=False, allow_null=True, help_text="Digits, optionally led by a `+`, or null when unanswered.",
    )
    language_proficiencies = AccountLanguageSerializer(
        many=True,
        required=False,
        allow_null=True,
        help_text="Languages the user speaks, null for an account without a profile.",
    )
    social_links = AccountSocialLinkSerializer(
        many=True,
        required=False,
        allow_null=True,
        help_text="The user's profiles on other sites, null for an account without a profile.",
    )
    extended_profile = AccountExtendedFieldSerializer(
        many=True,
        required=False,
        allow_null=True,
        help_text="The extra profile fields this site collects, null for an account without a profile.",
    )
    requires_parental_consent = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text=(
            "Whether the user is too young to share a profile without a guardian's consent, null "
            "for an account without a profile."
        ),
    )
    pending_name_change = serializers.CharField(
        required=False, allow_null=True, help_text="Name the user has asked to change to, null when none is pending.",
    )
    verified_name = serializers.CharField(
        required=False, allow_null=True, help_text="Name verified against the user's photo identification.",
    )
    secondary_email = serializers.EmailField(
        required=False, allow_null=True, help_text="Recovery address, present only where the site collects one.",
    )
    secondary_email_enabled = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Whether this site collects a recovery address, null where it collects none.",
    )
    course_certificates = serializers.DictField(
        required=False,
        allow_null=True,
        help_text="Always null here; certificates are served by the certificates API.",
    )
    time_zone = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Always null here; the time-zone preference is served by the preferences API.",
    )


#: Most addresses one email search may name, keeping the answer bounded.
EMAIL_SEARCH_MAX_ADDRESSES = 100


class EmailSearchSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """The addresses an account search is asked to resolve."""

    emails = serializers.ListField(
        child=serializers.CharField(allow_blank=True),
        max_length=EMAIL_SEARCH_MAX_ADDRESSES,
        help_text=(
            f"Email addresses to look up, at most {EMAIL_SEARCH_MAX_ADDRESSES} of them. "
            "An address no account holds is left out of the results."
        ),
    )


class EmailSearchResultSerializer(serializers.ModelSerializer):
    """The account holding one of the addresses searched for."""

    email = serializers.EmailField(read_only=True, help_text="Registered email address of the user.")
    id = serializers.IntegerField(read_only=True, help_text="Numeric identifier of the user.")
    username = serializers.CharField(read_only=True, help_text="Unique name the user is addressed by.")

    class Meta:
        model = User
        fields = ("email", "id", "username")


class NameChangeSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A request to put a different full name on a user's profile."""

    name = serializers.CharField(
        max_length=255,
        help_text="Full name to put on the profile once the request is confirmed.",
    )

    def validate_name(self, name):
        """Refuse a name carrying markup or a web address, as v1 does."""
        if contains_html(name):
            raise serializers.ValidationError("Name cannot contain the following characters: < >")
        if contains_url(name):
            raise serializers.ValidationError("Name cannot contain a URL")
        return name


class VerificationStatusSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Where a user stands on having proved their identity."""

    is_verified = serializers.BooleanField(
        help_text="Whether an accepted proof of identity is on record and has not expired.",
    )
    status = serializers.CharField(
        help_text=(
            "`none` until a proof has been sent in, `approved` once one has been accepted, "
            "`pending` while one is being looked at, `must_reverify` once one has been turned "
            "down, and `expired` once an accepted proof has run out."
        ),
    )
    expiration_datetime = serializers.CharField(
        allow_blank=True,
        help_text=(
            "Calendar day the accepted proof runs out, written as `MM/DD/YYYY`. It is empty "
            "until that day is near enough for the user to be asked to verify again."
        ),
    )


class VerificationSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """One attempt a user has made at proving their identity."""

    type = serializers.SerializerMethodField(
        help_text=(
            "How the identity was checked: `Software Secure` for a photo check, `Manual` for one "
            "recorded by hand, and `SSO` for one recorded when the user signed in elsewhere."
        ),
    )
    status = serializers.CharField(help_text="Where this attempt stands, for example `approved` or `denied`.")
    expiration_datetime = serializers.DateTimeField(
        allow_null=True,
        help_text="Moment this attempt stops counting as proof, null for one that never expires.",
    )
    message = serializers.SerializerMethodField(
        help_text="Why the attempt was turned down, or the reason it was recorded by hand. Empty otherwise.",
    )
    updated_at = serializers.DateTimeField(help_text="When this attempt last changed.")
    receipt_id = serializers.SerializerMethodField(
        help_text="Identifier the photo verification service filed this attempt under, null for other kinds.",
    )

    def get_type(self, obj) -> str:
        """Return how the identity was checked."""
        if isinstance(obj, SoftwareSecurePhotoVerification):
            return "Software Secure"
        if isinstance(obj, ManualVerification):
            return "Manual"
        return "SSO"

    def get_message(self, obj) -> str:
        """Return what was said about this attempt."""
        if isinstance(obj, SoftwareSecurePhotoVerification):
            return obj.error_msg
        if isinstance(obj, ManualVerification):
            return obj.reason
        return ""

    def get_receipt_id(self, obj) -> str | None:
        """Return the identifier the photo verification service filed this attempt under."""
        if isinstance(obj, SoftwareSecurePhotoVerification):
            return obj.receipt_id
        return None


class ProfileImageUploadSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """The image an upload carries."""

    file = serializers.ImageField(
        help_text="The image to store, which the site renders in each of its profile image sizes.",
    )


class AccountDetailQuerySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Query parameter every account read accepts."""

    view = serializers.ChoiceField(
        choices=("shared",),
        required=False,
        help_text="Send `shared` to receive only the properties each account's owner shares with everyone.",
    )


class AccountQuerySerializer(AccountDetailQuerySerializer):  # pylint: disable=abstract-method
    """Query parameters the account list reads."""

    username = serializers.CharField(
        required=False,
        help_text="Comma-separated usernames. A name no account holds is left out of the page.",
    )
    email = serializers.EmailField(
        required=False,
        help_text="Email address to select an account by. Answered to staff callers only.",
    )
    lms_user_id = serializers.IntegerField(
        required=False,
        help_text="Numeric identifier to select an account by. Answered to staff callers only.",
    )


class TimeZoneSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A time zone and its display form."""

    time_zone = serializers.CharField(help_text="Name of the time zone, for example ``US/Pacific``.")
    description = serializers.CharField(
        help_text="Display form of the time zone, for example ``US/Pacific (PST, UTC-0800)``.",
    )


class TimeZoneQuerySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Query parameters the time-zone list reads."""

    country_code = serializers.RegexField(
        r"^[A-Za-z]{2}$",
        required=False,
        allow_blank=True,
        error_messages={"invalid": "Enter a two-letter ISO 3166-1 alpha-2 country code, for example FR."},
        help_text=(
            "Two-letter ISO 3166-1 alpha-2 country code, case-insensitive. Every time zone "
            "is returned when it is omitted, empty, or names a country with no time zones."
        ),
    )


class AccountPreferencesSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """An account's preferences, as an object of preference name to stored text."""

    def to_representation(self, instance):
        """Return the stored preferences, which are already names and text."""
        return dict(instance)


class AccountPreferencesUpdateSerializer(AccountPreferencesSerializer):  # pylint: disable=abstract-method
    """Preferences to change, as an object of preference name to new text, or null to remove it."""

    def to_internal_value(self, data):
        """Return the changes by name, refusing a value that is neither text nor null under its name."""
        # Values are not trimmed: the preference service checks a time zone as it was sent.
        value = serializers.CharField(allow_null=True, trim_whitespace=False)
        try:
            # Names first: a refused value is reported under its name, which must be encodable.
            for name in data if isinstance(data, dict) else ():
                ProhibitSurrogateCharactersValidator()(name)
            return serializers.DictField(child=value, allow_empty=False).run_validation(data)
        except serializers.ValidationError as error:
            raise serializers.ValidationError(serializers.as_serializer_error(error)) from error


class AccountPreferencesSerializerExtension(OpenApiSerializerExtension):
    """Publish the preferences as an object with free-form names, since any feature may store its own."""

    target_class = AccountPreferencesSerializer
    match_subclasses = True

    def map_serializer(self, auto_schema, direction):
        """Return an object schema whose every member is text, or null in an update."""
        is_update = isinstance(self.target, AccountPreferencesUpdateSerializer)
        return build_object_type(
            description=get_doc(self.target.__class__),
            additionalProperties={"type": "string", **({"nullable": True} if is_update else {})},
            **({"minProperties": 1} if is_update else {}),
        )
