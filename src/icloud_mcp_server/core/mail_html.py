"""Bounded HTML to visible text conversion. No resource loading."""

from __future__ import annotations

import colorsys
import re
from dataclasses import dataclass
from typing import Any

from bs4 import (
    BeautifulSoup,
    CData,
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    ProcessingInstruction,
    Tag,
)

from .mail_models import BODY_CAP, mail_error


@dataclass
class HTMLText:
    text: str
    links: list[dict[str, str]]
    hidden_content_removed: bool
    hidden_check_incomplete: bool
    incomplete_reasons: frozenset[str] = frozenset()


INCOMPLETE_REASONS = frozenset(
    {
        "oversize_sheet",
        "escaped_css",
        "unsupported_selector",
        "css_function",
        "unknown_background",
        "unknown_color",
        "unevaluated_property",
        "uncertain_position",
        "oversize_or_escaped_inline",
    }
)

STYLE_CAP = 4096
STYLESHEET_CAP = 32768
# Keep rule merges constant-sized even with many selectors and unknown properties.
STYLE_PROPERTIES = {
    "all",
    "font",
    "position",
    "display",
    "visibility",
    "opacity",
    "font-size",
    "overflow",
    "overflow-y",
    "overflow-x",
    "width",
    "height",
    "max-height",
    "left",
    "top",
    "right",
    "bottom",
    "text-indent",
    "color",
    "background",
    "background-color",
}


# Unknown effects are collapsed to one entry, keeping cascade work bounded.
_UNEVALUATED = "__unevaluated_visibility"
_UNEVALUATED_PROPERTIES = {
    "clip",
    "clip-path",
    "transform",
    "translate",
    "scale",
    "rotate",
    "filter",
    "backdrop-filter",
    "max-width",
    "zoom",
    "content-visibility",
    "mix-blend-mode",
    "background-blend-mode",
}


def _unevaluated_property(key: str, value: str) -> bool:
    """True only when this value could plausibly make text invisible."""
    key = key.removeprefix("-webkit-").removeprefix("-moz-")
    if key not in _UNEVALUATED_PROPERTIES and not key.startswith("mask"):
        return False
    if value in {"", "none", "normal", "initial", "unset", "inherit", "revert"}:
        return False
    if key == "max-width":  # only a zero or computed maximum can squeeze text away
        return _zero(value) or "(" in value
    if key == "content-visibility":
        return value != "visible" and value != "auto"
    if key == "zoom":
        try:
            factor = float(value[:-1]) / 100 if value.endswith("%") else float(value)
        except ValueError:
            return True
        return not factor >= 0.5
    if key == "clip":
        return value != "auto"
    if key == "transform":
        return value not in {"translatez(0)", "translatez(0px)"} and any(
            part in value for part in ("scale", "translate", "matrix", "rotate", "var(", "skew")
        )
    if key == "filter" or key == "backdrop-filter":
        return any(part in value for part in ("opacity", "brightness", "contrast", "url(", "var("))
    return True


def _comments(value: str) -> str:
    pieces = []
    offset = 0
    while offset < len(value):
        start = value.find("/*", offset)
        if start < 0:
            pieces.append(value[offset:])
            break
        pieces.append(value[offset:start])
        end = value.find("*/", start + 2)
        if end < 0:
            break
        offset = end + 2
    return "".join(pieces)


def _tokens(value: str, separator: str | None = None) -> list[str]:
    """Split outside strings/functions in one pass, including on malformed input."""
    result = []
    start = 0
    depth = 0
    quote = ""
    escaped = False
    for i, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and (char == separator if separator else char.isspace()):
            result.append(value[start:i])
            start = i + 1
    result.append(value[start:])
    return result


@dataclass(frozen=True)
class _Declaration:
    value: str
    priority: tuple[bool, int, int]  # important, specificity, source order


def _merge(
    target: dict[str, _Declaration], source: dict[str, _Declaration], specificity: int | None = None
) -> None:
    for key, declaration in source.items():
        if specificity is not None:
            important, _, order = declaration.priority
            declaration = _Declaration(declaration.value, (important, specificity, order))
        if key not in target or declaration.priority >= target[key].priority:
            target[key] = declaration


