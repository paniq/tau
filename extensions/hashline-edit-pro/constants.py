"""Port of src/constants.ts."""

SNIFF_BYTES = 8192
MAX_BYTES = 100 * 1024 * 1024
MAX_RANGE_STALE_LINES = 100
MAX_OVERSIZED_WARNING_LINES = 100

MAX_HASH_SOURCE_BYTES = 500
MAX_GREP_LINE_BYTES = 500

MAX_DIFF_INPUT_BYTES = 1024 * 1024

TEXT_ENDING_NOTE = (
    "A trailing line break sets the newline of the last line written instead of adding a "
    "blank line; a lone newline writes one blank line."
)

HASH_STORE_BUSY_TIMEOUT = 1000
HASH_STORE_VERSION = 10

NEW_CONTENT_NOT_ARRAY_MSG = (
    '[E_BAD_SHAPE] "text" must be an array of strings, one per line (use [] to delete).'
)

NEW_CONTENT_NOT_STRING_MSG = (
    '[E_BAD_SHAPE] "text" must be a string holding the exact text to write. Use "" to delete '
    "the range and a lone newline for one blank line; line breaks inside the string separate lines."
)

TEXT_NOT_STRING_MSG = (
    '[E_BAD_SHAPE] "text" must be a string holding the exact text to insert. Use a lone newline '
    "for one blank line; line breaks inside the string separate lines."
)

NUL_CONTENT_MSG = (
    "[E_BAD_SHAPE] Content contains a NUL byte (U+0000); a text file cannot contain NUL, and "
    "writing it would break further reads and edits. Remove the NUL byte and retry."
)

ANCHOR_POOL_EXHAUSTED_PREFIX = "[E_FILE_TOO_LARGE] The session's anchor pool is exhausted"

ANCHOR_RECLAIM_WARNING_CODE = "[W_ANCHOR_RECLAIMED]"
MAX_RECLAIMED_PATHS_REPORTED = 10

AUTO_READ_ALL_CUSTOM_TYPE = "hashline-auto-read-all"
AUTO_READ_ALL_MAX_FILES = 500
AUTO_READ_ALL_MAX_FILE_BYTES = 200_000
AUTO_READ_ALL_MIN_BUDGET_BYTES = 200_000
AUTO_READ_ALL_MAX_BUDGET_BYTES = 2_000_000
AUTO_READ_ALL_DIR_BUDGET_SHARE = 0.4
