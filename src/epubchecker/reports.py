from datetime import datetime, timezone
from pathlib import Path
import json
import sys
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

from .diagnostic import Diagnostic, Report

CHECKER_VERSION = "5.4.0"
SEVERITY_ORDER = {
    "FATAL": 0,
    "ERROR": 1,
    "WARNING": 2,
    "INFO": 3,
    "USAGE": 4,
}


def _selected(
    report: Report, level: str, max_messages: int, include_usage: bool = False
) -> list[Diagnostic]:
    ceiling = SEVERITY_ORDER[level]
    diagnostics = (
        list(report.usage) + list(report.diagnostics)
        if include_usage
        else list(report.diagnostics)
    )
    diagnostics = [item for item in diagnostics if SEVERITY_ORDER[item.severity] <= ceiling]
    if max_messages >= 0:
        counts: dict[tuple[str, str], int] = {}
        selected = []
        for item in diagnostics:
            count = counts.get(item.key, 0)
            if count < max_messages:
                selected.append(item)
                counts[item.key] = count + 1
        diagnostics = selected
    return diagnostics


def write_console(
    report: Report,
    level: str = "INFO",
    quiet: bool = False,
    stream=None,
    error_stream=None,
) -> None:
    stream = stream or sys.stdout
    error_stream = error_stream or sys.stderr
    if process_error := report.metadata.get("processError"):
        error_stream.write(process_error + "\n")
    for item in _selected(report, level, -1, level == "USAGE"):
        suffix = ""
        if item.location.path and item.location.path != report.path:
            suffix = "/" + item.location.path
        error_stream.write(
            f"{item.severity}({item.message_id}): {report.path}{suffix}"
            f"({item.location.line},{item.location.column}): {item.text}\n"
        )
    if not quiet:
        version = report.metadata.get("epubVersion")
        if version and not report.metadata.get("singleFile"):
            stream.write(f"Validating using EPUB version {version} rules.\n")
        if process_error:
            pass
        elif report.has_errors:
            error_stream.write("\nCheck finished with errors\n")
        elif report.count("WARNING"):
            error_stream.write("\nCheck finished with warnings\n")
        else:
            stream.write("No errors or warnings detected.\n")
        write_counts(report, stream, level)


def write_counts(report: Report, stream, level: str = "INFO") -> None:
    names = (
        ("FATAL", "fatal"),
        ("ERROR", "error"),
        ("WARNING", "warning"),
        ("INFO", "info"),
        ("USAGE", "usage"),
    )
    parts = []
    for severity, word in names:
        if SEVERITY_ORDER[severity] > SEVERITY_ORDER[level]:
            continue
        count = report.count(severity)
        parts.append(
            f"{count} {word}" if count == 1 else f"{count} {word}s"
        )
    stream.write("Messages: " + " / ".join(parts) + "\n\nEPUBCheck completed\n")


def _location(item: Diagnostic, report: Report) -> dict:
    path = item.location.public_path(report.path)
    return {
        "url": {"opaque": False, "hierarchical": True},
        "path": path,
        "line": item.location.line,
        "column": item.location.column,
        "context": item.location.context,
    }


