"""Serializers for version 2 of the User API."""

from django.contrib.auth.models import User  # pylint: disable=imported-auth-user
from django_countries.serializer_fields import CountryField
from drf_spectacular.extensions import OpenApiSerializerExtension
from drf_spectacular.plumbing import build_object_type, get_doc
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey
from rest_framework import serializers
from rest_framework.fields import ProhibitSurrogateCharactersValidator

from lms.djangoapps.verify_student.models import ManualVerification, SoftwareSecurePhotoVerification
from openedx.core.djangoapps.user_api.models import RetirementState
from openedx.core.djangoapps.user_authn.views.registration_form import contains_html, contains_url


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


class EmailOptInSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A choice about receiving email from the organization running a course."""

    course_key = serializers.CharField(
        max_length=255,
        help_text="Course whose organization the choice applies to, for example `course-v1:edX+DemoX+Demo`.",
    )
    email_opt_in = serializers.BooleanField(help_text="Whether to receive the organization's email.")

    def validate_course_key(self, value):
        """Return the parsed key, refusing one that names no course or no organization."""
        try:
            course_key = CourseKey.from_string(value)
        except InvalidKeyError as error:
            raise serializers.ValidationError("Enter a valid course key.") from error
        if not course_key.is_course or not course_key.org:
            raise serializers.ValidationError("Enter a valid course key.")
        return course_key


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

    country_code = CountryField(
        required=False,
        allow_blank=True,
        error_messages={"invalid_choice": "Enter a country, or its ISO 3166-1 code."},
        help_text=(
            "Country, by name or ISO 3166-1 code (alpha-2 or alpha-3, case-insensitive). "
            "Every time zone is returned when it is omitted, empty, or names a country "
            "with no time zones."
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


class RetirementProfileSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """The profile of an account a retirement record is about."""

    id = serializers.IntegerField(help_text="Numeric identifier of the profile.")
    name = serializers.CharField(help_text="Full name on the profile now, empty once it has been erased.")


class RetirementAccountSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """The account a retirement record is about, as it is stored now."""

    id = serializers.IntegerField(help_text="Numeric identifier of the account.")
    username = serializers.CharField(help_text="Name the account is stored under now.")
    email = serializers.CharField(help_text="Email address the account is stored under now.")
    profile = RetirementProfileSerializer(allow_null=True, help_text="Null for an account without a profile.")


class RetirementSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    How far one account has been taken through the retirement pipeline.

    The log of what happened at each step is not published.
    """

    id = serializers.IntegerField(help_text="Numeric identifier of the retirement record.")
    user = RetirementAccountSerializer(help_text="The account being retired.")
    original_username = serializers.CharField(help_text="Username when retirement was requested.")
    original_email = serializers.CharField(help_text="Email address when retirement was requested.")
    original_name = serializers.CharField(help_text="Full name when retirement was requested.")
    retired_username = serializers.CharField(help_text="Hashed username that replaces the original one.")
    retired_email = serializers.CharField(help_text="Hashed email address that replaces the original one.")
    current_state = serializers.CharField(
        source="current_state.state_name",
        help_text="Name of the pipeline step the retirement stands at.",
    )
    last_state = serializers.CharField(
        source="last_state.state_name",
        help_text="Name of the pipeline step it stood at before this one.",
    )
    created = serializers.DateTimeField(help_text="When retirement was requested.")
    modified = serializers.DateTimeField(help_text="When the record last changed.")


class _ClosedBodySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """A request body in which a field that is not declared is refused."""

    def to_internal_value(self, data):
        """Refuse each field the body does not take, along with any unusable value."""
        errors = {}
        try:
            value = super().to_internal_value(data)
        except serializers.ValidationError as error:
            errors = dict(error.detail)
        unknown = [name for name in data if name not in self.fields] if isinstance(data, dict) else []
        try:
            # A refused name is echoed back, so it must be encodable.
            for name in unknown:
                ProhibitSurrogateCharactersValidator()(name)
        except serializers.ValidationError as error:
            raise serializers.ValidationError(serializers.as_serializer_error(error)) from error
        errors.update({name: ["No such field."] for name in unknown})
        if errors:
            raise serializers.ValidationError(errors)
        return value


class RetirementRequestSerializer(_ClosedBodySerializer):  # pylint: disable=abstract-method
    """A request to delete one's own account. A field not listed here is refused."""

    password = serializers.CharField(
        allow_blank=True,
        trim_whitespace=False,
        write_only=True,
        style={"input_type": "password"},
        help_text="The current password of the account the request is made from.",
    )


class RetirementMoveSerializer(_ClosedBodySerializer):  # pylint: disable=abstract-method
    """A move of one retirement to another step of the pipeline. A field not listed here is refused."""

    new_state = serializers.CharField(help_text="Name of the pipeline step to move the retirement to.")
    response = serializers.CharField(
        allow_blank=True,
        help_text="What happened, appended to the retirement's log.",
    )
    force = serializers.BooleanField(
        default=False,
        help_text="Move even to a step that does not come later, so that a step can be repeated.",
    )

    @property
    def partial(self):
        """Always false: a move is read whole, so ``new_state`` stays required for a PATCH."""
        return False

    @partial.setter
    def partial(self, value):
        """Ignore the flag DRF and the schema generator set for a PATCH."""

    def validate_new_state(self, value):
        """Refuse a name no configured step holds, compared exactly."""
        if value not in RetirementState.get_state_names_list():
            raise serializers.ValidationError("No pipeline step has this name.")
        return value


