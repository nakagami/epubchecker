from dataclasses import dataclass
import re
import xml.etree.ElementTree as ET

from .diagnostic import Location, Report

_ENTITY = re.compile(br"<!ENTITY\b", re.IGNORECASE)
_DOCTYPE = re.compile(br"<!DOCTYPE\s+([^\s>]+)", re.IGNORECASE)


@dataclass
class XmlDocument:
    root: ET.Element
    data: bytes
    doctype: str | None


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def namespace(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""


def parse_xml(
    data: bytes,
    path: str,
    report: Report,
    *,
    fatal: bool = False,
    allow_doctype: bool = True,
) -> XmlDocument | None:
    version_match = re.search(
        br"^(?:\xef\xbb\xbf)?<\?xml\s+version\s*=\s*['\"]([^'\"]+)['\"]",
        data[:200],
        re.IGNORECASE,
    )
    if version_match and version_match.group(1) != b"1.0":
        report.add(
            "HTM-001",
            Location(path),
            version_match.group(1).decode("ascii", "replace"),
        )
    if _ENTITY.search(data):
        match = re.search(br"<!ENTITY\s+([A-Za-z_:][\w:.-]*)", data, re.IGNORECASE)
        entity = match.group(1).decode("ascii", "replace") if match else ""
        report.add("HTM-003", Location(path), entity)
        return None
    doctype_match = _DOCTYPE.search(data)
    if doctype_match and not allow_doctype:
        report.add("OPF-073", Location(path))
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError) as exc:
        if isinstance(exc, ET.ParseError):
            line, column = exc.position
            message = str(exc)
        else:
            line, column = 1, 0
            encoding = re.search(
                br"encoding\s*=\s*['\"]([^'\"]*)['\"]",
                data[:200],
                re.IGNORECASE,
            )
            message = (
                f'Invalid encoding name "{encoding.group(1).decode("ascii", "replace")}".'
                if encoding
                else str(exc)
            )
        if (
            fatal
            and message.startswith("syntax error:")
            and data.lstrip()
            and not data.lstrip().startswith(b"<")
        ):
            message = "Content is not allowed in prolog."
        if fatal and message.startswith("not well-formed (invalid token):"):
            malformed_attribute = re.search(
                br"<([A-Za-z_:][\w:.-]*)\b[^>]*"
                br"\b(href|src)\s*=\s*['\"][^'\"]*<",
                data,
                re.IGNORECASE | re.DOTALL,
            )
            if malformed_attribute:
                element, attribute = (
                    malformed_attribute.group(1).decode("ascii", "replace"),
                    malformed_attribute.group(2).decode("ascii", "replace"),
                )
                message = (
                    f'The value of attribute "{attribute}" associated with an '
                    f'element type "{element}" must not contain the \'<\' '
                    "character."
                )
        if fatal and re.search(
            br"encoding\s*=\s*['\"]utf-16['\"]",
            data[:200],
            re.IGNORECASE,
        ) and message.startswith("encoding specified in XML declaration is incorrect"):
            message = "Content is not allowed in prolog."
        elif fatal and re.search(
            br"encoding\s*=\s*['\"]['\"]",
            data[:200],
            re.IGNORECASE,
        ):
            message = 'Invalid encoding name "".'
        entity_match = re.fullmatch(
            r"undefined entity(?: &([A-Za-z_:][\w:.-]*);)?: line \d+, column \d+",
            message,
        )
        if fatal and entity_match:
            entity = entity_match.group(1)
            if entity is None and 0 < line <= len(data.splitlines()):
                entity_in_line = re.search(
                    br"&([A-Za-z_:][\w:.-]*);", data.splitlines()[line - 1]
                )
                if entity_in_line:
                    entity = entity_in_line.group(1).decode("ascii", "replace")
            if entity is None:
                entity = ""
            reference = f"&{entity};".encode("ascii")
            data_lines = data.splitlines()
            if 0 < line <= len(data_lines):
                start = data_lines[line - 1].find(reference)
                if start >= 0:
                    column = start + len(reference) + 1
            message = f'The entity "{entity}" was referenced, but not declared.'
        elif fatal and re.fullmatch(r"no element found: line \d+, column \d+", message):
            message = "XML document structures must start and end within the same entity."
            column += 1
        elif fatal and message.startswith("duplicate attribute:"):
            attribute = re.search(
                br"<([A-Za-z_:][\w:.-]*)[^>]*\b([A-Za-z_:][\w:.-]*)\s*="
                br"\s*['\"][^'\"]*['\"][^>]*\b\2\s*=",
                data,
            )
            if attribute:
                message = (
                    f'Attribute "{attribute.group(2).decode("ascii", "replace")}" '
                    "was already specified for element "
                    f'"{attribute.group(1).decode("ascii", "replace")}".'
                )
        report.add(
            "RSC-016" if fatal else "RSC-005",
            Location(path, line, column),
            message,
        )
        return None
    doctype = (
        doctype_match.group(1).decode("ascii", "replace") if doctype_match else None
    )
    return XmlDocument(root, data, doctype)

