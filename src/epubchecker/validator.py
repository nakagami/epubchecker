import hashlib
import html
from io import BytesIO
from datetime import datetime
from pathlib import Path, PurePosixPath
import re
import codecs
import struct
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID
import xml.etree.ElementTree as ET

from .diagnostic import Location, Report
from .source import EpubSource, normalize_name, resolve_path
from .xmlutil import local_name, namespace, parse_xml

CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
XHTML_NS = "http://www.w3.org/1999/xhtml"
SVG_NS = "http://www.w3.org/2000/svg"
EPUB_NS = "http://www.idpf.org/2007/ops"
NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
OEBPS_NS = "http://openebook.org/namespaces/oeb-package/1.0/"
XMLENC_NS = "http://www.w3.org/2001/04/xmlenc#"
DEFAULT_VOCAB_URIS = {
    "http://idpf.org/epub/vocab/package/item/#",
    "http://idpf.org/epub/vocab/package/itemref/#",
    "http://idpf.org/epub/vocab/package/meta/#",
    "http://idpf.org/epub/vocab/package/link/#",
}
DEPRECATED_PREFIXES = {
    "xsd": "http://www.w3.org/2001/XMLSchema#",
}
DEPRECATED_CONTENT_PREFIXES = {
    "msv", "prism",
}
XHTML_DISALLOWED_EPUB_TYPES = {
    "aside", "figure", "list", "list-item", "table", "table-cell",
    "table-row",
}
CORE_MEDIA = {
    "image/gif", "image/jpeg", "image/png", "image/svg+xml",
    "image/avif", "image/jxl",
    "audio/mpeg", "audio/mp4", "audio/ogg", "video/mp4", "video/webm",
    "text/css", "application/javascript",
    "text/javascript", "application/font-sfnt", "font/ttf", "font/otf",
    "font/woff", "font/woff2", "application/vnd.ms-opentype",
    "application/xhtml+xml", "image/webp",
}
CONTENT_TYPES = {
    "application/xhtml+xml",
    "image/svg+xml",
}
XHTML11_DOCTYPE = (
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
    '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
)
_PUBLIC_DOCTYPE = re.compile(
    br"""<!DOCTYPE\s+[^\s>]+\s+PUBLIC\s+(["'])(.*?)\1\s+(["'])(.*?)\3\s*>""",
    re.IGNORECASE | re.DOTALL,
)
_SOURCE_NOT_ALLOWED = (
    'element "source" not allowed here; expected '
    'the element end-tag, text, element "a", "abbr", "address", "area", '
    '"article", "aside", "audio", "b", "bdi", "bdo", "blockquote", "br", '
    '"button", "canvas", "cite", "code", "data", "datalist", "del", '
    '"details", "dfn", "dialog", "div", "dl", "em", "embed", "fieldset", '
    '"figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", '
    '"header", "hgroup", "hr", "i", "iframe", "img", "input", "ins", "kbd", '
    '"label", "link", "main", "map", "mark", "menu", "meta", "meter", '
    '"nav", "ns1:switch", "ns1:trigger", "ns2:math", "ns3:svg", "object", '
    '"ol", "output", "p", "picture", "pre", "progress", "q", "ruby", "s", '
    '"samp", "script", "search", "section", "select", "selectedcontent", '
    '"slot", "small", "span", "strong", "sub", "sup", "table", "template", '
    '"textarea", "time", "u", "ul", "var", "video" or "wbr" (with '
    'xmlns:ns1="http://www.idpf.org/2007/ops" '
    'xmlns:ns2="http://www.w3.org/1998/Math/MathML" '
    'xmlns:ns3="http://www.w3.org/2000/svg") or an element from another '
    'namespace'
)


