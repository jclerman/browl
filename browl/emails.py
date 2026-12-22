"""Email addresses: checking one, and the form that browl compares (DESIGN.md §2.11).

Standard library only, and apart from `browl.accounts`, as `browl.settings` imports it: what the settings import is in
the build keys (`browl.precache.keys`), so a change here rebuilds every site's derived data.
"""

import re

_GMAIL_DOMAIN = "gmail.com"
"""The domain whose addresses ignore dots in the local part: `j.doe@gmail.com` is `jdoe@gmail.com`."""

_MAX_EMAIL_CHARS = 254
"""The longest email address accepted, the most an SMTP path allows (RFC 5321 with erratum 1690)."""

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")
"""An email address, loosely: no spaces, one `@`, and a dot in the domain. Google checks the rest at sign-in."""


def canonical_email(address: str) -> str:
    """Return the form of an email address that browl compares, and keys the tables by.

    It's lowercased, and a Gmail address loses the dots in its local part, which Gmail ignores. Other Gmail
    equivalences, such as `+` tags and `googlemail.com`, aren't applied.

    Examples:
        >>> canonical_email("J.Doe@Gmail.com"), canonical_email("J.Doe@Example.org")
        ('jdoe@gmail.com', 'j.doe@example.org')
    """
    local, at, domain = address.lower().rpartition("@")
    if at and domain == _GMAIL_DOMAIN:
        local = local.replace(".", "")
    return f"{local}{at}{domain}"


def parse_email(text: str) -> str:
    """Return an email address typed in a form or the settings, trimmed and lowercased, to show.

    Its canonical form must be an address too, so e.g. `...@gmail.com` isn't. Control characters, which would reach
    the logs, are refused.

    Raises:
        ValueError: The text isn't an email address.
    """
    address = text.strip().lower()
    if len(address) > _MAX_EMAIL_CHARS or not address.isprintable() or not _EMAIL.fullmatch(canonical_email(address)):
        raise ValueError(text)
    return address
