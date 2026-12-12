"""Port of tau-ai/src/utils/sanitize-unicode.ts."""

import re

# Unpaired high surrogates (not followed by a low surrogate) or unpaired low
# surrogates (not preceded by a high surrogate). Python strings cannot hold
# lone surrogates from normal decoding, but they can appear via surrogatepass
# or explicit construction; this mirrors the TS behavior for such inputs.
_UNPAIRED = re.compile(
    r"[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]"
)


def sanitize_surrogates(text: str) -> str:
    return _UNPAIRED.sub("", text)