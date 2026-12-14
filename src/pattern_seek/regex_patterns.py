# Define regex patterns for common patterns.
# All patterns are written to avoid catastrophic backtracking (ReDoS).

# GUID/UUID Pattern
# Format: 8-4-4-4-12 hexadecimal digits with hyphens, or 32 contiguous hex digits
# - Word boundaries (\b) ensure we don't match partial GUIDs
# - Disallows mixed hyphenated/unhyphenated forms
# Examples: 550e8400-e29b-41d4-a716-446655440000, 550E8400E29B41D4A716446655440000
GUID_PATTERN = (
    r"\b(?:"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{32}"
    r")\b"
)

# Shared DNS domain components (RFC 1035 label <= 63 chars, no edge hyphens)
_DOMAIN_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_TLD = r"(?:[a-zA-Z]{2,}|xn--[a-zA-Z0-9]{2,})"
_DOMAIN = rf"(?:{_DOMAIN_LABEL}\.)+{_TLD}"

# Email Pattern
# Format: local-part@domain
# - Local part: dot-separated atoms (no leading, trailing, or consecutive dots)
# - Negative lookbehind prevents O(N^2) backtracking on long punctuation-separated runs
# - Domain must have valid DNS labels and end with a TLD (2+ letters or punycode)
EMAIL_PATTERN = (
    r"(?<![a-zA-Z0-9._%+-])"
    r"[a-zA-Z0-9_%+-]+(?:\.[a-zA-Z0-9_%+-]+)*"
    rf"@{_DOMAIN}"
    r"(?![\w-]|\.[a-zA-Z0-9-])"
)

# Date Pattern
# Supports multiple common date formats:
# - ISO format: YYYY-MM-DD (e.g., 2023-01-15)
# - US/European numeric formats: MM/DD/YYYY, DD/MM/YYYY, MM-DD-YYYY, DD-MM-YYYY
# - Long format with month name: Jan 15, 2023, January 15 2023
# - Reverse long format: 15 Jan 2023
# Note: Validates month (1-12) and day (1-31) ranges syntactically, but does not
# validate calendar semantics (e.g., Feb 30 still matches).
_MONTH_NAME = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|"
    r"Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|"
    r"Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_MONTH_NUM = r"(?:0?[1-9]|1[0-2])"
_DAY_NUM = r"(?:0?[1-9]|[12][0-9]|3[01])"
DATE_PATTERN = (
    r"(?:"
    rf"(?<!\d)\d{{4}}-{_MONTH_NUM}-{_DAY_NUM}(?!\d)"
    rf"|(?<!\d)(?:{_MONTH_NUM}/{_DAY_NUM}|{_DAY_NUM}/{_MONTH_NUM})/\d{{4}}(?!\d)"
    rf"|(?<!\d)(?:{_MONTH_NUM}-{_DAY_NUM}|{_DAY_NUM}-{_MONTH_NUM})-\d{{4}}(?!\d)"
    rf"|\b{_MONTH_NAME} {_DAY_NUM},? \d{{4}}\b"
    rf"|\b{_DAY_NUM} {_MONTH_NAME} \d{{4}}\b"
    r")"
)

# Shared IPv4 core (four 0-255 octets)
_IPV4_OCTET = r"(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)"
_IPV4_CORE = rf"{_IPV4_OCTET}\.{_IPV4_OCTET}\.{_IPV4_OCTET}\.{_IPV4_OCTET}"

# URL Pattern
# Format: http://, https://, or www. followed by host, port, and path/query/fragment
# - Supports domains, localhost, and IPv4 hosts for http(s):// URLs
# - Excludes trailing sentence punctuation, quotes, commas (CSV), and delimiters
# - Preserves balanced parentheses such as Wikipedia URLs
_URL_SAFE = r"[^\s<>\"'\u2018\u2019\u201c\u201d{}|\\^\[\]`(),.;:!?]"
_URL_PUNCT = r"[.;:!?]"
_URL_PAREN = r"\([^\s<>\"'\u2018\u2019\u201c\u201d{}|\\^\[\]`(),]*\)"
_URL_TAIL = (
    rf"(?:[/?#](?:{_URL_SAFE}+|{_URL_PAREN}"
    rf"|{_URL_PUNCT}+(?:{_URL_SAFE}+|{_URL_PAREN}))*)?"
)
_URL_HOST_HTTP = rf"(?:{_DOMAIN}|localhost|{_IPV4_CORE})"
URL_PATTERN = (
    rf"(?:(?<![a-zA-Z0-9])https?://{_URL_HOST_HTTP}(?::\d{{1,5}})?{_URL_TAIL}"
    rf"|(?<![a-zA-Z0-9.-])www\.{_DOMAIN}(?::\d{{1,5}})?{_URL_TAIL})"
)

# IPv4 Pattern
# Format: Four decimal octets separated by dots (each 0-255)
# Examples: 192.168.1.1, 10.0.0.1, 255.255.255.255
IPV4_PATTERN = rf"(?<!\d\.)\b{_IPV4_CORE}\b(?!\.\d)"

# IPv6 Pattern
# Supports full, compressed (::), mixed IPv4/IPv6 (::ffff:192.0.2.1),
# and link-local interface zone identifiers (fe80::1%eth0).
_H4 = r"[0-9a-fA-F]{1,4}"
_ZONE = r"%[0-9a-zA-Z](?:[0-9a-zA-Z._-]*[0-9a-zA-Z])?"
_LINK_LOCAL_PREFIX = r"[fF][eE][89abAB][0-9a-fA-F]"
_IPV6_BODY = (
    rf"(?:{_H4}:){{7}}{_H4}"
    rf"|(?:{_H4}:){{1,7}}:"
    rf"|(?:{_H4}:){{1,6}}:{_H4}"
    rf"|(?:{_H4}:){{1,5}}(?::{_H4}){{1,2}}"
    rf"|(?:{_H4}:){{1,4}}(?::{_H4}){{1,3}}"
    rf"|(?:{_H4}:){{1,3}}(?::{_H4}){{1,4}}"
    rf"|(?:{_H4}:){{1,2}}(?::{_H4}){{1,5}}"
    rf"|{_H4}:(?::{_H4}){{1,6}}"
    rf"|:(?:(?::{_H4}){{1,7}}|:)"
    rf"|::(?:[fF]{{4}}(?::0{{1,4}})?:)?{_IPV4_CORE}"
    rf"|(?:{_H4}:){{1,4}}:{_IPV4_CORE}"
)
IPV6_PATTERN = (
    rf"(?<![\w:])(?:(?={_LINK_LOCAL_PREFIX}:)(?:{_IPV6_BODY}){_ZONE}"
    rf"|{_IPV6_BODY})(?![\w:]|\.\d)"
)