def _css(style: str, order: int = 0) -> tuple[dict[str, _Declaration], bool]:
    result: dict[str, _Declaration] = {}
    incomplete = len(style) > STYLE_CAP
    for i, declaration in enumerate(_tokens(_comments(style), ";")):
        # Never infer visibility from an unreadable declaration. Other declarations
        # still apply, even when the overall inline style exceeds the cap.
        if len(declaration) > STYLE_CAP or "\\" in declaration:
            incomplete = True
            continue
        key, sep, value = declaration.partition(":")
        key = key.strip().lower()
        if sep:
            value = value.strip().lower()
            base, bang, suffix = value.rpartition("!")
            important = bool(bang and suffix.strip() == "important")
            if important:
                value = base.rstrip()
            if key not in STYLE_PROPERTIES:
                if _unevaluated_property(key, value):
                    result[_UNEVALUATED] = _Declaration(value, (important, 0, order + i))
                continue
            item = _Declaration(value, (important, 0, order + i))
            # A shorthand resets the color as well as its other background layers.
            declarations = {key: item}
            if key == "background":
                declarations["background-color"] = item
            _merge(result, declarations)
    return result, incomplete


_ZERO = re.compile(r"[+-]?(0+(?:\.0*)?|\.0+)(?:e[+-]?[0-9]+)?(?:rem|px|pt|em|%)?", re.ASCII)


def _zero(value: str) -> bool:
    # Inspect the mantissa rather than converting to float (which can underflow).
    return _ZERO.fullmatch(value.strip().lower()) is not None


def _transparent(color: str) -> bool:
    if color == "transparent":
        return True
    if color.startswith("#") and len(color) in {5, 9}:
        return all(c in "0123456789abcdef" for c in color[1:]) and color.endswith(
            "00" if len(color) == 9 else "0"
        )
    if color.startswith(("rgba(", "hsla(", "rgb(", "hsl(")) and color.endswith(")"):
        body = color[color.index("(") + 1 : -1]
        if "/" in body:
            _, _, value = body.rpartition("/")
        else:
            components = body.split(",")
            value = components[-1] if len(components) == 4 else ""
        return _zero(value)
    return False