def report_json(
    report: Report, level: str = "INFO", max_messages: int = 25
) -> str:
    diagnostics = _selected(report, level, max_messages, level == "USAGE")
    now = datetime.now().astimezone()
    publication = {
        "publisher": report.metadata.get("publisher"),
        "title": report.metadata.get("title"),
        "creator": report.metadata.get("creator", []),
        "date": report.metadata.get("date"),
        "subject": report.metadata.get("subject", []),
        "description": report.metadata.get("description"),
        "rights": report.metadata.get("rights"),
        "identifier": report.metadata.get("identifier"),
        "language": report.metadata.get("language"),
        "nSpines": report.metadata.get("nSpines", 0),
        "checkSum": 0,
        "renditionLayout": report.metadata.get("renditionLayout", "reflowable"),
        "renditionOrientation": "auto",
        "renditionSpread": "auto",
        "ePubVersion": (
            None
            if report.metadata.get("singleFile")
            else report.metadata.get("epubVersion", "3.0")
        ),
        "isScripted": any(item.get("isScripted") for item in report.items),
        "hasFixedFormat": any(item.get("isFixedFormat") for item in report.items),
        "isBackwardCompatible": (
            True
            if report.metadata.get("singleFile")
            and report.metadata.get("mode") != "opf"
            else str(report.metadata.get("epubVersion", "")).startswith("2.")
        ),
        "hasAudio": any(
            str(item.get("media_type") or "").startswith("audio/")
            for item in report.items
        ),
        "hasVideo": any(
            str(item.get("media_type") or "").startswith("video/")
            for item in report.items
        ),
        "charsCount": report.metadata.get("charsCount", 0),
        "embeddedFonts": [],
        "refFonts": [],
        "hasEncryption": report.metadata.get("hasEncryption", False),
        "hasSignatures": report.metadata.get("hasSignatures", False),
        "contributors": report.metadata.get("contributor", []),
    }
    document = {
        "messages": [
            {
                "ID": item.message_id,
                "severity": item.severity,
                "message": item.text,
                "additionalLocations": 0,
                "locations": [_location(item, report)],
                "suggestion": item.suggestion,
            }
            for item in diagnostics
        ],
        "customMessageFileName": report.metadata.get("customMessageFileName"),
        "checker": {
            "path": report.path,
            "filename": Path(report.path).name,
            "checkerVersion": CHECKER_VERSION,
            "checkDate": now.strftime("%m-%d-%Y %H:%M:%S"),
            "elapsedTime": report.metadata.get("elapsedTime", 0),
            "nFatal": report.count("FATAL"),
            "nError": report.count("ERROR"),
            "nWarning": report.count("WARNING"),
            "nUsage": report.count("USAGE"),
        },
        "publication": publication,
        "items": report.items,
    }
    return json.dumps(document, indent=2, ensure_ascii=True) + "\n"


def report_xml(
    report: Report, level: str = "INFO", max_messages: int = 25
) -> str:
    diagnostics = _selected(report, level, max_messages, level == "USAGE")
    namespace = "http://schema.openpreservation.org/ois/xml/ns/jhove"
    ET.register_namespace("", namespace)
    ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")
    root = ET.Element(
        f"{{{namespace}}}jhove",
        {
            "date": "2026-09-15",
            "name": "epubcheck",
            "release": CHECKER_VERSION,
            "{http://www.w3.org/2001/XMLSchema-instance}schemaLocation":
                f"{namespace} https://schema.openpreservation.org/ois/xml/xsd/jhove/jhove.xsd",
        },
    )
    ET.SubElement(root, f"{{{namespace}}}date").text = datetime.now(
        timezone.utc
    ).astimezone().isoformat(timespec="seconds")
    info = ET.SubElement(root, f"{{{namespace}}}repInfo", {"uri": report.path})
    stat = None
    try:
        stat = Path(report.path).stat()
    except OSError:
        pass
    created = (
        datetime.fromtimestamp(stat.st_birthtime).astimezone()
        if stat is not None and hasattr(stat, "st_birthtime")
        else datetime.now(timezone.utc)
    )
    ET.SubElement(info, f"{{{namespace}}}created").text = created.isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")
    if report.metadata.get("date"):
        ET.SubElement(info, f"{{{namespace}}}lastModified").text = str(
            report.metadata["date"]
        )
    ET.SubElement(info, f"{{{namespace}}}format").text = "application/epub+zip"
    ET.SubElement(info, f"{{{namespace}}}version").text = str(
        report.metadata.get("epubVersion", "3.0")
    )
    ET.SubElement(info, f"{{{namespace}}}status").text = (
        "Not well-formed"
        if report.has_errors
        else "Well-formed"
    )
    ET.SubElement(info, f"{{{namespace}}}mimeType").text = "application/epub+zip"
    if diagnostics:
        message_container = ET.SubElement(info, f"{{{namespace}}}messages")
        for item in diagnostics:
            element = ET.SubElement(
                message_container,
                f"{{{namespace}}}message",
                {"id": item.message_id, "severity": item.severity.lower()},
            )
            element.text = (
                f"{item.message_id}, {item.severity}, [{item.text}], "
                f"{item.location.public_path(report.path)}"
            )
    properties = ET.SubElement(info, f"{{{namespace}}}properties")
    _xml_scalar(properties, namespace, "FileName", Path(report.path).name, "String")
    _xml_scalar(
        properties,
        namespace,
        "CharacterCount",
        report.metadata.get("charsCount", 0),
        "Long",
    )
    if report.metadata.get("language"):
        _xml_scalar(properties, namespace, "Language", report.metadata["language"], "String")
    info_property = ET.SubElement(properties, f"{{{namespace}}}property")
    ET.SubElement(info_property, f"{{{namespace}}}name").text = "Info"
    info_values = ET.SubElement(
        info_property,
        f"{{{namespace}}}values",
        {"arity": "List", "type": "Property"},
    )
    if report.metadata.get("identifier"):
        _xml_scalar(
            info_values,
            namespace,
            "Identifier",
            report.metadata["identifier"],
            "String",
        )
    _xml_scalar(
        info_values,
        namespace,
        "CreationDate",
        created.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "Date",
    )
    if report.metadata.get("date"):
        _xml_scalar(
            info_values,
            namespace,
            "ModDate",
            report.metadata["date"],
            "Date",
        )
    if report.metadata.get("title"):
        _xml_scalar(
            info_values,
            namespace,
            "Title",
            report.metadata["title"],
            "String",
        )
    media_types = sorted(
        {
            str(item["media_type"])
            for item in report.items
            if item.get("media_type")
        }
    )
    if media_types:
        _xml_scalar(
            properties,
            namespace,
            "MediaTypes",
            ", ".join(media_types),
            "String",
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        + ET.tostring(root, encoding="unicode")
        + "\n"
    )


