import json
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from epubchecker.checker import check
from epubchecker.cli import _apply_custom
from epubchecker.diagnostic import Report
from epubchecker.reports import report_json, report_xml


CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""

PACKAGE = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="book-id">urn:uuid:12345678-1234-1234-1234-123456789abc</dc:identifier>
    <dc:title>Test</dc:title>
    <dc:language>en</dc:language>
    <meta property="dcterms:modified">2025-01-01T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="chapter"/></spine>
</package>"""

XHTML = """<?xml version="1.0"?>
<html xmlns="http://www.w3.org/1999/xhtml" lang="en">
<head><title>Test</title></head><body><h1>Test</h1></body></html>"""

NAV = """<?xml version="1.0"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>Navigation</title></head>
<body><nav epub:type="toc"><ol><li><a href="chapter.xhtml">Chapter</a></li></ol></nav></body>
</html>"""


def create_epub(path: Path, include_mimetype: bool = True) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        if include_mimetype:
            archive.writestr(
                "mimetype",
                "application/epub+zip",
                compress_type=zipfile.ZIP_STORED,
            )
        for name, data in (
            ("META-INF/container.xml", CONTAINER),
            ("EPUB/package.opf", PACKAGE),
            ("EPUB/nav.xhtml", NAV),
            ("EPUB/chapter.xhtml", XHTML),
        ):
            archive.writestr(name, data)


class CheckerTests(unittest.TestCase):
    def test_custom_message_io_error_uses_chk_007(self) -> None:
        report = Report("book.epub")
        with patch("pathlib.Path.read_text", side_effect=OSError("read failed")):
            _apply_custom("messages.txt", report)
        self.assertEqual(
            [(item.message_id, item.arguments) for item in report.diagnostics],
            [("CHK-007", ("messages.txt", "read failed"))],
        )

    def test_custom_usage_override_is_promoted_to_error(self) -> None:
        report = Report("book.epub")
        report.add("CSS-028", Path("style.css"))
        with tempfile.TemporaryDirectory() as directory:
            messages_path = Path(directory) / "messages.txt"
            messages_path.write_text(
                "CSS-028\tERROR\tCustom CSS error\n",
                encoding="utf-8",
            )
            _apply_custom(str(messages_path), report)
        self.assertEqual(len(report.diagnostics), 1)
        self.assertEqual(report.diagnostics[0].severity, "ERROR")
        self.assertEqual(
            report.diagnostics[0].text,
            " (severity overridden from USAGE) Custom CSS error",
        )
        self.assertEqual(report.usage, [])

    def test_invalid_custom_format_does_not_override(self) -> None:
        report = Report("book.epub")
        report.add("PKG-006", Path("mimetype"))
        with tempfile.TemporaryDirectory() as directory:
            messages_path = Path(directory) / "messages.txt"
            messages_path.write_text(
                "PKG-006\tERROR\t%0$s\n",
                encoding="utf-8",
            )
            _apply_custom(str(messages_path), report)
        self.assertEqual(report.diagnostics[0].message_id, "CHK-006")
        self.assertNotIn("PKG-006\tERROR\t%0$s", report.diagnostics[-1].text)

    def test_valid_epub(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid.epub"
            create_epub(path)
            report = check(path)
        self.assertEqual(report.count("ERROR"), 0)
        self.assertEqual(report.count("FATAL"), 0)
        self.assertEqual(report.metadata["epubVersion"], "3.4")

    def test_mimetype_must_be_first(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.epub"
            create_epub(path, include_mimetype=False)
            report = check(path)
        self.assertEqual(
            {item.message_id for item in report.diagnostics},
            {"PKG-006"},
        )

    def test_warning_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            empty_directory = Path(directory) / "empty-directory.epub"
            create_epub(empty_directory)
            with zipfile.ZipFile(empty_directory, "a") as archive:
                archive.writestr("Empty/", b"")
            self.assertEqual(
                {item.message_id for item in check(empty_directory).diagnostics},
                {"PKG-014"},
            )

            uppercase_extension = Path(directory) / "uppercase.ePub"
            create_epub(uppercase_extension)
            self.assertEqual(
                {item.message_id for item in check(uppercase_extension).diagnostics},
                {"PKG-016"},
            )

    def test_check_accepts_bytesio(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.epub"
            create_epub(path, include_mimetype=False)
            stream = BytesIO(path.read_bytes())
            stream.seek(3)

            report = check(stream)

        self.assertEqual(stream.tell(), 3)
        self.assertEqual([item.message_id for item in report.diagnostics], ["PKG-006"])
        self.assertEqual(report.diagnostics[0].severity, "ERROR")

    def test_check_rejects_expanded_bytesio_mode(self) -> None:
        with self.assertRaises(ValueError):
            check(BytesIO(), mode="exp")

    def test_check_rejects_unsupported_options(self) -> None:
        with self.assertRaises(ValueError):
            check(BytesIO(), mode="unknown")
        with self.assertRaises(ValueError):
            check(BytesIO(), version="4.0")
        with self.assertRaises(ValueError):
            check(BytesIO(), mode="nav", version="2.0")

    def test_help_documents_supported_input_and_output_options(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "epubchecker.cli", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        headings = [
            "Input and validation options:",
            "Report output:",
            "Reporting controls:",
            "Message configuration:",
            "Other options:",
        ]
        self.assertEqual(result.returncode, 0)
        positions = [result.stdout.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("-m, --mode <mode>", result.stdout)
        self.assertNotIn("-m <file>", result.stdout)
        self.assertIn("output remains English", result.stdout)

    def test_check_bytesio_single_file_mode(self) -> None:
        stream = BytesIO(XHTML.encode("utf-8"))
        report = check(stream, mode="xhtml", version="3.0")
        self.assertFalse(report.has_errors)

    def test_missing_manifest_resource(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.epub"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "mimetype",
                    "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED,
                )
                archive.writestr("META-INF/container.xml", CONTAINER)
                archive.writestr("EPUB/package.opf", PACKAGE.replace('href="chapter.xhtml"', 'href="missing.xhtml"'))
                archive.writestr("EPUB/nav.xhtml", NAV)
            report = check(path)
        self.assertIn("RSC-001", {item.message_id for item in report.diagnostics})

    def test_report_formats(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid.epub"
            create_epub(path)
            report = check(path)
            payload = json.loads(report_json(report))
            xml = report_xml(report)
        self.assertEqual(payload["checker"]["checkerVersion"], "5.4.0")
        self.assertEqual(payload["publication"]["title"], "Test")
        self.assertIn("<jhove", xml)

    def test_expanded_epub(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "expanded"
            (root / "META-INF").mkdir(parents=True)
            (root / "EPUB").mkdir()
            (root / "mimetype").write_bytes(b"application/epub+zip")
            (root / "META-INF/container.xml").write_text(CONTAINER)
            (root / "EPUB/package.opf").write_text(PACKAGE)
            (root / "EPUB/nav.xhtml").write_text(NAV)
            (root / "EPUB/chapter.xhtml").write_text(XHTML)
            report = check(root, mode="exp")
        self.assertEqual(report.count("ERROR"), 0)

    def test_epub2_diagnostics_match_epubcheck_behavior(self) -> None:
        package = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0"
         unique-identifier="book-id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="book-id">book-id</dc:identifier>
    <dc:title>EPUB 2</dc:title>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
    <item id="style" href="style.css" media-type="text/css"/>
  </manifest>
  <spine toc="ncx"><itemref idref="chapter"/></spine>
</package>"""
        chapter = """<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN"
  "http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>EPUB 2</title></head>
<body><script type="text/javascript" id="loader"></script>&raquo;</body>
</html>"""
        css = """@font-face {
    src: url("res:///Data/fonts/example.otf");
}
"""
        ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>EPUB 2</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "epub2.epub"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "mimetype",
                    "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED,
                )
                archive.writestr("META-INF/container.xml", CONTAINER)
                archive.writestr("EPUB/package.opf", package)
                archive.writestr("EPUB/toc.ncx", ncx)
                archive.writestr("EPUB/chapter.xhtml", chapter)
                archive.writestr("EPUB/style.css", css)
            report = check(path)

        self.assertEqual(report.metadata["epubVersion"], "2.0.1")
        self.assertEqual(
            [
                (
                    item.severity,
                    item.message_id,
                    item.location.path,
                    item.location.line,
                    item.location.column,
                )
                for item in report.diagnostics
            ],
            [
                ("ERROR", "HTM-004", "EPUB/chapter.xhtml", 2, 60),
                ("ERROR", "RSC-005", "EPUB/chapter.xhtml", 5, 50),
                ("FATAL", "RSC-016", "EPUB/chapter.xhtml", 5, 66),
                ("ERROR", "OPF-014", "EPUB/style.css", 0, 0),
                ("ERROR", "RSC-006", "EPUB/style.css", 2, 5),
            ],
        )


if __name__ == "__main__":
    unittest.main()