# CSS named colors resolve without a renderer or an additional dependency.
_COLOR_NAMES = {
    "aliceblue": "#f0f8ff",
    "antiquewhite": "#faebd7",
    "aqua": "#00ffff",
    "aquamarine": "#7fffd4",
    "azure": "#f0ffff",
    "beige": "#f5f5dc",
    "bisque": "#ffe4c4",
    "black": "#000000",
    "blanchedalmond": "#ffebcd",
    "blue": "#0000ff",
    "blueviolet": "#8a2be2",
    "brown": "#a52a2a",
    "burlywood": "#deb887",
    "cadetblue": "#5f9ea0",
    "chartreuse": "#7fff00",
    "chocolate": "#d2691e",
    "coral": "#ff7f50",
    "cornflowerblue": "#6495ed",
    "cornsilk": "#fff8dc",
    "crimson": "#dc143c",
    "cyan": "#00ffff",
    "darkblue": "#00008b",
    "darkcyan": "#008b8b",
    "darkgoldenrod": "#b8860b",
    "darkgray": "#a9a9a9",
    "darkgrey": "#a9a9a9",
    "darkgreen": "#006400",
    "darkkhaki": "#bdb76b",
    "darkmagenta": "#8b008b",
    "darkolivegreen": "#556b2f",
    "darkorange": "#ff8c00",
    "darkorchid": "#9932cc",
    "darkred": "#8b0000",
    "darksalmon": "#e9967a",
    "darkseagreen": "#8fbc8f",
    "darkslateblue": "#483d8b",
    "darkslategray": "#2f4f4f",
    "darkslategrey": "#2f4f4f",
    "darkturquoise": "#00ced1",
    "darkviolet": "#9400d3",
    "deeppink": "#ff1493",
    "deepskyblue": "#00bfff",
    "dimgray": "#696969",
    "dimgrey": "#696969",
    "dodgerblue": "#1e90ff",
    "firebrick": "#b22222",
    "floralwhite": "#fffaf0",
    "forestgreen": "#228b22",
    "fuchsia": "#ff00ff",
    "gainsboro": "#dcdcdc",
    "ghostwhite": "#f8f8ff",
    "gold": "#ffd700",
    "goldenrod": "#daa520",
    "gray": "#808080",
    "grey": "#808080",
    "green": "#008000",
    "greenyellow": "#adff2f",
    "honeydew": "#f0fff0",
    "hotpink": "#ff69b4",
    "indianred": "#cd5c5c",
    "indigo": "#4b0082",
    "ivory": "#fffff0",
    "khaki": "#f0e68c",
    "lavender": "#e6e6fa",
    "lavenderblush": "#fff0f5",
    "lawngreen": "#7cfc00",
    "lemonchiffon": "#fffacd",
    "lightblue": "#add8e6",
    "lightcoral": "#f08080",
    "lightcyan": "#e0ffff",
    "lightgoldenrodyellow": "#fafad2",
    "lightgray": "#d3d3d3",
    "lightgrey": "#d3d3d3",
    "lightgreen": "#90ee90",
    "lightpink": "#ffb6c1",
    "lightsalmon": "#ffa07a",
    "lightseagreen": "#20b2aa",
    "lightskyblue": "#87cefa",
    "lightslategray": "#778899",
    "lightslategrey": "#778899",
    "lightsteelblue": "#b0c4de",
    "lightyellow": "#ffffe0",
    "lime": "#00ff00",
    "limegreen": "#32cd32",
    "linen": "#faf0e6",
    "magenta": "#ff00ff",
    "maroon": "#800000",
    "mediumaquamarine": "#66cdaa",
    "mediumblue": "#0000cd",
    "mediumorchid": "#ba55d3",
    "mediumpurple": "#9370db",
    "mediumseagreen": "#3cb371",
    "mediumslateblue": "#7b68ee",
    "mediumspringgreen": "#00fa9a",
    "mediumturquoise": "#48d1cc",
    "mediumvioletred": "#c71585",
    "midnightblue": "#191970",
    "mintcream": "#f5fffa",
    "mistyrose": "#ffe4e1",
    "moccasin": "#ffe4b5",
    "navajowhite": "#ffdead",
    "navy": "#000080",
    "oldlace": "#fdf5e6",
    "olive": "#808000",
    "olivedrab": "#6b8e23",
    "orange": "#ffa500",
    "orangered": "#ff4500",
    "orchid": "#da70d6",
    "palegoldenrod": "#eee8aa",
    "palegreen": "#98fb98",
    "paleturquoise": "#afeeee",
    "palevioletred": "#db7093",
    "papayawhip": "#ffefd5",
    "peachpuff": "#ffdab9",
    "peru": "#cd853f",
    "pink": "#ffc0cb",
    "plum": "#dda0dd",
    "powderblue": "#b0e0e6",
    "purple": "#800080",
    "rebeccapurple": "#663399",
    "red": "#ff0000",
    "rosybrown": "#bc8f8f",
    "royalblue": "#4169e1",
    "saddlebrown": "#8b4513",
    "salmon": "#fa8072",
    "sandybrown": "#f4a460",
    "seagreen": "#2e8b57",
    "seashell": "#fff5ee",
    "sienna": "#a0522d",
    "silver": "#c0c0c0",
    "skyblue": "#87ceeb",
    "slateblue": "#6a5acd",
    "slategray": "#708090",
    "slategrey": "#708090",
    "snow": "#fffafa",
    "springgreen": "#00ff7f",
    "steelblue": "#4682b4",
    "tan": "#d2b48c",
    "teal": "#008080",
    "thistle": "#d8bfd8",
    "tomato": "#ff6347",
    "turquoise": "#40e0d0",
    "violet": "#ee82ee",
    "wheat": "#f5deb3",
    "white": "#ffffff",
    "whitesmoke": "#f5f5f5",
    "yellow": "#ffff00",
    "yellowgreen": "#9acd32",
}


# Keywords that mean "whatever the parent has", and system colours of an ordinary light window.
# NOT "revert": it rolls back to the default style, so it stays unresolved and is reported.
_INHERIT_COLORS = {"inherit", "unset", "currentcolor", "auto"}
_SYSTEM_COLORS = {
    "initial": "#000000",
    "windowtext": "#000000",
    "canvastext": "#000000",
    "buttontext": "#000000",
    "fieldtext": "#000000",
    "window": "#ffffff",
    "canvas": "#ffffff",
}