def report_xmp(
    report: Report, level: str = "INFO", max_messages: int = 25
) -> str:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    now_utc = (
        datetime.now().astimezone()
        .isoformat(timespec="seconds")
        .rsplit("+", 1)[0]
        + "Z"
    )
    title = escape(str(report.metadata.get("title") or ""))
    identifier = quoteattr(str(report.metadata.get("identifier") or ""))
    language = quoteattr(str(report.metadata.get("language") or ""))
    detail = (
        "Not well-formed"
        if report.has_errors
        else "Well-formed"
    )
    messages_xml = "".join(
        f"<premis:hasEventDetail>{escape(item.message_id)}: {escape(item.text)}</premis:hasEventDetail>"
        for item in _selected(report, level, max_messages, level == "USAGE")
    )
    if not messages_xml:
        messages_xml = f"<premis:hasEventDetail>{detail}</premis:hasEventDetail>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Adobe XMP Core 5.1.0-jc003">
  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
    <rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/"
                     xmlns:premis="http://www.loc.gov/premis/rdf/v1#"
                     xmlns:xmp="http://ns.adobe.com/xap/1.0/"
                     xmlns:extended-properties="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties/"
                     rdf:about=""
                     dc:format="application/epub+zip;version={escape(str(report.metadata.get("epubVersion", "3.4")))}"
                     dc:identifier={identifier}
                     dc:language={language}
                     extended-properties:Characters="{report.metadata.get("charsCount", 0)}"
                     xmp:CreateDate="{now_utc}">
      <dc:title><rdf:Alt><rdf:li xml:lang="x-default">{title}</rdf:li></rdf:Alt></dc:title>
      <premis:hasEvent rdf:parseType="Resource">
        <premis:hasEventDateTime rdf:datatype="http://www.w3.org/2001/XMLSchema#dateTime">{now}</premis:hasEventDateTime>
        <premis:hasEventType rdf:resource="http://id.loc.gov/vocabulary/preservation/eventType/val"/>
        {messages_xml}
        <premis:hasEventRelatedAgent rdf:parseType="Resource">
          <premis:hasAgentType rdf:resource="http://id.loc.gov/vocabulary/preservation/agentType/sof"/>
          <premis:hasAgentName>epubcheck {CHECKER_VERSION}</premis:hasAgentName>
        </premis:hasEventRelatedAgent>
      </premis:hasEvent>
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>
"""


def _xml_scalar(parent, namespace: str, name: str, value, data_type: str) -> None:
    prop = ET.SubElement(parent, f"{{{namespace}}}property")
    ET.SubElement(prop, f"{{{namespace}}}name").text = name
    values = ET.SubElement(
        prop,
        f"{{{namespace}}}values",
        {"arity": "Scalar", "type": data_type},
    )
    ET.SubElement(values, f"{{{namespace}}}value").text = str(value)

