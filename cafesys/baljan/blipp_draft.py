"""Checks what an uploaded blipp theme contains.

The blipp repairs a broken draft by itself, see normalizeDraft in its draft.ts.
This is for what gets here without passing through its admin page, and makes
sure that everybody sees the same theme that was approved: a theme may only use
its own files, as another site could change what it serves afterwards.
"""

import re

from django.core.exceptions import ValidationError

MAX_TEXT = 5000
MAX_ITEMS = 100

TEXT, FLAG, LIST = "text", "flag", "list"
SCREEN = {
    "backgroundColor": TEXT,
    "backgroundImage": TEXT,
    "backgroundBlendMode": TEXT,
    "backgroundSize": TEXT,
}
STATUS = {**SCREEN, "fontColor": TEXT, "images": LIST, "sounds": LIST, "strategy": TEXT}
# A pair is the smallest and largest number allowed.
SECTIONS = {
    "main": {
        **SCREEN,
        "titleFontColor": TEXT,
        "infoFontColor": TEXT,
        "footerFontColor": TEXT,
        "title": TEXT,
        "infoText": TEXT,
        "invertGithub": FLAG,
    },
    "success": STATUS,
    "error": STATUS,
    "snowfall": {
        "enabled": FLAG,
        "content": LIST,
        "size": (0.1, 50),
        "count": (0, 300),
        "speed": (0.05, 20),
        "reverse": FLAG,
        "randomHue": FLAG,
        "randomRotation": FLAG,
    },
}
IMAGE_SIZE = (0.1, 20)

LOCAL_URL = re.compile(
    r"""url\(\s*(["']?)(/(?![/\\])[^"'()\\\x00-\x1f]*)\1\s*\)""", re.IGNORECASE
)
COLORS_AND_GRADIENTS = re.compile(r"[\w\s#%.,()+*/-]*", re.ASCII)
CSS_FUNCTION = re.compile(
    r"(repeating-)?(linear|radial|conic)-gradient|rgba?|hsla?", re.IGNORECASE
)


def _fits(value, kind):
    if kind == TEXT:
        return isinstance(value, str) and len(value) <= MAX_TEXT
    if kind == FLAG:
        return isinstance(value, bool)
    if kind == LIST:
        return isinstance(value, list) and len(value) <= MAX_ITEMS
    smallest, largest = kind
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and smallest <= value <= largest
    )


def _css_files(css):
    """The files in a CSS background. Refuses everything but those and colors."""
    rest = LOCAL_URL.sub("", css)
    functions = re.findall(r"([\w-]*)\s*\(", rest)
    if not COLORS_AND_GRADIENTS.fullmatch(rest) or not all(
        CSS_FUNCTION.fullmatch(f) for f in functions
    ):
        raise ValidationError("Temats bakgrund måste vara en färg eller en egen fil")
    return {m.group(2) for m in LOCAL_URL.finditer(css)}


def _item_files(items):
    files = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValidationError("Felaktigt tema")
        kind, size = item.get("kind"), item.get("size", 1)
        if (
            kind == "asset"
            and _fits(item.get("path"), TEXT)
            and _fits(size, IMAGE_SIZE)
        ):
            files.add(item["path"])
        elif kind != "text" or not _fits(item.get("value"), TEXT):
            raise ValidationError("Felaktigt tema")
    return files


def validate(draft, files):
    """Raise ValidationError unless the draft can be shown with these files.

    `files` are the paths that come with the theme. Fields left out get their
    default value in the blipp.
    """
    needed = set()
    for section, fields in SECTIONS.items():
        values = draft.get(section, {})
        if not isinstance(values, dict):
            raise ValidationError("Felaktigt tema")
        for field, kind in fields.items():
            if field in values and not _fits(values[field], kind):
                raise ValidationError(f"Felaktigt värde i temat: {section}.{field}")

        needed |= _css_files(values.get("backgroundImage", ""))
        needed |= _item_files(values.get("images", []))
        # Falling things that are turned off are not uploaded
        content = _item_files(values.get("content", []))
        if values.get("enabled"):
            needed |= content
        for sound in values.get("sounds", []):
            if not _fits(sound, TEXT):
                raise ValidationError("Felaktigt tema")
            needed.add(sound)

    if needed - set(files):
        raise ValidationError("Alla filer i temat är inte uppladdade")