def _color(value: str) -> str:
    value = value.strip().lower()
    value = _SYSTEM_COLORS.get(value, value)
    value = _COLOR_NAMES.get(value, value)
    if (
        len(value) == 4
        and value.startswith("#")
        and all(c in "0123456789abcdef" for c in value[1:])
    ):
        return "#" + "".join(c * 2 for c in value[1:])
    if value.startswith("rgb(") and value.endswith(")"):
        channels = [c.strip() for c in value[4:-1].split(",")]
        if len(channels) == 3 and all(
            c.isascii() and c.isdigit() and len(c) <= 3 and int(c) <= 255 for c in channels
        ):
            return "#" + "".join(f"{int(c):02x}" for c in channels)
    if value.startswith(("rgba(", "hsl(", "hsla(")) and value.endswith(")"):
        function, _, body = value.partition("(")
        channels = [c.strip() for c in body[:-1].split(",")]
        if function in {"rgba", "hsla"} and len(channels) == 4 and channels[-1] == "1":
            channels.pop()
            if function == "rgba":
                return _color("rgb(" + ",".join(channels) + ")")
        if function in {"hsl", "hsla"} and len(channels) == 3:
            try:
                hue = float(channels[0])
                sat, light = (float(c[:-1]) / 100 for c in channels[1:] if c.endswith("%"))
                if 0 <= hue <= 360 and 0 <= sat <= 1 and 0 <= light <= 1:
                    rgb = colorsys.hls_to_rgb(hue / 360, light, sat)
                    return "#" + "".join(f"{round(c * 255):02x}" for c in rgb)
            except (ValueError, OverflowError):
                pass
    return value


def _rgb(color: str | None) -> bool:
    return bool(
        color
        and len(color) == 7
        and color.startswith("#")
        and all(c in "0123456789abcdef" for c in color[1:])
    )


def _background(value: str, inherited: str | None) -> str | None:
    """Resolve a solid background; images and unknown paints stay unknown."""
    color = None
    for token in _tokens(value.lower()):
        if not token:
            continue
        normalized = _color(token)
        if (
            len(normalized) == 7
            and normalized.startswith("#")
            and all(c in "0123456789abcdef" for c in normalized[1:])
        ):
            color = normalized
        elif "(" in token:
            return None
    if color is not None:
        return color
    if value.strip() in {"transparent", "none"}:
        return inherited
    return None


def _hidden(style: dict[str, str]) -> bool:
    if style.get("display") == "none":
        return True
    if any(_zero(style.get(k, "")) for k in ("opacity", "font-size")):
        return True
    clipping = ("overflow", "overflow-x", "overflow-y")
    if any(style.get(k) in {"hidden", "clip"} for k in clipping) and any(
        _zero(style.get(k, "")) for k in ("width", "height", "max-width", "max-height")
    ):
        return True
    offsets = (
        ("left", "top", "right", "bottom") if style.get("position") in {"absolute", "fixed"} else ()
    )
    for key in (*offsets, "text-indent"):
        value = style.get(key, "")
        if value.startswith("-"):
            end = 1
            while end < len(value) and value[end] in "0123456789.":
                end += 1
            try:
                if float(value[:end]) <= -100:
                    return True
            except ValueError:
                pass
    return False


def _unresolved_hiding_function(style: dict[str, str]) -> bool:
    """Only unresolved functions on properties that could hide visible text matter.

    Dimensions need clipping to hide; evaluate the merged cascade so overflow
    supplied by a separate rule or inline declaration is considered as well.
    """
    dimensions = ("width", "height", "max-height")
    clipped = style.get("overflow") == "hidden" or style.get("overflow-y") == "hidden"
    for key, value in style.items():
        if "(" not in value:
            continue
        if key in {"background", "background-color", _UNEVALUATED, "all", "font"}:
            continue  # unknown paints are checked against actual foreground text
        if key in dimensions and not clipped:
            continue
        if key in {"overflow", "overflow-y"} and not any(
            _zero(style.get(k, "")) or "(" in style.get(k, "") for k in dimensions
        ):
            continue
        # Recognized color syntax is resolvable unless it nests another function.
        if (
            key == "color"
            and value.startswith(("rgb(", "rgba(", "hsl(", "hsla("))
            and "(" not in value[value.index("(") + 1 :]
        ):
            continue
        return True
    return False