class RetirementErasureSerializer(_ClosedBodySerializer):  # pylint: disable=abstract-method
    """One of the two erasures of a retiring account's data. A field not listed here is refused."""

    scope = serializers.ChoiceField(
        choices=("lms_core", "lms_misc"),
        help_text=(
            "`lms_core` erases the account itself: its profile and images, the name on its certificates, "
            "its pending email changes and recovery address, and what is stored under its email address; "
            "then deactivates it under the hashed username and email. `lms_misc` erases what other "
            "features hold, such as wiki revisions, credit requests and API access requests, and opts "
            "the account out of course email."
        ),
    )


#: Most partner reports one claim may be limited to.
PARTNER_REPORT_CLAIM_MAX = 100


class RetirementPartnerReportClaimSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """Query parameter a claim of partner reports reads."""

    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=PARTNER_REPORT_CLAIM_MAX,
        help_text=(
            f"Take at most this many reports, from 1 to {PARTNER_REPORT_CLAIM_MAX}. "
            "Without it every waiting report is taken."
        ),
    )


class RetirementPartnerReportSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """What an organization needs in order to forget one retired account."""

    user_id = serializers.IntegerField(help_text="Numeric identifier of the account.")
    original_username = serializers.CharField(help_text="Username when retirement was requested.")
    original_email = serializers.CharField(help_text="Email address when retirement was requested.")
    original_name = serializers.CharField(help_text="Full name when retirement was requested.")
    orgs = serializers.ListField(
        child=serializers.CharField(),
        help_text="Organizations whose courses the account was enrolled in, in alphabetical order.",
    )
    created = serializers.DateTimeField(help_text="When the account was queued for reporting.")


class NoBodySerializer(_ClosedBodySerializer):  # pylint: disable=abstract-method
    """A request that takes no body: any field sent is refused."""


class RetirementCleanupRequestSerializer(_ClosedBodySerializer):  # pylint: disable=abstract-method
    """The accounts whose finished entries are to be deleted. A field not listed here is refused."""

    usernames = serializers.ListField(
        child=serializers.CharField(trim_whitespace=False),
        allow_empty=False,
        help_text=(
            "Usernames the accounts had when retirement was requested, compared exactly as "
            "spelled. A name sent twice is answered once."
        ),
    )

    def to_internal_value(self, data):
        """Report a refused name under its position in the list, as in ``usernames[1]``."""
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError as error:
            errors = dict(error.detail)
            positions = errors.get("usernames")
            if isinstance(positions, dict):
                del errors["usernames"]
                errors.update({f"usernames[{index}]": messages for index, messages in positions.items()})
            raise serializers.ValidationError(errors) from error

    def validate_usernames(self, value):
        """Return each name once, in the order first sent."""
        return list(dict.fromkeys(value))


class RetirementCleanupResultSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """What a cleanup did about one of the names sent."""

    username = serializers.CharField(help_text="The name, as sent.")
    outcome = serializers.ChoiceField(
        choices=("deleted", "skipped", "already_absent"),
        help_text=(
            "`deleted`: what was finished under the name is now deleted. `skipped`: the name is "
            "held, but by nothing finished, so nothing was deleted. `already_absent`: nothing is "
            "held under the name, as when a request is sent again."
        ),
    )


class RetirementCleanupSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """What a cleanup did, name by name."""

    results = RetirementCleanupResultSerializer(many=True, help_text="One result per name, in the order sent.")


class UsernameReplacementRequestSerializer(_ClosedBodySerializer):  # pylint: disable=abstract-method
    """The usernames to replace. A field not listed here is refused."""

    username_mappings = serializers.ListField(
        child=serializers.DictField(
            child=serializers.CharField(allow_blank=True, allow_null=True, trim_whitespace=False),
        ),
        help_text=(
            "One object per username to replace, each holding a single member: the current username "
            "as its key and the username wanted in its place as its value. May be empty."
        ),
    )

    def to_internal_value(self, data):
        """Report a refused mapping under its position in the list, as in ``username_mappings[1]``."""
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError as error:
            errors = dict(error.detail)
            positions = errors.get("username_mappings")
            if isinstance(positions, dict):
                del errors["username_mappings"]
                for index, messages in positions.items():
                    if isinstance(messages, dict):
                        messages = [message for of_one_name in messages.values() for message in of_one_name]
                    errors[f"username_mappings[{index}]"] = messages
            raise serializers.ValidationError(errors) from error

    def validate_username_mappings(self, value):
        """Return each mapping as a pair of the current username and the one wanted."""
        errors = {}
        for index, mapping in enumerate(value):
            if len(mapping) != 1:
                errors[index] = ["A mapping holds exactly one current username and its replacement."]
                continue
            try:
                # The current username is echoed back, so it must be encodable.
                ProhibitSurrogateCharactersValidator()(next(iter(mapping)))
            except serializers.ValidationError as error:
                errors[index] = error.detail
        if errors:
            raise serializers.ValidationError(errors)
        return [next(iter(mapping.items())) for mapping in value]


class UsernameReplacementResultSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """What became of one of the mappings sent."""

    username = serializers.CharField(help_text="The current username, as sent.")
    outcome = serializers.ChoiceField(
        choices=("replaced", "no_such_account", "failed"),
        help_text=(
            "`replaced`: everything kept under the username is now kept under `new_username`, whether "
            "that was an account or only records made under a name the account no longer has. "
            "`no_such_account`: nothing is kept under the username, so nothing changed. `failed`: the "
            "database refused the change, and nothing kept under the username changed."
        ),
    )
    new_username = serializers.CharField(
        allow_null=True,
        help_text=(
            "The username now stored, which is the one wanted with a suffix added where an account "
            "already held it. Null unless `outcome` is `replaced`."
        ),
    )


class UsernameReplacementSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """What a username replacement did, mapping by mapping."""

    results = UsernameReplacementResultSerializer(many=True, help_text="One result per mapping, in the order sent.")