class Validator:
    def __init__(
        self,
        source: EpubSource,
        report: Report,
        version: str = "3.0",
        profile: str = "default",
    ) -> None:
        self.source = source
        self.report = report
        self.version = version
        self.profile = profile
        self.standalone = False
        self._spine_reference_error = False
        self.opf_path = ""
        self.manifest: dict[str, dict[str, str]] = {}
        self.manifest_paths: dict[str, list[dict[str, str]]] = {}
        self.spine_ids: list[str] = []
        self.spine_linearity: dict[str, bool] = {}
        self.xml_docs: dict[str, object] = {}
        self.fragment_ids: dict[str, set[str]] = {}
        self.fixed_layout = False
        self._reported_fallback_cycles: set[frozenset[str]] = set()
        self._duplicate_manifest_ids: list[str] = []
        self._duplicate_manifest_missing: list[str] = []
        self._deferred_spine_errors: list[tuple[str, tuple[object, ...]]] = []
        self._deferred_rsc010: list[str] = []
        self._deferred_rsc009: list[str] = []
        self._reported_unreferenced: set[str] = set()
        self._overlay_targets: dict[str, str] = {}
        self._reported_conflicting_overlays: set[tuple[str, str]] = set()
        self._overlay_content_targets: dict[str, set[str]] = {}
        self._reported_overlay_missing: set[str] = set()
        self._deferred_overlay_missing: set[str] = set()
        self._deferred_overlay_mismatch: dict[str, str] = {}
        self._deferred_overlay_fragments: list[tuple[str, str, tuple[str, ...]]] = []
        self._deferred_dictionary_collection: list[
            tuple[str, tuple[object, ...]]
        ] = []
        self._deferred_dictionary_warnings: list[
            tuple[str, tuple[object, ...]]
        ] = []
        self._pending_refinement_targets: list[str] = []
        self._invalid_resource_ids: set[str] = set()
        self._metadata_links: list[dict[str, str]] = []
        self._reported_unmanifested: set[str] = set()
        self._deferred_remote_manifest: list[str] = []
        self._reported_remote_properties: set[str] = set()
        self._duplicate_archive_names: set[str] = set()
        self._reported_content_properties: dict[str, set[str]] = {}
        self._deferred_nav_diagnostics: list[tuple[str, str]] = []
        self._deferred_svg_usage: list[tuple[str, str]] = []
        self.rootfile_paths: list[str] = []
        self._invalid_manifest_url = False
        self._invalid_package_order = False

    def check(self) -> None:
        if not self.source.open():
            return
        try:
            self._check_archive()
            self._check_container()
            if self.opf_path:
                self._check_package()
                self._check_secondary_packages()
                if not self.report.metadata.get("archive_error"):
                    self._check_encryption()
                    self._report_unmanifested()
                    self._report_remote_manifest_spine_resources()
                    self._check_resources()
                    self._report_remote_manifest_resources()
                    self._check_unmanifested()
                    for path, message_id in self._deferred_svg_usage:
                        self.report.add(message_id, Location(path))
        finally:
            self.source.close()

    def check_single(self, mode: str) -> None:
        self.standalone = True
        path = self.source.path
        if self.source.stream is not None:
            self.source.stream.seek(0)
            data = self.source.stream.read()
        else:
            try:
                data = open(path, "rb").read()
            except OSError:
                self.report.metadata["processError"] = f'File not found: "{path}"'
                return
        if mode == "opf":
            self._check_opf_document(path, data, standalone=True)
        elif mode in ("xhtml", "nav", "svg"):
            self._check_content_document(path, data, mode)
            self._flush_deferred_nav_diagnostics()
        elif mode == "mo":
            self._check_smil(path, data)

    def _flush_deferred_nav_diagnostics(self) -> None:
        for path, message in self._deferred_nav_diagnostics:
            self.report.add("RSC-005", Location(path), message)
        self._deferred_nav_diagnostics.clear()

    def _check_archive(self) -> None:
        names = self.source.names
        if not names:
            self.report.add("PKG-014", Location(""))
            return
        if self.source.expanded:
            mimetype = self.source.read("mimetype")
            if mimetype is None:
                self.report.add("PKG-006", Location(""))
            elif mimetype != b"application/epub+zip":
                suffix = (
                    " with no whitespace or newline."
                    if mimetype.strip() == b"application/epub+zip"
                    else ""
                )
                self.report.add("PKG-007", Location("mimetype"), suffix)
            return
        infos = self.source.zip_infos
        seen: dict[str, str] = {}
        duplicate_names: set[str] = set()
        for name in names:
            comparable = normalize_name(name)
            if comparable in seen and name not in duplicate_names:
                self.report.add("OPF-060", Location(""), name)
                duplicate_names.add(name)
                self._duplicate_archive_names.add(name)
            seen[comparable] = name
        if not infos or infos[0].filename != "mimetype":
            self.report.add("PKG-006", Location(""))
        if infos and infos[0].filename == "mimetype":
            if infos[0].extra:
                extra_length = len(infos[0].extra)
                try:
                    with open(self.source.path, "rb") as stream:
                        header = stream.read(30)
                    extra_length = struct.unpack_from("<H", header, 28)[0]
                except (OSError, struct.error):
                    pass
                self.report.add("PKG-005", Location(""), extra_length)
        mimetype = self.source.read("mimetype")
        if mimetype is not None and mimetype != b"application/epub+zip":
            suffix = ""
            if mimetype.strip() == b"application/epub+zip":
                suffix = "with no whitespace or newline."
            self.report.add("PKG-007", Location("mimetype"), suffix)
        extension = Path(self.source.path).suffix
        if extension.lower() == ".epub" and extension != ".epub":
            self.report.add(
                "PKG-016",
                Location(""),
                suggestion="For maximum compatibility, use \".epub\".",
            )

        non_utf8_name = False
        for info in infos:
            name = info.filename
            if any(ord(ch) > 127 for ch in name) and not info.flag_bits & 0x800:
                non_utf8_name = True
            self._check_filename(name)
            if name.endswith("/") and not any(
                other.startswith(name) and other != name for other in names
            ):
                self.report.add("PKG-014", Location(name), name)
        if non_utf8_name:
            self.report.add("PKG-027", Location(""))

    def _check_filename(self, name: str) -> None:
        forbidden = [ch for ch in name if ord(ch) < 32 or ord(ch) == 127 or ch in '"*:<>?\\|']
        if forbidden:
            display_name = "".join(
                " " if ord(char) < 32 or ord(char) == 127 else char
                for char in name
            )
            descriptions = []
            for char in sorted(set(forbidden)):
                code = ord(char)
                if code < 32:
                    descriptions.append(
                        f"U+{code:04X} ("
                        + "CONTROL"
                        + ")"
                    )
                else:
                    descriptions.append(
                        f"U+{code:04X} ({char})"
                    )
            self.report.add(
                "PKG-009",
                Location(""),
                display_name,
                ", ".join(descriptions),
            )
            if any(ord(char) < 32 for char in forbidden):
                self.report.add("PKG-010", Location(""), display_name)
        elif name.count(" ") > 0:
            self.report.add("PKG-010", Location(name), name)
        if name.endswith("."):
            self.report.add("PKG-011", Location(name), name)
        if any(ord(ch) > 127 for ch in name):
            self.report.add("PKG-012", Location(name), name)

    def _check_container(self) -> None:
        container_path = "META-INF/container.xml"
        data = self.source.read(container_path)
        if data is None:
            self.report.add("RSC-002", Location(container_path))
            return
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            self.report.add("RSC-027", Location(container_path))
            self.report.add("RSC-027", Location(container_path))
        doc = parse_xml(data, container_path, self.report, fatal=True)
        if doc is None:
            if container_path in self._duplicate_archive_names:
                self.report.add("RSC-003", Location(container_path))
            return
        if namespace(doc.root.tag) != CONTAINER_NS or local_name(doc.root.tag) != "container":
            self.report.add("RSC-003", Location(container_path))
            return
        rootfiles = [
            element
            for element in doc.root.iter()
            if local_name(element.tag) == "rootfile"
        ]
        suitable = [
            element for element in rootfiles
            if element.get("media-type") == "application/oebps-package+xml"
            and bool((element.get("full-path") or "").strip())
        ]
        if len(suitable) > 1:
            first_path = suitable[0].get("full-path") or ""
            first_opf = self.source.read(first_path) or b""
            if b'version="2.0"' in first_opf or b"version='2.0'" in first_opf:
                self.report.add("PKG-013", Location(container_path))
        for element in rootfiles:
            full_path = element.get("full-path")
            if full_path is None:
                self.report.add("OPF-016", Location(container_path))
            elif not full_path.strip():
                self.report.add("OPF-017", Location(container_path))
            elif (
                element in suitable
                and element is not suitable[0]
                and not self.source.exists(full_path)
            ):
                self.report.add("OPF-002", Location(container_path), full_path)
                return
        if not suitable:
            self.report.add("RSC-003", Location(container_path))
        if suitable:
            self.opf_path = suitable[0].get("full-path") or ""
            self.report.metadata["opfPath"] = self.opf_path
        if len(suitable) > 1:
            first_path = suitable[0].get("full-path") or ""
            first_opf = self.source.read(first_path) or b""
            is_epub2 = (
                b'version="2.0"' in first_opf
                or b"version='2.0'" in first_opf
            )
            if not is_epub2 and not self.source.exists("META-INF/metadata.xml"):
                self.report.add("RSC-019", Location("META-INF/metadata.xml"))
            for rootfile in (() if is_epub2 else suitable[1:]):
                if not any(
                    namespace(attribute) == "http://www.idpf.org/2013/rendition"
                    for attribute in rootfile.attrib
                ):
                    self.report.add(
                        "RSC-017",
                        Location(container_path),
                        "At least one rendition selection attribute should be "
                        'specified for each non-first rootfile element, which '
                        'represents a non-default rendition."',
                    )
            metadata = (
                None
                if is_epub2
                else self.source.read("META-INF/metadata.xml")
            )
            if metadata is not None:
                doc = parse_xml(
                    metadata, "META-INF/metadata.xml", self.report
                )
                if doc and namespace(doc.root.tag) != "http://www.idpf.org/2013/metadata":
                    self.report.add(
                        "RSC-005",
                        Location("META-INF/metadata.xml"),
                        'element "metadata" not allowed anywhere; expected '
                        'element "ns:metadata" (with '
                        'xmlns:ns="http://www.idpf.org/2013/metadata")',
                    )
        self.rootfile_paths = [
            element.get("full-path") or ""
            for element in suitable
            if (element.get("full-path") or "").strip()
        ]

    def _check_secondary_packages(self) -> None:
        for path in self.rootfile_paths[1:]:
            child_report = Report(self.report.path)
            child = Validator(
                self.source,
                child_report,
                version=self.version,
                profile=self.profile,
            )
            child.opf_path = path
            child._check_package()
            if not child_report.metadata.get("archive_error"):
                child._check_resources()
            for diagnostic in child_report.all_diagnostics:
                target = (
                    self.report.usage
                    if diagnostic.severity == "USAGE"
                    else self.report.diagnostics
                )
                target.append(diagnostic)
                self.report._diagnostic_order.append(diagnostic)

    def _check_package(self) -> None:
        data = self.source.read(self.opf_path)
        if data is None:
            self.report.add("OPF-002", Location(self.opf_path), self.opf_path)
            return
        self._check_opf_document(self.opf_path, data)

    def _check_opf_document(self, path: str, data: bytes, standalone: bool = False) -> None:
        self.standalone = standalone
        duplicate_version = bool(
            re.search(
                br"<package\b[^>]*\bversion\s*=\s*(['\"]).*?\1[^>]*\bversion\s*=",
                data,
                re.IGNORECASE | re.DOTALL,
            )
        )
        encoding = re.search(
            br"encoding\s*=\s*['\"]([^'\"]*)['\"]",
            data[:200],
            re.IGNORECASE,
        )
        encoding_name = (
            encoding.group(1).decode("ascii", "replace")
            if encoding
            else ""
        )
        invalid_encoding = bool(
            encoding
            and encoding_name.lower().replace("_", "-")
            not in {"utf-8", "us-ascii"}
        )
        if invalid_encoding:
            if encoding_name.lower().replace("_", "-") == "utf-16":
                self.report.add("RSC-027", Location(path))
            else:
                display_encoding = encoding_name.upper()
                self.report.add("RSC-028", Location(path), display_encoding)
                try:
                    codecs.lookup(encoding_name)
                except LookupError:
                    pass
                else:
                    self.report.add(
                        "RSC-028", Location(path), display_encoding
                    )
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            self.report.add("RSC-027", Location(path))
            self.report.add("RSC-027", Location(path))
        if (
            (
                self.version == "2.0"
                or b'version="2.' in data
                or b"version='2." in data
            )
            and re.search(br"<!DOCTYPE\b", data, re.IGNORECASE)
        ):
            self.report.add("PKG-008", Location(path), path)
            self.report.add("OPF-001", Location(path), "Version not found")
            self.report.metadata["archive_error"] = path
            return
        doc = parse_xml(data, path, self.report, fatal=True, allow_doctype=False)
        if doc is None and (
            duplicate_version or path in self._duplicate_archive_names
        ):
            self.report.add("OPF-001", Location(path), "Version not found")
        elif doc is None and invalid_encoding:
            self.report.add("OPF-001", Location(path), "Version not found")
        if doc is None:
            return
        root = doc.root
        if namespace(root.tag) == OEBPS_NS and local_name(root.tag) == "package":
            self._check_oebps_package(root, path)
            return
        if namespace(root.tag) != OPF_NS or local_name(root.tag) != "package":
            self.report.add("RSC-005", Location(path), "root element must be package")
            return
        version = root.get("version")
        if version is None:
            if standalone:
                self.report.add("RSC-005", Location(path), 'package element is missing "version"')
            else:
                self.report.add("OPF-001", Location(path), "Version attribute not found")
        elif version == "2.0":
            self.version = "2.0"
            self.report.metadata["epubVersion"] = "2.0.1"
            if not standalone and self.profile != "default":
                self.report.add("PKG-023", Location(path))
                self.profile = "default"
        elif version == "3.0":
            self.version = "3.4"
            self.report.metadata["epubVersion"] = "3.4"
        else:
            if standalone:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "version" is invalid; must be equal to '
                    f'"{self.version}"',
                )
            else:
                self.report.add("OPF-001", Location(path), "Version not supported")
        unique_identifier = root.get("unique-identifier")
        if not unique_identifier:
            self.report.add(
                "RSC-005",
                Location(path),
                'element "package" missing required attribute "unique-identifier"',
            )
            self.report.add("OPF-048", Location(path))
            self.report.add("OPF-030", Location(path), "null")

        metadata = root.find(f"{{{OPF_NS}}}metadata")
        manifest = root.find(f"{{{OPF_NS}}}manifest")
        spine = root.find(f"{{{OPF_NS}}}spine")
        manifest_after_spine = False
        if manifest is not None and spine is not None:
            children = list(root)
            if children.index(spine) < children.index(manifest):
                manifest_after_spine = True
                self._invalid_package_order = True
                spine_location = self._tag_location(path, data, "spine")
                self.report.add(
                    "RSC-005",
                    spine_location,
                    'element "spine" not allowed yet; missing required '
                    'element "manifest"',
                )
        if metadata is None:
            self.report.add("RSC-005", Location(path), "package element is missing metadata")
        else:
            self._check_metadata(metadata, path, unique_identifier)
        if manifest is None:
            self.report.add("RSC-005", Location(path), "package element is missing manifest")
            return
        if spine is None:
            self.report.add("RSC-005", Location(path), "package element is missing spine")

        for item in (
            ()
            if manifest_after_spine
            else manifest.findall(f"{{{OPF_NS}}}item")
        ):
            item_id = item.get("id", "").strip()
            href = item.get("href", "")
            media_type = item.get("media-type", "").strip()
            properties = item.get("properties", "")
            if self.version == "2.0" and properties:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'attribute "properties" not allowed here; expected '
                    'attribute "fallback", "fallback-style", '
                    '"required-modules" or "required-namespace"',
                )
            if (
                item.get("properties") is not None
                and not item.get("properties", "").strip()
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "properties" is invalid; must be a '
                    "list of XML NMTOKENs with length at least 1 "
                    "(actual length was 0)",
                )
            if "," in properties:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "properties" is invalid; must be a '
                    "list of XML NMTOKENs",
                )
            if item.get("media-type") is None:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'element "item" missing required attribute "media-type"',
                )
            elif not media_type.strip():
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "media-type" is invalid; must be a '
                    'string matching the regular expression '
                    '"[a-zA-Z0-9!#$&+\\-\\^_]+/[a-zA-Z0-9!#$&+\\-\\^_]+.*"',
                )
            try:
                parsed = urlsplit(href)
            except ValueError:
                self._invalid_manifest_url = True
                location = self._reference_location(path, data, "href", href)
                self.report.add(
                    "RSC-005",
                    location,
                    'value of attribute "href" is invalid; must be a URI',
                )
                self.report.add(
                    "RSC-020",
                    location,
                    href,
                    self._invalid_url_reason(href),
                )
                continue
            resolved_resource_path = ""
            try:
                resolved_resource_path = resolve_path(
                    path, self._unquote_manifest_path(parsed.path)
                )
            except ValueError:
                pass
            for prop in sorted(set(properties.split())):
                if ":" in prop and not prop.split(":", 1)[1]:
                    self.report.add("OPF-026", Location(path), prop)
                    continue
                if prop not in {
                    "cover-image",
                    "data-nav",
                    "dictionary",
                    "glossary",
                    "index",
                    "mathml",
                    "nav",
                    "remote-resources",
                    "scripted",
                    "search-key-map",
                    "svg",
                    "switch",
                }:
                    if ":" in prop:
                        self.report.add(
                            "OPF-028",
                            Location(path),
                            prop.split(":", 1)[0],
                        )
                    else:
                        self.report.add("OPF-027", Location(path), prop)
                elif prop == "cover-image" and not media_type.startswith("image/"):
                    self.report.add("OPF-012", Location(path), prop, media_type)
                elif prop == "nav" and media_type != "application/xhtml+xml":
                    self.report.add("OPF-012", Location(path), prop, media_type)
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        "The manifest item representing the Navigation Document "
                        'must be of the "application/xhtml+xml" type '
                        f'(given type was "{media_type}")',
                    )
                    self.report.metadata["invalidNavItem"] = resource_path = (
                        resolved_resource_path
                    )
                elif (
                    prop in {"dictionary", "search-key-map"}
                    and media_type
                    != "application/vnd.epub.search-key-map+xml"
                ):
                    self.report.add(
                        "OPF-012", Location(path), prop, media_type
                    )
            if not item_id:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "id" is invalid; must be an XML name '
                    "without colons",
                )
                continue
            if item_id in self.manifest:
                self._duplicate_manifest_ids.append(item_id)
                if (
                    resolved_resource_path
                    and not self.source.exists(resolved_resource_path)
                    and not urlsplit(resolved_resource_path).scheme
                ):
                    self._duplicate_manifest_missing.append(
                        resolved_resource_path
                    )
                continue
            if not href:
                self.manifest[item_id] = {
                    "id": item_id,
                    "href": "",
                    "path": path,
                    "media-type": media_type,
                    "properties": properties,
                    "fallback": item.get("fallback", ""),
                    "fallback-style": item.get("fallback-style", ""),
                    "media-overlay": item.get("media-overlay", ""),
                }
                self.manifest_paths.setdefault(path, []).append(
                    self.manifest[item_id]
                )
                self._invalid_resource_ids.add(item_id)
                self.report.add("OPF-099", Location(path))
                continue
            if not href.strip():
                self.manifest[item_id] = {
                    "id": item_id,
                    "href": href,
                    "path": path,
                    "media-type": media_type,
                    "properties": properties,
                    "fallback": item.get("fallback", ""),
                    "fallback-style": item.get("fallback-style", ""),
                    "media-overlay": item.get("media-overlay", ""),
                }
                self.manifest_paths.setdefault(path, []).append(
                    self.manifest[item_id]
                )
                self._invalid_resource_ids.add(item_id)
                self.report.add("OPF-099", Location(path))
                continue
            if self.version != "2.0" and item.get("fallback-style"):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'attribute "fallback-style" not allowed here; expected '
                    'attribute "fallback", "media-overlay", "media-type" or '
                    '"properties"',
                )
            if self._invalid_url_href(href):
                if re.search(r"%(?![0-9A-Fa-f]{2})", href):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'value of attribute "href" is invalid; must be a URI',
                    )
                self.report.add(
                    "RSC-020",
                    Location(path),
                    href,
                    self._invalid_url_reason(href),
                )
            if parsed.scheme or parsed.netloc:
                resource_path = self._normalize_url(href)
                if parsed.scheme == "data":
                    self.report.add("RSC-029", Location(path))
                    self._invalid_resource_ids.add(item_id)
            elif parsed.query:
                self.report.add("RSC-033", Location(path), href)
                resource_path = resolve_path(
                    path,
                    self._normalize_url(parsed.path)
                    if self._invalid_url_href(href)
                    else self._unquote_manifest_path(parsed.path),
                )
            elif parsed.fragment or "#" in href:
                if self._invalid_url_href(href):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'value of attribute "href" is invalid; must be a URI',
                    )
                    self.report.add(
                        "RSC-020",
                        Location(path),
                        href,
                        self._invalid_url_reason(href),
                    )
                self.report.add("OPF-091", Location(path))
                resource_path = resolve_path(
                    path,
                    self._normalize_url(parsed.path)
                    if self._invalid_url_href(href)
                    else self._unquote_manifest_path(parsed.path),
                )
                self.report.add("RSC-001", Location(path), resource_path)
                self._invalid_resource_ids.add(item_id)
            else:
                decoded_path = self._unquote_manifest_path(parsed.path)
                if re.match(r"%2f", parsed.path, re.IGNORECASE):
                    decoded_path = (
                        str(PurePosixPath(path).parent)
                        + "/"
                        + decoded_path
                    )
                else:
                    decoded_path = str(
                        PurePosixPath(path).parent / decoded_path
                    )
                if parsed.path.startswith("/"):
                    self.report.add("RSC-026", Location(path), href)
                    resource_path = parsed.path.lstrip("/")
                    self._invalid_resource_ids.add(item_id)
                else:
                    try:
                        resource_path = (
                            decoded_path
                            if re.match(r"%2f", parsed.path, re.IGNORECASE)
                            else resolve_path(
                                path,
                                self._normalize_url(parsed.path)
                                if self._invalid_url_href(href)
                                else self._unquote_manifest_path(parsed.path),
                            )
                        )
                    except ValueError:
                        self.report.add("RSC-026", Location(path), href)
                        resource_path = Path(
                            self._unquote_manifest_path(parsed.path)
                        ).name
            record = {
                "id": item_id,
                "href": href,
                "path": resource_path,
                "media-type": media_type,
                "properties": properties,
                "fallback": item.get("fallback", ""),
                "fallback-style": item.get("fallback-style", ""),
                "media-overlay": item.get("media-overlay", ""),
            }
            self.manifest[item_id] = record
            if item_id not in self._invalid_resource_ids:
                self.manifest_paths.setdefault(resource_path, []).append(record)
            elif parsed.path.startswith("/") and not parsed.scheme:
                self.manifest_paths.setdefault(resource_path, []).append(record)
            if media_type == "application/x-dtbncx+xml":
                self.report.metadata["ncx"] = resource_path
            if "nav" in properties.split():
                self.report.metadata["nav"] = resource_path

        duplicate_spine_ids = {
            itemref.get("idref", "")
            for itemref in (
                spine.findall(f"{{{OPF_NS}}}itemref")
                if spine is not None
                else []
            )
        } & set(self._duplicate_manifest_ids)
        if duplicate_spine_ids:
            self._report_duplicate_manifest_items(path)
        self._check_manifest_standalone(path) if standalone else self._check_manifest(path)
        if spine is not None:
            self._check_spine(spine, path)
        elif self.version == "2.0":
            self._spine_reference_error = True
        if manifest_after_spine:
            self.report.add(
                "RSC-005",
                self._tag_location(path, data, "manifest"),
                'element "manifest" not allowed here; expected the element '
                'end-tag or element "bindings", "collection" or "guide"',
            )
            spine_item_ids = {
                itemref.get("idref", "")
                for itemref in spine.findall(f"{{{OPF_NS}}}itemref")
            }
            item_paths: dict[str, str] = {}
            for item in manifest.findall(f"{{{OPF_NS}}}item"):
                href = item.get("href", "")
                if not href:
                    continue
                try:
                    parsed_href = urlsplit(href)
                except ValueError:
                    continue
                item_paths[
                    resolve_path(path, unquote(parsed_href.path))
                ] = item.get("id", "")
            for item in manifest.findall(f"{{{OPF_NS}}}item"):
                if "nav" not in item.get("properties", "").split():
                    continue
                try:
                    nav_href = urlsplit(item.get("href", "")).path
                except ValueError:
                    continue
                nav_path = resolve_path(path, unquote(nav_href))
                data = self.source.read(nav_path)
                doc = parse_xml(data, nav_path, self.report) if data else None
                if doc is None:
                    continue
                for anchor in doc.root.iter():
                    if local_name(anchor.tag) != "a" or not anchor.get("href"):
                        continue
                    try:
                        target_href = urlsplit(
                            anchor.get("href") or ""
                        ).path
                    except ValueError:
                        continue
                    target_path = resolve_path(nav_path, unquote(target_href))
                    if item_paths.get(target_path) in spine_item_ids:
                        self.report.add(
                            "RSC-011",
                            self._reference_location(
                                nav_path,
                                data,
                                "href",
                                anchor.get("href") or "",
                            ),
                        )
        if not duplicate_spine_ids:
            self._report_duplicate_manifest_items(path)
        for message_id, arguments in self._deferred_spine_errors:
            self.report.add(message_id, Location(path), *arguments)
        if (
            self.version != "2.0"
            and not standalone
            and not manifest_after_spine
        ):
            nav_count = sum(
                "nav" in record["properties"].split()
                for record in self.manifest.values()
            )
            if nav_count != 1:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'Exactly one manifest item must declare the "nav" property '
                    f'(number of "nav" items: {nav_count}).',
                )

        self._check_guide(root.find(f"{{{OPF_NS}}}guide"), path)
        for target in self._pending_refinement_targets:
            if target[1:] not in self.manifest and target[1:] not in {
                item.get("id")
                for item in metadata or []
                if item.get("id")
            }:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    f'@refines missing target id: "{target[1:]}"',
                )
        for link in root.findall(f".//{{{OPF_NS}}}metadata/{{{OPF_NS}}}link"):
            href = link.get("href", "")
            rel = link.get("rel", "").split()
            media_type = link.get("media-type", "")
            invalid_host = href.startswith("http://[")
            has_space = any(character.isspace() for character in href)
            if has_space:
                reason = "Illegal character in path segment: space is not allowed"
                self.report.add(
                    "RSC-020", Location(path), href, reason
                )
            elif invalid_host:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "href" is invalid; must be a URI',
                )
                self.report.add(
                    "RSC-020",
                    Location(path),
                    href,
                    "Invalid host: Address too short",
                )
            try:
                parsed_href = urlsplit(href)
                href_scheme = parsed_href.scheme
                href_path = parsed_href.path
            except ValueError:
                href_scheme = "http"
                href_path = href
            if not link.get("media-type") and not href_scheme:
                self.report.add("OPF-093", Location(path))
            elif not link.get("media-type") and href_scheme and not invalid_host:
                self.report.add(
                    "OPF-094",
                    Location(path),
                    rel[0] if rel else "",
                )
            if href.startswith("#"):
                self.report.add("OPF-098", Location(path), href)
            if href_scheme == "data":
                self.report.add("RSC-029", Location(path))
            if "alternate" in rel and len(rel) != 1:
                self.report.add("OPF-089", Location(path))
            if "voicing" in rel:
                if not media_type.startswith("audio/"):
                    self.report.add("OPF-095", Location(path), media_type)
                if not link.get("refines"):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        '"voicing" links must have a "refines" attribute.',
                    )
            try:
                target = resolve_path(path, unquote(href_path))
            except ValueError:
                target = ""
            if target and self._manifest_record_for_path(target):
                if (
                    link.get("media-type")
                ):
                    self.report.metadata.setdefault(
                        "metadataLinkConflicts", []
                    ).append(target)
            if has_space:
                target = resolve_path(path, href.replace(" ", "%20"))
                self.report.add(
                    "RSC-007w",
                    Location(path),
                    target,
                )
            self._metadata_links.append({
                "href": href,
                "path": target,
                "rel": " ".join(rel),
                "media-type": media_type,
            })
        self._check_collections(root, path)
        if self.version != "2.0":
            for record in self.manifest.values():
                overlay_id = record.get("media-overlay", "")
                if not overlay_id:
                    continue
                overlay = self.manifest.get(overlay_id)
                overlay_type = overlay["media-type"] if overlay else ""
                if overlay_type != "application/smil+xml":
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'media overlay items must be of the '
                        '"application/smil+xml" type '
                        f'(given type was "{overlay_type}")',
                    )
                    expected_id = overlay["id"] if overlay else ""
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        "item media:duration meta element not set "
                        "(expecting: meta property='media:duration' "
                        f"refines='#{expected_id}')",
                    )
            overlays = [
                record
                for record in self.manifest.values()
                if record["media-type"] == "application/smil+xml"
                and any(
                    other.get("media-overlay") == record["id"]
                    for other in self.manifest.values()
                )
            ]
            duration_metadata = self.report.metadata.get(
                "mediaDurationMetadata", []
            )
            if overlays:
                if not any(not refines for _, refines in duration_metadata):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        "global media:duration meta element not set",
                    )
                for record in overlays:
                    if not any(
                        refines == f"#{record['id']}"
                        for _, refines in duration_metadata
                    ):
                        self.report.add(
                            "RSC-005",
                            Location(path),
                            "item media:duration meta element not set "
                            f"(expecting: meta property='media:duration' "
                            f"refines='#{record['id']}')",
                        )
                global_durations = [
                    seconds
                    for value, refines in duration_metadata
                    if not refines
                    for seconds in [self._smil_seconds(value)]
                    if seconds is not None
                ]
                item_durations = [
                    seconds
                    for value, refines in duration_metadata
                    if refines
                    for seconds in [self._smil_seconds(value)]
                    if seconds is not None
                ]
                if (
                    len(global_durations) == 1
                    and item_durations
                    and abs(global_durations[0] - sum(item_durations)) > 1
                ):
                    self.report.add("MED-016", Location(path))
        self._check_profile(root, metadata, path)

    def _report_duplicate_manifest_items(self, path: str) -> None:
        for item_id in self._duplicate_manifest_ids:
            self.report.add(
                "RSC-005", Location(path), f'Duplicate "{item_id}"'
            )
            self.report.add(
                "RSC-005", Location(path), f'Duplicate "{item_id}"'
            )
        for missing_path in self._duplicate_manifest_missing:
            self.report.add("RSC-001", Location(path), missing_path)

    def _check_oebps_package(self, root, path: str) -> None:
        self.version = "2.0"
        self.report.metadata["epubVersion"] = "2.0.1"
        self.report.add("OPF-047", Location(path))
        manifest = next(
            (
                element
                for element in root
                if local_name(element.tag) == "manifest"
            ),
            None,
        )
        spine = next(
            (
                element
                for element in root
                if local_name(element.tag) == "spine"
            ),
            None,
        )
        if manifest is not None:
            for item in manifest:
                if local_name(item.tag) != "item":
                    continue
                item_id = (item.get("id") or "").strip()
                href = item.get("href", "")
                media_type = item.get("media-type", "")
                try:
                    parsed_href = urlsplit(href)
                except ValueError:
                    location = self._reference_location(
                        path, self.source.read(path) or b"", "href", href
                    )
                    self.report.add(
                        "RSC-005",
                        location,
                        'value of attribute "href" is invalid; must be a URI',
                    )
                    self.report.add(
                        "RSC-020",
                        location,
                        href,
                        self._invalid_url_reason(href),
                    )
                    continue
                resource_path = resolve_path(path, unquote(parsed_href.path))
                record = {
                    "id": item_id,
                    "href": href,
                    "path": resource_path,
                    "media-type": media_type,
                    "properties": "",
                    "fallback": item.get("fallback") or "",
                    "fallback-style": "",
                    "media-overlay": "",
                }
                self.manifest[item_id] = record
                self.manifest_paths.setdefault(resource_path, []).append(record)
                if media_type == "application/xhtml+xml":
                    self.report.add("OPF-038", Location(path), media_type)
                elif media_type == "text/css":
                    self.report.add("OPF-039", Location(path), media_type)
        if spine is not None:
            for itemref in spine:
                if local_name(itemref.tag) != "itemref":
                    continue
                item_id = (itemref.get("idref") or "").strip()
                if item_id in self.manifest:
                    self.spine_ids.append(item_id)
                    self.spine_linearity[item_id] = (
                        itemref.get("linear", "yes") != "no"
                    )

    def _check_metadata(self, metadata, path: str, unique_identifier: str | None) -> None:
        children = list(metadata)
        required = {
            "identifier": f"{{{DC_NS}}}identifier",
            "title": f"{{{DC_NS}}}title",
            "language": f"{{{DC_NS}}}language",
        }
        for key, tag in required.items():
            values = metadata.findall(tag)
            if not values:
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        self.source.read(path) or b"",
                        path,
                        "metadata",
                        closing=True,
                    ),
                    'element "metadata" incomplete; missing required element '
                    f'"dc:{key}"',
                )
            elif (
                key in ("title", "identifier", "language")
                and not "".join(values[0].itertext()).strip()
                and not (self.version == "2.0" and key in {"title", "language"})
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    f'character content of element "dc:{key}" invalid; must be '
                    "a string with length at least 1 (actual length was 0)",
                )
            elif key == "title":
                self.report.metadata["title"] = "".join(values[0].itertext())
            elif key == "identifier":
                self.report.metadata["identifier"] = "".join(values[0].itertext())
            elif key == "language":
                self.report.metadata["language"] = "".join(values[0].itertext())
        ids = {item.get("id"): item for item in children if item.get("id")}
        refinement_targets = {
            item.get("id"): item for item in children if item.get("id")
        }
        id_counts: dict[str, int] = {}
        for item in children:
            identifier = item.get("id")
            if identifier:
                id_counts[identifier] = id_counts.get(identifier, 0) + 1
        self._check_refinement_cycles(children, path)

        if unique_identifier and unique_identifier not in ids:
            self.report.add(
                "RSC-005",
                Location(path),
                "package element unique-identifier attribute does not resolve to a "
                f'dc:identifier element (given reference was "{unique_identifier}")',
            )
        for identifier, count in id_counts.items():
            if count > 1:
                self.report.add(
                    "RSC-005", Location(path), f'Duplicate "{identifier}"'
                )
                self.report.add(
                    "RSC-005", Location(path), f'Duplicate "{identifier}"'
                )
        if unique_identifier and unique_identifier not in ids:
            self.report.add("OPF-030", Location(path), unique_identifier)
        modified = []
        allowed_properties = {
            "alternate-script", "authority", "belongs-to-collection", "belongs-to-collection",
            "collection-type", "display-seq", "dcterms:modified", "file-as",
            "group-position", "identifier-type", "meta-auth", "role", "scheme",
            "source-of", "term", "title-type",
            "rendition:flow", "rendition:layout", "rendition:orientation",
            "rendition:spread",
            "schema:accessMode", "schema:accessibilityFeature",
            "schema:accessibilityHazard", "schema:accessibilitySummary",
            "schema:accessModeSufficient", "media:active-class",
            "media:duration", "media:narrator",
            "a11y:certifierCredential", "a11y:certifierReport",
            "a11y:conformance", "a11y:contactEmail", "a11y:exemption",
            "source-language", "target-language",
        }
        prefix_map = self._metadata_prefixes(path)
        for item in children:
            text = "".join(item.itertext()).strip()
            role = item.get(f"{{{OPF_NS}}}role")
            if role is not None:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'attribute "opf:role" not allowed here; expected attribute '
                    '"dir", "id" or "xml:lang"',
                )
                valid_roles = {
                    "adp", "art", "aut", "bkd", "bkp", "bnd", "brd", "brl",
                    "bwl", "clb", "clr", "cmm", "cov", "cwt", "dsr", "edt",
                    "ill", "lyr", "mdc", "mus", "nrt", "oth", "pht", "prf",
                    "prt", "red", "rev", "spk", "ths", "trc", "trl",
                }
                if role not in valid_roles:
                    self.report.add("OPF-052", Location(path), role)
            if namespace(item.tag) == DC_NS and not text:
                element_name = local_name(item.tag)
                if self.version == "2.0" and element_name not in {
                    "title",
                    "identifier",
                    "language",
                    "publisher",
                    "date",
                }:
                    self.report.add(
                        "OPF-072", Location(path), f"dc:{element_name}"
                    )
                elif self.version != "2.0" and element_name not in {
                    "title",
                    "identifier",
                    "language",
                }:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        f'character content of element "dc:{element_name}" '
                        "invalid; must be a string with length at least 1 "
                        "(actual length was 0)",
                    )
            prop = item.get("property", "")
            if (
                self.version == "2.0"
                and namespace(item.tag) == DC_NS
                and local_name(item.tag) in {"title", "language"}
                and not text
            ):
                self.report.add(
                    "OPF-055", Location(path), local_name(item.tag)
                )
            if len(prop.split()) > 1:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "property" is invalid; must be an '
                    "XML NMTOKEN",
                )
                self.report.add("OPF-025", Location(path), prop)
                continue
            if ":" in prop and not prop.split(":", 1)[1]:
                self.report.add("OPF-026", Location(path), prop)
                continue
            if ":" in prop:
                prefix = prop.split(":", 1)[0]
                if (
                    prefix_map.get(prefix)
                    == DEPRECATED_PREFIXES.get(prefix)
                    and prefix in DEPRECATED_PREFIXES
                ):
                    self.report.add("OPF-086c", Location(path), prefix)
                if prefix not in prefix_map and prefix not in {
                    "dcterms", "rendition", "schema", "media", "a11y"
                }:
                    self.report.add("OPF-028", Location(path), prefix)
                elif (
                    prop not in allowed_properties
                    and prop != "rendition:viewport"
                    and prefix not in prefix_map
                    and prefix != "schema"
                ):
                    self.report.add("OPF-027", Location(path), prop)
            elif prop and prop not in allowed_properties:
                self.report.add("OPF-027", Location(path), prop)
            if prop in {
                "rendition:flow",
                "rendition:orientation",
                "rendition:spread",
            }:
                self.report.add(
                    "OBS-001",
                    Location(path),
                    f'the "{prop}" property',
                )
            if prop == "rendition:viewport":
                self.report.add(
                    "OPF-086",
                    Location(path),
                    prop,
                    "a custom prefixed property",
                )
                assignments = {
                    match.group(1): match.group(2)
                    for match in re.finditer(
                        r"(width|height)\s*=\s*([^,\s]+)",
                        text,
                    )
                }
                remainder = re.sub(
                    r"(?:width|height)\s*=\s*[^,\s]+",
                    "",
                    text,
                ).replace(",", "").strip()
                if (
                    set(assignments) != {"width", "height"}
                    or remainder
                    or any(
                        not re.fullmatch(
                            r"(?:0*[1-9]\d*)(?:\.\d+)?",
                            value,
                        )
                        for value in assignments.values()
                    )
                ):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'The value of the "rendition:viewport" property must '
                        'be of the form "width=x, height=y"',
                    )
            refines = item.get("refines", "")
            if refines.startswith("#"):
                self._pending_refinement_targets.append(refines)
                if (
                    prop == "role"
                    and refines[1:] not in refinement_targets
                ):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        f'@refines missing target id: "{refines[1:]}"',
                    )
                    self._pending_refinement_targets.remove(refines)
            if prop == "role":
                target = refinement_targets.get(refines[1:]) if refines else None
                if target is None or local_name(target.tag) not in {
                    "creator", "contributor", "publisher"
                }:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'Property "role" must refine a "creator", "contributor", '
                        'or "publisher" property.',
                    )
            if prop == "dcterms:modified":
                modified.append(text)
            if prop == "media:duration":
                self.report.metadata.setdefault(
                    "mediaDurationMetadata", []
                ).append((text, item.get("refines", "")))
            if prop in {"media:active-class", "media:playback-active-class"}:
                self.report.metadata["mediaOverlayClassNames"] = True
                self.report.metadata.setdefault(
                    "mediaOverlayClassProperties", set()
                ).add(prop)
            if item.get("property") == "rendition:layout" and text == "pre-paginated":
                self.fixed_layout = True
                self.report.metadata["renditionLayout"] = "pre-paginated"
            if (
                item.get("property") == "rendition:layout"
                and text not in {"reflowable", "pre-paginated", "roll"}
            ):
                self.report.metadata.setdefault(
                    "deferredRenditionLayout", []
                ).append(path)
            if prop and not text:
                self.report.add("OPF-072", Location(path), prop)
                if local_name(item.tag) == "meta":
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'character content of element "meta" invalid; must be a '
                        "string with length at least 1 (actual length was 0)",
                    )
        for deferred_path in self.report.metadata.pop(
            "deferredRenditionLayout", []
        ):
            self.report.add(
                "RSC-005",
                Location(deferred_path),
                'The value of the "rendition:layout" property must be '
                'either "reflowable", "pre-paginated", or "roll"',
            )
        if self.version != "2.0":
            if len(modified) != 1:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    "package dcterms:modified meta element must occur exactly once",
                )
            elif not self._valid_modified(modified[0]):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'dcterms:modified illegal syntax (expecting: "CCYY-MM-DDThh:mm:ssZ")',
                )
            if len(modified) == 1 and not self.report.metadata.get("date"):
                self.report.metadata["date"] = modified[0]
            language = str(self.report.metadata.get("language", ""))
            if language and not self._valid_language_tag(language):
                self.report.add(
                    "OPF-092",
                    Location(path),
                    language,
                    f"Invalid subtag: {language} [at index 0]",
                )
            identifier = str(self.report.metadata.get("identifier", ""))
            unique_scheme = next(
                (
                    item.get(f"{{{OPF_NS}}}scheme")
                    for item in metadata.findall(f"{{{DC_NS}}}identifier")
                    if item.get("id") == unique_identifier
                ),
                None,
            )
            if (
                identifier.lower().startswith("urn:uuid:")
                or (unique_scheme or "").lower() == "uuid"
            ):
                try:
                    UUID(
                        identifier[9:]
                        if identifier.lower().startswith("urn:uuid:")
                        else identifier
                    )
                except ValueError:
                    self.report.add("OPF-085", Location(path), identifier)
        creator = metadata.findall(f"{{{DC_NS}}}creator")
        self.report.metadata["creator"] = ["".join(item.itertext()) for item in creator]
        self.report.metadata["dcTypes"] = {
            "".join(item.itertext()).strip()
            for item in metadata.findall(f"{{{DC_NS}}}type")
        }
        dates = metadata.findall(f"{{{DC_NS}}}date")
        for date in dates:
            value = "".join(date.itertext()).strip()
            reason = self._invalid_date_reason(value)
            if reason:
                self.report.add(
                    "OPF-054" if self.version == "2.0" else "OPF-053",
                    Location(path),
                    value,
                    reason,
                )
        self.report.metadata["date"] = (
            "".join(dates[0].itertext())
            if dates
            else self.report.metadata.get("date")
        )
        for name in ("publisher", "description", "rights"):
            values = metadata.findall(f"{{{DC_NS}}}{name}")
            self.report.metadata[name] = (
                "".join(values[0].itertext()) if values else None
            )
        for name in ("subject", "contributor"):
            values = metadata.findall(f"{{{DC_NS}}}{name}")
            self.report.metadata[name] = [
                "".join(item.itertext()) for item in values
            ]
        dc_sources = metadata.findall(f"{{{DC_NS}}}source")
        source_ids = {
            source.get("id")
            for source in dc_sources
            if source.get("id")
        }
        self.report.metadata["hasPaginationSource"] = bool(
            dc_sources
            and any(
                item.get("property") == "source-of"
                and (
                    not item.get("refines")
                    or item.get("refines", "")[1:] in source_ids
                )
                for item in children
            )
        )

    def _metadata_prefixes(self, path: str) -> dict[str, str]:
        data = self.source.read(path) or b""
        match = re.search(
            br"""<package\b[^>]*\bprefix\s*=\s*(['"])(.*?)\1""",
            data,
            re.IGNORECASE | re.DOTALL,
        )
        if match is None:
            return {}
        declaration = html.unescape(
            match.group(2).decode("utf-8", "replace")
        )
        if declaration != declaration.strip():
            self.report.add("OPF-004", Location(path))
        result: dict[str, str] = {}
        index = 0
        length = len(declaration)
        while index < length:
            start = index
            while index < length and declaration[index].isspace():
                if (
                    declaration[index] not in " \t\r\n"
                    and start == 0
                ):
                    self.report.add("OPF-004f", Location(path))
                index += 1
            if index >= length:
                break
            prefix_start = index
            while (
                index < length
                and not declaration[index].isspace()
                and declaration[index] != ":"
            ):
                index += 1
            prefix = declaration[prefix_start:index]
            if not prefix:
                self.report.add("OPF-004a", Location(path))
                if index >= length - 1:
                    self.report.add("OPF-005", Location(path), "null")
                index += 1
                continue
            if not re.fullmatch(
                r"[^\W\d][\w.-]*|_[\w.-]*", prefix, flags=re.UNICODE
            ):
                self.report.add("OPF-004b", Location(path), prefix)
            if index >= length or declaration[index] != ":":
                if index >= length:
                    if prefix:
                        self.report.add("OPF-005", Location(path), prefix)
                else:
                    self.report.add("OPF-004c", Location(path), prefix)
                    while index < length and not declaration[index].isspace():
                        index += 1
                    while index < length and declaration[index].isspace():
                        index += 1
                    while index < length and not declaration[index].isspace():
                        index += 1
                continue
            index += 1
            double_colon = index < length and declaration[index] == ":"
            if double_colon:
                index += 1
            whitespace_start = index
            while index < length and declaration[index].isspace():
                index += 1
            separator = declaration[whitespace_start:index]
            if separator and any(char != " " for char in separator):
                self.report.add("OPF-004e", Location(path), prefix)
            if index >= length:
                self.report.add("OPF-005", Location(path), prefix or "null")
                continue
            if not separator and not double_colon:
                self.report.add("OPF-004d", Location(path), prefix)
            uri_start = index
            while index < length and not declaration[index].isspace():
                index += 1
            uri = declaration[uri_start:index]
            if double_colon:
                uri = ":" + uri
            result[prefix] = uri
            if not uri:
                self.report.add("OPF-005", Location(path), prefix or "null")
            elif prefix == "_":
                self.report.add("OPF-007a", Location(path))
            if uri in DEFAULT_VOCAB_URIS:
                self.report.add("OPF-007b", Location(path), prefix)
            if uri == DC_NS:
                self.report.add("OPF-007c", Location(path))
            if prefix in {"rendition", "a11y"}:
                self.report.add("OPF-007", Location(path), prefix)
            if DEPRECATED_PREFIXES.get(prefix) == uri:
                self.report.add("OPF-086c", Location(path), prefix)
            try:
                parsed_uri = urlsplit(uri)
                parsed_uri.hostname
            except ValueError:
                self.report.add("OPF-006", Location(path), uri)
            whitespace_start = index
            while index < length and declaration[index].isspace():
                index += 1
            gap = declaration[whitespace_start:index]
            if any(char not in " \t\r\n" for char in gap):
                self.report.add("OPF-004f", Location(path))
        return result

    @staticmethod
    def _invalid_date_reason(value: str) -> str | None:
        if not value:
            return "zero-length string"
        try:
            if re.fullmatch(r"\d{4}", value):
                return None
            if re.fullmatch(r"\d{4}-\d{2}", value):
                datetime.strptime(value, "%Y-%m")
                return None
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                datetime.strptime(value, "%Y-%m-%d")
                return None
            return f'[For input string: "{value}"] is not an integer'
        except ValueError as error:
            if re.fullmatch(r"\d{4}-\d{2}", value):
                return (
                    f"{value} class java.lang.IllegalArgumentException MONTH"
                )
            if "day" in str(error).lower():
                return (
                    f"{value} class java.lang.IllegalArgumentException "
                    "MONTH: 1 -> 2"
                )
            return f"{value} class java.lang.IllegalArgumentException {error}"

    def _check_refinement_cycles(self, children, path: str) -> None:
        targets = {
            item.get("id"): item
            for item in children
            if item.get("id")
        }
        for item in targets.values():
            seen: set[str] = set()
            current = item
            while refines := current.get("refines", ""):
                target_id = refines[1:] if refines.startswith("#") else ""
                if target_id in seen:
                    self.report.add("OPF-065", Location(path))
                    return
                seen.add(target_id)
                current = targets.get(target_id)
                if current is None:
                    break

    @staticmethod
    def _xml_element_location(
        data: bytes,
        path: str,
        name: str,
        *,
        closing: bool = False,
    ) -> Location:
        prefix = re.escape(name)
        pattern = (
            rb"</(?:[A-Za-z_][\w.-]*:)?" + prefix.encode() + rb"\s*>"
            if closing
            else rb"<(?:[A-Za-z_][\w.-]*:)?" + prefix.encode()
            + rb"\b[^>]*>"
        )
        match = re.search(pattern, data)
        if match is None:
            return Location(path)
        end = match.end()
        line = data.count(b"\n", 0, end) + 1
        column = len(data[:end].rsplit(b"\n", 1)[-1]) + 1
        return Location(path, line, column)

    @staticmethod
    def _valid_modified(value: str) -> bool:
        try:
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return False
        return True

    @staticmethod
    def _valid_language_tag(value: str) -> bool:
        if "_" in value or not re.fullmatch(
            r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", value
        ):
            return False
        return True

    def _check_profile(self, root, metadata, path: str) -> None:
        types = (
            {
                "".join(item.itertext()).strip()
                for item in metadata.findall(f"{{{DC_NS}}}type")
            }
            if metadata is not None
            else set()
        )
        if self.profile == "default":
            profiles = {
                "dictionary": "dict",
                "edupub": "edupub",
                "index": "idx",
                "preview": "preview",
            }
            for publication_type, profile in profiles.items():
                if publication_type in types:
                    self.profile = profile
                    self.report.add(
                        "OPF-064",
                        Location(path),
                        publication_type,
                        profile.upper(),
                    )
                    break
        if self.profile == "default" or metadata is None:
            return
        if self.profile == "edupub":
            if "edupub" not in types:
                self.report.add(
                    "RSC-005", Location(path),
                    'The dc:type identifier "edupub" is required.',
                )
            if not any(
                item.get("property") == "schema:accessibilityFeature"
                for item in metadata
            ):
                self.report.add(
                    "RSC-005", Location(path),
                    "At least one schema:accessibilityFeature declaration is required.",
                )
        elif self.profile == "preview":
            if "preview" not in types:
                self.report.add(
                    "RSC-005", Location(path),
                    'An EPUB Preview publication must have a "preview" dc:type.',
                )
            if not metadata.findall(f"{{{DC_NS}}}source"):
                self.report.add(
                    "RSC-017",
                    Location(path),
                    "An EPUB Preview publication should link back to its source "
                    'Publication using a "dc:source" element.',
                )
        elif self.profile == "dict":
            search_maps = [
                item for item in self.manifest.values()
                if {"search-key-map", "dictionary"} <= set(item["properties"].split())
            ]
            if len(search_maps) != 1:
                self.report.add(
                    "RSC-005", Location(path),
                    "An EPUB Publication consisting of a single EPUB Dictionary must "
                    'contain exactly one Search Key Map document for this dictionary '
                    '(i.e. exactly one item with properties "search-key-map" and "dictionary").',
                )
            properties = {item.get("property") for item in metadata}
            for language in ("source-language", "target-language"):
                if language not in properties:
                    self.report.add(
                        "RSC-005", Location(path),
                        f'An EPUB Dictionary must declare its source language using a '
                        f'"{language}" metadata.',
                    )
            declared_languages = {
                "".join(item.itertext()).strip()
                for item in metadata.findall(f"{{{DC_NS}}}language")
            }
            dictionary_languages = {
                "".join(item.itertext()).strip()
                for item in metadata
                if item.get("property") in {
                    "source-language", "target-language"
                }
            }
            if dictionary_languages - declared_languages:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'EPUB Dictionaries "source-language" and "target-language" '
                    'must also be declared as "dc:language" in package-level '
                    "metadata.",
                )
            if "dictionary" not in types:
                self.report.add(
                    "RSC-005", Location(path),
                    'The dc:type identifier "dictionary" is required.',
                )
            self.report.metadata["requiresDictionaryContent"] = True
            for message_id, arguments in (
                self._deferred_dictionary_collection
            ):
                self.report.add(message_id, Location(path), *arguments)
            for message_id, arguments in (
                self._deferred_dictionary_warnings
            ):
                self.report.add(message_id, Location(path), *arguments)
        elif self.profile == "idx":
            self.report.metadata["requiresIndex"] = True

    def _check_collections(self, root, path: str) -> None:
        collections = list(root.iter(f"{{{OPF_NS}}}collection"))
        for collection in collections:
            self.report.add(
                "OBS-001", Location(path), 'the "collection" element'
            )
            role = collection.get("role", "")
            if role and role not in {
                "dictionary", "index", "manifest", "preview",
            }:
                try:
                    urlsplit(role)
                except ValueError:
                    self.report.add("OPF-070", Location(path), role)
            direct_links = collection.findall(f"{{{OPF_NS}}}link")
            direct_collections = collection.findall(
                f"{{{OPF_NS}}}collection"
            )
            direct_metadata = collection.findall(f"{{{OPF_NS}}}metadata")
            for metadata in direct_metadata:
                for item in metadata.findall(f"{{{OPF_NS}}}meta"):
                    property_name = item.get("property", "")
                    if (
                        property_name
                        and property_name not in {
                            "belongs-to-collection",
                            "collection-type",
                            "group-position",
                            "identifier-type",
                            "role",
                            "source-of",
                        }
                        and ":" not in property_name
                    ):
                        self.report.add(
                            "OPF-027", Location(path), property_name
                        )
            if (
                role != "dictionary"
                and not direct_links
                and not direct_collections
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'element "collection" incomplete; expected element '
                    + (
                        '"collection", "link" or "metadata"'
                        if not direct_metadata
                        else '"collection" or "link"'
                    ),
                )
            if role == "index":
                self.report.metadata["requiresIndex"] = True
            elif role == "preview":
                self.report.metadata["previewCollection"] = True
            if role == "dictionary":
                links = collection.findall(f"{{{OPF_NS}}}link")
                if not links:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'element "collection" incomplete; expected element '
                        '"collection", "link" or "metadata"',
                    )
                skm_links = 0
                content_links = 0
                for link in links:
                    href = link.get("href", "")
                    try:
                        target = resolve_path(path, unquote(urlsplit(href).path))
                    except ValueError:
                        target = href
                    record = self._manifest_record_for_path(target)
                    if not self.source.exists(target):
                        self._deferred_dictionary_collection.append(
                            ("OPF-081", (target,))
                        )
                        self._deferred_dictionary_warnings.append(
                            ("RSC-007w", (target,))
                        )
                        continue
                    if record is None:
                        self._deferred_dictionary_collection.append(
                            ("OPF-084", (target,))
                        )
                    elif record["media-type"] == (
                        "application/vnd.epub.search-key-map+xml"
                    ):
                        skm_links += 1
                    elif record["media-type"] == "application/xhtml+xml":
                        content_links += 1
                    else:
                        self._deferred_dictionary_collection.append(
                            ("OPF-084", (target,))
                        )
                if skm_links == 0:
                    self._deferred_dictionary_collection.append(
                        ("OPF-083", ())
                    )
                elif skm_links > 1:
                    self._deferred_dictionary_collection.append(
                        ("OPF-082", ())
                    )
                if content_links == 0:
                    self._deferred_dictionary_collection.append(
                        ("OPF-078", ())
                    )
                    self.report.metadata[
                        "reportedDictionaryCollection"
                    ] = True
            if (
                self.profile == "preview"
                and role == "preview"
            ) or role == "preview":
                manifest_collections = [
                    child
                    for child in collection.findall(
                        f"{{{OPF_NS}}}collection"
                    )
                    if child.get("role") == "manifest"
                ]
                if len(manifest_collections) != 1:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'A "preview" collection must include exactly one child '
                        '"manifest" collection',
                    )
                if not collection.findall(f"{{{OPF_NS}}}link"):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'A "preview" collection must include at least one child '
                        '"link" element, pointing to an EPUB Content Document.',
                    )
            for link in direct_links:
                href = link.get("href", "")
                record = self._manifest_record_for_reference(path, href)
                if (
                    role == "index"
                    and record
                    and record["media-type"] != "application/xhtml+xml"
                ):
                    self.report.add("OPF-071", Location(path))
                if role == "preview":
                    if record and record["media-type"] not in CONTENT_TYPES:
                        self.report.add("OPF-075", Location(path))
                    if urlsplit(href).fragment.startswith("epubcfi("):
                        self.report.add("OPF-076", Location(path))
        for collection in collections:
            if (
                collection.get("role") == "manifest"
                and not collection.findall(f"{{{OPF_NS}}}link")
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    "A manifest collection must include at least one child "
                    "link element.",
                )

    def _check_manifest_standalone(self, path: str) -> None:
        for records in self.manifest_paths.values():
            if len(records) > 1:
                record = records[1]
                self.report.add("OPF-074", Location(path), record["path"])

    def _check_manifest(self, path: str) -> None:
        for resource_path, records in self.manifest_paths.items():
            if len(records) > 1:
                self.report.add("OPF-074", Location(path), resource_path)
            record = records[0]
            if record["id"] in self._invalid_resource_ids:
                continue
            if (
                not self.source.exists(resource_path)
                and not urlsplit(resource_path).scheme
                and not urlsplit(resource_path).netloc
            ):
                self.report.add(
                    "OPF-002"
                    if resource_path == self.opf_path
                    else "RSC-001",
                    Location(path if resource_path == self.opf_path else resource_path),
                    resource_path,
                )
                self._invalid_resource_ids.add(record["id"])
                continue
            if urlsplit(resource_path).scheme or urlsplit(resource_path).netloc:
                display_resource = resource_path
                if (
                    not urlsplit(resource_path).scheme
                    and urlsplit(resource_path).netloc
                ):
                    display_resource = f"https:{resource_path}"
                    if not urlsplit(resource_path).path:
                        display_resource += "/"
                self._deferred_remote_manifest.append(display_resource)
                continue
            fallback = self._fallback_id(record)
            if fallback and fallback not in self.manifest:
                self.report.add("OPF-040", Location(path), fallback)
            elif fallback:
                self._check_fallback_cycle(record["id"], path)
            if self.version == "2.0" and record["media-type"] in {
                "text/x-oeb1-document",
                "text/x-oeb1-css",
            }:
                self.report.metadata.setdefault(
                    "deferredDeprecatedMedia", []
                ).append((path, record["media-type"]))
                if (
                    record["id"] in self.spine_ids
                    and not self._fallback_id(record)
                ):
                    self.report.metadata.setdefault(
                        "deferredSpineMedia", []
                    ).append((path, record["media-type"]))
            if (
                "search-key-map" in record["properties"].split()
                and Path(record["path"]).suffix != ".xml"
            ):
                self.report.add("OPF-080", Location(record["path"]))
            fallback_style = record.get("fallback-style", "")
            if (
                self.version == "2.0"
                and fallback_style
                and fallback_style not in self.manifest
            ):
                self.report.metadata.setdefault(
                    "deferredFallbackStyles", []
                ).append((path, record.get("fallback", "")))
            if self.version != "2.0" and record["path"].startswith("META-INF/"):
                self.report.add("PKG-025", Location(record["path"]))
            if record["path"] == path:
                self.report.add("OPF-099", Location(path))

    def _fallback_id(self, record: dict[str, str]) -> str | None:
        return record.get("fallback")

    def _check_spine(self, spine, path: str) -> None:
        if page_map := spine.get("page-map"):
            if self.version == "2.0":
                self.report.add("OPF-062", Location(path))
            self.report.add(
                "RSC-005",
                Location(path),
                'attribute "page-map" not allowed here; expected attribute '
                + (
                    '"id"'
                    if self.version == "2.0"
                    else '"id", "page-progression-direction" or "toc"'
                ),
            )
            if page_map not in self.manifest:
                self.report.add("OPF-063", Location(path), page_map)
        if self.version == "2.0":
            toc_id = (spine.get("toc") or "").strip()
            if not toc_id:
                self.report.add(
                    "RSC-005", Location(path), 'element "spine" missing required attribute "toc"'
                )
            elif toc_id not in self.manifest:
                self.report.add("OPF-050", Location(path))
            elif self.manifest[toc_id]["media-type"] != "application/x-dtbncx+xml":
                self.report.add("OPF-050", Location(path))
                self.report.metadata["badToc"] = self.manifest[toc_id]["path"]
                if self.manifest[toc_id]["media-type"] == "text/html":
                    self.report.add("OPF-035", Location(path))
        seen: set[str] = set()
        linear = 0
        for itemref in spine.findall(f"{{{OPF_NS}}}itemref"):
            raw_item_id = itemref.get("idref")
            item_id = (raw_item_id or "").strip()
            if raw_item_id is not None and (
                not raw_item_id
                or not raw_item_id.strip()
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "idref" is invalid; must be an XML '
                    "name without colons",
                )
            if item_id not in self.manifest:
                itemref_location = self._tag_location(
                    path, self.source.read(path) or b"", "itemref"
                )
                self.report.add(
                    "OPF-049",
                    itemref_location,
                    raw_item_id if raw_item_id is not None else "",
                )
                if not (
                    self._invalid_manifest_url
                    or self._invalid_package_order
                ):
                    self._deferred_spine_errors.append(
                        (
                            "RSC-005",
                            (
                                "itemref element idref attribute does not "
                                "resolve to a manifest item element",
                            ),
                        ),
                    )
                self._spine_reference_error = True
                continue
            if item_id in seen:
                if self.version == "2.0":
                    self.report.add("OPF-034", Location(path), item_id)
                else:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        "Itemref refers to the same manifest entry "
                        "as a previous itemref",
                    )
                self._spine_reference_error = True
            seen.add(item_id)
            self.spine_ids.append(item_id)
            is_linear = itemref.get("linear", "yes") != "no"
            self.spine_linearity[item_id] = is_linear
            if is_linear:
                linear += 1
            properties = set(itemref.get("properties", "").split())
            if (
                itemref.get("properties") is not None
                and not itemref.get("properties", "").strip()
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "properties" is invalid; must be a '
                    "list of XML NMTOKENs with length at least 1 "
                    "(actual length was 0)",
                )
            for prop in sorted(properties):
                if ":" in prop and not prop.split(":", 1)[1]:
                    self.report.add("OPF-026", Location(path), prop)
                    continue
                if prop not in {
                    "page-spread-left",
                    "page-spread-right",
                    "rendition:page-spread-center",
                    "rendition:layout-pre-paginated",
                }:
                    self.report.add("OPF-027", Location(path), prop)
            if "rendition:layout-pre-paginated" in properties:
                self.fixed_layout = True
            linear_value = itemref.get("linear")
            if linear_value is not None and linear_value not in {"yes", "no"}:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "linear" is invalid; must be equal to '
                    '"no" or "yes"',
                )
            if {
                "page-spread-left",
                "page-spread-right",
                "rendition:page-spread-center",
            } & properties:
                page_spreads = [
                    value
                    for value in (
                        "page-spread-left",
                        "page-spread-right",
                        "rendition:page-spread-center",
                    )
                    if value in properties
                ]
                if len(page_spreads) > 1:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'Properties "page-spread-right", "page-spread-left" '
                        'and "rendition:page-spread-center" are mutually '
                        "exclusive",
                    )
            item_fixed_layout = (
                self.fixed_layout
                or "rendition:layout-pre-paginated" in properties
            )
            if (
                not item_fixed_layout
                or self.report.metadata.get("renditionLayout") == "roll"
            ):
                for prop in sorted(
                    properties
                    & {
                        "page-spread-left",
                        "page-spread-right",
                        "rendition:page-spread-center",
                    }
                ):
                    self.report.add("OPF-100", Location(path), prop)
            media_type = self.manifest[item_id]["media-type"]
            if media_type not in CONTENT_TYPES and self.version != "2.0":
                fallback = self._fallback_chain(item_id)
                if not fallback or self.manifest.get(fallback, {}).get("media-type") not in CONTENT_TYPES:
                    self.report.add(
                        "OPF-044" if self._fallback_id(self.manifest[item_id]) else "OPF-043",
                        Location(path),
                        media_type,
                    )
                    if self._fallback_id(self.manifest[item_id]):
                        self.report.add("RSC-010", Location(path))
            if self.version == "2.0" and media_type in {
                "text/x-oeb1-document",
                "text/x-oeb1-css",
            }:
                if media_type == "text/x-oeb1-css":
                    self.report.metadata.setdefault(
                        "deferredSpineMedia", []
                    ).append((path, media_type))
        if not linear and not self._spine_reference_error:
            self.report.add("OPF-033", Location(path))

    def _fallback_chain(self, item_id: str) -> str | None:
        for fallback in self._fallback_targets(item_id, self.opf_path):
            if self.manifest[fallback]["media-type"] in CONTENT_TYPES:
                return fallback
        return None

    def _report_remote_manifest_resources(self) -> None:
        referenced = {
            target
            for targets in self.report.metadata.get("referencedItems", {}).values()
            for target in targets
        }
        has_scripts = any(
            "scripted" in properties
            for properties in self.report.metadata.get(
                "actualProperties", {}
            ).values()
        )
        for resource in self._deferred_remote_manifest:
            record = next(
                (
                    candidate
                    for candidate in self.manifest.values()
                    if candidate["path"] == resource
                ),
                None,
            )
            if record is not None:
                media_type = record["media-type"]
                if (
                    media_type.startswith(("audio/", "video/", "font/", "application/font-"))
                    or media_type
                    in {
                        "application/vnd.ms-opentype",
                        "application/x-shockwave-flash",
                    }
                ):
                    continue
                if record["id"] in self.spine_ids:
                    continue
                if resource in referenced:
                    continue
                message_id = (
                    "RSC-006b"
                    if record["id"] not in self.spine_ids and has_scripts
                    else "RSC-006"
                )
            else:
                message_id = "RSC-006"
            self.report.add(message_id, Location(self.opf_path), resource)

    def _report_remote_manifest_spine_resources(self) -> None:
        for resource in self._deferred_remote_manifest:
            record = next(
                (
                    candidate
                    for candidate in self.manifest.values()
                    if candidate["path"] == resource
                ),
                None,
            )
            if record is None or record["id"] not in self.spine_ids:
                continue
            media_type = record["media-type"]
            if (
                media_type.startswith(("audio/", "video/", "font/", "application/font-"))
                or media_type
                in {
                    "application/vnd.ms-opentype",
                    "application/x-shockwave-flash",
                }
            ):
                continue
            self.report.add("RSC-006", Location(self.opf_path), resource)

    def _check_resources(self) -> None:
        validated_resources: set[str] = set()
        for item_id, record in self.manifest.items():
            if item_id in self._invalid_resource_ids:
                continue
            path = record["path"]
            if urlsplit(path).scheme or not self.source.exists(path):
                continue
            data = self.source.read(path)
            if data is None:
                self.report.add("PKG-008", Location(path), path)
                continue
            entry = self.source.entry(path)
            if entry is not None and entry.encrypted:
                self.report.metadata["hasEncryption"] = True
                self.report.add("RSC-004", Location(path), path)
                continue
            self._add_item_report(item_id, record, data)
            if path == self.report.metadata.get("invalidNavItem"):
                self.report.add("CHK-008", Location(path), path)
                continue
            if path in validated_resources:
                continue
            validated_resources.add(path)
            media_type = record["media-type"]
            if media_type in ("application/xhtml+xml", "image/svg+xml"):
                mode = (
                    "nav"
                    if "nav" in record["properties"].split()
                    else "svg"
                    if media_type == "image/svg+xml"
                    else "xhtml"
                )
                self._check_content_document(path, data, mode)
            elif media_type == "application/smil+xml":
                self._check_smil(path, data)
            elif media_type == "application/vnd.epub.search-key-map+xml":
                self._check_search_key_map(path, data)
            elif media_type in ("application/xml", "application/oebps-package+xml"):
                parse_xml(data, path, self.report)
            elif media_type == "application/x-dtbncx+xml":
                self._check_ncx(path, data)
            elif media_type == "application/x-dtbook+xml":
                self._check_dtbook(path, data)
            elif media_type == "text/css":
                self._check_css(path, data)
            elif media_type.startswith("image/"):
                self._check_image(path, data, media_type)
        self._check_manifest_properties()
        self._flush_deferred_nav_diagnostics()
        self._check_navigation_requirements()
        for path, media_type in self.report.metadata.pop(
            "deferredDeprecatedMedia", []
        ):
            self.report.add("OPF-037", Location(path), media_type)
        for path, media_type in self.report.metadata.pop(
            "deferredSpineMedia", []
        ):
            self.report.add("OPF-042", Location(path), media_type)
        for source_path in self._deferred_rsc009:
            self.report.add("RSC-009", Location(source_path))
        for overlay_path in self._deferred_overlay_mismatch.values():
            self.report.add("MED-012", Location(overlay_path))
        for source_path in self._deferred_rsc010:
            self.report.add("RSC-010", Location(source_path))
        if self.report.metadata.get("requiresDictionaryContent"):
            actual = self.report.metadata.get("actualProperties", {})
            if not self.report.metadata.get(
                "reportedDictionaryCollection"
            ) and not any(
                "dictionary" in properties
                for properties in actual.values()
            ):
                self.report.add("OPF-078", Location(self.opf_path))
        if (
            "dictionary"
            not in self.report.metadata.get("dcTypes", set())
            and any(
                "dictionary" in properties
                for properties in self.report.metadata.get(
                    "actualProperties", {}
                ).values()
            )
        ):
            dictionary_path = next(
                path
                for path, properties in self.report.metadata.get(
                    "actualProperties", {}
                ).items()
                if "dictionary" in properties
            )
            self.report.add("OPF-079", Location(dictionary_path))
        if bad_toc := self.report.metadata.get("badToc"):
            self.report.add("CHK-008", Location(self.opf_path), bad_toc)

    def _add_item_report(self, item_id: str, record: dict[str, str], data: bytes) -> None:
        entry = self.source.entry(record["path"])
        if entry is None:
            return
        self.report.items.append({
            "id": item_id,
            "fileName": record["path"],
            "media_type": record["media-type"],
            "compressedSize": entry.compressed_size,
            "uncompressedSize": len(data),
            "compressionMethod": entry.compression,
            "checkSum": self._checksum(data),
            "isSpineItem": item_id in self.spine_ids,
            "spineIndex": self.spine_ids.index(item_id) if item_id in self.spine_ids else None,
            "isLinear": self.spine_linearity.get(item_id, False),
            "isScripted": b"<script" in data.lower(),
            "isFixedFormat": (
                self.fixed_layout if item_id in self.spine_ids else None
            ),
            "renditionLayout": (
                "pre-paginated" if self.fixed_layout else "reflowable"
            ) if item_id in self.spine_ids else None,
            "renditionOrientation": "auto" if item_id in self.spine_ids else None,
            "renditionSpread": "auto" if item_id in self.spine_ids else None,
            "referencedItems": [],
        })

    def _check_dtbook(self, path: str, data: bytes) -> None:
        doc = parse_xml(data, path, self.report, fatal=True)
        if doc is None:
            return
        if (
            namespace(doc.root.tag)
            != "http://www.daisy.org/z3986/2005/dtbook/"
            or local_name(doc.root.tag) != "dtbook"
        ):
            self.report.add(
                "RSC-005",
                Location(path),
                'element "'
                + local_name(doc.root.tag)
                + '" not allowed anywhere; expected element "ns:dtbook" '
                '(with xmlns:ns="http://www.daisy.org/z3986/2005/dtbook/")',
            )
            return
        registered = {
            "cid", "data", "ftp", "ftps", "gopher", "http", "https",
            "imap", "irc", "mailto", "news", "nntp", "sftp", "sip",
            "sips", "sms", "ssh", "tel", "telnet", "urn",
        }
        for element in doc.root.iter():
            if local_name(element.tag) != "a":
                continue
            href = element.get("href", "")
            if (
                element.get("external") == "true"
                and urlsplit(href).scheme
                and urlsplit(href).scheme.lower() not in registered
            ):
                self.report.add("OPF-021", Location(path), href)
                continue
            if href and element.get("external") != "true":
                self._check_reference(path, href, "a")

    def _check_content_document(self, path: str, data: bytes, mode: str) -> None:
        if data[:4] in (b"<\x00?\x00", b"\x00<\x00?"):
            self.report.add("HTM-058" if mode != "svg" else "RSC-027", Location(path))
            return
        if (
            mode == "xhtml"
            and self.version != "2.0"
            and re.search(br"<!DOCTYPE\b", data, re.IGNORECASE)
            and not re.search(
                br"<!DOCTYPE\s+html\s*>",
                data,
                re.IGNORECASE,
            )
            and not re.search(br"<!ENTITY\b", data, re.IGNORECASE)
        ):
            public = _PUBLIC_DOCTYPE.search(data)
            self.report.add(
                "HTM-004",
                Location(path),
                (
                    public.group(2).decode("ascii", "replace")
                    if public
                    else "null"
                ),
                "<!DOCTYPE html>",
            )
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            self.report.add("HTM-058" if mode != "svg" else "RSC-027", Location(path))
        elif re.search(br"encoding\s*=\s*['\"][^'\"]+['\"]", data[:200], re.IGNORECASE):
            match = re.search(
                br"encoding\s*=\s*['\"]([^'\"]+)['\"]", data[:200], re.IGNORECASE
            )
            if match and match.group(1).decode("ascii", "ignore").lower().replace("_", "-") not in {
                "utf-8", "us-ascii"
            }:
                self.report.add(
                    "RSC-028", Location(path), match.group(1).decode("ascii", "ignore")
                )
        if mode == "nav" and b"<nav" not in data:
            pass
        if mode in ("xhtml", "nav") and self.version == "2.0":
            self._check_epub2_xhtml(path, data)
        doc = parse_xml(data, path, self.report, fatal=True)
        if doc is None:
            return
        root = doc.root
        try:
            namespace_events = ET.iterparse(
                BytesIO(data), events=("start-ns",)
            )
            for _, (prefix, uri) in namespace_events:
                if prefix == "epub" and uri != EPUB_NS:
                    self.report.add("HTM-010", Location(path), uri)
        except ET.ParseError:
            pass
        actual_properties = self._content_actual_properties(root, path)
        self.report.metadata.setdefault("actualProperties", {})[
            path
        ] = actual_properties
        self._report_content_properties(path, actual_properties)
        for element in root.iter():
            tag = local_name(element.tag)
            if (
                tag in {"img", "source", "input"}
                and element.get("src") is not None
                and not element.get("src", "").strip()
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "src" is invalid; must be a string '
                    "with length at least 1 (actual length was 0)",
                )
            if (
                tag == "input"
                and element.get("type") == "image"
                and "alt" not in element.attrib
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'element "input" missing required attribute "alt"',
                )
            if tag == "h1" and element.get("role") in {"", "unknown"}:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "role" is invalid; must be equal to '
                    '"doc-subtitle", "heading", "none", "presentation" or "tab"',
                )
            if (
                element.get("aria-hidden") is not None
                and element.get("aria-hidden") not in {"false", "true"}
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "aria-hidden" is invalid; must be '
                    'equal to "false" or "true"',
                )
            if (
                element.get("dir") is not None
                and element.get("dir") not in {"auto", "ltr", "rtl"}
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "dir" is invalid; must be equal to '
                    '"auto", "ltr" or "rtl"',
                )
            epub_type = element.get(f"{{{EPUB_NS}}}type")
            if (
                mode == "nav"
                and tag == "nav"
                and epub_type == ""
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'value of attribute "epub:type" is invalid; must be a '
                    "list of XML NMTOKENs with length at least 1 "
                    "(actual length was 0)",
                )
        if mode == "nav":
            nav_types = {
                nav_type
                for element in root.iter()
                if local_name(element.tag) == "nav"
                for nav_type in element.get(
                    f"{{{EPUB_NS}}}type", ""
                ).split()
            }
            self.report.metadata["navTypes"] = nav_types
            toc_links = sum(
                1
                for nav in root.iter()
                if local_name(nav.tag) == "nav"
                and "toc"
                in nav.get(f"{{{EPUB_NS}}}type", "").split()
                for anchor in nav.iter()
                if local_name(anchor.tag) == "a"
                and anchor.get("href")
            )
            self.report.metadata["edupubTocLinks"] = toc_links
        else:
            features = self.report.metadata.setdefault(
                "contentFeatures", set()
            )
            body = next(
                (
                    element
                    for element in root.iter()
                    if local_name(element.tag) == "body"
                ),
                None,
            )
            for element in root.iter():
                tag = local_name(element.tag)
                if tag in {"figure", "table", "audio", "video"}:
                    if tag not in {"audio", "video"} or element.get("src"):
                        features.add(tag)
                if "pagebreak" in element.get(
                    f"{{{EPUB_NS}}}type", ""
                ).split():
                    features.add("pagebreak")
            if body is not None:
                first_child = next(iter(body), None)
                sections = self.report.metadata.get("edupubSections", 0)
                if (
                    first_child is not None
                    and local_name(first_child.tag) != "section"
                ):
                    sections += 1
                sections += sum(
                    1
                    for element in body.iter()
                    if local_name(element.tag) == "section"
                )
                self.report.metadata["edupubSections"] = sections
            if self.profile == "edupub" and body is not None:
                headings = [
                    child
                    for child in body
                    if re.fullmatch(
                        r"h[1-6]", local_name(child.tag)
                    )
                ]
                if len(headings) > 1:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        "More than one ranked heading found as direct "
                        "descendant of body.",
                    )
                for heading in headings:
                    rank = int(local_name(heading.tag)[1])
                    if rank != 1:
                        self.report.add(
                            "RSC-005",
                            Location(path),
                            f"The heading rank h{rank} does not match the "
                            "current nesting level (1).",
                        )
        has_viewport = False
        self.report.metadata["charsCount"] = (
            self.report.metadata.get("charsCount", 0)
            + sum(len(text) for text in root.itertext())
        )
        parent_tags = {
            child: local_name(parent.tag)
            for parent in root.iter()
            for child in parent
        }
        parent_elements = {
            child: parent
            for parent in root.iter()
            for child in parent
        }
        document_elements = list(root.iter())
        element_indexes = {
            element: index for index, element in enumerate(document_elements)
        }
        outer_tables = [
            element
            for element in document_elements
            if local_name(element.tag) == "table"
            and not any(
                local_name(ancestor.tag) == "table"
                for ancestor in self._element_ancestors(
                    element, parent_elements
                )
            )
        ]
        table_end_indexes = {
            element_indexes[element] + sum(1 for _ in element.iter()) - 1
            : element
            for element in outer_tables
        }
        invalid_source_elements = {
            element
            for element in root.iter()
            if local_name(element.tag) == "source"
            and parent_tags.get(element) not in {"audio", "picture", "video"}
        }
        for _ in invalid_source_elements:
            self.report.add(
                "RSC-005",
                Location(path),
                _SOURCE_NOT_ALLOWED,
            )
        if mode in {"xhtml", "nav"}:
            id_locations: dict[str, list[Location]] = {}
            for match in re.finditer(
                br"""\bid\s*=\s*(["'])([^"']+)\1""", data, re.IGNORECASE
            ):
                value = match.group(2).decode("utf-8", "replace")
                end = data.find(b">", match.end())
                if end < 0:
                    end = match.end()
                line, column = self._source_location(data, end, 2)
                id_locations.setdefault(value, []).append(
                    Location(path, line, column)
                )
            for value, locations in id_locations.items():
                if len(locations) > 1:
                    for location in locations:
                        self.report.add(
                            "RSC-005",
                            location,
                            f'Duplicate ID "{value}"',
                        )
            obsolete_elements = {
                "acronym", "applet", "basefont", "big", "center", "dir",
                "font", "frame", "frameset", "isindex", "listing", "marquee",
                "nobr", "noframes", "plaintext", "strike", "tt", "xmp",
            }
            for element_index, element in enumerate(document_elements):
                tag = local_name(element.tag)
                if (
                    namespace(element.tag) == XHTML_NS
                    and tag == "td"
                    and (
                        parent_tags.get(element) != "tr"
                        or parent_elements.get(element) is None
                        or namespace(parent_elements[element].tag) != XHTML_NS
                    )
                ):
                    location = self._tag_location(path, data, "td")
                    self.report.add(
                        "RSC-005",
                        location,
                        'element "td" not allowed here; expected the element '
                        'end-tag or element "caption", "colgroup", "script", '
                        '"tbody", "template", "tfoot", "thead" or "tr"',
                    )
                if (
                    namespace(element.tag) == XHTML_NS
                    and tag in obsolete_elements
                ):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        _SOURCE_NOT_ALLOWED.replace(
                            '"source"', f'"{tag}"', 1
                        ),
                    )
        if (
            self.report.metadata.get("requiresIndex")
            and mode == "xhtml"
        ):
            if not any(
                element.get(f"{{{EPUB_NS}}}type") == "index"
                for element in root.iter()
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'At least one "index" element must be present in a '
                    "document declared as an index in the OPF.",
                )
            for index_element in (
                element
                for element in root.iter()
                if "index" in element.get(
                    f"{{{EPUB_NS}}}type", ""
                ).split()
            ):
                self._check_index_structure(index_element, path)
        if self.version == "2.0" and mode in {"xhtml", "nav"}:
            forbidden_navs = [
                element
                for element in root.iter()
                if local_name(element.tag) == "nav"
            ]
            for _ in forbidden_navs:
                for _ in range(2):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'element "nav" not allowed anywhere; expected element '
                        '"address", "blockquote", "del", "div", "dl", "h1", '
                        '"h2", "h3", "h4", "h5", "h6", "hr", "ins", '
                        '"noscript", "ns:svg", "ol", "p", "pre", "script", '
                        '"table" or "ul" '
                        '(with xmlns:ns="http://www.w3.org/2000/svg")',
                    )
            if forbidden_navs:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'element "body" incomplete; expected element "address", '
                    '"blockquote", "del", "div", "dl", "h1", "h2", "h3", '
                    '"h4", "h5", "h6", "hr", "ins", "noscript", "ns:svg", '
                    '"ol", "p", "pre", "script", "table" or "ul" '
                    '(with xmlns:ns="http://www.w3.org/2000/svg")',
                )
        nav_types: dict[object, str] = {}
        for nav in (
            element for element in root.iter() if local_name(element.tag) == "nav"
        ):
            types = nav.get(f"{{{EPUB_NS}}}type", "").split()
            for nav_type in types:
                for descendant in nav.iter():
                    nav_types[descendant] = nav_type
        if mode in ("xhtml", "nav"):
            if namespace(root.tag) != XHTML_NS:
                self.report.add("RSC-005", Location(path), "root element is not XHTML")
            if self.version != "2.0" and any(
                local_name(element.tag) == "title"
                and not "".join(element.itertext()).strip()
                for element in root.iter()
            ):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'Element "title" must not be empty.',
                )
        elif mode == "svg" and namespace(root.tag) != SVG_NS:
            self.report.add(
                "RSC-005",
                Location(path),
                f'elements from namespace "{namespace(root.tag)}" are not allowed',
            )
        if (
            mode == "svg"
            and local_name(root.tag) != "svg"
            and namespace(root.tag) == SVG_NS
        ):
            self.report.add(
                "RSC-005",
                Location(path),
                f'element "{local_name(root.tag)}" not allowed here; expected '
                'element "svg"',
            )
        if mode == "svg" and self.version != "2.0":
            self._check_informative_svg(root, path)
        if self.fixed_layout and mode == "svg" and root.get("viewBox") is None:
            self.report.add("HTM-048", Location(path))
        for element_index, element in enumerate(document_elements):
            element_id = element.get("id")
            if element_id:
                self.fragment_ids.setdefault(path, set()).add(element_id)
            epub_type = element.get(f"{{{EPUB_NS}}}type")
            if epub_type and self.version != "2.0":
                for value in epub_type.split():
                    if value.split(":", 1)[0] in DEPRECATED_CONTENT_PREFIXES:
                        self.report.add(
                            "OPF-086c",
                            Location(path),
                            value.split(":", 1)[0],
                        )
                    if value in XHTML_DISALLOWED_EPUB_TYPES and mode in {
                        "xhtml", "nav"
                    }:
                        self.report.add(
                            "OPF-087",
                            Location(path),
                            value,
                            "application/xhtml+xml",
                        )
                    replacement = {
                        "annoref": "open annotations",
                        "rearnote": 'the "endnote" property',
                        "endnote": "a custom prefixed value",
                        "help": 'the "tip" property',
                        "marginalia": 'a bare "aside" element',
                        "note": 'a "footnote" or "endnote" property',
                        "rearnotes": 'the "endnotes" property',
                        "sidebar": 'a bare "aside" element',
                        "annotation": "open annotations",
                        "warning": 'the "notice" property',
                    }.get(value)
                    if replacement:
                        self.report.add(
                            "OPF-086b",
                            Location(path),
                            value,
                            replacement,
                        )
                    if value == "unknown":
                        self.report.add(
                            "OPF-088",
                            Location(path),
                            value,
                        )
                    if value == "dictionary":
                        self.report.metadata.setdefault(
                            "actualProperties", {}
                        ).setdefault(path, set()).add("dictionary")
                        articles = [
                            child
                            for child in element
                            if local_name(child.tag) == "article"
                        ]
                        if not articles:
                            self.report.add(
                                "RSC-005",
                                Location(path),
                                'A "dictionary" must have at least one article '
                                "child.",
                            )
                        for article in articles:
                            if not any(
                                local_name(child.tag) == "dfn"
                                for child in article.iter()
                            ):
                                self.report.add(
                                    "RSC-005",
                                    Location(path),
                                    "A dictionary entry must have at least one "
                                    '"dfn" descendant (outside of the optional '
                                    'condensed entry "aside").',
                                )
            for attribute in element.attrib:
                local_attribute = local_name(attribute)
                if local_attribute.startswith("data-"):
                    suffix = local_attribute[5:]
                    if (
                        not suffix
                        or suffix != suffix.lower()
                        or not re.fullmatch(
                            r"[A-Za-z_][A-Za-z0-9_.:-]*", suffix
                        )
                    ):
                        self.report.add(
                            "HTM-061",
                            Location(path),
                            local_attribute,
                        )
                if (
                    namespace(attribute)
                    == "http://www.w3.org/2001/10/synthesis"
                    and local_attribute == "ph"
                    and not element.get(attribute, "").strip()
                ):
                    self.report.add("HTM-007", Location(path))
                attribute_namespace = namespace(attribute)
                if attribute_namespace and attribute_namespace not in {
                    XHTML_NS,
                    EPUB_NS,
                    SVG_NS,
                    "http://www.w3.org/XML/1998/namespace",
                    "http://www.w3.org/1999/xlink",
                    "http://www.w3.org/2001/10/synthesis",
                }:
                    try:
                        domain = urlsplit(attribute_namespace).hostname or ""
                    except ValueError:
                        domain = ""
                    forbidden_domain = (
                        "idpf.org"
                        if "idpf.org" in domain
                        else "w3.org"
                        if "w3.org" in domain
                        else ""
                    )
                    if forbidden_domain:
                        self.report.add(
                            "HTM-054",
                            Location(path),
                            attribute_namespace,
                            forbidden_domain,
                        )
            attributes = (
                "href", "src", "cite", "poster", "data", "altimg", "xlink:href"
            )
            for attribute in attributes:
                value = element.get(attribute)
                if value is None and attribute == "xlink:href":
                    value = element.get("{http://www.w3.org/1999/xlink}href")
                if value is not None:
                    content_type = element.get("type")
                    if (
                        attribute == "src"
                        and content_type
                        and local_name(element.tag) in {"source", "audio", "video"}
                    ):
                        target_record = self._manifest_record_for_reference(
                            path, value
                        )
                        if target_record:
                            expected = target_record["media-type"]
                            declared = content_type
                            declared_essence = declared.split(";", 1)[0].strip().lower()
                            expected_essence = expected.split(";", 1)[0].strip().lower()
                            if (
                                declared_essence in {"audio/mp4", "audio/ogg"}
                                and "codecs=" not in declared.lower()
                            ):
                                declared = declared_essence
                            if (
                                expected_essence in {"audio/mp4", "audio/ogg"}
                                and "codecs=" not in expected.lower()
                            ):
                                expected = expected_essence
                            if declared.lower() != expected.lower():
                                self.report.add(
                                    "OPF-013",
                                    Location(path),
                                    target_record["path"],
                                    declared,
                                    expected,
                                )
                    if element in invalid_source_elements:
                        continue
                    if (
                        local_name(element.tag) in {"img", "source", "input"}
                        and attribute == "src"
                        and not value.strip()
                    ):
                        continue
                    reference_element = local_name(element.tag)
                    if attribute == "cite":
                        reference_element = "cite"
                    if reference_element in ("object", "audio", "video") and any(
                        local_name(child.tag) != "param" for child in element
                    ):
                        reference_element += "-intrinsic"
                    if (
                        reference_element == "source"
                        and parent_tags.get(element) == "picture"
                        and not element.get("type")
                        and self._foreign_reference(path, value)
                    ):
                        target_record = self._manifest_record_for_reference(path, value)
                        if target_record:
                            self.report.add(
                                "MED-007",
                                Location(path),
                                target_record["path"],
                                target_record["media-type"],
                            )
                            continue
                    if (
                        reference_element == "img"
                        and parent_tags.get(element) == "picture"
                    ):
                        target_record = (
                            self._manifest_record_for_reference(path, value)
                        )
                        if (
                            target_record
                            and not self._is_core_media_type(
                                target_record["media-type"]
                            )
                        ):
                            self.report.add(
                                "MED-003",
                                Location(path),
                                target_record["path"],
                                target_record["media-type"],
                            )
                            continue
                    self._check_reference(
                        path,
                        value,
                        reference_element,
                        self._reference_location(path, data, attribute, value),
                        nav_types.get(element),
                        stylesheet=(
                            reference_element == "link"
                            and "stylesheet"
                            in element.get("rel", "").split()
                        ),
                    )
            style = element.get("style")
            if style is not None:
                tokens = self._css_tokenize(style)
                for start, reference, end in self._css_url_references(
                    style, tokens
                ):
                    location = self._inline_style_location(path, data, style)
                    if not reference:
                        if re.fullmatch(
                            r"""url\(\s*(['"])\s*\1\s*\)""",
                            style[start:end],
                            flags=re.IGNORECASE,
                        ):
                            self.report.add("CSS-002", location)
                        continue
                    self._check_reference(
                        path,
                        reference,
                        "style",
                        location,
                    )
            srcset = element.get("srcset") or ""
            srcset_values = [srcset] if srcset.startswith("data:") else srcset.split(",")
            for value in srcset_values:
                candidate = value.strip().split()[0] if value.strip() else ""
                if candidate:
                    if (
                        local_name(element.tag) == "source"
                        and parent_tags.get(element) == "picture"
                        and not element.get("type")
                        and self._foreign_reference(path, candidate)
                    ):
                        target_record = self._manifest_record_for_reference(
                            path, candidate
                        )
                        if target_record:
                            self.report.add(
                                "MED-007",
                                Location(path),
                                target_record["path"],
                                target_record["media-type"],
                            )
                            continue
                    self._check_reference(
                        path,
                        candidate,
                        local_name(element.tag),
                        self._reference_location(path, data, "srcset", candidate),
                    )
            if local_name(element.tag) == "script" and element.get("src"):
                script_type = element.get("type", "text/javascript")
                if script_type != "module" and script_type not in {
                    "application/javascript",
                    "application/ecmascript",
                    "text/ecmascript",
                    "text/javascript",
                }:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        "A 'script' element must not have an 'src' attribute if it "
                        "has 'type' attribute whose value is neither a JavaScript "
                        "MIME Type nor 'module'.",
                    )
                    self.report.add("RSC-034", Location(path))
                target_record = self._manifest_record_for_reference(
                    path, element.get("src") or ""
                )
                if (
                    script_type != "module"
                    and script_type in {
                        "application/javascript",
                        "application/ecmascript",
                        "text/ecmascript",
                        "text/javascript",
                    }
                    and
                    target_record
                    and target_record["media-type"]
                    not in {
                        "application/javascript",
                        "application/ecmascript",
                        "text/javascript",
                        "text/ecmascript",
                    }
                ):
                    self.report.add("RSC-034", Location(path))
                elif target_record:
                    media_type = target_record["media-type"]
                    if media_type == "text/ecmascript":
                        self.report.add("RSC-035", Location(path), media_type)
                    elif media_type in {
                        "text/javascript", "application/ecmascript"
                    }:
                        self.report.add(
                            "OPF-090",
                            Location(target_record["path"]),
                            "application/javascript",
                            media_type,
                        )
            if (
                local_name(element.tag) == "link"
                and "alternate" in element.get("rel", "").split()
                and "stylesheet" in element.get("rel", "").split()
                and not element.get("title")
            ):
                self.report.add("CSS-015", Location(path))
            if (
                local_name(element.tag) == "link"
                and element.get("class")
                and any(
                    pair <= set(element.get("class", "").split())
                    for pair in (
                        {"vertical", "horizontal"},
                        {"day", "night"},
                    )
                )
            ):
                self.report.add(
                    "CSS-005",
                    Location(path),
                    element.get("class", ""),
                )
            if (
                namespace(element.tag) == XHTML_NS
                and local_name(element.tag) in {"base", "embed", "rp"}
            ):
                self.report.add(
                    "HTM-055",
                    Location(path),
                    local_name(element.tag),
                )
            if (
                self.profile == "edupub"
                and "itemscope" in element.attrib
                and not any(
                    attribute in element.attrib
                    for attribute in ("vocab", "property", "typeof")
                )
            ):
                self.report.add("HTM-051", Location(path))
            if local_name(element.tag) == "img" and "alt" not in element.attrib:
                self.report.add("ACC-004", Location(path), )
            if (
                self.fixed_layout
                and local_name(element.tag) == "meta"
                and element.get("name") == "viewport"
            ):
                if has_viewport:
                    self.report.add(
                        "HTM-060a",
                        Location(path),
                        element.get("content", ""),
                    )
                else:
                    has_viewport = True
                    self._check_viewport(path, element.get("content", ""))
            elif (
                self.version != "2.0"
                and not self.fixed_layout
                and local_name(element.tag) == "meta"
                and element.get("name") == "viewport"
            ):
                if "content" not in element.attrib:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'element "meta" missing required attribute "content"',
                    )
                self.report.add(
                    "HTM_060b",
                    Location(path),
                    element.get("content") if "content" in element.attrib else "null",
                )
            if (
                local_name(element.tag) == "a"
                and element.get("href") is not None
                and not "".join(element.itertext()).strip()
            ):
                self.report.add("ACC-004", Location(path))
            if local_name(element.tag) == "math" and (
                element.get("alttext") is None
                and not any(
                    local_name(child.tag) == "annotation-xml"
                    for child in element
                )
            ):
                self.report.add("ACC-009", Location(path))
            if (
                local_name(element.tag) == "a"
                and any(namespace(child.tag) == SVG_NS for child in element)
                and not "".join(element.itertext()).strip()
                and not any(
                    local_name(child.tag) in {"title", "desc"}
                    for child in element
                )
                and not element.get("aria-label")
            ):
                self.report.add("ACC-011", Location(path))
            if element.get(
                "{http://www.w3.org/1999/xlink}href"
            ):
                xlink_href = element.get(
                    "{http://www.w3.org/1999/xlink}href"
                )
                href = element.get("href")
                if href is None:
                    self.report.add("HTM-062", Location(path))
                elif href != xlink_href:
                    self.report.add(
                        "HTM-063",
                        Location(path),
                        xlink_href,
                        href,
                    )
            table = table_end_indexes.get(element_index)
            if table is not None:
                if not any(
                    local_name(child.tag) == "th"
                    for child in table.iter()
                ):
                    self.report.add("ACC-005", Location(path))
                if not any(
                    local_name(child.tag) == "thead"
                    for child in table.iter()
                ):
                    self.report.add("ACC-006", Location(path))
                if not any(
                    local_name(child.tag) == "caption"
                    for child in table.iter()
                ):
                    self.report.add("ACC-012", Location(path))
        if (
            mode in {"xhtml", "nav"}
            and self.version != "2.0"
            and not any(
                element.get(f"{{{EPUB_NS}}}type")
                for element in document_elements
            )
        ):
            self.report.add("ACC-007", Location(path))
        if self.fixed_layout and mode == "xhtml" and not has_viewport:
            self.report.add("HTM-046", Location(path))
        if (
            mode == "xhtml"
            and self.report.metadata.get("mediaOverlayClassNames")
            and not any(
                local_name(element.tag) == "link"
                and "stylesheet" in element.get("rel", "").split()
                for element in root.iter()
            )
        ):
            self.report.add("CSS-030", Location(path))
        if mode == "nav":
            toc_navs = [
                element
                for element in root.iter()
                if local_name(element.tag) == "nav"
                and "toc" in element.get(f"{{{EPUB_NS}}}type", "").split()
            ]
            for nav in (
                element
                for element in root.iter()
                if local_name(element.tag) == "nav"
            ):
                nav_type = nav.get(f"{{{EPUB_NS}}}type")
                if nav_type:
                    for ordered_list in nav.iter():
                        if (
                            local_name(ordered_list.tag) == "ol"
                            and not any(
                                local_name(child.tag) == "li"
                                for child in ordered_list
                            )
                        ):
                            self.report.add(
                                "RSC-005",
                                Location(path),
                                'element "ol" incomplete; missing required '
                                'element "li"',
                            )
                    for list_item in nav.iter():
                        if local_name(list_item.tag) != "li":
                            continue
                        direct_a_or_span = [
                            child
                            for child in list_item
                            if local_name(child.tag) in {"a", "span"}
                        ]
                        if (
                            list_item.text
                            and list_item.text.strip()
                            and not direct_a_or_span
                        ):
                            self.report.add(
                                "RSC-005",
                                Location(path),
                                'text not allowed here; expected element "a" '
                                'or "span"',
                            )
                            self.report.add(
                                "RSC-005",
                                Location(path),
                                'element "li" incomplete; expected element "a" '
                                'or "span"',
                            )
                        elif (
                            direct_a_or_span
                            and local_name(direct_a_or_span[0].tag) == "span"
                            and not any(
                                local_name(child.tag) == "ol"
                                for child in list_item
                            )
                        ):
                            self.report.add(
                                "RSC-005",
                                Location(path),
                                'element "li" incomplete; missing required '
                                'element "ol"',
                            )
                for anchor in (
                    child for child in nav.iter()
                    if local_name(child.tag) == "a"
                ):
                    if (
                        not "".join(anchor.itertext()).strip()
                        and not anchor.get("aria-label")
                    ):
                        self.report.add(
                            "RSC-005",
                            Location(path),
                            "Anchors within nav elements must contain text",
                        )
            if len(toc_navs) != 1:
                self._deferred_nav_diagnostics.append(
                    (
                        path,
                        'Exactly one "toc" nav element must be present',
                    )
                )
            previous_target: tuple[int, int] | None = None
            for anchor in (
                element
                for toc_nav in toc_navs
                for element in toc_nav.iter()
                if local_name(element.tag) == "a" and element.get("href")
            ):
                target = self._manifest_record_for_reference(
                    path, anchor.get("href") or ""
                )
                if target is None or target["id"] not in self.spine_ids:
                    continue
                spine_index = self.spine_ids.index(target["id"])
                fragment_index = self._fragment_position(
                    target["path"], anchor.get("href") or ""
                )
                position = (spine_index, fragment_index)
                if previous_target and position < previous_target:
                    self.report.add(
                        "NAV-011",
                        Location(path),
                        "toc",
                        target["path"] + (
                            f"#{urlsplit(anchor.get('href') or '').fragment}"
                            if urlsplit(anchor.get("href") or "").fragment
                            else ""
                        ),
                        (
                            "document"
                            if previous_target
                            and position[0] == previous_target[0]
                            else "spine"
                        ),
                    )
                previous_target = position
            for nav in (
                element
                for element in root.iter()
                if local_name(element.tag) == "nav"
            ):
                nav_type = nav.get(f"{{{EPUB_NS}}}type")
                if nav_type and "landmarks" in nav_type.split():
                    for anchor in (
                        element
                        for element in nav.iter()
                        if local_name(element.tag) == "a"
                    ):
                        if anchor.get(f"{{{EPUB_NS}}}type") is None:
                            self._deferred_nav_diagnostics.append(
                                (
                                    path,
                                    'Missing epub:type attribute on anchor '
                                    'inside "landmarks" nav element',
                                )
                            )
                if (
                    nav_type is not None
                    and "region-based" in nav_type.split()
                    and not any(
                        record["path"] == path
                        and "data-nav"
                        in record["properties"].split()
                        for record in self.manifest.values()
                    )
                ):
                    self.report.add("HTM-052", Location(path))
                if (
                    nav_type
                    and "region-based" in nav_type.split()
                    and any(
                        record["path"] == path
                        and "data-nav" in record["properties"].split()
                        for record in self.manifest.values()
                    )
                    and not self.fixed_layout
                ):
                    self.report.add("NAV-009", Location(path))
                if nav_type is not None and not {
                    "toc", "page-list", "landmarks"
                }.intersection(nav_type.split()):
                    first_child = next(iter(nav), None)
                    if first_child is None or local_name(
                        first_child.tag
                    ) not in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                        self.report.add(
                            "RSC-005",
                            Location(path),
                            'nav elements other than "toc", "page-list" and '
                            '"landmarks" must have a heading as their '
                            "first child",
                        )
        actual_properties = self._content_actual_properties(root, path)
        self.report.metadata.setdefault("actualProperties", {})[
            path
        ] = actual_properties

    def _check_informative_svg(self, root, path: str) -> None:
        svg_elements = {
            "a", "altGlyphDef", "animate", "animateColor", "animateMotion",
            "animateTransform", "altGlyph", "altGlyphItem", "circle",
            "clipPath", "color-profile", "cursor", "defs", "desc", "ellipse",
            "feBlend", "feColorMatrix", "feComponentTransfer", "feComposite",
            "feConvolveMatrix", "feDiffuseLighting", "feDisplacementMap",
            "feDistantLight", "feFlood", "feFuncA", "feFuncB", "feFuncG",
            "feFuncR", "feGaussianBlur", "feImage", "feMerge", "feMergeNode",
            "feMorphology", "feOffset", "fePointLight",
            "feSpecularLighting", "feSpotLight", "feTile", "feTurbulence",
            "filter", "font", "font-face", "font-face-format",
            "font-face-name", "font-face-src", "font-face-uri",
            "foreignObject", "g", "glyph", "glyphRef", "hkern", "image",
            "line", "linearGradient", "marker", "mask", "metadata",
            "missing-glyph", "mpath", "path", "pattern", "polygon",
            "polyline", "radialGradient", "rect", "script", "set", "stop",
            "style", "svg", "switch", "symbol", "text", "textPath", "title",
            "tref", "tspan", "use", "view", "vkern",
        }
        descriptive = {
            "animate", "animateColor", "animateMotion", "animateTransform",
            "desc", "metadata", "set", "title",
        }
        shapes = {
            "circle", "ellipse", "image", "line", "path", "polygon",
            "polyline", "rect", "use",
        }
        for parent in root.iter():
            if namespace(parent.tag) != SVG_NS:
                continue
            for child in parent:
                if namespace(child.tag) != SVG_NS:
                    continue
                name = local_name(child.tag)
                if name not in svg_elements:
                    expected = (
                        '"a", "altGlyphDef", "animate", "animateColor", '
                        '"animateMotion", "animateTransform", "circle", '
                        '"clipPath", "color-profile", "cursor", "defs", "desc", '
                        '"ellipse", "filter", "font", "font-face", '
                        '"foreignObject", "g", "image", "line", "linearGradient", '
                        '"marker", "mask", "metadata", "path", "pattern", '
                        '"polygon", "polyline", "radialGradient", "rect", '
                        '"script", "set", "style", "svg", "switch", "symbol", '
                        '"text", "title", "use" or "view"'
                    )
                    self.report.add(
                        "RSC-025",
                        Location(path),
                        f'element "{name}" not allowed here; expected the '
                        f'element end-tag, element {expected} or an element '
                        "from another namespace",
                    )
                    return
                if local_name(parent.tag) in shapes and name not in descriptive:
                    self.report.add(
                        "RSC-025",
                        Location(path),
                        f'element "{name}" not allowed here; expected the '
                        'element end-tag or element "animate", '
                        '"animateColor", "animateMotion", '
                        '"animateTransform", "desc", "metadata", "set" '
                        'or "title"',
                    )
                    return

    def _content_actual_properties(self, root, path: str) -> set[str]:
        actual_properties: set[str] = set()
        tags = {local_name(element.tag) for element in root.iter()}
        namespaces = {namespace(element.tag) for element in root.iter()}
        executable_scripts = [
            element
            for element in root.iter()
            if local_name(element.tag) == "script"
            and element.get("type", "text/javascript")
            in {
                "application/javascript",
                "application/ecmascript",
                "text/ecmascript",
                "text/javascript",
            }
        ]
        if executable_scripts or "form" in tags:
            actual_properties.add("scripted")
        if SVG_NS in namespaces:
            actual_properties.add("svg")
        if "http://www.w3.org/1998/Math/MathML" in namespaces:
            actual_properties.add("mathml")
        if any(
            "dictionary" in (
                element.get(f"{{{EPUB_NS}}}type", "").split()
            )
            for element in root.iter()
        ):
            actual_properties.add("dictionary")
        if any(
            self._url_scheme(value) not in {"", "data"}
            and local_name(element.tag) != "a"
            for element in root.iter()
            for attribute in ("href", "src", "poster", "data")
            if (value := element.get(attribute)) is not None
        ):
            actual_properties.add("remote-resources")
        existing_properties = self.report.metadata.get(
            "actualProperties", {}
        ).get(path, set())
        actual_properties.update(
            prop for prop in existing_properties if prop == "dictionary"
        )
        return actual_properties

    def _report_content_properties(
        self, path: str, actual: set[str]
    ) -> None:
        if self.standalone or self.version == "2.0":
            return
        record = self._manifest_record_for_path(path)
        if not record or record["media-type"] != "application/xhtml+xml":
            return
        declared = set(record["properties"].split())
        early_properties = (
            {"scripted", "svg", "mathml"}
            if not self.fixed_layout
            else {"scripted"}
        )
        undeclared = sorted(
            prop
            for prop in early_properties
            if prop in actual and prop not in declared
        )
        if undeclared:
            self.report.add(
                "OPF-014",
                Location(path, 0, 0),
                ", ".join(undeclared),
            )
            self._reported_content_properties.setdefault(path, set()).update(
                undeclared
            )

    def _check_index_structure(self, index_element, path: str) -> None:
        if local_name(index_element.tag) not in {
            "body", "article", "aside", "nav", "section"
        }:
            self.report.add(
                "RSC-005",
                Location(path),
                'The "index" type is only allowed on "body" or sectioning '
                "elements.",
            )
        entry_lists = [
            child
            for child in index_element.iter()
            if "index-entry-list" in child.get(
                f"{{{EPUB_NS}}}type", ""
            ).split()
        ]
        groups = [
            child
            for child in index_element.iter()
            if "index-group" in child.get(
                f"{{{EPUB_NS}}}type", ""
            ).split()
        ]
        if len(entry_lists) != 1 and not groups:
            self.report.add(
                "RSC-005",
                Location(path),
                'An "index" must contain one and only one '
                '"index-entry-list" (possibly implied) OR one or more '
                '"index-group"s.',
            )
        for entry_list in entry_lists:
            if local_name(entry_list.tag) != "ul":
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'The "index-entry-list" type is only allowed on "ul" '
                    "elements.",
                )
            entries = [
                child
                for child in entry_list
                if "index-entry" in child.get(
                    f"{{{EPUB_NS}}}type", ""
                ).split()
            ]
            valid_entries = [
                entry for entry in entries
                if local_name(entry.tag) == "li"
            ]
            if not valid_entries:
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'At least one "index-entry" child.',
                )
            for entry in entries:
                if local_name(entry.tag) != "li":
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'The "index-entry" type is only allowed on "li" '
                        "elements.",
                    )
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'The "index-entry" type is only allowed on children '
                        'of (possibly-implied) "index-entry-list".',
                    )
                terms = [
                    child
                    for child in entry
                    if "index-term" in child.get(
                        f"{{{EPUB_NS}}}type", ""
                    ).split()
                ]
                if len(terms) != 1:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'An "index-entry" must have one and only one '
                        '"index-term" child.',
                    )
                entry_payloads = [
                    child
                    for child in entry
                    if set(
                        child.get(f"{{{EPUB_NS}}}type", "").split()
                    ) & {
                        "index-entry-list",
                        "index-locator-list",
                        "index-locator",
                        "index-locator-range",
                        "index-editor-note",
                        "index-xref-preferred",
                        "index-xref-related",
                    }
                ]
                if not entry_payloads:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'An "index-entry" must have at least one child with '
                        'the type "index-entry-list" or '
                        '"index-locator-list" or "index-locator", '
                        '"index-locator-range" or "index-editor-note" or '
                        '"index-xref-preferred" or "index-xref-related".',
                    )

    def _check_navigation_requirements(self) -> None:
        nav_types = self.report.metadata.get("navTypes", set())
        features = self.report.metadata.get("contentFeatures", set())
        edupub = (
            self.profile == "edupub"
            or "edupub" in self.report.metadata.get("dcTypes", set())
        )
        nav_is_data = any(
            "data-nav" in record["properties"].split()
            for record in self.manifest.values()
        )
        if edupub and self.report.metadata.get("edupubSections") != (
            self.report.metadata.get("edupubTocLinks", 0)
        ):
            self.report.add(
                "NAV-004",
                Location(self.report.metadata.get("nav", "")),
            )
        if not nav_is_data and not edupub:
            return
        if "pagebreak" in features and "page-list" not in nav_types:
            self.report.add("NAV-003", Location(self.opf_path))
            if not self.report.metadata.get("hasPaginationSource"):
                self.report.add("OPF-066", Location(self.opf_path))
        for feature, nav_type, message_id in (
            ("audio", "loa", "NAV-005"),
            ("figure", "loi", "NAV-006"),
            ("table", "lot", "NAV-007"),
            ("video", "lov", "NAV-008"),
        ):
            if feature in features and nav_type not in nav_types:
                self.report.add(
                    message_id, Location(self.report.metadata.get("nav", ""))
                )

    def _check_epub2_xhtml(self, path: str, data: bytes) -> None:
        doctype = _PUBLIC_DOCTYPE.search(data)
        if doctype is None:
            return
        actual = doctype.group(2).decode("ascii", "replace") if doctype else ""
        system = doctype.group(4).decode("ascii", "replace") if doctype else ""
        if (
            actual != "-//W3C//DTD XHTML 1.1//EN"
            or system != "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd"
        ):
            offset = doctype.end() if doctype else 0
            line, column = self._source_location(data, offset)
            self.report.add(
                "HTM-004",
                Location(path, line, column),
                actual,
                XHTML11_DOCTYPE,
            )
        for match in re.finditer(
            br"""<script\b(?=[^>]*\bid\s*=)[^>]*>""",
            data,
            re.IGNORECASE | re.DOTALL,
        ):
            line, column = self._source_location(data, match.end(), 1)
            self.report.add(
                "RSC-005",
                Location(path, line, column),
                'attribute "id" not allowed here; expected attribute "charset", '
                '"defer", "src" or "xml:space"',
            )

    @staticmethod
    def _source_location(data: bytes, offset: int, adjustment: int = 0) -> tuple[int, int]:
        prefix = data[:offset]
        line = prefix.count(b"\n") + 1
        column = len(prefix.rsplit(b"\n", 1)[-1]) + adjustment
        return line, column

    def _reference_location(
        self, path: str, data: bytes, attribute: str, value: str
    ) -> Location:
        attribute_bytes = attribute.encode("ascii", "ignore")
        value_bytes = re.escape(value.encode("utf-8"))
        match = re.search(
            attribute_bytes
            + br"\s*=\s*[\"']"
            + value_bytes
            + br"[\"']",
            data,
            re.IGNORECASE,
        )
        if match is None:
            return Location(path)
        end = data.find(b">", match.end())
        if end < 0:
            end = match.end()
        line, column = self._source_location(data, end, 2)
        return Location(path, line, column)

    @classmethod
    def _tag_location(cls, path: str, data: bytes, tag: str) -> Location:
        match = re.search(
            rb"<" + re.escape(tag.encode("ascii")) + rb"\b[^>]*>",
            data,
            re.IGNORECASE,
        )
        if match is None:
            return Location(path)
        line, column = cls._source_location(data, match.end() - 1, 2)
        return Location(path, line, column)

    @staticmethod
    def _invalid_url_href(value: str) -> bool:
        if "\\" in value or any(character.isspace() for character in value):
            return True
        return bool(re.search(r"%(?![0-9A-Fa-f]{2})", value))

    @staticmethod
    def _css_tokenize(text: str) -> list[tuple[str, str, int, int]]:
        tokens: list[tuple[str, str, int, int]] = []
        index = 0
        length = len(text)
        while index < length:
            start = index
            if text.startswith("/*", index):
                end = text.find("*/", index + 2)
                index = length if end < 0 else end + 2
                tokens.append(("comment", text[start:index], start, index))
                continue
            character = text[index]
            if character.isspace():
                index += 1
                while index < length and text[index].isspace():
                    index += 1
                tokens.append(("space", text[start:index], start, index))
                continue
            if character in {"'", '"'}:
                quote = character
                index += 1
                value: list[str] = []
                while index < length:
                    if text[index] == quote:
                        index += 1
                        break
                    if text[index] == "\\" and index + 1 < length:
                        value.append(text[index + 1])
                        index += 2
                    else:
                        value.append(text[index])
                        index += 1
                tokens.append(("string", "".join(value), start, index))
                continue
            if character == "@" and index + 1 < length:
                match = re.match(r"[-\w]+", text[index + 1 :])
                if match:
                    index += len(match.group(0)) + 1
                    tokens.append(("ident", text[start:index].lower(), start, index))
                    continue
            match = re.match(
                r"[-_A-Za-z\u0080-\uffff][-\w\u0080-\uffff]*",
                text[index:],
            )
            if match:
                index += len(match.group(0))
                tokens.append(("ident", text[start:index].lower(), start, index))
                continue
            index += 1
            tokens.append(("delim", character, start, index))
        return tokens

    @staticmethod
    def _css_code_mask(
        text: str, tokens: list[tuple[str, str, int, int]]
    ) -> str:
        masked = list(text)
        for kind, _, start, end in tokens:
            if kind in {"comment", "string"}:
                for index in range(start, end):
                    if masked[index] not in {"\r", "\n"}:
                        masked[index] = " "
        return "".join(masked)

    @staticmethod
    def _css_url_references(
        text: str,
        tokens: list[tuple[str, str, int, int]],
    ) -> list[tuple[int, str, int]]:
        visible = [
            token
            for token in tokens
            if token[0] not in {"space", "comment"}
        ]
        references: list[tuple[int, str, int]] = []
        index = 0
        while index + 1 < len(visible):
            kind, value, start, end = visible[index]
            if (
                kind != "ident"
                or value != "url"
                or visible[index + 1][1] != "("
            ):
                index += 1
                continue
            cursor = index + 2
            if cursor >= len(visible):
                references.append((start, "", end))
                break
            if visible[cursor][0] == "string":
                reference = visible[cursor][1]
                cursor += 1
                if cursor >= len(visible) or visible[cursor][1] != ")":
                    index += 1
                    continue
                references.append((start, reference.strip(), visible[cursor][3]))
                index = cursor + 1
                continue
            close = cursor
            depth = 0
            while close < len(visible):
                token = visible[close][1]
                if token == "(":
                    depth += 1
                elif token == ")":
                    if depth == 0:
                        break
                    depth -= 1
                close += 1
            if close >= len(visible):
                index += 1
                continue
            reference_start = visible[cursor][2]
            reference_end = visible[close][2]
            references.append(
                (
                    start,
                    text[reference_start:reference_end].strip(),
                    visible[close][3],
                )
            )
            index = close + 1
        return references

    @staticmethod
    def _css_import_references(
        tokens: list[tuple[str, str, int, int]],
        urls: list[tuple[int, str, int]],
    ) -> list[tuple[int, str, int]]:
        visible = [
            token
            for token in tokens
            if token[0] not in {"space", "comment"}
        ]
        url_by_start = {
            start: (reference, end) for start, reference, end in urls
        }
        references: list[tuple[int, str, int]] = []
        for index, (kind, value, start, _) in enumerate(visible):
            if (
                kind != "ident"
                or value != "@import"
                or index + 1 >= len(visible)
            ):
                continue
            next_token = visible[index + 1]
            if next_token[0] == "string":
                references.append((start, next_token[1], next_token[3]))
                continue
            if next_token[2] in url_by_start:
                reference, end = url_by_start[next_token[2]]
                references.append((start, reference, end))
        return references

    @staticmethod
    def _css_declaration_syntax_error(
        tokens: list[tuple[str, str, int, int]],
    ) -> tuple[int, str] | None:
        visible = [
            token
            for token in tokens
            if token[0] not in {"space", "comment"}
        ]
        frames: list[int] = []
        parenthesis_depth = 0
        bracket_depth = 0
        for index, (_, value, _, _) in enumerate(visible):
            if value == "(":
                parenthesis_depth += 1
            elif value == ")":
                parenthesis_depth = max(0, parenthesis_depth - 1)
            elif value == "[":
                bracket_depth += 1
            elif value == "]":
                bracket_depth = max(0, bracket_depth - 1)
            elif value == "{" and parenthesis_depth == bracket_depth == 0:
                frames.append(index + 1)
            elif (
                value in {";", "}"}
                and frames
                and parenthesis_depth == bracket_depth == 0
            ):
                segment = visible[frames[-1]:index]
                if segment and not any(item[1] == ":" for item in segment):
                    first = segment[0]
                    bad = segment[1][1] if len(segment) > 1 else value
                    return first[2], bad
                if value == "}":
                    frames.pop()
                    if frames:
                        frames[-1] = index + 1
                else:
                    frames[-1] = index + 1
        return None

    @staticmethod
    def _inline_style_location(
        path: str, data: bytes, style: str
    ) -> Location:
        encoded = re.escape(style.encode("utf-8"))
        match = re.search(
            br"""style\s*=\s*(['"])""" + encoded + br"""\1""",
            data,
            re.IGNORECASE,
        )
        if match is None:
            return Location(path)
        line = data[:match.start()].count(b"\n") + 1
        return Location(path, line, 1)

    @staticmethod
    def _element_ancestors(
        element: ET.Element,
        parents: dict[ET.Element, ET.Element],
    ):
        while element in parents:
            element = parents[element]
            yield element

    @classmethod
    def _invalid_url_reason(cls, value: str) -> str:
        if "\\" in value:
            return 'Backslash ("\\") used as path segment delimiter'
        if any(character.isspace() for character in value):
            try:
                has_scheme = bool(urlsplit(value).scheme)
            except ValueError:
                has_scheme = False
            if has_scheme:
                return (
                    "Invalid host: Illegal character in domain: space is not "
                    "allowed"
                )
            return (
                "Illegal character in path segment: space is not allowed"
            )
        match = re.search(r"%(?![0-9A-Fa-f]{2})", value)
        if "[" in value and "]" not in value:
            return "Invalid host: Unmatched '['"
        try:
            urlsplit(value)
        except ValueError:
            return "Invalid host: Invalid IPv6 address"
        token = match.group(0) if match else "%"
        return (
            f'Percentage ("{token}") is not followed by two hexadecimal digits'
        )

    @staticmethod
    def _normalize_url(value: str) -> str:
        value = value.replace("\\", "/").replace(" ", "%20")
        return re.sub(
            r"%(?![0-9A-Fa-f]{2})",
            "%25",
            value,
        )

    @staticmethod
    def _unquote_manifest_path(value: str) -> str:
        def decode(match: re.Match[str]) -> str:
            tokens = re.findall(
                r"%[0-9A-Fa-f]{2}",
                match.group(0),
            )
            output: list[str] = []
            buffer: list[int] = []
            original: list[str] = []

            def flush() -> None:
                if not buffer:
                    return
                try:
                    output.append(bytes(buffer).decode("utf-8"))
                except UnicodeDecodeError:
                    output.extend(original)
                buffer.clear()
                original.clear()

            for token in tokens:
                byte = int(token[1:], 16)
                if byte < 128 and chr(byte) in '"*:<>?\\|[]':
                    flush()
                    output.append(token)
                else:
                    buffer.append(byte)
                    original.append(token)
            flush()
            return "".join(output)

        return re.sub(r"(?:%[0-9A-Fa-f]{2})+", decode, value)

    def _check_viewport(self, path: str, content: str) -> None:
        if re.search(
            r"(?:^|,)\s*(?:width|height)\s*=\s*(?:,|$)",
            content,
        ):
            self.report.add("HTM-047", Location(path), content)
            return
        values: dict[str, list[str]] = {}
        for part in content.split(","):
            if "=" in part:
                key, value = part.split("=", 1)
                values.setdefault(key.strip(), []).append(value.strip())
        for dimension in ("width", "height"):
            if dimension not in values:
                if re.search(
                    rf"(?:^|[;,])\s*{dimension}\s*(?:[;,]|$)",
                    content,
                ):
                    self.report.add("HTM-057", Location(path), dimension)
                else:
                    self.report.add("HTM-056", Location(path), dimension)
            elif len(values[dimension]) > 1:
                self.report.add(
                    "HTM-059",
                    Location(path),
                    dimension,
                    ", ".join(f'"{value}"' for value in values[dimension]),
                )
            else:
                value = values[dimension][0]
                if value != f"device-{dimension}":
                    try:
                        if float(value) <= 0:
                            self.report.add("HTM-057", Location(path), dimension)
                    except ValueError:
                        self.report.add("HTM-057", Location(path), dimension)

    def _check_reference(
        self,
        source_path: str,
        reference: str,
        element: str,
        location: Location | None = None,
        nav_type: str | None = None,
        stylesheet: bool = False,
    ) -> None:
        location = location or Location(source_path)
        try:
            parsed = urlsplit(reference)
        except ValueError:
            self.report.add(
                "RSC-020",
                location,
                reference,
                self._invalid_url_reason(reference),
            )
            return
        if not reference:
            if element == "use":
                self._deferred_svg_usage.append((source_path, "RSC-015"))
            else:
                self.report.add("HTM-045", location)
            return
        if self.standalone:
            return
        if element == "a" and not reference.strip():
            return
        invalid_reference = self._invalid_url_href(reference)
        if invalid_reference:
            self.report.add(
                "RSC-020",
                location,
                reference,
                self._invalid_url_reason(reference),
            )
            if parsed.scheme:
                return
            reference = self._normalize_url(reference)
            try:
                parsed = urlsplit(reference)
            except ValueError:
                return
        if parsed.scheme and (
            any(character.isspace() for character in parsed.netloc)
            or any(character.isspace() for character in parsed.path)
        ):
            self.report.add(
                "RSC-020",
                location,
                reference,
                "Invalid host: Illegal character in domain: space is not allowed",
            )
            return
        if parsed.scheme in ("http", "https"):
            if element == "cite":
                return
            source_record = self._manifest_record_for_path(source_path)
            original_reference = reference
            reference = (
                reference + "/"
                if parsed.netloc and not parsed.path
                else reference
            )
            self.report.metadata.setdefault("referencedItems", {}).setdefault(
                source_path, []
            ).append(reference)
            if (
                source_record
                and "nav" in source_record["properties"].split()
            ):
                self.report.add(
                    "NAV-010",
                    location,
                    nav_type or "toc",
                    original_reference,
                )
                return
            if element == "a":
                return
            if element != "css":
                self._report_remote_reference(source_path)
            declared = any(
                record["href"].split("#", 1)[0] == reference.split("#", 1)[0]
                for record in self.manifest.values()
            )
            if not declared or not self._source_declares_remote(source_path):
                self.report.add(
                    "RSC-008" if element == "css" and self._source_declares_remote(source_path) else "RSC-006",
                    location,
                    reference,
                )
            return
        if parsed.scheme:
            if parsed.scheme == "data":
                if element in {"img", "embed"}:
                    self.report.add(
                        "RSC-032",
                        location,
                        reference,
                        "",
                    )
                elif element not in ("img", "source", "link", "audio", "video"):
                    self.report.add("RSC-029", location)
            elif parsed.scheme == "file":
                self.report.add("RSC-030", location, reference)
                if element != "a":
                    if element != "css":
                        self._report_remote_reference(source_path)
                    self.report.add("RSC-006", location, reference)
            elif element == "css" and self.version != "2.0":
                if parsed.scheme != "https":
                    self.report.add("RSC-031", location, reference)
                self.report.add("RSC-008", location, reference)
            elif element == "css":
                self.report.add("RSC-006", location, reference)
            elif element == "a" and parsed.scheme in {
                "mailto", "javascript", "tel"
            }:
                return
            elif parsed.scheme not in {
                "http", "https", "file", "data", "epubcfi"
            }:
                if element == "a":
                    self.report.add("HTM-025", location)
                else:
                    self._report_remote_reference(source_path)
                    self.report.add("RSC-006", location, reference)
            else:
                self.report.add("RSC-006", location, reference)
            return
        if parsed.query:
            self.report.add("RSC-033", Location(source_path), reference)
            if self._manifest_record_for_path(source_path) and "nav" in (
                self._manifest_record_for_path(source_path)
                or {}
            ).get("properties", "").split():
                self.report.add("RSC-033", Location(source_path), reference)
            return
        if parsed.path in {".", "./"} and not parsed.fragment:
            return
        try:
            encoded_path = parsed.path if invalid_reference else unquote(parsed.path)
            target = resolve_path(source_path, encoded_path) if parsed.path else source_path
        except ValueError:
            self.report.add("RSC-026", Location(source_path), reference)
            return
        if not self.source.exists(target):
            self.report.add("RSC-007", location, target)
            return
        target_record = self._manifest_record_for_path(target)
        if element == "use":
            if not parsed.fragment:
                self._deferred_svg_usage.append((source_path, "RSC-015"))
                return
            if (
                target_record
                and parsed.path
                and target_record["media-type"] != "image/svg+xml"
            ):
                self._deferred_svg_usage.append((source_path, "RSC-014"))
                return
        if (
            (
                stylesheet
                or element == "css"
            )
            and target_record
            and target_record["media-type"] == "text/css"
            and parsed.fragment
        ):
            self.report.add("RSC-013", location)
        if not (
            target_record
            and target_record["media-type"] == "text/css"
            and not stylesheet
            and element != "css"
        ):
            self.report.metadata.setdefault("referencedItems", {}).setdefault(
                source_path, []
            ).append(target)
        source_record = self._manifest_record_for_path(source_path)
        if (
            target != self.opf_path
            and not self._manifest_has_path(target)
            and target not in ("", source_path)
            and (
                not self._duplicate_manifest_ids
                or any(
                    item_id in self.spine_ids
                    for item_id in self._duplicate_manifest_ids
                )
            )
        ):
            if (
                source_record
                and "nav" in source_record["properties"].split()
                and not self._manifest_record_for_path(target)
                and self._spine_reference_error
                and not self._invalid_manifest_url
                and not self._duplicate_manifest_ids
            ):
                self.report.add("RSC-011", location)
            else:
                self.report.add("RSC-008", location, target)
        target_record = self._manifest_record_for_path(target)
        if (
            target_record
            and element == "a"
            and target_record["media-type"] in CONTENT_TYPES
            and target_record["id"] not in self.spine_ids
            and not (
                source_record
                and "nav" in source_record["properties"].split()
            )
        ):
            self.report.add("RSC-011", Location(source_path))
        if (
            (parsed.fragment or "#" in reference)
            and target_record
            and (
                (
                    target_record["media-type"].startswith("image/")
                    and target_record["media-type"] != "image/svg+xml"
                )
                or (
                    element in {"img", "image"}
                    and target_record["media-type"] != "image/svg+xml"
                )
            )
        ):
            if source_path not in self._deferred_rsc009:
                self._deferred_rsc009.append(source_path)
        if (
            source_record
            and "nav" in source_record["properties"].split()
            and target_record
            and target_record["id"] not in self.spine_ids
            and target_record["media-type"] in CONTENT_TYPES
        ):
            if target_record["path"] not in self._reported_unreferenced:
                self.report.add(
                    "OPF-097",
                    Location(target_record["path"]),
                    target_record["path"],
                )
                self._reported_unreferenced.add(target_record["path"])
            self.report.add("RSC-011", Location(source_path))
        if (
            target_record
        and element in (
            "img", "image", "object", "embed", "input", "source"
        )
            and not self._is_core_media_type(target_record["media-type"])
            and not self._fallback_id(target_record)
        ):
            self.report.add(
                "RSC-032",
                Location(source_path),
                target,
                target_record["media-type"],
            )
        if (
            target_record
            and not self._fallback_id(target_record)
            and target_record["media-type"] not in CONTENT_TYPES
            and element != "use"
            and element not in {
                "img", "image", "object", "embed", "audio", "video",
                "input", "source", "css",
            }
            and (
                target_record["media-type"].split("/", 1)[0]
                not in {"text", "application"}
                or (
                    source_path.lower().endswith(".ncx")
                    and target_record["media-type"]
                    not in {
                        "text/x-oeb1-document",
                        "application/x-dtbook+xml",
                    }
                )
                or (
                    source_record
                    and "nav" in source_record["properties"].split()
                    and target_record["media-type"] not in CONTENT_TYPES
                    and target_record["media-type"] != "text/html"
                )
                or (
                    element == "a"
                    and target_record["media-type"]
                    not in CONTENT_TYPES
                    and target_record["media-type"] != "text/html"
                )
            )
        ):
            if source_path not in self._deferred_rsc010:
                self._deferred_rsc010.append(source_path)
        if (
            parsed.fragment
            and not parsed.fragment.startswith("epubcfi(")
            and not (element == "css" and target == source_path)
            and element not in {"img", "image"}
            and not (
                element == "a"
                and target_record
                and target_record["id"] not in self.spine_ids
            )
            and self.source.exists(target)
        ):
            data = self.source.read(target) or b""
            fragment = unquote(parsed.fragment)
            try:
                is_xml = (
                    data.lstrip().startswith(b"<")
                    or target.endswith((".xhtml", ".html", ".svg", ".xml", ".opf"))
                )
                doc = (
                    parse_xml(data, target, self.report)
                    if is_xml and target not in self.xml_docs
                    else None
                )
                ids = self.fragment_ids.setdefault(target, set())
                if doc:
                    self.xml_docs[target] = doc
                    ids.update(
                        element.get("id")
                        for element in doc.root.iter()
                        if element.get("id")
                    )
                if is_xml and fragment not in ids and not re.fullmatch(
                    r"(svgView\(.+\)|xywh=.+)", fragment
                ):
                    self.report.add("RSC-012", Location(source_path))
            except (TypeError, ValueError):
                pass

    def _check_ncx(self, path: str, data: bytes) -> None:
        doc = parse_xml(data, path, self.report)
        if doc is None:
            return
        if namespace(doc.root.tag) != NCX_NS:
            self.report.add("RSC-005", Location(path), "root element is not NCX")
            return
        nav_maps = [
            element
            for element in doc.root
            if local_name(element.tag) == "navMap"
        ]
        if not nav_maps:
            self.report.add(
                "RSC-005",
                Location(path),
                'element "ncx" incomplete; missing required element "navMap"',
            )
        for nav_map in nav_maps:
            if not any(local_name(child.tag) == "navPoint" for child in nav_map):
                self.report.add(
                    "RSC-005",
                    Location(path),
                    'element "navMap" incomplete; missing required element "navPoint"',
                )
        ids: set[str] = set()
        for element in doc.root.iter():
            value = element.get("id")
            if value:
                if value in ids:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'The "id" attribute does not have a unique value',
                    )
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'The "id" attribute does not have a unique value',
                    )
                ids.add(value)
        for element in doc.root.iter():
            if local_name(element.tag) == "text" and not "".join(
                element.itertext()
            ).strip():
                self.report.add("NCX-006", Location(path))
        for element in doc.root.iter():
            if local_name(element.tag) == "meta" and element.get("name") == "dtb:uid":
                ncx_uid = element.get("content", "")
                opf_uid = str(self.report.metadata.get("identifier", ""))
                if ncx_uid.strip() != opf_uid.strip():
                    self.report.add("NCX-001", Location(path), ncx_uid, opf_uid)
                if ncx_uid != ncx_uid.strip():
                    self.report.add("NCX-004", Location(path))
                break
        for item in doc.root.iter():
            if local_name(item.tag) == "content" and item.get("src"):
                self._check_reference(path, item.get("src") or "", "content")

    def _check_search_key_map(self, path: str, data: bytes) -> None:
        doc = parse_xml(data, path, self.report)
        if doc is None:
            return
        for element in doc.root.iter():
            href = element.get("href")
            if href:
                record = self._manifest_record_for_reference(path, href)
                if record and record["id"] not in self.spine_ids:
                    self.report.add(
                        "RSC-021", Location(path), record["path"]
                    )
                self._check_reference(path, href, "search-key")

    def _check_smil(self, path: str, data: bytes) -> None:
        doc = parse_xml(data, path, self.report, fatal=True)
        if doc is None:
            return
        root = doc.root
        if local_name(root.tag) != "smil" or namespace(root.tag) != "http://www.w3.org/ns/SMIL":
            self.report.add("RSC-005", Location(path), "root element is not SMIL")
            return
        if root.get("version") is None:
            self.report.add(
                "RSC-005",
                Location(path),
                'element "smil" missing required attribute "version"',
            )
        previous_text: tuple[int, int] | None = None
        parent_tags = {
            child: parent
            for parent in root.iter()
            for child in parent
        }
        prior_texts: dict[object, int] = {}
        for element in root.iter():
            if local_name(element.tag) == "text":
                parent = parent_tags.get(element)
                if parent is not None and local_name(parent.tag) == "par":
                    prior_texts[parent] = prior_texts.get(parent, 0) + 1
                    if prior_texts[parent] > 1:
                        self.report.add(
                            "RSC-005",
                            Location(path),
                            'element "text" not allowed here; expected the '
                            'element end-tag or element "audio"',
                        )
                source = element.get("src", "")
                self._check_overlay_fragment(path, source)
                target = source.split("#", 1)[0]
                if target:
                    resolved = self._manifest_record_for_reference(path, target)
                    key = resolved["path"] if resolved else target
                    if (
                        resolved
                        and not resolved.get("media-overlay")
                        and key not in self._reported_overlay_missing
                    ):
                        self._deferred_overlay_missing.add(path)
                        self._reported_overlay_missing.add(key)
                    current_overlay = self._manifest_record_for_path(path)
                    if (
                        resolved
                        and resolved.get("media-overlay")
                        and resolved["media-overlay"] not in self.manifest
                        and current_overlay
                        and resolved["media-overlay"] != current_overlay["id"]
                    ):
                        self._deferred_overlay_mismatch.setdefault(key, path)
                    prior_overlay = self._overlay_targets.get(key)
                    if prior_overlay and prior_overlay != path:
                        conflict = (key, path)
                        if conflict not in self._reported_conflicting_overlays:
                            self.report.add("MED-011", Location(path))
                            self.report.add("MED-011", Location(path))
                            self._reported_conflicting_overlays.add(conflict)
                        else:
                            self.report.add("MED-011", Location(path))
                    if key not in self._overlay_targets:
                        self._overlay_targets[key] = path
                    self._overlay_content_targets.setdefault(
                        path, set()
                    ).add(key)
                    self.report.metadata.setdefault(
                        "referencedItems", {}
                    ).setdefault(path, []).append(key)
                    if resolved and resolved["id"] in self.spine_ids:
                        text_position = (
                            self.spine_ids.index(resolved["id"]),
                            self._fragment_position(resolved["path"], source),
                        )
                        if previous_text and text_position < previous_text:
                            self.report.add(
                                "MED-015",
                                Location(path),
                                resolved["path"]
                                + (
                                    f"#{urlsplit(source).fragment}"
                                    if urlsplit(source).fragment
                                    else ""
                                ),
                                (
                                    "document"
                                    if text_position[0] == previous_text[0]
                                    else "spine"
                                ),
                            )
                        previous_text = text_position
            if local_name(element.tag) == "body":
                allowed = {"par", "seq"}
                for child in element:
                    if local_name(child.tag) not in allowed:
                        self.report.add(
                            "RSC-005",
                            Location(path),
                            f'element "{local_name(child.tag)}" not allowed here; '
                            'expected element "par" or "seq"',
                        )
                if not any(local_name(child.tag) in allowed for child in element):
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'element "body" incomplete; expected element "par" or "seq"',
                    )
            if local_name(element.tag) == "seq":
                self._check_overlay_fragment(
                    path, element.get(f"{{{EPUB_NS}}}textref", "")
                )
                if element.get(f"{{{EPUB_NS}}}textref") is None:
                    self.report.add(
                        "RSC-005",
                        Location(path),
                        'element "seq" missing required attribute "ns:textref" '
                        '(with xmlns:ns="http://www.idpf.org/2007/ops")',
                    )
            if local_name(element.tag) == "audio":
                audio_source = element.get("src", "").split("#", 1)[0]
                if audio_source:
                    resolved_audio = self._manifest_record_for_reference(
                        path, audio_source
                    )
                    if resolved_audio:
                        self.report.metadata.setdefault(
                            "referencedItems", {}
                        ).setdefault(path, []).append(resolved_audio["path"])
                        if not resolved_audio["media-type"].startswith(
                            "audio/"
                        ):
                            self.report.add(
                                "MED-005",
                                Location(path),
                                resolved_audio["path"],
                                resolved_audio["media-type"],
                            )
                begin_seconds = self._smil_seconds(element.get("clipBegin"))
                end_seconds = self._smil_seconds(element.get("clipEnd"))
                if begin_seconds is not None and end_seconds is not None:
                    if begin_seconds > end_seconds:
                        self.report.add("MED-008", Location(path))
                    elif begin_seconds == end_seconds:
                        self.report.add("MED-009", Location(path))
                source = element.get("src", "")
                if "#" in source:
                    self.report.add(
                        "MED-014",
                        Location(path),
                        source.split("#", 1)[1],
                    )

    def _check_overlay_fragment(self, path: str, reference: str) -> None:
        parsed = urlsplit(reference)
        if not parsed.fragment:
            return
        target = self._manifest_record_for_reference(path, reference)
        fragment = parsed.fragment
        is_svg = bool(
            target and target["media-type"] == "image/svg+xml"
        )
        if is_svg:
            if not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_.:-]*|svgView\(.+\)|xywh=.+",
                fragment,
            ):
                self._deferred_overlay_fragments.append(
                    (path, "MED-018", (fragment,))
                )
        elif not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]*", fragment):
            self._deferred_overlay_fragments.append(
                (path, "MED-017", (fragment,))
            )
        target_path = target["path"] if target else ""
        target_data = self.source.read(target_path) if target_path else None
        fragment_exists = False
        if target_data:
            try:
                target_doc = parse_xml(target_data, target_path, Report(""))
                fragment_exists = bool(
                    target_doc
                    and any(
                        element.get("id") == fragment
                        for element in target_doc.root.iter()
                    )
                )
            except (TypeError, ValueError):
                fragment_exists = False
        if not fragment_exists and (
            is_svg or not fragment.startswith("epubcfi(")
        ):
            self._deferred_overlay_fragments.append(
                (path, "RSC-012", ())
            )

    @staticmethod
    def _smil_seconds(value: str | None) -> float | None:
        if value is None:
            return None
        match = re.fullmatch(
            r"\s*(\d+(?:\.\d+)?)(h|min|s|ms)?\s*",
            value,
        )
        if match is not None:
            number = float(match.group(1))
            return number * {
                "h": 3600,
                "min": 60,
                "s": 1,
                "ms": 0.001,
            }[match.group(2) or "s"]
        full_clock = re.fullmatch(
            r"\s*(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)\s*",
            value,
        )
        if full_clock:
            return (
                int(full_clock.group(1)) * 3600
                + int(full_clock.group(2)) * 60
                + float(full_clock.group(3))
            )
        partial_clock = re.fullmatch(
            r"\s*([0-5]?\d):([0-5]\d(?:\.\d+)?)\s*",
            value,
        )
        if partial_clock:
            return int(partial_clock.group(1)) * 60 + float(
                partial_clock.group(2)
            )
        return None

    def _fragment_position(self, path: str, reference: str) -> int:
        fragment = urlsplit(reference).fragment
        if not fragment:
            return 0
        if path not in self.xml_docs:
            data = self.source.read(path)
            if data is None:
                return 0
            self.xml_docs[path] = parse_xml(
                data, path, self.report
            )
        doc = self.xml_docs.get(path)
        if doc is None:
            return 0
        root = doc.root
        for index, element in enumerate(root.iter()):
            if element.get("id") == unquote(fragment):
                return index
        return 0

    def _check_guide(self, guide, path: str) -> None:
        if guide is None:
            return
        data = self.source.read(path) or b""
        for reference in guide:
            if local_name(reference.tag) != "reference":
                continue
            href = reference.get("href", "")
            if not href:
                continue
            try:
                parsed_href = urlsplit(href)
            except ValueError:
                location = self._reference_location(path, data, "href", href)
                self.report.add(
                    "RSC-005",
                    location,
                    'value of attribute "href" is invalid; must be a URI',
                )
                self.report.add(
                    "RSC-020",
                    location,
                    href,
                    self._invalid_url_reason(href),
                )
                continue
            try:
                target = resolve_path(path, unquote(parsed_href.path))
            except ValueError:
                self.report.add("RSC-026", Location(path), href)
                continue
            record = self._manifest_record_for_reference(path, href)
            if record is None:
                display_target = target
                if parsed_href.fragment:
                    display_target += "#" + parsed_href.fragment
                self.report.add("OPF-031", Location(path), display_target)
                if target == self.opf_path:
                    self.report.add(
                        "RSC-032",
                        Location(path),
                        target,
                        "application/oebps-package+xml",
                    )
            elif record["media-type"] not in CONTENT_TYPES:
                self.report.add("OPF-032", Location(path), target)
            if not self.source.exists(target):
                self.report.add("RSC-007", Location(path), target)

    def _check_css(self, path: str, data: bytes) -> None:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            self.report.add("CSS-003", Location(path))
            return
        declared_charset = re.match(
            br"""(?:\xef\xbb\xbf)?\s*@charset\s+["']([^"']+)["']\s*;""",
            data,
            re.IGNORECASE,
        )
        if (
            declared_charset
            and declared_charset.group(1).decode("ascii", "replace")
            .lower()
            .replace("_", "-")
            not in {"utf-8", "utf8"}
        ):
            charset = declared_charset.group(1).decode("ascii", "replace").lower()
            if charset.startswith("utf-16"):
                self.report.add("CSS-003", Location(path), charset)
            else:
                self.report.add("CSS-004", Location(path), charset)
            return
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self.report.add("CSS-004", Location(path), "non-UTF-8")
            return
        charset = re.match(
            r"\s*@charset\s+(['\"])([^'\"]+)\1\s*;",
            text,
            flags=re.IGNORECASE,
        )
        if charset:
            encoding = charset.group(2).lower()
            if encoding != "utf-8":
                if encoding.startswith("utf-16"):
                    self.report.add("CSS-003", Location(path), encoding)
                else:
                    self.report.add("CSS-004", Location(path), encoding)
                return
        tokens = self._css_tokenize(text)
        syntax_text = self._css_code_mask(text, tokens)
        significant_syntax = syntax_text.strip()
        if syntax_text.count("{") != syntax_text.count("}"):
            self.report.add(
                "CSS-008",
                Location(path),
                "Premature end of grammar (expecting: '}')",
            )
        elif (
            significant_syntax
            and "{" not in significant_syntax
            and not significant_syntax.startswith("@")
        ):
            self.report.add(
                "CSS-008",
                Location(path),
                "Premature end of grammar (expecting: '{')",
            )
        syntax_error = self._css_declaration_syntax_error(tokens)
        if syntax_error is not None:
            start, bad_token = syntax_error
            line, column = self._css_match_location(text, start)
            self.report.add(
                "CSS-008",
                Location(path, line, column),
                f'Token "{bad_token}" not allowed here, expecting :',
            )
        url_references = self._css_url_references(text, tokens)
        namespace_ranges: list[tuple[int, int]] = []
        visible_tokens = [
            token
            for token in tokens
            if token[0] not in {"space", "comment"}
        ]
        for index, token in enumerate(visible_tokens):
            if token[0] != "ident" or token[1] != "@namespace":
                continue
            end = next(
                (
                    candidate[3]
                    for candidate in visible_tokens[index + 1 :]
                    if candidate[1] == ";"
                ),
                len(text),
            )
            namespace_ranges.append((token[2], end))
        url_references = [
            reference
            for reference in url_references
            if not any(
                start <= reference[0] < end
                for start, end in namespace_ranges
            )
        ]
        unquoted_empty_urls = [
            (start, end)
            for start, reference, end in url_references
            if not reference
            and re.fullmatch(
                r"url\(\s*\)", text[start:end], flags=re.IGNORECASE
            )
        ]
        if unquoted_empty_urls:
            start, end = unquoted_empty_urls[0]
            self.report.add(
                "CSS-008",
                Location(path, *self._css_match_location(text, len(text))),
                "Premature end of file",
            )
            self.report.add(
                "CSS-008",
                Location(path, *self._css_match_location(text, start)),
                "Premature end of grammar (expecting: ';' or '}')",
            )
        import_references = self._css_import_references(
            tokens, url_references
        )
        for start, reference, _ in import_references:
            line, column = self._css_match_location(
                text,
                start + len("@import "),
            )
            self._check_reference(
                path,
                reference,
                "css",
                Location(path, line, column),
            )
        remote_references = [
            reference for _, reference, _ in url_references
        ] + [reference for _, reference, _ in import_references]
        remote = False
        for reference in remote_references:
            try:
                parsed_reference = urlsplit(reference)
            except ValueError:
                continue
            if (
                parsed_reference.scheme not in ("", "data", "file")
                or parsed_reference.netloc
            ):
                remote = True
                break
        record = self._manifest_record_for_path(path)
        if remote:
            self.report.metadata.setdefault("actualProperties", {}).setdefault(
                path, set()
            ).add("remote-resources")
        declared = bool(
            record and self._record_has_property(record, "remote-resources")
        )
        if remote and not declared:
            self.report.add("OPF-014", Location(path, 0, 0), "remote-resources")
        for start, reference, end in url_references:
            if not reference:
                continue
            if any(
                import_start <= start and end <= import_end
                for import_start, _, import_end in import_references
            ):
                continue
            declaration_start = max(
                syntax_text.rfind("{", 0, start),
                syntax_text.rfind(";", 0, start),
            ) + 1
            declaration_start += len(
                syntax_text[declaration_start:start]
            ) - len(syntax_text[declaration_start:start].lstrip())
            line, column = self._css_match_location(text, declaration_start)
            reference_location = Location(path, line, column)
            self._check_reference(
                path,
                reference,
                "css",
                reference_location,
            )
        for start, reference, end in url_references:
            if reference or not re.fullmatch(
                r"""url\(\s*(['"])\s*\1\s*\)""",
                text[start:end],
                flags=re.IGNORECASE,
            ):
                continue
            self.report.metadata.setdefault(
                "deferredCssErrors", []
            ).append(
                (
                    path,
                    text.count("\n", 0, start) + 1,
                    "CSS-002",
                )
            )
        overlay_properties = self.report.metadata.get(
            "mediaOverlayClassProperties", set()
        )
        for match in re.finditer(
            r"(?<![\w-])\.-epub-media-overlay-(active|playing)\b",
            syntax_text,
        ):
            package_property = (
                "media:active-class"
                if match.group(1) == "active"
                else "media:playback-active-class"
            )
            if package_property not in overlay_properties:
                line, column = self._css_match_location(syntax_text, match.start())
                self.report.add(
                    "CSS-029",
                    Location(path, line, column),
                    f"-epub-media-overlay-{match.group(1)}",
                    package_property,
                )
        property_text = syntax_text
        for prop_match in re.finditer(r"([\w-]+)\s*:", property_text):
            prop = prop_match.group(1)
            if prop in ("position"):
                if re.search(r"position\s*:\s*fixed", property_text):
                    self.report.add("CSS-006", Location(path))
            if prop in {"direction", "unicode-bidi"}:
                line, column = self._css_match_location(
                    property_text, prop_match.start(1)
                )
                self.report.add(
                    "CSS-001", Location(path, line, column), prop
                )
        font_faces = list(
            re.finditer(
                r"@font-face\s*\{(.*?)\}",
                property_text,
                re.IGNORECASE | re.DOTALL,
            )
        )
        has_font_face_declarations = any(
            font_face.group(1).strip() for font_face in font_faces
        )
        if has_font_face_declarations:
            self.report.add("CSS_028", Location(path))
        for font_face in font_faces:
            for start, reference, end in url_references:
                if not (
                    font_face.start(1) <= start
                    and end <= font_face.end(1)
                ):
                    continue
                record = self._manifest_record_for_reference(path, reference)
                if (
                    record
                    and record["media-type"]
                    not in {
                        "application/font-sfnt",
                        "font/ttf",
                        "font/otf",
                        "font/woff",
                        "font/woff2",
                        "application/vnd.ms-opentype",
                    }
                ):
                    line, column = self._css_match_location(
                        text, start
                    )
                    self.report.add(
                        "CSS-007",
                        Location(path, line, column),
                        (
                            reference
                            if self._url_scheme(reference)
                            else record["path"]
                        ),
                        record["media-type"],
                    )
        if has_font_face_declarations:
            self.report.add("CSS_028", Location(path))
        for font_face in font_faces:
            if not font_face.group(1).strip():
                line, column = self._css_match_location(
                    property_text, font_face.start()
                )
                self.report.metadata.setdefault(
                    "deferredCssWarnings", []
                ).append((path, "CSS-019", (), line, column))

    def _check_image(self, path: str, data: bytes, declared_type: str) -> None:
        detected = None
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            detected = "image/png"
        elif data.startswith((b"\xff\xd8\xff",)):
            detected = "image/jpeg"
        elif data.startswith((b"GIF87a", b"GIF89a")):
            detected = "image/gif"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            detected = "image/webp"
        if (
            detected
            and declared_type in {"image/png", "image/jpeg", "image/gif", "image/webp"}
            and declared_type != detected
        ):
            self.report.add("OPF-029", Location(path), path, declared_type)
        if detected and not self._valid_image_structure(data, detected):
            self.report.add("PKG-021", Location(path))
        if detected:
            extension = Path(path).suffix.lstrip(".")
            accepted_extensions = {
                "image/jpeg": {"jpg", "jpeg"},
                "image/png": {"png"},
                "image/gif": {"gif"},
                "image/webp": {"webp"},
            }
            known_extensions = {
                extension
                for extensions in accepted_extensions.values()
                for extension in extensions
            }
            if (
                extension.lower() in known_extensions
                and extension.lower()
                not in accepted_extensions.get(detected, set())
            ):
                format_name = detected.split("/", 1)[1]
                if format_name == "jpeg":
                    format_name = "JPEG"
                self.report.add(
                    "PKG-022",
                    Location(path),
                    format_name,
                    extension,
                )
        elif detected is None and declared_type in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
            if data.lstrip().startswith(b"<") or b"DOCTYPE" in data[:500]:
                self.report.add("OPF-029", Location(path), path, declared_type)
            else:
                self.report.add("MED-004", Location(path))
            self.report.add("PKG-021", Location(path))

    @staticmethod
    def _valid_image_structure(data: bytes, media_type: str) -> bool:
        if media_type == "image/png":
            return (
                len(data) >= 33
                and data[12:16] == b"IHDR"
                and b"IEND" in data
            )
        if media_type == "image/jpeg":
            return len(data) > 4 and data.rstrip().endswith(b"\xff\xd9")
        if media_type == "image/gif":
            return len(data) > 13
        if media_type == "image/webp":
            return len(data) >= 12
        return False

    def _check_unmanifested(self) -> None:
        ignored = {
            "mimetype",
            "META-INF/container.xml",
            *self.rootfile_paths,
        }
        for name in self.source.names:
            if name.endswith("/"):
                continue
            if name in ignored:
                data = self.source.read(name)
                if data is not None and not any(
                    item["fileName"] == name for item in self.report.items
                ):
                    self.report.items.append(
                        self._item_report(
                            f"ePubCheck.NoManifestRef:{name}",
                            name,
                            None,
                            data,
                        )
                    )
                continue
            if name.startswith("META-INF/"):
                continue
            if not self._manifest_has_path(name) and not any(
                link["path"] == name for link in self._metadata_links
            ):
                self._report_unmanifested_item(name)

        for path, media_type in self.report.metadata.get(
            "deferredSpineMedia", []
        ):
            self.report.add("OPF-042", Location(path), media_type)
        for path, fallback in self.report.metadata.get(
            "deferredFallbackStyles", []
        ):
            self.report.add("OPF-041", Location(path), fallback)

        references = self.report.metadata.get("referencedItems", {})
        for item in self.report.items:
            item["referencedItems"] = sorted(
                set(references.get(item["fileName"], []))
            )
        non_nav_references: set[str] = set()
        for record in self._records():
            overlay_id = record["media-overlay"]
            if overlay_id and overlay_id in self.manifest:
                non_nav_references.add(self.manifest[overlay_id]["path"])
        for source, targets in references.items():
            source_records = [
                record
                for record in self._records()
                if record["path"] == source
            ]
            if not any(
                "nav" in record["properties"].split()
                for record in source_records
            ):
                if not any(
                    record["media-type"] == "application/smil+xml"
                    for record in source_records
                ):
                    non_nav_references.update(targets)
        for record in self.manifest.values():
            if (
                record["id"] in self.spine_ids
                or "nav" in record["properties"].split()
                or record["media-type"] == "application/x-dtbncx+xml"
                or (
                    self.version == "2.0"
                    and record["media-type"] in {
                        "text/css", "text/x-oeb1-css"
                    }
                )
                or record["media-type"].startswith(("audio/", "video/"))
                or record["path"] in non_nav_references
                or record["path"] in self._reported_unreferenced
            ):
                continue
            self.report.add("OPF-097", Location(record["path"]), record["path"])
        for item_id in self.spine_ids:
            record = self.manifest.get(item_id)
            if record and "data-nav" in record["properties"].split():
                self.report.add("OPF-077", Location(record["path"]))
        nonlinear = [
            record
            for item_id, record in self.manifest.items()
            if item_id in self.spine_linearity
            and not self.spine_linearity[item_id]
        ]
        reachable = set()
        for targets in references.values():
            reachable.update(targets)
        for record in nonlinear:
            if record["path"] not in reachable:
                has_scripts = any(
                    "scripted" in properties
                    for properties in self.report.metadata.get(
                        "actualProperties", {}
                    ).values()
                )
                self.report.add(
                    "OPF-096b" if has_scripts else "OPF-096",
                    Location(self.opf_path),
                    record["path"],
                )
        for target in self.report.metadata.get("metadataLinkConflicts", []):
            self.report.add("OPF-067", Location(self.opf_path), target)
        for record in self.manifest.values():
            overlay_id = record.get("media-overlay", "")
            if not overlay_id:
                continue
            overlay = self.manifest.get(overlay_id)
            if (
                overlay
                and record["path"]
                not in self._overlay_content_targets.get(overlay["path"], set())
            ):
                self.report.add("MED-013", Location(record["path"]))
        for overlay_path in sorted(self._deferred_overlay_missing):
            self.report.add("MED-010", Location(overlay_path))
        for overlay_path, message_id, arguments in self._deferred_overlay_fragments:
            self.report.add(message_id, Location(overlay_path), *arguments)
        for path, message_id, arguments, line, column in self.report.metadata.get(
            "deferredCssWarnings", []
        ):
            self.report.add(
                message_id, Location(path, line, column), *arguments
            )
        for path, line, message_id in self.report.metadata.get(
            "deferredCssErrors", []
        ):
            self.report.add(message_id, Location(path, line, 1))

    @staticmethod
    def _css_match_location(text: str, offset: int) -> tuple[int, int]:
        prefix = text[:offset]
        return (
            prefix.count("\n") + 1,
            len(prefix.rsplit("\n", 1)[-1]) + 1,
        )

    def _report_unmanifested(self) -> None:
        ignored = {
            "mimetype",
            "META-INF/container.xml",
            *self.rootfile_paths,
        }
        for name in self.source.names:
            if (
                name.endswith("/")
                or name.startswith("META-INF/")
                or name in ignored
                or self._manifest_has_path(name)
                or any(link["path"] == name for link in self._metadata_links)
            ):
                continue
            self._report_unmanifested_item(name)

    def _report_unmanifested_item(self, name: str) -> None:
        if name in self._reported_unmanifested:
            return
        self.report.add("OPF-003", Location(name), quote(name, safe="/"))
        self._reported_unmanifested.add(name)

    def _check_encryption(self) -> None:
        data = self.source.read("META-INF/encryption.xml")
        if data is None:
            return
        path = "META-INF/encryption.xml"
        doc = parse_xml(data, path, self.report, fatal=True)
        if doc is None:
            return
        root = doc.root
        if root.tag != f"{{{CONTAINER_NS}}}encryption":
            self.report.add(
                "RSC-005",
                self._xml_element_location(data, path, local_name(root.tag)),
                f'element "{local_name(root.tag)}" not allowed here; expected '
                'element "encryption" '
                '(with xmlns="urn:oasis:names:tc:opendocument:xmlns:container")',
            )
            return
        encrypted_items = list(root)
        if not encrypted_items:
            self.report.add(
                "RSC-005",
                self._xml_element_location(
                    data, path, "encryption", closing=True
                ),
                'element "encryption" incomplete; expected element '
                '"enc:EncryptedData" or "enc:EncryptedKey"',
            )
            return
        for encrypted in encrypted_items:
            if encrypted.tag not in {
                f"{{{XMLENC_NS}}}EncryptedData",
                f"{{{XMLENC_NS}}}EncryptedKey",
            }:
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, local_name(encrypted.tag)
                    ),
                    f'element "{local_name(encrypted.tag)}" not allowed here; '
                    'expected element "enc:EncryptedData" or "enc:EncryptedKey"',
                )
                continue
            label = (
                "EncryptedData"
                if encrypted.tag == f"{{{XMLENC_NS}}}EncryptedData"
                else "EncryptedKey"
            )
            child_names = {
                f"{{{XMLENC_NS}}}EncryptionMethod",
                f"{{http://www.w3.org/2000/09/xmldsig#}}KeyInfo",
                f"{{{XMLENC_NS}}}CipherData",
                f"{{{XMLENC_NS}}}EncryptionProperties",
            }
            cipher_data = encrypted.find(f"{{{XMLENC_NS}}}CipherData")
            for child in encrypted:
                if child.tag in child_names:
                    continue
                if cipher_data is None:
                    expected = 'element "ds:KeyInfo" or "enc:CipherData"'
                else:
                    expected = (
                        'the element end-tag or element '
                        '"enc:EncryptionProperties"'
                    )
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, local_name(child.tag)
                    ),
                    f'element "{local_name(child.tag)}" not allowed here; '
                    f"expected {expected}",
                )
            if cipher_data is None:
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, label, closing=True
                    ),
                    f'element "enc:{label}" incomplete; missing required '
                    'element "enc:CipherData"',
                )
                continue
            method = encrypted.find(f"{{{XMLENC_NS}}}EncryptionMethod")
            if method is not None and method.get("Algorithm") is None:
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, "EncryptionMethod"
                    ),
                    'element "enc:EncryptionMethod" missing required attribute '
                    '"Algorithm"',
                )
            cipher_items = list(cipher_data)
            if not cipher_items:
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, "CipherData", closing=True
                    ),
                    'element "enc:CipherData" incomplete; expected element '
                    '"enc:CipherReference" or "enc:CipherValue"',
                )
                continue
            if len(cipher_items) > 1:
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data,
                        path,
                        local_name(cipher_items[1].tag),
                    ),
                    f'element "enc:{local_name(cipher_items[1].tag)}" not '
                    "allowed here; expected the element end-tag",
                )
            cipher = cipher_items[0]
            if cipher.tag == f"{{{XMLENC_NS}}}CipherValue":
                continue
            if cipher.tag != f"{{{XMLENC_NS}}}CipherReference":
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, local_name(cipher.tag)
                    ),
                    f'element "{local_name(cipher.tag)}" not allowed here; '
                    'expected element "enc:CipherReference" or '
                    '"enc:CipherValue"',
                )
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, "CipherData", closing=True
                    ),
                    'element "enc:CipherData" incomplete; expected element '
                    '"enc:CipherReference" or "enc:CipherValue"',
                )
                continue
            reference = cipher.get("URI")
            if reference is None:
                self.report.add(
                    "RSC-005",
                    self._xml_element_location(
                        data, path, "CipherReference"
                    ),
                    'element "enc:CipherReference" missing required attribute '
                    '"URI"',
                )
                continue
            if not self.source.exists(reference):
                self.report.add(
                    "RSC-007",
                    self._xml_element_location(
                        data, path, "CipherReference"
                    ),
                    reference,
                )
                continue
            self.report.metadata["hasEncryption"] = True
            record = self._manifest_record_for_path(reference)
            algorithm = method.get("Algorithm") if method is not None else ""
            if algorithm == "http://www.idpf.org/2008/embedding" and record:
                if not record["media-type"].startswith(
                    (
                        "font/",
                        "application/font-",
                        "application/vnd.ms-opentype",
                    )
                ):
                    self.report.add(
                        "RSC-004",
                        Location(record["path"]),
                        record["path"],
                    )
                    self.report.add(
                        "PKG-026",
                        Location(record["path"]),
                        record["media-type"],
                        self.opf_path,
                    )
            elif algorithm != "http://ns.adobe.com/pdf/enc#RC":
                entry = self.source.entry(reference)
                if entry is not None:
                    entry.encrypted = True

    def _item_report(
        self,
        item_id: str,
        path: str,
        media_type: str | None,
        data: bytes,
    ) -> dict[str, object]:
        entry = self.source.entry(path)
        assert entry is not None
        return {
            "id": item_id,
            "fileName": path,
            "media_type": media_type,
            "compressedSize": entry.compressed_size,
            "uncompressedSize": len(data),
            "compressionMethod": entry.compression,
            "checkSum": self._checksum(data),
            "isSpineItem": False,
            "spineIndex": None,
            "isLinear": False,
            "isFixedFormat": None,
            "isScripted": False,
            "renditionLayout": None,
            "renditionOrientation": None,
            "renditionSpread": None,
            "referencedItems": [],
        }

    @staticmethod
    def _checksum(data: bytes) -> str:
        # EPUBCheck 5.4.0's report formatter omits leading zero nibbles.
        return "".join(f"{byte:x}" for byte in hashlib.sha256(data).digest())

    def _has_remote_resources_declaration(self) -> bool:
        return any(self._record_has_property(record, "remote-resources") for record in self._records())

    def _source_declares_remote(self, source_path: str) -> bool:
        return any(
            self._record_has_property(record, "remote-resources")
            for record in self._records()
            if record["path"] == source_path
        )

    def _manifest_record_for_reference(
        self, source_path: str, reference: str
    ) -> dict[str, str] | None:
        try:
            parsed = urlsplit(reference)
        except ValueError:
            return None
        if parsed.scheme:
            return next(
                (record for record in self.manifest.values() if record["href"] == reference),
                None,
            )
        try:
            target = resolve_path(source_path, unquote(parsed.path))
        except ValueError:
            return None
        return self._manifest_record_for_path(target)

    def _manifest_record_for_path(self, path: str) -> dict[str, str] | None:
        return next(
            (
                record
                for record in self.manifest_paths.get(path, [])
                if record["id"] not in self._duplicate_manifest_ids
            ),
            None,
        )

    def _manifest_has_path(self, path: str) -> bool:
        return any(
            record["id"] not in self._duplicate_manifest_ids
            for record in self.manifest_paths.get(path, [])
        )

    @staticmethod
    def _url_scheme(value: str) -> str:
        try:
            return urlsplit(value).scheme
        except ValueError:
            return ""

    def _records(self) -> list[dict[str, str]]:
        return [
            record
            for records in self.manifest_paths.values()
            for record in records
        ]

    @staticmethod
    def _record_has_property(record: dict[str, str], prop: str) -> bool:
        return prop in record["properties"].split()

    def _report_remote_reference(self, source_path: str) -> None:
        record = self._manifest_record_for_path(source_path)
        if (
            record
            and not self._record_has_property(record, "remote-resources")
            and source_path not in self._reported_remote_properties
        ):
            self.report.add(
                "OPF-014",
                Location(source_path, 0, 0),
                "remote-resources",
            )
            self._reported_remote_properties.add(source_path)

    def _foreign_reference(self, source_path: str, reference: str) -> bool:
        record = self._manifest_record_for_reference(source_path, reference)
        return bool(record and not self._is_core_media_type(record["media-type"]))

    @staticmethod
    def _is_core_media_type(media_type: str) -> bool:
        return media_type.split(";", 1)[0].strip().lower() in CORE_MEDIA

    def _check_fallback_cycle(self, item_id: str, path: str) -> None:
        self._fallback_targets(item_id, path)

    def _fallback_targets(self, item_id: str, path: str) -> list[str]:
        seen: set[str] = set()
        targets: list[str] = []
        current = item_id
        while current in self.manifest:
            if current in seen:
                cycle = frozenset(seen)
                if cycle not in self._reported_fallback_cycles:
                    self.report.add("OPF-045", Location(path))
                    self._reported_fallback_cycles.add(cycle)
                return targets
            seen.add(current)
            fallback = self._fallback_id(self.manifest[current])
            if not fallback or fallback not in self.manifest:
                return targets
            targets.append(fallback)
            current = fallback
        return targets

    def _check_manifest_properties(self) -> None:
        actual_by_path = self.report.metadata.get("actualProperties", {})
        for record in self.manifest.values():
            if record["media-type"] != "application/xhtml+xml":
                continue
            if self.version == "2.0":
                continue
            declared = set(record["properties"].split())
            actual = set(actual_by_path.get(record["path"], set()))
            undeclared = sorted(
                prop
                for prop in (
                    "scripted",
                    "svg",
                    "mathml",
                    "remote-resources",
                )
                if (
                    prop in actual
                    and prop not in declared
                    and prop not in self._reported_content_properties.get(
                        record["path"], set()
                    )
                )
                and (
                    prop != "remote-resources"
                    or record["path"] not in self._reported_remote_properties
                )
            )
            unused = sorted(
                prop
                for prop in ("scripted", "svg", "mathml", "dictionary")
                if prop in declared and prop not in actual
            )
            if undeclared:
                self.report.add(
                    "OPF-014",
                    Location(record["path"], 0, 0),
                    ", ".join(undeclared),
                )
            if (
                "remote-resources" in declared
                and "remote-resources" not in actual
                and not urlsplit(record["path"]).scheme
            ):
                self.report.add(
                    "OPF-018b"
                    if "scripted" in actual or "scripted" in declared
                    else "OPF-018",
                    Location(record["path"]),
                )
            if unused:
                self.report.add(
                    "OPF-015",
                    Location(record["path"]),
                    ", ".join(unused),
                )