# These pseudo-elements never style the message's own text. ::first-line and ::first-letter DO.
_STATIC_IRRELEVANT = re.compile(
    r"::(?:before|after|selection|placeholder|-webkit-[a-z-]*scrollbar[a-z-]*)$", re.IGNORECASE
)
# A quoted CSS string, e.g. content:"\\200C"; escapes inside it cannot change visibility.
_CSS_STRING = re.compile(r""""(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'""")


def _could_hide(declarations: dict[str, _Declaration]) -> bool:
    style = {key: item.value for key, item in declarations.items()}
    # Text colour equal to the background hides it: the rule's own solid background, else white.
    declared = style.get("color", "").strip()
    color = "" if declared in _INHERIT_COLORS else _color(declared)
    painted = style.get("background-color", style.get("background"))
    background = _background(painted, "#ffffff") if painted is not None else "#ffffff"
    return (
        _hidden(style)
        or style.get("visibility") in {"hidden", "collapse"}
        or _UNEVALUATED in style
        or _transparent(style.get("color", ""))
        or (bool(color) and not _rgb(color))
        or (
            painted is not None
            and background is None
            and painted.strip() not in _INHERIT_COLORS | {"initial", "none"}
            and (bool(color) or not ("url(" in painted or "gradient(" in painted))
        )
        or bool(color and color == background)
        or _unresolved_hiding_function(style)
    )


