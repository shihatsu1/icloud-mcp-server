"""Bounded HTML to visible text conversion. No resource loading."""

from __future__ import annotations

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


STYLE_CAP = 4096
STYLESHEET_CAP = 32768
# Keep rule merges constant-sized even with many selectors and unknown properties.
STYLE_PROPERTIES = {
    "display",
    "visibility",
    "opacity",
    "font-size",
    "overflow",
    "overflow-y",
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


def _css(style: str) -> tuple[dict[str, str], bool]:
    result = {}
    incomplete = len(style) > STYLE_CAP
    for declaration in _tokens(_comments(style), ";"):
        # Never infer visibility from an unreadable declaration. Other declarations
        # still apply, even when the overall inline style exceeds the cap.
        if len(declaration) > STYLE_CAP or "\\" in declaration:
            incomplete = True
            continue
        key, sep, value = declaration.partition(":")
        key = key.strip().lower()
        if sep and key in STYLE_PROPERTIES:
            result[key] = value.strip().lower().replace("!important", "").strip()
    return result, incomplete


def _zero(value: str) -> bool:
    for unit in ("rem", "px", "pt", "em", "%"):
        if value.endswith(unit):
            value = value[: -len(unit)]
            break
    return bool(value) and "0" in value and all(c in "0." for c in value) and value.count(".") <= 1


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


def _color(value: str) -> str:
    value = "".join(value.lower().split())
    names = {
        "white": "#ffffff",
        "black": "#000000",
        "red": "#ff0000",
        "blue": "#0000ff",
        "green": "#008000",
        "yellow": "#ffff00",
        "gray": "#808080",
        "grey": "#808080",
        "silver": "#c0c0c0",
        "maroon": "#800000",
        "purple": "#800080",
        "fuchsia": "#ff00ff",
        "lime": "#00ff00",
        "olive": "#808000",
        "navy": "#000080",
        "teal": "#008080",
        "aqua": "#00ffff",
    }
    value = names.get(value, value)
    if (
        len(value) == 4
        and value.startswith("#")
        and all(c in "0123456789abcdef" for c in value[1:])
    ):
        return "#" + "".join(c * 2 for c in value[1:])
    if value.startswith("rgb(") and value.endswith(")"):
        channels = value[4:-1].split(",")
        if len(channels) == 3 and all(
            c.isascii() and c.isdigit() and len(c) <= 3 and int(c) <= 255 for c in channels
        ):
            return "#" + "".join(f"{int(c):02x}" for c in channels)
    return value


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
    if style.get("display") == "none" or style.get("visibility") in {"hidden", "collapse"}:
        return True
    if any(_zero(style.get(k, "")) for k in ("opacity", "font-size")):
        return True
    if (style.get("overflow") == "hidden" or style.get("overflow-y") == "hidden") and any(
        _zero(style.get(k, "")) for k in ("width", "height", "max-height")
    ):
        return True
    for key in ("left", "top", "right", "bottom", "text-indent"):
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


def html_to_text(html: str) -> HTMLText:
    if len(html.encode("utf-8", errors="replace")) > BODY_CAP:
        raise mail_error("TOO_LARGE")
    soup = BeautifulSoup(html, "html.parser")
    rules: dict[str, dict[str, str]] = {}
    incomplete = False
    for tag in soup.find_all("style"):
        sheet = tag.get_text()
        if len(sheet) > STYLESHEET_CAP:
            incomplete = True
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
                incomplete = True
                offset = closing + 1
                continue
            declarations, partial = _css(block)
            incomplete |= partial
            for selector in sheet[offset:opening].split(","):
                selector = selector.strip()
                if (
                    selector[:1] in {".", "#"}
                    and len(selector) > 1
                    and all(c.isalnum() or c in "_-" for c in selector[1:])
                ):
                    rules.setdefault(selector, {}).update(declarations)
            offset = closing + 1
    text: list[str] = []
    links: list[dict[str, str]] = []
    removed = False
    stack: list[tuple[Any, int, bool, str, str | None, dict[str, str] | None]] = [
        (child, 0, False, "#000000", "#ffffff", None) for child in reversed(list(soup.children))
    ]
    while stack:
        node, depth, hidden, color, background, link = stack.pop()
        if depth > 100:
            raise mail_error("TOO_LARGE")
        if isinstance(node, (Comment, Doctype, Declaration, ProcessingInstruction, CData)):
            continue
        if isinstance(node, NavigableString):
            value = str(node)
            if hidden or _transparent(color) or bool(color and color == background):
                removed |= bool(value.strip())
            else:
                if value.strip() and background is None and color == "#ffffff":
                    incomplete = True
                text.append(value)
                if link is not None:
                    link["text"] = (link["text"] + value)[:500]
            continue
        if not isinstance(node, Tag):
            continue
        if node.name in {"script", "style", "head", "title", "template"}:
            continue
        style: dict[str, str] = {}
        for cls in node.get_attribute_list("class"):
            style.update(rules.get("." + str(cls), {}))
        style.update(rules.get("#" + str(node.get("id", "")), {}))
        inline = str(node.get("style", ""))
        declarations, partial = _css(inline)
        incomplete |= partial
        style.update(declarations)
        color = _color(style.get("color", color))
        if node.has_attr("bgcolor"):
            background = _background(str(node["bgcolor"]), background)
        if "background" in style:
            background = _background(style["background"], background)
        if "background-color" in style and ("background" not in style or background is not None):
            background = _background(style["background-color"], background)
        hidden = (
            hidden
            or node.name in {"img", "iframe", "object", "embed"}
            or node.has_attr("hidden")
            or str(node.get("aria-hidden", "")).lower() == "true"
            or _hidden(style)
        )
        if not hidden:
            if node.name in {"p", "div", "br", "li", "tr", "blockquote", "h1", "h2", "h3"}:
                text.append("\n")
            if node.name == "a" and node.get("href") and len(links) < 50:
                link = {"text": "", "url": str(node["href"])[:1000]}
                links.append(link)
        stack.extend(
            (child, depth + 1, hidden, color, background, link)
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
    return HTMLText("".join(visible).strip(), links, removed, incomplete)
