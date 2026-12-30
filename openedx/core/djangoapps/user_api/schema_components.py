"""Parts of this API's documents that are written out rather than generated."""

# No imports: a settings module reads this while settings are still being built.

# The generator describes the session cookie by itself, from the class that reads
# it, and knows nothing of the CSRF token the sign-in names. An operation naming a
# credential its document does not describe makes that document invalid, so each
# service serving the sign-in appends this.
CREDENTIAL_SCHEMES = {
    'csrf': {
        'type': 'apiKey',
        'name': 'X-CSRFToken',
        'in': 'header',
        'description': (
            'The value of the `csrftoken` cookie the sign-in, registration and password reset forms set, '
            'sent in this header along with that cookie.'
        ),
    },
}