def html_to_text(html: str) -> HTMLText:
    if len(html.encode("utf-8", errors="replace")) > BODY_CAP:
        raise mail_error("TOO_LARGE")
    soup = BeautifulSoup(html, "html.parser")
    rules: dict[str, dict[str, _Declaration]] = {}
    source_order = 0
    uncertain_properties: set[str] = set()
    reasons: set[str] = set()
    for tag in soup.find_all("style"):
        sheet = tag.get_text()
        if len(sheet) > STYLESHEET_CAP:
            reasons.add("oversize_sheet")
            continue
        sheet = _comments(sheet)
        offset = 0
        while offset < len(sheet):
            opening = sheet.find("{", offset)
            if opening < 0:
                break
            closing = sheet.find("}", opening + 1)
            if closing < 0:
                break
            block = sheet[opening + 1 : closing]
            if "\\" in block:
                block = _CSS_STRING.sub('""', block)
            if "\\" in block:
                reasons.add("escaped_css")
                offset = closing + 1
                continue
            declarations, partial = _css(block, source_order)
            source_order += len(block) + 1
            if partial:
                reasons.add("oversize_sheet")
            # Record only properties an unapplied rule could override. This
            # constant-sized summary needs no selector/ancestor rescans and does
            # not make an unrelated color or font rule invalidate display:none.
            could_restore = STYLE_PROPERTIES.intersection(declarations)
            if "all" in declarations:
                could_restore.update(STYLE_PROPERTIES)
            if "font" in declarations:
                could_restore.add("font-size")
            could_hide = _could_hide(declarations)
            for selector in sheet[offset:opening].split(","):
                selector = selector.strip()
                if _STATIC_IRRELEVANT.search(selector):
                    continue
                if "\\" in selector:
                    if could_hide:
                        reasons.add("escaped_css")
                elif (
                    selector[:1] in {".", "#"}
                    and len(selector) > 1
                    and all(c.isalnum() or c in "_-" for c in selector[1:])
                ):
                    _merge(
                        rules.setdefault(selector, {}), declarations, 2 if selector[0] == "#" else 1
                    )
                else:
                    uncertain_properties.update(could_restore)
                    if could_hide:
                        reasons.add("unsupported_selector")
            offset = closing + 1

    uncertain_paint = bool({"color", "background", "background-color"} & uncertain_properties)

    @dataclass
    class Link:
        url: str
        text: str = ""
        image: bool = False
        hidden_text: bool = False

    text: list[str] = []
    links: list[Link] = []
    removed = False
    stack: list[tuple[Any, int, bool, bool, str, str | None, Link | None]] = [
        (child, 0, False, False, "#000000", "#ffffff", None)
        for child in reversed(list(soup.children))
    ]
    while stack:
        node, depth, hidden, visibility_hidden, color, background, link = stack.pop()
        if depth > 100:
            raise mail_error("TOO_LARGE")
        if isinstance(node, (Comment, Doctype, Declaration, ProcessingInstruction, CData)):
            continue
        if isinstance(node, NavigableString):
            value = str(node)
            paint_hidden = _transparent(color) or (_rgb(color) and color == background)
            if uncertain_paint and paint_hidden:
                reasons.add("unsupported_selector")
            if hidden or visibility_hidden or (paint_hidden and not uncertain_paint):
                removed |= bool(value.strip())
                if link is not None and value.strip():
                    link.hidden_text = True
            else:
                if value.strip():
                    if background is None:
                        reasons.add("unknown_background")
                    if not _rgb(color) and not _transparent(color):
                        # Function failures already have a fixed diagnostic label.
                        reasons.add("css_function" if "(" in color else "unknown_color")
                text.append(value)
                if link is not None:
                    link.text = (link.text + value)[:500]
            continue
        if not isinstance(node, Tag):
            continue
        if node.name in {"script", "style", "head", "title", "template"}:
            continue
        cascade: dict[str, _Declaration] = {}
        for cls in node.get_attribute_list("class"):
            _merge(cascade, rules.get("." + str(cls), {}))
        _merge(cascade, rules.get("#" + str(node.get("id", "")), {}))
        inline = str(node.get("style", ""))
        declarations, partial = _css(inline)
        if partial:
            reasons.add("oversize_or_escaped_inline")
        _merge(cascade, declarations, 3)
        style = {key: item.value for key, item in cascade.items()}
        if _UNEVALUATED in style:
            reasons.add("unevaluated_property")
        if style.get("position", "static") not in {"static", "absolute", "fixed"} and any(
            style.get(k, "").startswith("-") for k in ("left", "top", "right", "bottom")
        ):
            reasons.add("uncertain_position")
        if _unresolved_hiding_function(style):
            reasons.add("css_function")
        if style.get("color", "").strip() not in _INHERIT_COLORS:
            color = _color(style.get("color", color))
        if node.has_attr("bgcolor"):
            background = _background(str(node["bgcolor"]), background)
        inherited_background = background
        if "background-color" in style:
            background = _background(style["background-color"], inherited_background)
        # A later color cannot remove an image/gradient from the shorthand.
        if (
            "background" in style
            and "(" in style["background"]
            and _background(style["background"], inherited_background) is None
        ):
            background = None
        if node.name == "img" and link is not None and not hidden and not _hidden(style):
            link.image = True
        visibility = style.get("visibility")
        if visibility in {"hidden", "collapse", "visible"}:
            visibility_hidden = visibility != "visible"
        css_hidden = _hidden(style)
        reliable_hidden = _hidden({k: v for k, v in style.items() if k not in uncertain_properties})
        if (css_hidden and not reliable_hidden) or (
            visibility_hidden and "visibility" in uncertain_properties
        ):
            reasons.add("unsupported_selector")
        css_hidden = reliable_hidden
        if "visibility" in uncertain_properties:
            visibility_hidden = False
        hidden = (
            hidden
            or node.name in {"img", "iframe", "object", "embed"}
            or node.has_attr("hidden")
            or str(node.get("aria-hidden", "")).lower() == "true"
            or css_hidden
        )
        if not hidden:
            if node.name in {"p", "div", "br", "li", "tr", "blockquote", "h1", "h2", "h3"}:
                text.append("\n")
            if node.name == "a":
                link = None
                if node.get("href") and (
                    uncertain_paint
                    or not (_transparent(color) or (_rgb(color) and color == background))
                ):
                    link = Link(str(node["href"])[:1000])
                    links.append(link)
        stack.extend(
            (child, depth + 1, hidden, visibility_hidden, color, background, link)
            for child in reversed(list(node.children))
        )
    visible: list[str] = []
    space = False
    for char in "".join(text):
        if char in " \t":
            if not space:
                visible.append(" ")
            space = True
        else:
            visible.append(char)
            space = False
    visible_links = [
        {"text": item.text, "url": item.url}
        for item in links
        if item.text.strip() or (item.image and not item.hidden_text)
    ][:50]
    return HTMLText(
        "".join(visible).strip(), visible_links, removed, bool(reasons), frozenset(reasons)
    )
