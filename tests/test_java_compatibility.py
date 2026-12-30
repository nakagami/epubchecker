import os
from pathlib import Path
import json
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
import io
import shutil
import struct
import xml.etree.ElementTree as ET


CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""

PACKAGE = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="book-id">book-id</dc:identifier>
    <dc:title>Compatibility Test</dc:title>
    <dc:language>en</dc:language>
    <meta property="dcterms:modified">2025-01-01T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="chapter"/></spine>
</package>"""

NAV = """<?xml version="1.0"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
  <head><title>Navigation</title></head>
  <body>
    <nav epub:type="toc"><ol><li><a href="chapter.xhtml">Chapter</a></li></ol></nav>
  </body>
</html>"""

CHAPTER = """<?xml version="1.0"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Chapter</title></head>
  <body><h1>Chapter</h1></body>
</html>"""

DIAGNOSTIC = re.compile(
    r"^(FATAL|ERROR|WARNING|INFO|USAGE)\(([A-Z]{3}[-_][0-9]+[a-z]?)\): "
    r".*?\([+-]?\d+,[+-]?\d+\): (.*)$",
    re.MULTILINE,
)
LOCATED_DIAGNOSTIC = re.compile(
    r"^(FATAL|ERROR|WARNING|INFO|USAGE)\(([A-Z]{3}[-_][0-9]+[a-z]?)\): "
    r"(.*?)\(([+-]?\d+),([+-]?\d+)\): (.*)$",
    re.MULTILINE,
)


def create_epub(
    path: Path,
    *,
    include_mimetype: bool = True,
    empty_directory: bool = False,
    package: str = PACKAGE,
    chapter: str = CHAPTER,
    nav: str | None = NAV,
    container: str = CONTAINER,
    extra: dict[str, str | bytes] | None = None,
    compressed_mimetype: bool = False,
) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        if include_mimetype:
            archive.writestr(
                "mimetype",
                "application/epub+zip",
                compress_type=(
                    zipfile.ZIP_DEFLATED
                    if compressed_mimetype
                    else zipfile.ZIP_STORED
                ),
            )
        resources = [
            ("META-INF/container.xml", container),
            ("EPUB/package.opf", package),
            ("EPUB/chapter.xhtml", chapter),
        ]
        if nav is not None:
            resources.append(("EPUB/nav.xhtml", nav))
        for name, content in resources:
            archive.writestr(name, content)
        if empty_directory:
            archive.writestr("Empty/", b"")
        for name, content in (extra or {}).items():
            archive.writestr(name, content)


def diagnostics(result: subprocess.CompletedProcess[str]) -> list[tuple[str, str, str]]:
    output = result.stdout + "\n" + result.stderr
    return DIAGNOSTIC.findall(output)


def located_diagnostics(
    result: subprocess.CompletedProcess[str],
) -> list[tuple[str, str, str, str, str, str]]:
    output = result.stdout + "\n" + result.stderr
    return LOCATED_DIAGNOSTIC.findall(output)


@unittest.skipUnless(
    os.environ.get("EPUBCHECK_JAR"),
    "EPUBCHECK_JAR must point to the EPUBCheck 5.4.0 JAR",
)
class JavaCompatibilityTests(unittest.TestCase):
    def assert_process_started(
        self, result: subprocess.CompletedProcess[str], checker: str
    ) -> None:
        output = result.stdout + "\n" + result.stderr
        process_errors = (
            "Unable to access jarfile",
            "Could not find or load main class",
            "Exception in thread",
            "Traceback (most recent call last):",
        )
        self.assertGreaterEqual(
            result.returncode,
            0,
            f"{checker} terminated by signal {-result.returncode}: {output}",
        )
        for marker in process_errors:
            self.assertNotIn(marker, output, f"{checker} failed to run")

    def run_checker(
        self, path: Path, *arguments: str
    ) -> tuple[
        subprocess.CompletedProcess[str],
        subprocess.CompletedProcess[str],
    ]:
        java = subprocess.run(
            [
                "java",
                "-Duser.language=en",
                "-Duser.country=US",
                "-jar",
                os.environ["EPUBCHECK_JAR"],
                str(path),
                *arguments,
                "--locale",
                "en",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        python = subprocess.run(
            [sys.executable, "-m", "epubchecker.cli", str(path), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assert_process_started(java, "Java EPUBCheck")
        self.assert_process_started(python, "Python EPUBCheck")
        return java, python

    def assert_same_diagnostics(self, path: Path, *arguments: str) -> None:
        java, python = self.run_checker(path, *arguments)
        java_diagnostics = diagnostics(java)
        self.assertTrue(java_diagnostics, "EPUBCheck did not report a diagnostic")
        self.assertEqual(python.returncode, java.returncode)
        self.assertEqual(diagnostics(python), java_diagnostics)

    def assert_same_result(self, path: Path, *arguments: str) -> None:
        java, python = self.run_checker(path, *arguments)
        self.assertEqual(python.returncode, java.returncode)
        self.assertEqual(diagnostics(python), diagnostics(java))

    def test_valid_epub_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid.epub"
            create_epub(path)
            self.assert_same_result(path)

    def test_malformed_urls_in_resources_match_java(self) -> None:
        cases = [
            (
                "manifest",
                {
                    "package": PACKAGE.replace(
                        'href="chapter.xhtml"', 'href="//["'
                    )
                },
            ),
            (
                "xhtml",
                {
                    "chapter": CHAPTER.replace(
                        "<h1>Chapter</h1>", '<img src="//["/>'
                    )
                },
            ),
            (
                "css",
                {
                    "package": PACKAGE.replace(
                        "</manifest>",
                        '<item id="css" href="style.css" '
                        'media-type="text/css"/></manifest>',
                    ),
                    "chapter": CHAPTER.replace(
                        "</head>",
                        '<link rel="stylesheet" href="style.css"/></head>',
                    ),
                    "extra": {
                        "EPUB/style.css": "a { background: url(//[); }"
                    },
                },
            ),
            (
                "reference",
                {
                    "package": PACKAGE.replace(
                        "</spine>",
                        '</spine><guide><reference type="text" '
                        'href="//["/></guide>',
                    )
                },
            ),
        ]
        for name, arguments in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / f"malformed-{name}.epub"
                create_epub(path, **arguments)
                self.assert_same_diagnostics(path)

    def test_xhtml_duplicate_id_and_td_nesting_match_java(self) -> None:
        cases = [
            (
                "duplicate-id",
                CHAPTER.replace(
                    "<h1>Chapter</h1>",
                    '<h1 id="same">One</h1><p id="same">Two</p>',
                ),
            ),
            (
                "td-nesting",
                CHAPTER.replace(
                    "<h1>Chapter</h1>", "<table><td>cell</td></table>"
                ),
            ),
        ]
        for name, chapter in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / f"{name}.epub"
                create_epub(path, chapter=chapter)
                self.assert_same_diagnostics(path)

    def test_package_manifest_spine_order_matches_java(self) -> None:
        manifest_and_spine = (
            "  <manifest>\n"
            '    <item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>\n'
            '    <item id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"/>\n'
            "  </manifest>\n"
            '  <spine><itemref idref="chapter"/></spine>'
        )
        package = PACKAGE.replace(
            manifest_and_spine,
            '  <spine><itemref idref="chapter"/></spine>\n'
            + manifest_and_spine.split(
                '\n  <spine><itemref idref="chapter"/></spine>'
            )[0],
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest-spine-order.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_epub2_invalid_date_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        ).replace(
            "</metadata>",
            "<dc:date>2013-13</dc:date></metadata>",
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "epub2-date.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path, "-u")

    def test_epub2_empty_date_uses_opf054_only_like_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        ).replace(
            "</metadata>", "<dc:date/></metadata>"
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty-date.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path)

    def test_epub2_empty_publisher_is_allowed_like_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        ).replace(
            "</metadata>", "<dc:publisher/></metadata>"
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty-publisher.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_result(path)

    def test_epub2_opf_doctype_failure_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<?xml version="1.0"?>',
            '<?xml version="1.0"?>\n'
            '<!DOCTYPE package PUBLIC "-//OEB//DTD OPF 1.2//EN" "x">',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opf-doctype.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path, "-u")

    def test_mismatched_image_with_unknown_extension_matches_java(
        self,
    ) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="image" href="image.bin" '
            'media-type="image/jpeg"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image-unknown-extension.epub"
            create_epub(
                path,
                package=package,
                extra={
                    "EPUB/image.bin":
                    b"\x89PNG\r\n\x1a\n" + b"0" * 40
                },
            )
            self.assert_same_diagnostics(path)

    def test_epub2_legacy_media_and_fallback_style_match_java(self) -> None:
        base = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        cases = {
            "legacy-document": base.replace(
                'media-type="application/xhtml+xml"/>',
                'media-type="text/x-oeb1-document"/>',
                1,
            ),
            "legacy-css": base.replace(
                "</manifest>",
                '<item id="css" href="style.css" '
                'media-type="text/x-oeb1-css"/></manifest>',
            ),
            "missing-fallback-style": base.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" fallback-style="missing"',
            ),
            "valid-fallback-style": base.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" fallback-style="css"',
            ).replace(
                "</manifest>",
                '<item id="css" href="style.css" '
                'media-type="text/css"/></manifest>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    extra = {"EPUB/toc.ncx": ncx}
                    if name in {"legacy-css", "valid-fallback-style"}:
                        extra["EPUB/style.css"] = "p{}"
                    create_epub(
                        path,
                        package=package,
                        nav=None,
                        extra=extra,
                    )
                    if name == "valid-fallback-style":
                        self.assert_same_result(path, "--usage")
                    else:
                        self.assert_same_diagnostics(path, "--usage")

    def test_epub2_nav_properties_and_duplicate_spine_match_java(
        self,
    ) -> None:
        base = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        nav = '''<?xml version="1.0"?>
<html xmlns="http://www.w3.org/1999/xhtml"
      xmlns:epub="http://www.idpf.org/2007/ops">
  <head><title>Nav</title></head>
  <body><nav epub:type="toc"><ol><li>
    <a href="chapter.xhtml">Chapter</a>
  </li></ol></nav></body>
</html>'''
        cases = {
            "properties": base.replace(
                "</manifest>",
                '<item id="nav3" href="nav.xhtml" '
                'media-type="application/xhtml+xml" '
                'properties="nav"/></manifest>',
            ),
            "duplicate-spine": base.replace(
                "</spine>",
                '<itemref idref="chapter"/></spine>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        nav=None,
                        extra={
                            "EPUB/toc.ncx": ncx,
                            "EPUB/nav.xhtml": nav,
                        },
                    )
                    self.assert_same_diagnostics(path)

    def test_manifest_leak_and_empty_properties_match_java(self) -> None:
        cases = {
            "leaking-path": PACKAGE.replace(
                'href="chapter.xhtml"', 'href="../../outside.xhtml"'
            ),
            "empty-properties": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" properties=""',
            ),
            "space-path": PACKAGE.replace(
                'href="chapter.xhtml"', 'href="foo bar"'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                        path = Path(directory) / f"{name}.epub"
                        create_epub(path, package=package)
                        self.assert_same_diagnostics(path, "--usage")

    def test_utf16_package_and_container_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for name, target, content in (
                ("container", "META-INF/container.xml", CONTAINER),
                ("package", "EPUB/package.opf", PACKAGE),
            ):
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path)
                    with zipfile.ZipFile(path, "a") as archive:
                        archive.writestr(target, content.encode("utf-16"))
                    self.assert_same_diagnostics(path)

    def test_epub2_adobe_page_map_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx" page-map="missing">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page-map.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path, "--usage")

    def test_valid_single_file_modes_match_java(self) -> None:
        cases = {
            "opf": (PACKAGE, "package.opf"),
            "xhtml": (CHAPTER, "chapter.xhtml"),
            "nav": (NAV, "nav.xhtml"),
            "svg": (
                '<?xml version="1.0"?>'
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>',
                "image.svg",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for mode, (content, filename) in cases.items():
                with self.subTest(mode=mode):
                    path = Path(directory) / filename
                    path.write_text(content, encoding="utf-8")
                    self.assert_same_result(
                        path, "--mode", mode, "-v", "3.0"
                    )

    def test_single_file_json_publication_metadata_matches_java(
        self,
    ) -> None:
        samples = {
            "opf": PACKAGE,
            "xhtml": CHAPTER,
            "nav": NAV,
            "svg": (
                '<?xml version="1.0"?>'
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'viewBox="0 0 1 1"/>'
            ),
            "mo": (
                '<?xml version="1.0"?>'
                '<smil xmlns="http://www.w3.org/ns/SMIL" '
                'xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">'
                '<body><seq epub:textref="x.xhtml#x"><par>'
                '<text src="x.xhtml#x"/></par></seq></body></smil>'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for mode, content in samples.items():
                with self.subTest(mode=mode):
                    path = Path(directory) / f"{mode}.xml"
                    path.write_text(content, encoding="utf-8")
                    java_path = Path(directory) / f"java-{mode}.json"
                    python_path = Path(directory) / f"python-{mode}.json"
                    for output, command in (
                        (
                            java_path,
                            [
                                "java",
                                "-Duser.language=en",
                                "-Duser.country=US",
                                "-jar",
                                os.environ["EPUBCHECK_JAR"],
                                "--locale",
                                "en",
                            ],
                        ),
                        (
                            python_path,
                            [sys.executable, "-m", "epubchecker.cli"],
                        ),
                    ):
                        subprocess.run(
                            command
                            + [
                                str(path),
                                "--mode",
                                mode,
                                "-v",
                                "3.0",
                                "--json",
                                str(output),
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                    java_publication = json.loads(
                        java_path.read_text(encoding="utf-8")
                    )["publication"]
                    python_publication = json.loads(
                        python_path.read_text(encoding="utf-8")
                    )["publication"]
                    for field in (
                        "ePubVersion",
                        "isBackwardCompatible",
                        "nSpines",
                        "charsCount",
                    ):
                        self.assertEqual(
                            python_publication[field],
                            java_publication[field],
                            field,
                        )

    def test_invalid_single_file_modes_match_java(self) -> None:
        cases = {
            "xhtml": (
                CHAPTER.replace("</body>", "&bad;</body>"),
                "xhtml",
            ),
            "opf": (
                PACKAGE.replace('version="3.0"', 'version="4.0"'),
                "opf",
            ),
            "nav": (
                NAV.replace('epub:type="toc"', 'epub:type="landmarks"'),
                "nav",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (content, mode) in cases.items():
                with self.subTest(mode=mode):
                    path = Path(directory) / (
                        f"{name}.opf" if mode == "opf" else f"{name}.xhtml"
                    )
                    path.write_text(content, encoding="utf-8")
                    self.assert_same_diagnostics(
                        path, "--mode", mode, "-v", "3.0"
                    )

    def test_expanded_epub_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "expanded.epub"
            create_epub(archive_path)
            expanded_path = Path(directory) / "expanded"
            expanded_path.mkdir()
            with zipfile.ZipFile(archive_path) as archive:
                archive.extractall(expanded_path)
            self.assert_same_result(expanded_path, "--mode", "exp")

    def test_expanded_save_behavior_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "source.epub"
            create_epub(archive_path)
            for name, arguments in (
                ("plain", ()),
                ("saved", ("--save",)),
                ("saved-quiet", ("--save", "--quiet")),
            ):
                with self.subTest(case=name):
                    java_dir = Path(directory) / f"java-{name}"
                    python_dir = Path(directory) / f"python-{name}"
                    java_dir.mkdir()
                    python_dir.mkdir()
                    for target in (java_dir, python_dir):
                        with zipfile.ZipFile(archive_path) as archive:
                            archive.extractall(target)
                    java = subprocess.run(
                        [
                            "java",
                            "-Duser.language=en",
                            "-Duser.country=US",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            str(java_dir),
                            "--mode",
                            "exp",
                            *arguments,
                            "--locale",
                            "en",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            str(python_dir),
                            "--mode",
                            "exp",
                            *arguments,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    self.assertEqual(diagnostics(python), diagnostics(java))
                    self.assertEqual(
                        java_dir.with_suffix(".epub").exists(),
                        python_dir.with_suffix(".epub").exists(),
                    )

    def test_bytesio_api_matches_file_api(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.epub"
            create_epub(path)
            stream = io.BytesIO(path.read_bytes())
            stream.seek(7)
            from epubchecker.checker import check

            file_report = check(path)
            memory_report = check(stream)
            self.assertEqual(stream.tell(), 7)
            self.assertEqual(
                [item.message_id for item in memory_report.all_diagnostics],
                [item.message_id for item in file_report.all_diagnostics],
            )
            self.assertEqual(memory_report.items, file_report.items)
            self.assertEqual(
                memory_report.metadata["epubVersion"],
                file_report.metadata["epubVersion"],
            )

    def test_missing_file_result_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assert_same_result(Path(directory) / "missing.epub")

    def test_css_locations_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        css = (
            "@font-face {\n"
            '    src: url("res:///Data/fonts/example.otf");\n'
            "}\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "location.epub"
            create_epub(
                path,
                package=package,
                extra={"EPUB/style.css": css},
            )
            java, python = self.run_checker(path)
            self.assertEqual(python.returncode, java.returncode)
            self.assertEqual(
                located_diagnostics(python),
                located_diagnostics(java),
            )

    def test_missing_mimetype_error_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing-mimetype.epub"
            create_epub(path, include_mimetype=False)
            self.assert_same_diagnostics(path)
            java, _ = self.run_checker(path)
        self.assertEqual(diagnostics(java), [
            (
                "ERROR",
                "PKG-006",
                "Mimetype file entry is missing or is not the first file in the archive.",
            )
        ])

    def test_media_overlay_audio_media_type_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">1s</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="media" href="audio.avi" '
            'media-type="video/avi"/></manifest>',
        )
        smil = '''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml"><par>
    <text src="chapter.xhtml"/>
    <audio src="audio.avi"/>
  </par></seq></body>
</smil>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audio-media-type.epub"
            create_epub(
                path,
                package=package,
                extra={
                    "EPUB/overlay.smil": smil,
                    "EPUB/audio.avi": b"x",
                },
            )
            self.assert_same_diagnostics(path)

    def test_corrupt_archive_diagnostics_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "corrupt.epub"
            path.write_bytes(b"not an EPUB")
            self.assert_same_diagnostics(path)

    def test_process_error_matrix_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = {
                "missing": root / "missing.epub",
                "empty": root / "empty.epub",
                "junk": root / "junk",
                "wrong-extension": root / "book.zip",
                "expanded-file": root / "not-a-directory",
            }
            cases["empty"].write_bytes(b"")
            cases["junk"].write_bytes(b"junk")
            cases["expanded-file"].write_text("x", encoding="utf-8")
            create_epub(cases["wrong-extension"])
            for name, path in cases.items():
                with self.subTest(case=name):
                    arguments = (
                        ("--mode", "exp")
                        if name == "expanded-file"
                        else ()
                    )
                    self.assert_same_result(path, *arguments)

    def test_report_file_output_exit_codes_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing-mimetype.epub"
            create_epub(path, include_mimetype=False)
            for index, option in enumerate(("--json", "--out", "--xmp")):
                with self.subTest(format=option):
                    java_output = Path(directory) / f"java-{index}.out"
                    python_output = Path(directory) / f"python-{index}.out"
                    java = subprocess.run(
                        [
                            "java",
                            "-Duser.language=en",
                            "-Duser.country=US",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            option,
                            str(java_output),
                            "--locale",
                            "en",
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            option,
                            str(python_output),
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    self.assertTrue(java_output.exists())
                    self.assertTrue(python_output.exists())

    def test_report_output_io_errors_are_silent_like_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid.epub"
            create_epub(path)
            for output in (
                Path(directory),
                Path(directory) / "missing" / "report",
            ):
                with self.subTest(output=output):
                    java = subprocess.run(
                        [
                            "java",
                            "-Duser.language=en",
                            "-Duser.country=US",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            str(path),
                            "--json",
                            str(output),
                            "--locale",
                            "en",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            str(path),
                            "--json",
                            str(output),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    self.assertEqual(python.stdout, java.stdout)
                    self.assertEqual(python.stderr, java.stderr)

    def test_report_stdout_summary_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report-stdout.epub"
            create_epub(
                path,
                package=PACKAGE.replace(
                    'href="chapter.xhtml"', 'href="missing.xhtml"'
                ),
            )
            for option in ("--json", "--out", "--xmp"):
                with self.subTest(format=option):
                    java = subprocess.run(
                        [
                            "java",
                            "-Duser.language=en",
                            "-Duser.country=US",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            option,
                            "-",
                            "--locale",
                            "en",
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            option,
                            "-",
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    self.assertEqual(
                        python.stderr.strip(),
                        java.stderr.strip(),
                    )

    def test_valid_report_stdout_has_no_summary_like_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid-stdout.epub"
            create_epub(path)
            for option in ("--json", "--out", "--xmp"):
                with self.subTest(format=option):
                    java = subprocess.run(
                        [
                            "java",
                            "-Duser.language=en",
                            "-Duser.country=US",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            option,
                            "-",
                            "--locale",
                            "en",
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            option,
                            "-",
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    self.assertEqual(python.stderr, java.stderr)

    def test_cli_option_error_matrix_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package_path = Path(directory) / "package.opf"
            package_path.write_text(PACKAGE, encoding="utf-8")
            cases = (
                (
                    "--json",
                    str(Path(directory) / "report.json"),
                    "--out",
                    str(Path(directory) / "report.xml"),
                    str(package_path),
                    "-m",
                    "opf",
                ),
                ("--json",),
                (
                    "--maxOfEachMessage",
                    "bad",
                    str(package_path),
                    "-m",
                    "opf",
                ),
            )
            for arguments in cases:
                with self.subTest(arguments=arguments):
                    java = subprocess.run(
                        [
                            "java",
                            "-Duser.language=en",
                            "-Duser.country=US",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            "--locale",
                            "en",
                            *arguments,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            *arguments,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    if arguments[0] == "--maxOfEachMessage":
                        self.assertIn(
                            java.stderr.strip().splitlines()[-1],
                            python.stderr,
                        )
                    elif arguments == ("--json",):
                        self.assertEqual(python.stdout, java.stdout)
                    else:
                        self.assertEqual(python.stderr, java.stderr)

    def test_single_file_missing_and_unknown_locale_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package_path = Path(directory) / "package.opf"
            package_path.write_text(PACKAGE, encoding="utf-8")
            for path, arguments in (
                (
                    Path(directory) / "missing.opf",
                    ("--mode", "opf"),
                ),
                (
                    package_path,
                    (
                        "--mode",
                        "opf",
                        "--locale",
                        "not-a-locale",
                    ),
                ),
            ):
                with self.subTest(path=path):
                    self.assert_same_result(path, *arguments)

    def test_css_at_rules_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "at-rules.epub"
            create_epub(
                path,
                package=package,
                nav=NAV.replace("chapter.xhtml", "chapter.svg"),
                extra={
                    "EPUB/style.css": '@charset "UTF-8";'
                },
            )
            java, python = self.run_checker(path)
            self.assertEqual(python.returncode, java.returncode)
            self.assertEqual(diagnostics(python), diagnostics(java))

    def test_image_extension_matrix_matches_java(self) -> None:
        cases = {
            "gif-declared-gif": (
                "image/gif",
                "cover.png",
                b"GIF89a"
                b"\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
                b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;",
            ),
            "gif-declared-png": (
                "image/png",
                "cover.gif",
                b"GIF89a"
                b"\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
                b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (media_type, filename, image) in cases.items():
                with self.subTest(case=name):
                    package = PACKAGE.replace(
                        "</manifest>",
                        f'<item id="image" href="{filename}" '
                        f'media-type="{media_type}"/>'
                        "</manifest>",
                    )
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={f"EPUB/{filename}": image},
                    )
                    self.assert_same_diagnostics(path)

    def test_empty_directory_warning_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty-directory.epub"
            create_epub(path, empty_directory=True)
            self.assert_same_diagnostics(path)
            self.assert_same_diagnostics(path, "--failonwarnings")

    def test_uppercase_extension_warning_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "uppercase.ePub"
            create_epub(path)
            self.assert_same_diagnostics(path)
            self.assert_same_diagnostics(path, "--failonwarnings")

    def test_reporting_levels_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mixed-severity.ePub"
            create_epub(path, include_mimetype=False)
            for option in ("--fatal", "--error", "--warn", "--info", "--quiet"):
                with self.subTest(option=option):
                    self.assert_same_result(path, option)

    def test_epub2_xhtml_diagnostics_match_java(self) -> None:
        package = PACKAGE.replace('version="3.0"', 'version="2.0"').replace(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        ).replace("<spine>", '<spine toc="ncx">').replace(
            '<meta property="dcterms:modified">2025-01-01T00:00:00Z</meta>',
            "",
        )
        chapter = """<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN"
  "http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Chapter</title></head>
  <body><p>&raquo;</p></body>
</html>"""
        ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "epub2.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path)

    def test_epub3_invalid_entity_is_fatal_like_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid-entity.epub"
            create_epub(
                path,
                chapter=CHAPTER.replace("</h1>", "&bogus;</h1>"),
            )
            self.assert_same_diagnostics(path)

    def test_unsupported_epub_version_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unsupported-version.epub"
            create_epub(
                path,
                package=PACKAGE.replace('version="3.0"', 'version="4.0"'),
            )
            self.assert_same_diagnostics(path)

    def test_compressed_mimetype_is_accepted_like_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "compressed-mimetype.epub"
            create_epub(path, compressed_mimetype=True)
            java, python = self.run_checker(path)
        self.assertEqual(python.returncode, java.returncode)
        self.assertEqual(diagnostics(python), diagnostics(java))

    def test_validation_profiles_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.epub"
            create_epub(path)
            for profile in ("dict", "edupub", "idx", "preview"):
                with self.subTest(profile=profile):
                    self.assert_same_diagnostics(path, "--profile", profile)

    def test_media_overlay_clock_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">1s</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="audio" href="audio.mp3" media-type="audio/mpeg"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "<body>", '<body><p id="p1">One</p>'
        )
        cases = {
            "valid": ("0s", "1s", ""),
            "begin-after-end": ("2s", "1s", ""),
            "equal": ("1s", "1s", ""),
            "audio-fragment": ("0s", "1s", "#clip"),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (begin, end, fragment) in cases.items():
                with self.subTest(case=name):
                    smil = f'''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml#p1"><par>
    <text src="chapter.xhtml#p1"/>
    <audio src="audio.mp3{fragment}" clipBegin="{begin}" clipEnd="{end}"/>
  </par></seq></body>
</smil>'''
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={
                            "EPUB/overlay.smil": smil,
                            "EPUB/audio.mp3": b"ID3",
                        },
                    )
                    if name == "valid":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_media_overlay_styling_without_css_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">1s</meta>'
            '<meta property="media:active-class">active</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/></manifest>',
        )
        smil = '''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml"><par>
    <text src="chapter.xhtml"/>
  </par></seq></body>
</smil>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "overlay-style.epub"
            create_epub(
                path,
                package=package,
                extra={"EPUB/overlay.smil": smil},
            )
            self.assert_same_diagnostics(path)

    def test_media_overlay_duration_matrix_matches_java(self) -> None:
        base_package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="audio" href="audio.mp3" media-type="audio/mpeg"/>'
            "</manifest>",
        )
        cases = {
            "missing-duration": "",
            "global-only": '<meta property="media:duration">1s</meta>',
            "item-only": (
                '<meta property="media:duration" '
                'refines="#overlay">1s</meta>'
            ),
        }
        smil = '''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml#p1"><par>
    <text src="chapter.xhtml#p1"/>
    <audio src="audio.mp3" clipBegin="0s" clipEnd="1s"/>
  </par></seq></body>
</smil>'''
        with tempfile.TemporaryDirectory() as directory:
            for name, metadata in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=base_package.replace(
                            "</metadata>", metadata + "</metadata>"
                        ),
                        chapter=CHAPTER.replace(
                            "<body>", '<body><p id="p1">One</p>'
                        ),
                        extra={
                            "EPUB/overlay.smil": smil,
                            "EPUB/audio.mp3": b"ID3",
                        },
                    )
                    self.assert_same_diagnostics(path)

    def test_media_overlay_duration_total_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">3s</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="audio" href="audio.mp3" media-type="audio/mpeg"/>'
            "</manifest>",
        )
        smil = '''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml#p1"><par>
    <text src="chapter.xhtml#p1"/>
    <audio src="audio.mp3" clipBegin="0s" clipEnd="1s"/>
  </par></seq></body>
</smil>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duration-total.epub"
            create_epub(
                path,
                package=package,
                chapter=CHAPTER.replace(
                    "<body>", '<body><p id="p1">One</p>'
                ),
                extra={
                    "EPUB/overlay.smil": smil,
                    "EPUB/audio.mp3": b"ID3",
                },
            )
            self.assert_same_diagnostics(path, "--usage")

    def test_media_overlay_clock_forms_match_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">1s</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="audio" href="audio.mp3" media-type="audio/mpeg"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as directory:
            for begin, end in (
                ("00:00:02", "00:00:01"),
                ("01:02", "01:01"),
            ):
                with self.subTest(begin=begin):
                    smil = f'''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml#p1"><par>
    <text src="chapter.xhtml#p1"/>
    <audio src="audio.mp3" clipBegin="{begin}" clipEnd="{end}"/>
  </par></seq></body>
</smil>'''
                    path = Path(directory) / f"{begin.replace(':', '-')}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=CHAPTER.replace(
                            "<body>", '<body><p id="p1">One</p>'
                        ),
                        extra={
                            "EPUB/overlay.smil": smil,
                            "EPUB/audio.mp3": b"ID3",
                        },
                    )
                    self.assert_same_diagnostics(path)

    def test_media_overlay_reading_order_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">1s</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            "</manifest>",
        )
        smil = '''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml">
    <par><text src="chapter.xhtml#second"/></par>
    <par><text src="chapter.xhtml#first"/></par>
  </seq></body>
</smil>'''
        chapter = CHAPTER.replace(
            "<body>",
            '<body><p id="first">First</p><p id="second">Second</p>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "overlay-order.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={"EPUB/overlay.smil": smil},
            )
            self.assert_same_diagnostics(path, "--usage")

    def test_multiple_media_overlays_match_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">2s</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            '<meta property="media:duration" refines="#overlay2">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="overlay2" href="overlay2.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="audio" href="audio.mp3" media-type="audio/mpeg"/>'
            "</manifest>",
        )
        smil = '''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml#p1"><par>
    <text src="chapter.xhtml#p1"/>
    <audio src="audio.mp3" clipBegin="0s" clipEnd="1s"/>
  </par></seq></body>
</smil>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "multiple-overlays.epub"
            create_epub(
                path,
                package=package,
                chapter=CHAPTER.replace(
                    "<body>", '<body><p id="p1">One</p>'
                ),
                extra={
                    "EPUB/overlay.smil": smil,
                    "EPUB/overlay2.smil": smil,
                    "EPUB/audio.mp3": b"ID3",
                },
            )
            self.assert_same_diagnostics(path)

    def test_navigation_order_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            '<item id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"/>',
            '<item id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<item id="second" href="second.xhtml" '
            'media-type="application/xhtml+xml"/>',
        ).replace(
            "<spine><itemref idref=\"chapter\"/></spine>",
            '<spine><itemref idref="chapter"/>'
            '<itemref idref="second"/></spine>',
        )
        with tempfile.TemporaryDirectory() as directory:
            cases = {
                "non-spine-target": NAV.replace(
                    'href="chapter.xhtml"', 'href="extra.xhtml"'
                ),
                "reverse-order": NAV.replace(
                    'href="chapter.xhtml"', 'href="second.xhtml"'
                ).replace(
                    "</ol>",
                    '<li><a href="chapter.xhtml">Chapter</a></li></ol>',
                ),
            }
            for name, nav in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    extra = {"EPUB/second.xhtml": CHAPTER}
                    case_package = package
                    if name == "non-spine-target":
                        case_package = package.replace(
                            "</manifest>",
                            '<item id="extra" href="extra.xhtml" '
                            'media-type="application/xhtml+xml"/></manifest>',
                        )
                        extra["EPUB/extra.xhtml"] = CHAPTER
                    create_epub(
                        path,
                        package=case_package,
                        nav=nav,
                        extra=extra,
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_navigation_semantic_edge_matrix_matches_java(self) -> None:
        chapter = CHAPTER.replace(
            "</body>",
            '<span id="p1" epub:type="pagebreak" '
            'xmlns:epub="http://www.idpf.org/2007/ops"/></body>',
        )
        cases = {
            "empty-anchor": NAV.replace(
                'href="chapter.xhtml">Chapter</a>',
                'href="chapter.xhtml"></a>',
            ),
            "query-link": NAV.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml?x=1"',
            ),
            "valid-page-list": NAV.replace(
                "</body>",
                '<nav epub:type="page-list"><ol><li>'
                '<a href="chapter.xhtml#p1">1</a></li></ol></nav>'
                "</body>",
            ),
            "aria-label": NAV.replace(
                'href="chapter.xhtml">',
                'href="chapter.xhtml" aria-label="Chapter">',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, nav in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, nav=nav, chapter=chapter)
                    if name in {"valid-page-list", "aria-label"}:
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_unknown_epub_type_usage_matches_java(self) -> None:
        chapter = CHAPTER.replace(
            "</body>",
            '<span epub:type="unknown" '
            'xmlns:epub="http://www.idpf.org/2007/ops">x</span></body>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unknown-epub-type.epub"
            create_epub(path, chapter=chapter)
            self.assert_same_result(path, "--usage")

    def test_edupub_navigation_requirements_match_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            "<dc:type>edupub</dc:type>"
            '<meta property="schema:accessibilityFeature">'
            "structuralNavigation</meta></metadata>",
        ).replace(
            'properties="nav"',
            'properties="nav data-nav"',
        ).replace(
            "</manifest>",
            '<item id="audio" href="audio.mp3" media-type="audio/mpeg"/>'
            '<item id="video" href="video.mp4" media-type="video/mp4"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "</body>",
            "<h3>Deep</h3>"
            '<span epub:type="pagebreak" id="p" '
            'xmlns:epub="http://www.idpf.org/2007/ops">1</span>'
            "<figure><figcaption>x</figcaption></figure>"
            "<table><tr><td>x</td></tr></table>"
            '<audio src="audio.mp3"></audio>'
            '<video src="video.mp4"></video>'
            "</body>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "edupub-navigation.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={
                    "EPUB/audio.mp3": b"ID3",
                    "EPUB/video.mp4": b"mp4",
                },
            )
            self.assert_same_diagnostics(
                path, "--profile", "edupub", "--usage"
            )

    def test_invalid_metadata_link_urls_match_java(self) -> None:
        cases = {
            "invalid-host": "http://[bad]",
            "space-path": "foo bar",
            "manifest-conflict": "chapter.xhtml",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, href in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "</metadata>",
                            f'<link rel="record" href="{href}"/>'
                            "</metadata>",
                        ),
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_epub3_text_html_spine_diagnostic_matches_java(self) -> None:
        package = PACKAGE.replace(
            'media-type="application/xhtml+xml"/>',
            'media-type="text/html"/>',
            1,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "text-html.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_ncx_non_content_reference_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        ).replace(
            'media-type="application/xhtml+xml"/>',
            'media-type="text/x-oeb1-css"/>',
            1,
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ncx-non-content.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path)

    def test_css_empty_reference_and_comment_only_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, css in (
                ("empty-reference", 'p{background:url("")}'),
                ("comment-only", "/* comment */"),
                ("empty-font-face", "@font-face {}"),
            ):
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/style.css": css},
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_css_diagnostic_locations_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        cases = {
            "font-face": "\n@font-face {\n}\n",
            "direction": "\np { direction: rtl; }\n",
            "import": '@import url("missing.css");',
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, css in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                    path,
                    package=package,
                    extra={"EPUB/style.css": css},
                    )
                    java, python = self.run_checker(path)
                    self.assertEqual(python.returncode, java.returncode)
                    self.assertEqual(
                    located_diagnostics(python),
                    located_diagnostics(java),
                    )

    def test_special_navigation_requires_heading_like_java(self) -> None:
        nav = NAV.replace(
            "</body>",
            '<nav epub:type="loa"><ol><li>'
            '<a href="chapter.xhtml">Audio</a></li></ol></nav></body>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "special-nav.epub"
            create_epub(path, nav=nav)
            self.assert_same_diagnostics(path)

    def test_picture_core_media_rule_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="foreign" href="foreign.bin" '
            'media-type="application/octet-stream"/></manifest>',
        )
        chapter = CHAPTER.replace(
            "</body>",
            '<picture><img src="foreign.bin" alt="x"/></picture></body>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "picture.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={"EPUB/foreign.bin": b"x"},
            )
            self.assert_same_diagnostics(path)

    def test_audio_does_not_require_fallback_for_video_like_java(
        self,
    ) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="media" href="media.avi" '
            'media-type="video/avi"/></manifest>',
        )
        chapter = CHAPTER.replace(
            "</body>", '<audio src="media.avi"></audio></body>'
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audio-media.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={"EPUB/media.avi": b"x"},
            )
            self.assert_same_result(path)

    def test_navigation_fragment_order_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml"',
        )
        nav = NAV.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml#second"',
        ).replace(
            "</ol>",
            '<li><a href="chapter.xhtml#first">First</a></li></ol>',
        )
        chapter = CHAPTER.replace(
            "<body>",
            '<body><p id="first">First</p><p id="second">Second</p>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nav-fragment-order.epub"
            create_epub(
                path,
                package=package,
                nav=nav,
                chapter=chapter,
            )
            self.assert_same_diagnostics(path, "--usage")

    def test_spec_css_rules_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        cases = {
            "direction": "p { direction: rtl; }",
            "unicode-bidi": "p { unicode-bidi: bidi-override; }",
            "empty-url": "@font-face { src: url(); }",
            "commented-property": "/* direction: rtl; */ p {}",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, css in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/style.css": css},
                    )
                    if name == "commented-property":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_css_tokenization_blockers_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "</head>",
            '<link rel="stylesheet" href="style.css"/></head>',
        )
        cases = {
            "comment-markup": (
                "/* url(comment-missing.png) and unmatched } { */"
                " p { color: red; }"
            ),
            "string-markup": (
                'p { content: "} url(string-missing.png) {"; color: red; }'
            ),
            "missing-colon": "p{color red;}",
            "resource": "p { background: url(missing.png); }",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, css in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={"EPUB/style.css": css},
                    )
                    if name in {"comment-markup", "string-markup"}:
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_inline_style_resources_match_java(self) -> None:
        cases = {
            "missing": 'body style="background:url(missing-inline.png)"',
            "comment": (
                'body style="/* url(comment-inline.png) } */ color:red"'
            ),
            "string": (
                """body style="content:'url(string-inline.png)' ; color:red" """
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, body in cases.items():
                with self.subTest(case=name):
                    chapter = CHAPTER.replace(
                        "<body>",
                        f"<{body}>",
                    )
                    path = Path(directory) / f"inline-{name}.epub"
                    create_epub(path, chapter=chapter)
                    if name == "missing":
                        self.assert_same_diagnostics(path)
                    else:
                        self.assert_same_result(path)

    def test_css_import_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        cases = {
            "missing": ('@import "missing.css";', None),
            "unmanifested": (
                '@import "base.css";',
                {"EPUB/base.css": "p{}"},
            ),
            "manifested": (
                '@import "base.css";',
                {"EPUB/base.css": "p{}"},
            ),
            "url-missing": ("@import url(missing.css);", None),
            "url-unmanifested": (
                "@import url(base.css);",
                {"EPUB/base.css": "p{}"},
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (css, resources) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    case_package = package
                    if name == "manifested":
                        case_package = package.replace(
                            "</manifest>",
                            '<item id="base" href="base.css" '
                            'media-type="text/css"/></manifest>',
                        )
                    create_epub(
                        path,
                        package=case_package,
                        extra={"EPUB/style.css": css, **(resources or {})},
                    )
                    if name == "manifested":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_epub2_spine_toc_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace(
            "<spine>", '<spine toc="ncx">'
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>'''
        cases = {
            "missing-toc": package.replace(' toc="ncx"', ""),
            "non-ncx-toc": package.replace(
                'toc="ncx"', 'toc="chapter"'
            ),
            "identifier-mismatch": package,
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, case_package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    case_ncx = (
                        ncx.replace("book-id", "bad")
                        if name == "identifier-mismatch"
                        else ncx
                    )
                    create_epub(
                        path,
                        package=case_package,
                        nav=None,
                        extra={"EPUB/toc.ncx": case_ncx},
                    )
                    self.assert_same_diagnostics(path)

    def test_accessibility_metadata_matrix_matches_java(self) -> None:
        cases = {
            "valid-schema": (
                '<meta property="schema:accessibilityFeature">'
                "structuralNavigation</meta>"
            ),
            "valid-a11y-prefix": (
                '<meta property="a11y:exemption">eaa-microenterprise</meta>'
            ),
            "unknown-a11y-property": '<meta property="a11y:unknown">x</meta>',
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, metadata in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "</metadata>", metadata + "</metadata>"
                        ),
                    )
                    if name == "unknown-a11y-property":
                        self.assert_same_diagnostics(path)
                    else:
                        self.assert_same_result(path)

    def test_opf_metadata_diagnostics_match_java(self) -> None:
        mutations = {
            "invalid-language": PACKAGE.replace(
                "<dc:language>en</dc:language>",
                "<dc:language>not_a_language</dc:language>",
            ),
            "invalid-modified": PACKAGE.replace(
                "2025-01-01T00:00:00Z", "yesterday"
            ),
            "duplicate-modified": PACKAGE.replace(
                "</metadata>",
                '<meta property="dcterms:modified">2025-01-02T00:00:00Z</meta>'
                "</metadata>",
            ),
            "cover-image-media-type": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" properties="cover-image"',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in mutations.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/style.css": "p{}"},
                    )
                    self.assert_same_diagnostics(path)

    def test_opf_structure_diagnostics_match_java(self) -> None:
        mutations = {
            "missing-unique-identifier": PACKAGE.replace(
                ' unique-identifier="book-id"', ""
            ),
            "bad-unique-identifier": PACKAGE.replace(
                'unique-identifier="book-id"',
                'unique-identifier="missing"',
            ),
            "missing-version": PACKAGE.replace('version="3.0" ', ""),
            "duplicate-manifest-id": PACKAGE.replace(
                '<item id="chapter"', '<item id="nav"'
            ),
            "duplicate-manifest-resource": PACKAGE.replace(
                'href="chapter.xhtml"', 'href="nav.xhtml"'
            ),
            "missing-nav": PACKAGE.replace(
                '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                "",
            ),
            "bad-spine-reference": PACKAGE.replace(
                'idref="chapter"', 'idref="missing"'
            ),
            "duplicate-spine-reference": PACKAGE.replace(
                "</spine>",
                '<itemref idref="chapter"/></spine>',
            ),
            "bad-spine-media": PACKAGE.replace(
                '<item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>',
                '<item id="chapter" href="chapter.xhtml" media-type="image/png"/>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in mutations.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/style.css": "p{}"},
                    )
                    self.assert_same_diagnostics(path)

    def test_manifest_property_cardinality_and_prefix_match_java(self) -> None:
        cases = {
            "comma-properties": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" properties="svg,mathml"',
            ),
            "prefixed-property": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" properties="foo:bar"',
            ),
            "duplicate-cover": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" '
                'properties="cover-image cover-image"',
            ),
            "multiple-unused": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" properties="svg mathml"',
            ),
            "metadata-value-list": PACKAGE.replace(
                "</metadata>",
                '<meta property="rendition:layout layout">x</meta>'
                "</metadata>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_guide_and_fallback_controls_match_java(self) -> None:
        cases = {
            "guide-non-content": (
                PACKAGE.replace(
                    "</manifest>",
                    '<item id="css" href="style.css" '
                    'media-type="text/css"/></manifest>',
                ).replace(
                    "</package>",
                    '<guide><reference type="cover" href="style.css"/>'
                    "</guide></package>",
                ),
                {"EPUB/style.css": "p{}"},
            ),
            "fallback-non-content": (
                PACKAGE.replace(
                    '<item id="chapter" href="chapter.xhtml" '
                    'media-type="application/xhtml+xml"/>',
                    '<item id="chapter" href="chapter.xhtml" '
                    'media-type="application/xhtml+xml" fallback="css"/>'
                    '<item id="css" href="style.css" media-type="text/css"/>',
                ),
                {"EPUB/style.css": "p{}"},
            ),
            "fallback-no-content-chain": (
                PACKAGE.replace(
                    '<item id="chapter" href="chapter.xhtml" '
                    'media-type="application/xhtml+xml"/>',
                    '<item id="chapter" href="chapter.xhtml" '
                    'media-type="application/xml" fallback="missing"/>',
                ),
                {},
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, extra) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, extra=extra)
                    if name == "fallback-non-content":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_data_navigation_property_in_spine_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" properties="data-nav"',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data-nav.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_fallback_cycle_and_chain_matrix_matches_java(self) -> None:
        cases = {
            "cycle": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" fallback="nav"',
            ).replace(
                'href="nav.xhtml"',
                'href="nav.xhtml" fallback="chapter"',
            ),
            "self": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" fallback="chapter"',
            ),
            "valid-chain": PACKAGE.replace(
                '<item id="chapter" href="chapter.xhtml" '
                'media-type="application/xhtml+xml"/>',
                '<item id="chapter" href="chapter.xhtml" '
                'media-type="application/xml" fallback="mid"/>'
                '<item id="mid" href="mid.xml" '
                'media-type="application/xml" fallback="end"/>'
                '<item id="end" href="end.xhtml" '
                'media-type="application/xhtml+xml"/>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={
                            "EPUB/mid.xml": "<x/>",
                            "EPUB/end.xhtml": CHAPTER,
                        },
                    )
                    if name == "valid-chain":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_empty_manifest_attribute_matrix_matches_java(self) -> None:
        cases = {
            "empty-id": PACKAGE.replace('id="chapter"', 'id=""'),
            "empty-href": PACKAGE.replace(
                'href="chapter.xhtml"', 'href=""'
            ),
            "invalid-linear": PACKAGE.replace(
                '<itemref idref="chapter"/>',
                '<itemref idref="chapter" linear="maybe"/>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_empty_font_face_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty-font-face.epub"
            create_epub(
                path,
                package=package,
                extra={"EPUB/style.css": "@font-face {}"},
            )
            self.assert_same_result(path)

    def test_ncx_duplicate_id_count_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace("<spine>", '<spine toc="ncx">').replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        )
        ncx = '''<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap>
    <navPoint id="same"><navLabel><text>A</text></navLabel>
      <content src="chapter.xhtml"/></navPoint>
    <navPoint id="same"><navLabel><text>B</text></navLabel>
      <content src="chapter.xhtml"/></navPoint>
  </navMap>
</ncx>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate-ncx-id.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path)

    def test_nav_property_media_type_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            'media-type="application/xhtml+xml" properties="nav"/>',
            'media-type="image/svg+xml" properties="nav"/>',
            1,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nav-svg.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_ocf_edge_case_matrix_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases = {
                "space": {"space name.txt": "x"},
                "line-feed": {"bad\nname": "x"},
                "control": {"bad\tname": "x"},
                "backslash": {"bad\\name": "x"},
                "non-ascii": {"caf\u00e9.txt": "x"},
                "trailing-dot": {"bad.": "x"},
                "metadata-resource": {"META-INF/bad.txt": "x"},
                "orphan": {"EPUB/orphan.txt": "x"},
                "mimetype-whitespace": None,
                "duplicate-entry": None,
                "wrong-mimetype": None,
            }
            for name, extra in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    if name == "mimetype-whitespace":
                        create_epub(
                            path,
                            include_mimetype=False,
                            extra={"mimetype": "application/epub+zip\n"},
                        )
                    elif name == "wrong-mimetype":
                        create_epub(
                            path,
                            include_mimetype=False,
                            extra={"mimetype": "bad"},
                        )
                    else:
                        create_epub(path, extra=extra)
                    if name == "duplicate-entry":
                        with zipfile.ZipFile(path, "a") as archive:
                            archive.writestr(
                                "mimetype", "application/epub+zip"
                            )
                    if name in {"non-ascii", "metadata-resource", "orphan"}:
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_corrupt_zip_header_controls_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for name, data in (
                ("short", b"PK"),
                ("junk", b"garbage"),
                ("empty", b""),
            ):
                with self.subTest(case=name):
                        path = Path(directory) / f"{name}.epub"
                        path.write_bytes(data)
                        self.assert_same_diagnostics(path)

    def test_ocf_structure_matrix_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing_container = Path(directory) / "missing-container.epub"
            with zipfile.ZipFile(missing_container, "w") as archive:
                archive.writestr(
                    "mimetype",
                    "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED,
                )
                archive.writestr("EPUB/package.opf", PACKAGE)
            self.assert_same_diagnostics(missing_container)

            extra_field = Path(directory) / "mimetype-extra.epub"
            with zipfile.ZipFile(extra_field, "w") as archive:
                info = zipfile.ZipInfo("mimetype")
                info.extra = b"\x00\x00\x00\x00"
                archive.writestr(info, "application/epub+zip")
                archive.writestr("META-INF/container.xml", CONTAINER)
                archive.writestr("EPUB/package.opf", PACKAGE)
                archive.writestr("EPUB/nav.xhtml", NAV)
                archive.writestr("EPUB/chapter.xhtml", CHAPTER)
            self.assert_same_diagnostics(extra_field)

            normalized_collision = Path(directory) / "normalized-collision.epub"
            create_epub(
                normalized_collision,
                extra={"Case.txt": "a", "case.txt": "b"},
            )
            self.assert_same_diagnostics(normalized_collision)

    def test_xhtml_reference_matrix_matches_java(self) -> None:
        cases = {
            "empty-title": CHAPTER.replace(
                "<title>Chapter</title>", "<title></title>"
            ),
            "empty-link": CHAPTER.replace(
                "</body>", '<a href="chapter.xhtml"></a></body>'
            ),
            "file-reference": CHAPTER.replace(
                "</body>", '<a href="file:///tmp/x">x</a></body>'
            ),
            "data-audio": CHAPTER.replace(
                "</body>", '<audio src="data:x"></audio></body>'
            ),
            "missing-reference": CHAPTER.replace(
                "</body>", '<a href="missing.xhtml">x</a></body>'
            ),
            "missing-fragment": CHAPTER.replace(
                "</body>", '<a href="chapter.xhtml#missing">x</a></body>'
            ),
            "invalid-entity": CHAPTER.replace("</body>", "&bogus;</body>"),
            "invalid-script-type": CHAPTER.replace(
                "</body>",
                '<script src="chapter.xhtml" type="text/plain"/></body>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, chapter in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, chapter=chapter)
                    if name in {"data-audio", "empty-link"}:
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_unknown_scheme_and_custom_data_attributes_match_java(self) -> None:
        cases = {
            "unknown-scheme": CHAPTER.replace(
                "</body>", '<a href="foo:bar">x</a></body>'
            ),
            "empty-data-attribute": CHAPTER.replace(
                "</body>", '<div data-="x"></div></body>'
            ),
            "uppercase-data-attribute": CHAPTER.replace(
                "</body>", '<div data-Foo="x"></div></body>'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, chapter in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, chapter=chapter)
                    self.assert_same_diagnostics(path)

    def test_epub3_rejects_fallback_style_attribute_like_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" fallback-style="missing"',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fallback-style.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_metadata_empty_and_mime_controls_match_java(self) -> None:
        cases = {
            "empty-creator": PACKAGE.replace(
                "</metadata>", "<dc:creator/></metadata>"
            ),
            "empty-publisher": PACKAGE.replace(
                "</metadata>", "<dc:publisher/></metadata>"
            ),
            "mime-mismatch": PACKAGE.replace(
                "</manifest>",
                '<item id="image" href="image.png" '
                'media-type="image/jpeg"/></manifest>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={
                            "EPUB/image.png":
                            b"\x89PNG\r\n\x1a\n" + b"x" * 20
                        },
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_manifest_required_media_type_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="missing-media" href="missing.bin"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing-media-type.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_rendition_layout_value_matrix_matches_java(self) -> None:
        cases = {
            "empty": "",
            "valid": "pre-paginated",
            "invalid": "continuous",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, value in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"layout-{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "</metadata>",
                            f'<meta property="rendition:layout">'
                            f"{value}</meta></metadata>",
                        ),
                    )
                    if name == "valid":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_epub3_irregular_doctype_matches_java(self) -> None:
        chapter = CHAPTER.replace(
            '<?xml version="1.0"?>',
            '<?xml version="1.0"?>\n'
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "x">',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "irregular-doctype.epub"
            create_epub(path, chapter=chapter)
            self.assert_same_diagnostics(path, "--usage")

    def test_html5_doctype_is_valid_like_java(self) -> None:
        chapter = CHAPTER.replace(
            '<?xml version="1.0"?>',
            '<?xml version="1.0"?>\n<!DOCTYPE html>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "html5-doctype.epub"
            create_epub(path, chapter=chapter)
            self.assert_same_result(path)

    def test_epub3_system_doctype_matches_java(self) -> None:
        chapter = CHAPTER.replace(
            '<?xml version="1.0"?>',
            '<?xml version="1.0"?>\n<!DOCTYPE html SYSTEM "x">',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "system-doctype.epub"
            create_epub(path, chapter=chapter)
            self.assert_same_diagnostics(path)

    def test_content_document_diagnostic_order_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="x" href="x.bin" '
            'media-type="application/octet-stream"/></manifest>',
        )
        cases = {
            "entity": CHAPTER.replace("</body>", "&nbsp;</body>"),
            "custom-domain": CHAPTER.replace(
                "</body>",
                '<div xmlns:x="http://w3.org/x" x:a="y">x</div></body>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, chapter in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={"EPUB/x.bin": b"x"},
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_html_semantic_warning_matrix_matches_java(self) -> None:
        edupub_package = PACKAGE.replace(
            "</metadata>",
            "<dc:type>edupub</dc:type>"
            '<meta property="schema:accessibilityFeature">'
            "structuralNavigation</meta></metadata>",
        )
        fixed_package = PACKAGE.replace(
            "</metadata>",
            '<meta property="rendition:layout">pre-paginated</meta>'
            "</metadata>",
        )
        cases = {
            "ssml-empty": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<span ssml:ph="" '
                    'xmlns:ssml="http://www.w3.org/2001/10/synthesis">'
                    "x</span></body>",
                ),
                None,
            ),
            "edupub-microdata": (
                edupub_package,
                CHAPTER.replace(
                    "</body>",
                    '<div itemscope="itemscope" '
                    'itemtype="https://schema.org/Book">x</div></body>',
                ),
                "edupub",
            ),
            "viewport-syntax": (
                fixed_package,
                CHAPTER.replace(
                    "</head>",
                    '<meta name="viewport" content="width=,height="/>'
                    "</head>",
                ),
                None,
            ),
            "invalid-url": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<a href="http://exa mple.com">x</a></body>',
                ),
                None,
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, chapter, profile) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, chapter=chapter)
                    arguments = ("--profile", profile) if profile else ()
                    self.assert_same_diagnostics(path, *arguments)

    def test_region_based_navigation_rule_matches_java(self) -> None:
        nav = NAV.replace(
            'epub:type="toc"', 'epub:type="toc region-based"'
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "region-based.epub"
            create_epub(path, nav=nav)
            self.assert_same_diagnostics(path)

    def test_alternate_stylesheet_requires_title_like_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "</head>",
            '<link rel="alternate stylesheet" href="style.css"/></head>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alternate-style.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={"EPUB/style.css": "p{}"},
            )
            self.assert_same_diagnostics(path)

    def test_fixed_layout_malformed_viewport_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            '<meta property="rendition:layout">pre-paginated</meta>'
            "</metadata>",
        )
        chapter = CHAPTER.replace(
            "</head>",
            '<meta name="viewport" content="width=abc;height"/></head>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "malformed-viewport.epub"
            create_epub(path, package=package, chapter=chapter)
            self.assert_same_diagnostics(path)

    def test_empty_required_dublin_core_metadata_matches_java(self) -> None:
        mutations = {
            "title": PACKAGE.replace(
                "<dc:title>Compatibility Test</dc:title>",
                "<dc:title/>",
            ),
            "identifier": PACKAGE.replace(
                "<dc:identifier id=\"book-id\">book-id</dc:identifier>",
                '<dc:identifier id="book-id"/>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in mutations.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"empty-{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_data_url_context_matrix_matches_java(self) -> None:
        cases = {
            "image": CHAPTER.replace(
                "</body>", '<img src="data:x"/></body>'
            ),
            "embed": CHAPTER.replace(
                "</body>", '<embed src="data:x"/></body>'
            ),
            "audio": CHAPTER.replace(
                "</body>", '<audio src="data:x"/></body>'
            ),
            "video": CHAPTER.replace(
                "</body>", '<video src="data:x"/></body>'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, chapter in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, chapter=chapter)
                    if name in {"audio", "video"}:
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_unknown_image_signature_with_non_image_extension_matches_java(
        self,
    ) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="image" href="image.bin" media-type="image/png"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unknown-image.epub"
            create_epub(
                path,
                package=package,
                extra={"EPUB/image.bin": b"abc"},
            )
            self.assert_same_diagnostics(path)

    def test_corrupt_mismatched_image_signature_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="image" href="image.png" '
            'media-type="image/jpeg"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mismatched-image.epub"
            create_epub(
                path,
                package=package,
                extra={
                    "EPUB/image.png":
                    b"\x89PNG\r\n\x1a\n" + b"0" * 40
                },
            )
            self.assert_same_diagnostics(path)

    def test_manifest_fragment_marks_resource_invalid_like_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml#section"',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest-fragment.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_pagination_source_controls_match_java(self) -> None:
        chapter = CHAPTER.replace(
            "</body>",
            '<span epub:type="pagebreak" '
            'xmlns:epub="http://www.idpf.org/2007/ops">1</span>'
            "</body>",
        )
        cases = {
            "none": PACKAGE,
            "source": PACKAGE.replace(
                "</metadata>", "<dc:source>print</dc:source></metadata>"
            ),
            "source-of": PACKAGE.replace(
                "</metadata>",
                '<dc:source id="src">print</dc:source>'
                '<meta refines="#src" property="source-of">pagination</meta>'
                "</metadata>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path, package=package, chapter=chapter
                    )
                    self.assert_same_result(path)

    def test_foreign_resource_fallback_matrix_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases = {
                "image": ("img", "src"),
                "object": ("object", "data"),
            }
            for name, (element, attribute) in cases.items():
                with self.subTest(case=name):
                    package = PACKAGE.replace(
                        "</manifest>",
                        '<item id="foreign" href="foreign.bin" '
                        'media-type="application/octet-stream"/>'
                        "</manifest>",
                    )
                    chapter = CHAPTER.replace(
                        "</body>",
                        f'<{element} {attribute}="foreign.bin"/></body>',
                    )
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={"EPUB/foreign.bin": b"x"},
                    )
                    self.assert_same_diagnostics(path)

    def test_stylesheet_and_svg_fragment_controls_match_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" properties="svg"',
        ).replace(
            "</manifest>",
            '<item id="style" href="style.css" media-type="text/css"/>'
            '<item id="symbols" href="symbols.svg" '
            'media-type="image/svg+xml"/></manifest>',
        )
        chapter = CHAPTER.replace(
            "</head>",
            '<link rel="stylesheet" href="style.css#x"/></head>',
        ).replace(
            "</body>",
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<use href="symbols.svg"/></svg></body>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fragment-controls.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={
                    "EPUB/style.css": "p{}",
                    "EPUB/symbols.svg": (
                        '<svg xmlns="http://www.w3.org/2000/svg">'
                        '<symbol id="x"/></svg>'
                    ),
                },
            )
            self.assert_same_result(path)

    def test_manifest_content_property_controls_match_java(self) -> None:
        cases = {
            "scripted-unused": (
                PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="chapter.xhtml" properties="scripted"',
                ),
                CHAPTER,
            ),
            "mathml-unused": (
                PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="chapter.xhtml" properties="mathml"',
                ),
                CHAPTER,
            ),
            "svg-unused": (
                PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="chapter.xhtml" properties="svg"',
                ),
                CHAPTER,
            ),
            "svg-undeclared": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<svg xmlns="http://www.w3.org/2000/svg">'
                    "<circle/></svg></body>",
                ),
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, chapter) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, chapter=chapter)
                    self.assert_same_diagnostics(path)

    def test_remote_https_and_http_resources_match_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" properties="remote-resources"',
        )
        with tempfile.TemporaryDirectory() as directory:
            for scheme in ("http", "https"):
                with self.subTest(scheme=scheme):
                    path = Path(directory) / f"{scheme}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=CHAPTER.replace(
                            "</body>",
                            f'<img src="{scheme}://example.com/x.png" '
                            'alt="x"/></body>',
                        ),
                    )
                    self.assert_same_diagnostics(path)

    def test_modified_datetime_variants_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            values = (
                "2025-01-01T00:00:00Z",
                "2025-01-01T00:00:00.123Z",
                "2025-01-01T00:00:00+09:00",
            )
            for index, value in enumerate(values):
                with self.subTest(value=value):
                    path = Path(directory) / f"modified-{index}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "2025-01-01T00:00:00Z", value
                        ),
                    )
                    if index == 0:
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_zip_archive_comment_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "comment.epub"
            create_epub(path)
            with zipfile.ZipFile(path, "a") as archive:
                archive.comment = b"archive comment"
            self.assert_same_result(path)

    def test_duplicate_resource_encoding_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, content, target in (
                (
                    "xhtml-utf16",
                    CHAPTER.encode("utf-16"),
                    "EPUB/chapter.xhtml",
                ),
                (
                    "xhtml-utf16le",
                    CHAPTER.encode("utf-16-le"),
                    "EPUB/chapter.xhtml",
                ),
                (
                    "css-utf16",
                    "p{}".encode("utf-16"),
                    "EPUB/style.css",
                ),
            ):
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/style.css": "p{}"},
                    )
                    with zipfile.ZipFile(path, "a") as archive:
                        archive.writestr(target, content)
                    self.assert_same_diagnostics(path)

    def test_valid_date_and_font_resources_match_java(self) -> None:
        font_package = PACKAGE.replace(
            "</manifest>",
            '<item id="font" href="font.ttf" '
            'media-type="font/ttf"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            for index, date in enumerate(("2013", "2013-01", "2013-01-01")):
                with self.subTest(date=date):
                    path = Path(directory) / f"date-{index}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "</metadata>",
                            f"<dc:date>{date}</dc:date></metadata>",
                        ),
                    )
                    self.assert_same_result(path)
            path = Path(directory) / "font.epub"
            create_epub(
                path,
                package=font_package,
                extra={"EPUB/font.ttf": b"\0\1\0\0bad"},
            )
            self.assert_same_result(path, "--usage")

    def test_css_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        cases = {
            "remote": "a{background:url(http://x.test/a)}",
            "missing": "a{background:url(missing.png)}",
            "fixed-position": "a{position:fixed}",
            "premature-open": "bad",
            "premature-close": "a{",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, css in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/style.css": css},
                    )
                    if name == "fixed-position":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_svg_matrix_matches_java(self) -> None:
        cases = {
            "bad-root": (
                '<?xml version="1.0"?>'
                '<xhtml xmlns="http://www.w3.org/1999/xhtml"/>'
            ),
            "xlink-reference": (
                '<?xml version="1.0"?>'
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                '<a xlink:href="missing"><text>x</text></a></svg>'
            ),
            "script": (
                '<?xml version="1.0"?>'
                '<svg xmlns="http://www.w3.org/2000/svg">'
                '<script type="text/plain"/></svg>'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, svg in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.svg"
                    path.write_text(svg, encoding="utf-8")
                    if name in {"script", "xlink-reference"}:
                        self.assert_same_result(path, "-m", "svg", "-v", "3.0")
                    else:
                        self.assert_same_diagnostics(
                            path, "-m", "svg", "-v", "3.0"
                        )

    def test_svg_href_and_xlink_value_mismatch_matches_java(
        self,
    ) -> None:
        chapter = CHAPTER.replace(
            "</body>",
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<a href="one" xlink:href="two"><text>x</text></a>'
            "</svg></body>",
        )
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" properties="svg"',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "svg-href-mismatch.epub"
            create_epub(path, package=package, chapter=chapter)
            self.assert_same_diagnostics(path, "--usage")

    def test_svg_href_and_xlink_equal_match_java(
        self,
    ) -> None:
        chapter = CHAPTER.replace(
            "</body>",
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<a href="chapter.xhtml" xlink:href="chapter.xhtml">'
            "<text>x</text></a></svg></body>",
        )
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" properties="svg"',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "svg-href-equal.epub"
            create_epub(path, package=package, chapter=chapter)
            self.assert_same_result(path, "--usage")

    def test_nav_reference_to_nonstandard_spine_type_matches_java(
        self,
    ) -> None:
        package = PACKAGE.replace(
            '<item id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"/>',
            '<item id="chapter" href="chapter.xhtml" '
            'media-type="application/pdf"/>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nonstandard-nav-target.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_image_signature_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="image" href="image.png" media-type="image/png"/>'
            "</manifest>",
        )
        cases = {
            "unknown-header": b"bad",
            "jpeg-header": b"\xff\xd8\xff\x00\xff\xd9",
            "truncated-png": b"\x89PNG\r\n\x1a\n" + b"\0" * 20,
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, image in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/image.png": image},
                    )
                    self.assert_same_diagnostics(path)

    def test_ncx_schema_matrix_matches_java(self) -> None:
        package = PACKAGE.replace('version="3.0"', 'version="2.0"').replace(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        ).replace("<spine>", '<spine toc="ncx">').replace(
            '<meta property="dcterms:modified">2025-01-01T00:00:00Z</meta>',
            "",
        )
        cases = {
            "missing-navmap": (
                '<?xml version="1.0"?>'
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" '
                'version="2005-1"><head><meta name="dtb:uid" content="x"/>'
                "</head><docTitle><text/></docTitle></ncx>"
            ),
            "missing-navpoint": (
                '<?xml version="1.0"?>'
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" '
                'version="2005-1"><head><meta name="dtb:uid" content=" y "/>'
                "</head><docTitle><text>x</text></docTitle><navMap/></ncx>"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, ncx in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        nav=None,
                        extra={"EPUB/toc.ncx": ncx},
                    )
                    self.assert_same_diagnostics(path)

    def test_navigation_matrix_matches_java(self) -> None:
        cases = {
            "duplicate-toc": NAV.replace(
                "</nav>",
                '</nav><nav epub:type="toc"><ol><li>'
                '<a href="chapter.xhtml">Again</a></li></ol></nav>',
            ),
            "missing-nav": NAV.replace(
                '<nav epub:type="toc"><ol><li><a href="chapter.xhtml">'
                "Chapter</a></li></ol></nav>",
                "",
            ),
            "landmarks-without-type": NAV.replace(
                'epub:type="toc"', 'epub:type="landmarks"'
            ),
            "remote-toc": NAV.replace(
                'href="chapter.xhtml"', 'href="https://example.com"'
            ),
            "page-list": NAV.replace(
                'epub:type="toc"', 'epub:type="page-list"'
            ),
            "remote-landmarks": NAV.replace(
                'epub:type="toc"', 'epub:type="landmarks"'
            ).replace(
                '<a href="chapter.xhtml">',
                '<a epub:type="landmark" href="https://example.com">',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, nav in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, nav=nav)
                    self.assert_same_diagnostics(path)

    def test_package_xml_matrix_matches_java(self) -> None:
        cases = {
            "duplicate-version": PACKAGE.replace(
                'version="3.0"', 'version="3.0" version="3.0"'
            ),
            "xml-version": PACKAGE.replace(
                '<?xml version="1.0"?>', '<?xml version="1.1"?>'
            ),
            "package-listed": PACKAGE.replace(
                "</manifest>",
                '<item id="opf" href="package.opf" '
                'media-type="application/oebps-package+xml"/>'
                "</manifest>",
            ),
            "commented-xml-version": PACKAGE.replace(
                '<?xml version="1.0"?>',
                '<!-- <?xml version="1.1"?> -->',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    if name == "commented-xml-version":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_opf_reference_matrix_matches_java(self) -> None:
        cases = {
            "query": PACKAGE.replace(
                'href="chapter.xhtml"', 'href="chapter.xhtml?x=1"'
            ),
            "missing-fallback": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" fallback="missing"',
            ),
            "fallback-cycle": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="chapter.xhtml" fallback="nav"',
            ).replace(
                'href="nav.xhtml"',
                'href="nav.xhtml" fallback="chapter"',
            ),
            "guide-missing": PACKAGE.replace(
                "</package>",
                '<guide><reference type="toc" href="missing.xhtml"/>'
                "</guide></package>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_fixed_layout_viewport_matrix_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            '<meta property="rendition:layout">pre-paginated</meta>'
            "</metadata>",
        )
        cases = {
            "missing": CHAPTER,
            "invalid": CHAPTER.replace(
                "</head>",
                '<meta name="viewport" content="width=abc,height=-1"/>'
                "</head>",
            ),
            "duplicate": CHAPTER.replace(
                "</head>",
                '<meta name="viewport" '
                'content="width=device-width,height=device-height"/>'
                '<meta name="viewport" '
                'content="width=device-width,height=device-height"/>'
                "</head>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, chapter in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, chapter=chapter)
                    self.assert_same_diagnostics(path, "--usage")

    def test_embedded_svg_and_mathml_usage_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            '<meta property="rendition:layout">pre-paginated</meta>'
            "</metadata>",
        )
        cases = {
            "mathml-no-alt": CHAPTER.replace(
                "</body>",
                '<math xmlns="http://www.w3.org/1998/Math/MathML">'
                "<mi>x</mi></math></body>",
            ),
            "svg-no-name": CHAPTER.replace(
                "</body>",
                '<svg xmlns="http://www.w3.org/2000/svg">'
                '<a href="chapter.xhtml"><circle/></a></svg></body>',
            ),
            "xlink": CHAPTER.replace(
                "</body>",
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink">'
                '<a xlink:href="chapter.xhtml"><text>x</text></a>'
                "</svg></body>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, chapter in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, chapter=chapter)
                    self.assert_same_diagnostics(path, "--usage")

    def test_svg_fixed_layout_viewbox_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            '<meta property="rendition:layout">pre-paginated</meta>'
            "</metadata>",
        ).replace(
            '<item id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"/>',
            '<item id="chapter" href="chapter.svg" '
            'media-type="image/svg+xml"/>',
        ).replace(
            '<itemref idref="chapter"/>',
            '<itemref idref="chapter"/>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "svg-viewbox.epub"
            create_epub(
                path,
                package=package,
                nav=NAV.replace("chapter.xhtml", "chapter.svg"),
                extra={
                    "EPUB/chapter.svg":
                    '<?xml version="1.0"?><svg '
                    'xmlns="http://www.w3.org/2000/svg"/>'
                },
            )
            self.assert_same_diagnostics(path)

    def test_metadata_prefix_refinement_matrix_matches_java(self) -> None:
        cases = {
            "malformed-prefix": PACKAGE.replace(
                "<package xmlns=", '<package prefix=" :" xmlns='
            ),
            "undeclared-prefix": PACKAGE.replace(
                "</metadata>",
                '<meta property="foo:bar">x</meta></metadata>',
            ),
            "cycle": PACKAGE.replace(
                "</metadata>",
                '<meta id="a" refines="#b" property="role">x</meta>'
                '<meta id="b" refines="#a" property="role">y</meta>'
                "</metadata>",
            ),
            "missing-target": PACKAGE.replace(
                "</metadata>",
                '<meta refines="#nope" property="role">x</meta>'
                "</metadata>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_prefix_declaration_error_matrix_matches_java(self) -> None:
        cases = {
            "missing-colon": "foo http://example.com/",
            "missing-space": "foo:http://example.com/",
            "missing-uri": "foo:",
            "reserved-dc": "dc: http://purl.org/dc/elements/1.1/",
            "reserved-rendition": "rendition: http://example.com/",
            "no-uri": "foo",
            "no-spacing": "foo:bar baz:qux",
            "non-reserved-dc": "dc: x",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, prefix in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "<package xmlns=",
                            f'<package prefix="{prefix}" xmlns=',
                        ),
                    )
                    if name == "non-reserved-dc":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_reserved_and_invalid_prefix_uri_matrix_matches_java(self) -> None:
        cases = {
                    "underscore": "_: http://example.com/",
                    "a11y": "a11y: http://www.idpf.org/epub/vocab/a11y#",
                    "invalid-uri": "foo: http://[bad]",
                    "double-colon": "foo:: x",
        }
        with tempfile.TemporaryDirectory() as directory:
                    for name, prefix in cases.items():
                        with self.subTest(case=name):
                            path = Path(directory) / f"{name}.epub"
                            create_epub(
                                path,
                                package=PACKAGE.replace(
                                    "<package xmlns=",
                                    f'<package prefix="{prefix}" xmlns=',
                                ),
                            )
                            if name == "double-colon":
                                self.assert_same_result(path)
                            else:
                                self.assert_same_diagnostics(path)

    def test_opf_role_and_page_map_attributes_match_java(self) -> None:
        cases = {
                    "invalid-role": PACKAGE.replace(
                        "<metadata xmlns:dc=",
                        '<metadata xmlns:opf="http://www.idpf.org/2007/opf" '
                        "xmlns:dc=",
                    ).replace(
                        "</metadata>",
                        '<dc:creator opf:role="bogus">X</dc:creator>'
                        "</metadata>",
                    ),
                    "page-map": PACKAGE.replace(
                        "<spine>", '<spine page-map="map">'
                    ).replace(
                        "</manifest>",
                        '<item id="map" href="map.xml" '
                        'media-type="application/xml"/></manifest>',
                    ),
        }
        with tempfile.TemporaryDirectory() as directory:
                    for name, package in cases.items():
                        with self.subTest(case=name):
                            path = Path(directory) / f"{name}.epub"
                            extra = (
                                {"EPUB/map.xml": "<page-map/>"}
                                if name == "page-map"
                                else None
                            )
                            create_epub(path, package=package, extra=extra)
                            self.assert_same_diagnostics(path)

    def test_guide_reference_to_package_fragment_matches_java(self) -> None:
        package = PACKAGE.replace(
                    "</package>",
                    '<guide><reference type="text" href="package.opf#section"/>'
                    "</guide></package>",
        )
        with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "package-fragment.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_empty_dc_creator_and_invalid_month_match_java(self) -> None:
        cases = {
            "empty-creator": "<dc:creator/>",
            "invalid-month": "<dc:date>2013-13</dc:date>",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, metadata in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "</metadata>", metadata + "</metadata>"
                        ),
                    )
                    self.assert_same_diagnostics(path)

    def test_media_overlay_wrong_association_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="missing"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">1s</meta>'
            '<meta property="media:duration" refines="#one">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="one" href="one.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="two" href="two.smil" '
            'media-type="application/smil+xml"/></manifest>',
        )
        smil = '''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="chapter.xhtml"><par>
    <text src="chapter.xhtml"/>
  </par></seq></body>
</smil>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wrong-overlay.epub"
            create_epub(
                path,
                package=package,
                extra={
                    "EPUB/one.smil": smil,
                    "EPUB/two.smil": smil,
                },
            )
            self.assert_same_diagnostics(path)

    def test_overlay_missing_reference_and_fragment_warnings_match_java(
        self,
    ) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</metadata>",
            '<meta property="media:duration">1s</meta>'
            '<meta property="media:duration" refines="#overlay">1s</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="svg" href="image.svg" '
            'media-type="image/svg+xml"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, href in (
                ("xhtml-fragment", "chapter.xhtml#epubcfi(/6/2)"),
                ("svg-fragment", "image.svg#epubcfi(/6/2)"),
                ("missing-fragment", "chapter.xhtml#missing"),
            ):
                with self.subTest(case=name):
                    smil = f'''<?xml version="1.0"?>
<smil xmlns="http://www.w3.org/ns/SMIL"
      xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">
  <body><seq epub:textref="{href}"><par>
    <text src="{href}"/>
  </par></seq></body>
</smil>'''
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={
                            "EPUB/overlay.smil": smil,
                            "EPUB/image.svg": (
                                '<svg xmlns="http://www.w3.org/2000/svg">'
                                '<g id="x"/></svg>'
                            ),
                        },
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_custom_attribute_namespace_domain_matches_java(self) -> None:
        chapter = CHAPTER.replace(
            "</body>",
            '<div xmlns:x="http://idpf.org/custom" x:value="y">'
            "x</div></body>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-namespace.epub"
            create_epub(path, chapter=chapter)
            self.assert_same_diagnostics(path)

    def test_region_based_navigation_fixed_layout_match_java(self) -> None:
        package = PACKAGE.replace(
            'properties="nav"',
            'properties="nav data-nav"',
        )
        nav = NAV.replace(
            'epub:type="toc"',
            'epub:type="toc region-based"',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "region-link.epub"
            create_epub(path, package=package, nav=nav)
            self.assert_same_diagnostics(path)

    def test_reserved_metadata_vocabulary_matrix_matches_java(self) -> None:
        cases = {
            "rendition-unknown": PACKAGE.replace(
                "</metadata>",
                '<meta property="rendition:wat">x</meta></metadata>',
            ),
            "a11y-unknown": PACKAGE.replace(
                "</metadata>",
                '<meta property="a11y:wat">x</meta></metadata>',
            ),
            "schema-custom": PACKAGE.replace(
                "</metadata>",
                '<meta property="schema:wat">x</meta></metadata>',
            ),
            "schema-empty": PACKAGE.replace(
                "</metadata>",
                '<meta property="schema:accessibilityFeature"/>'
                "</metadata>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    if name == "schema-custom":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_svg_namespace_root_matrix_matches_java(self) -> None:
        cases = {
            "math-namespace": (
                '<?xml version="1.0"?><svg '
                'xmlns="http://www.w3.org/1998/Math/MathML"/>'
            ),
            "math-root": (
                '<?xml version="1.0"?><math '
                'xmlns="http://www.w3.org/2000/svg"/>'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, svg in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.svg"
                    path.write_text(svg, encoding="utf-8")
                    self.assert_same_diagnostics(
                        path, "-m", "svg", "-v", "3.0"
                    )

    def test_custom_prefix_and_collection_role_matches_java(self) -> None:
        cases = {
            "valid-custom-prefix": PACKAGE.replace(
                "<package xmlns=",
                '<package prefix="foo: http://example.com/" xmlns=',
            ).replace(
                "</metadata>",
                '<meta property="foo:bar">x</meta></metadata>',
            ),
            "invalid-collection-role": PACKAGE.replace(
                "</metadata>",
                '<meta id="c" property="belongs-to-collection">C</meta>'
                '<meta refines="#c" property="collection-role">bad</meta>'
                "</metadata>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    if name == "valid-custom-prefix":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_remote_manifest_resource_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="https://example.com/chapter.xhtml" '
            'properties="remote-resources"',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "remote-manifest.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_scripted_unreferenced_remote_manifest_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" properties="scripted"',
        ).replace(
            "</manifest>",
            '<item id="remote" href="https://example.com/image.png" '
            'media-type="image/png"/>'
            "</manifest>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scripted-remote.epub"
            create_epub(
                path,
                package=package,
                chapter=CHAPTER.replace(
                    "</body>",
                    "<script>fetch('https://example.com/image.png')</script>"
                    "</body>",
                ),
            )
            java, _ = self.run_checker(path, "--usage")
            self.assertIn("RSC-006b", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(path, "--usage")

    def test_epub2_nondefault_profile_matches_java(self) -> None:
        package = PACKAGE.replace('version="3.0"', 'version="2.0"').replace(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
            'properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace("<spine>", '<spine toc="ncx">').replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        )
        ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "epub2-profile.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            java, _ = self.run_checker(path, "--profile", "edupub", "--usage")
            self.assertIn("PKG-023", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(
                path, "--profile", "edupub", "--usage"
            )

    def test_informative_svg_error_matches_java(self) -> None:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            "<rect><circle/></rect></svg>"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "informative.svg"
            path.write_text(svg, encoding="utf-8")
            java, _ = self.run_checker(
                path, "--mode", "svg", "-v", "3.0", "--usage"
            )
            self.assertIn("RSC-025", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(
                path, "--mode", "svg", "-v", "3.0", "--usage"
            )

    def test_publication_metadata_dates_match_java(self) -> None:
        cases = {
            "invalid-calendar": (
                '<dc:date>2013-02-31</dc:date>'
            ),
            "invalid-syntax": (
                "<dc:date>2013/01/01</dc:date>"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, date in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "</metadata>", date + "</metadata>"
                        ),
                    )
                    self.assert_same_result(path)

    def test_multiple_renditions_match_java(self) -> None:
        container = CONTAINER.replace(
            "</rootfiles>",
            '<rootfile full-path="EPUB/package2.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles>',
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, metadata in (
                ("missing-metadata", None),
                (
                    "invalid-metadata",
                    '<metadata xmlns="http://www.idpf.org/2013/rendition"/>',
                ),
            ):
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    with zipfile.ZipFile(path, "w") as archive:
                        archive.writestr(
                            "mimetype",
                            "application/epub+zip",
                            compress_type=zipfile.ZIP_STORED,
                        )
                        archive.writestr(
                            "META-INF/container.xml", container
                        )
                        archive.writestr("EPUB/package.opf", PACKAGE)
                        archive.writestr("EPUB/package2.opf", PACKAGE)
                        archive.writestr("EPUB/nav.xhtml", NAV)
                        archive.writestr("EPUB/chapter.xhtml", CHAPTER)
                        if metadata is not None:
                            archive.writestr(
                                "META-INF/metadata.xml", metadata
                            )
                    self.assert_same_result(path)

    def test_secondary_renditions_are_validated_independently_like_java(
        self,
    ) -> None:
        container = CONTAINER.replace(
            "</rootfiles>",
            '<rootfile full-path="EPUB/second.opf" '
            'media-type="application/oebps-package+xml" '
            'rendition:layout="reflowable" '
            'xmlns:rendition="http://www.idpf.org/2013/rendition"/>'
            "</rootfiles>",
        )
        metadata = """<?xml version="1.0"?>
<metadata xmlns="http://www.idpf.org/2013/metadata"
          xmlns:dc="http://purl.org/dc/elements/1.1/"
          unique-identifier="publication-id">
  <dc:identifier id="publication-id">publication-id</dc:identifier>
  <meta property="dcterms:modified">2025-01-01T00:00:00Z</meta>
</metadata>"""
        cases = {
            "missing-title": PACKAGE.replace(
                "<dc:title>Compatibility Test</dc:title>", ""
            ),
            "missing-resource": PACKAGE.replace(
                'href="chapter.xhtml"', 'href="missing.xhtml"'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        container=container,
                        extra={
                            "EPUB/second.opf": package,
                            "META-INF/metadata.xml": metadata,
                        },
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_encryption_structure_and_targets_match_java(self) -> None:
        header = """<?xml version="1.0"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
 xmlns:enc="http://www.w3.org/2001/04/xmlenc#">"""
        valid_data = """<enc:EncryptedData>
  <enc:EncryptionMethod
   Algorithm="http://www.w3.org/2001/04/xmlenc#aes256-cbc"/>
  <enc:CipherData><enc:CipherReference
   URI="EPUB/chapter.xhtml"/></enc:CipherData>
</enc:EncryptedData>"""
        cases = {
            "wrong-root": "<encryption/>",
            "unexpected-child": header
            + valid_data.replace(
                "</enc:EncryptedData>",
                "<unexpected/></enc:EncryptedData>",
            )
            + "</encryption>",
            "missing-uri": header
            + valid_data.replace('URI="EPUB/chapter.xhtml"', "")
            + "</encryption>",
            "missing-target": header
            + valid_data.replace(
                'URI="EPUB/chapter.xhtml"', 'URI="EPUB/missing.xhtml"'
            )
            + "</encryption>",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, encryption in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        extra={"META-INF/encryption.xml": encryption},
                    )
                    self.assert_same_diagnostics(path)

    def test_uri_scheme_matrix_matches_java(self) -> None:
        cases = {
            "unknown-scheme": PACKAGE.replace(
                'href="chapter.xhtml"', 'href="foo:bar"'
            ),
            "http-remote": PACKAGE.replace(
                'href="chapter.xhtml"',
                'href="http://example.com/x" '
                'properties="remote-resources"',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path, "--usage")

    def test_invalid_manifest_and_content_url_encoding_matches_java(self) -> None:
        cases = {
            "manifest-percent": (
                PACKAGE.replace(
                    'href="chapter.xhtml"', 'href="%ZZ"'
                ),
                CHAPTER,
            ),
            "content-space": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>", '<a href="foo bar">x</a></body>'
                ),
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, chapter) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path, package=package, chapter=chapter
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_valid_percent_encoding_in_manifest_path_matches_java(
        self,
    ) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"', 'href="%5Bbad"'
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "encoded-path.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path, "--usage")

    def test_duplicate_metadata_id_and_role_refines_match_java(self) -> None:
        cases = {
            "duplicate-id": PACKAGE.replace(
                'id="book-id"', 'id="same"'
            ).replace(
                "</metadata>",
                '<dc:creator id="same">Author</dc:creator></metadata>',
            ),
            "role-without-refines": PACKAGE.replace(
                "</metadata>",
                '<meta property="role">aut</meta></metadata>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_epub2_legacy_media_type_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            "",
        ).replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        ).replace(
            "<spine>", '<spine toc="chapter">'
        ).replace(
            'media-type="application/xhtml+xml"/>',
            'media-type="text/html"/>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "epub2-legacy-media.epub"
            create_epub(path, package=package, nav=None)
            self.assert_same_diagnostics(path)

    def test_valid_page_list_matrix_matches_java(self) -> None:
        chapter = CHAPTER.replace(
            "</body>",
            '<span epub:type="pagebreak" id="p1" '
            'xmlns:epub="http://www.idpf.org/2007/ops"/></body>',
        )
        nav = NAV.replace(
            "</body>",
            '<nav epub:type="page-list"><ol><li>'
            '<a href="chapter.xhtml#p1">1</a></li></ol></nav></body>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid-page-list.epub"
            create_epub(path, chapter=chapter, nav=nav)
            self.assert_same_result(path)

    def test_metadata_link_relationships_match_java(self) -> None:
        cases = {
            "manifest-and-link": (
                PACKAGE.replace(
                    "</manifest>",
                    '<item id="record" href="record.xml" '
                    'media-type="application/xml"/></manifest>',
                ).replace(
                    "</metadata>",
                    '<link rel="record" href="record.xml" '
                    'media-type="application/xml"/></metadata>',
                ),
                {"EPUB/record.xml": "<x/>"},
            ),
            "alternate-and-record": (
                PACKAGE.replace(
                    "</metadata>",
                    '<link rel="alternate record" href="record.xml" '
                    'media-type="application/xml"/></metadata>',
                ),
                {"EPUB/record.xml": "<x/>"},
            ),
            "voicing-non-audio": (
                PACKAGE.replace(
                    "</metadata>",
                    '<link rel="voicing" href="voice.png" '
                    'media-type="image/png"/></metadata>',
                ),
                {"EPUB/voice.png": b"x"},
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, extra) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, extra=extra)
                    self.assert_same_diagnostics(path, "--usage")

    def test_non_linear_reachability_matches_java(self) -> None:
        unreachable = PACKAGE.replace(
            '<item id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"/>',
            '<item id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"/>'
            '<item id="nonlinear" href="nonlinear.xhtml" '
            'media-type="application/xhtml+xml"/>',
        ).replace(
            "</spine>",
            '<itemref idref="nonlinear" linear="no"/></spine>',
        )
        reachable = unreachable.replace(
            "</body>", '<a href="nonlinear.xhtml">Supplement</a></body>'
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, package, chapter in (
                ("unreachable", unreachable, CHAPTER),
                (
                    "reachable",
                    unreachable,
                    CHAPTER.replace(
                        "</body>",
                        '<a href="nonlinear.xhtml">Supplement</a></body>',
                    ),
                ),
            ):
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={"EPUB/nonlinear.xhtml": CHAPTER},
                    )
                    if name == "reachable":
                        self.assert_same_result(path)
                    else:
                        self.assert_same_diagnostics(path)

    def test_unreferenced_script_usage_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="script" href="script.js" '
            'media-type="text/ecmascript"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unused-script.epub"
            create_epub(
                path,
                package=package,
                extra={"EPUB/script.js": "x"},
            )
            self.assert_same_result(path, "--usage")

    def test_javascript_media_type_usage_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for index, media_type in enumerate((
                "text/javascript",
                "application/javascript",
                "text/ecmascript",
                "application/ecmascript",
            )):
                with self.subTest(media_type=media_type):
                    package = PACKAGE.replace(
                        "</manifest>",
                        '<item id="script" href="script.js" '
                        f'media-type="{media_type}"/></manifest>',
                    ).replace(
                        'href="chapter.xhtml"'
                        ' media-type="application/xhtml+xml"/>',
                        'href="chapter.xhtml" '
                        'media-type="application/xhtml+xml" '
                        'properties="scripted"/>',
                    )
                    chapter = CHAPTER.replace(
                        "</body>", '<script src="script.js"/></body>'
                    )
                    path = Path(directory) / f"script-{index}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={"EPUB/script.js": "x"},
                    )
                    self.assert_same_result(path, "--usage")

    def test_metadata_link_media_type_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "local-link.epub"
            create_epub(
                path,
                package=PACKAGE.replace(
                    "</metadata>",
                    '<link rel="record" href="record.xml"/>'
                    "</metadata>",
                ),
                extra={"EPUB/record.xml": "<x/>"},
            )
            self.assert_same_diagnostics(path)

    def test_link_media_type_and_package_fragment_matrix_matches_java(self) -> None:
        cases = {
            "remote-link": PACKAGE.replace(
                "</metadata>",
                '<link rel="record" href="https://example.com/x"/>'
                "</metadata>",
            ),
            "data-link": PACKAGE.replace(
                "</metadata>",
                '<link rel="record" href="data:x" '
                'media-type="application/xml"/></metadata>',
            ),
            "package-fragment": PACKAGE.replace(
                "</metadata>",
                '<link rel="record" href="#chapter" '
                'media-type="application/xhtml+xml"/></metadata>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path)

    def test_dictionary_profile_content_and_map_rules_match_java(self) -> None:
        package = PACKAGE.replace(
            "<dc:language>en</dc:language>",
            "<dc:type>dictionary</dc:type>"
            '<meta property="source-language">en</meta>'
            '<meta property="target-language">ja</meta>'
            "<dc:language>en</dc:language><dc:language>ja</dc:language>",
        )
        chapter = CHAPTER.replace(
            "<body>",
            '<body epub:type="dictionary" '
            'xmlns:epub="http://www.idpf.org/2007/ops">',
        )
        cases = {
            "no-map": (
                package,
                chapter,
                {},
            ),
            "wrong-map-media-type": (
                package.replace(
                    "</manifest>",
                    '<item id="map" href="map.xml" '
                    'media-type="application/xml" '
                    'properties="dictionary search-key-map"/>'
                    "</manifest>",
                ),
                chapter.replace(
                    "<body ", '<body '
                ).replace(
                    "</body>",
                    "<article><dfn>term</dfn></article></body>",
                ),
                {"EPUB/map.xml": "<search-key-map/>"},
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (case_package, case_chapter, extra) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=case_package,
                        chapter=case_chapter,
                        extra=extra,
                    )
                    self.assert_same_diagnostics(path, "--profile", "dict")

    def test_collection_profile_resource_rules_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for name, role, href, content in (
                ("index-xhtml", "index", "chapter.xhtml", CHAPTER),
                ("index-css", "index", "style.css", "p{}"),
                ("preview-css", "preview", "style.css", "p{}"),
                (
                    "preview-cfi",
                    "preview",
                    "chapter.xhtml#epubcfi(/6/2)",
                    CHAPTER,
                ),
            ):
                with self.subTest(case=name):
                    package = PACKAGE.replace(
                        "</manifest>",
                        '<item id="css" href="style.css" '
                        'media-type="text/css"/></manifest>',
                    ).replace(
                        "</package>",
                        f'<collection role="{role}">'
                        f'<link href="{href}"/></collection></package>',
                    )
                    if role == "preview":
                        package = package.replace(
                            "</metadata>",
                            "<dc:type>preview</dc:type>"
                            "<dc:source>source.epub</dc:source>"
                            "</metadata>",
                        )
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        extra={"EPUB/style.css": "p{}"},
                    )
                    profile = "idx" if role == "index" else role
                    if name == "index-css":
                        self.assert_same_diagnostics(
                            path, "--profile", profile
                        )
                    elif name == "index-xhtml":
                        self.assert_same_diagnostics(
                            path, "--profile", profile
                        )
                    else:
                        self.assert_same_diagnostics(
                            path, "--profile", profile
                        )

    def test_collection_role_triggers_profile_rules_like_java(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases = {
                "index": (
                    '<collection role="index">'
                    '<link href="chapter.xhtml"/></collection>',
                    (),
                ),
                "preview": (
                    '<collection role="preview">'
                    '<link href="chapter.xhtml"/></collection>',
                    (),
                ),
            }
            for name, (collection, arguments) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "</package>",
                            collection + "</package>",
                        ),
                    )
                    self.assert_same_diagnostics(path, *arguments)

    def test_index_profile_structure_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" properties="index"',
        )
        chapter = CHAPTER.replace(
            "</body>",
            '<div epub:type="index" '
            'xmlns:epub="http://www.idpf.org/2007/ops">'
            '<div epub:type="index-entry-list">'
            '<div epub:type="index-entry"><a href="#x">x</a></div>'
            "</div></div></body>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index-profile.epub"
            create_epub(path, package=package, chapter=chapter)
            self.assert_same_diagnostics(path, "--profile", "idx")

    def test_anchor_to_application_or_text_resource_matches_java(
        self,
    ) -> None:
        for name, media_type in (
            ("pdf", "application/pdf"),
            ("plain", "text/plain"),
            ("video", "video/mp4"),
            ("audio", "audio/mpeg"),
        ):
            with self.subTest(media_type=media_type):
                package = PACKAGE.replace(
                    "</manifest>",
                    f'<item id="{name}" href="{name}.bin" '
                    f'media-type="{media_type}"/></manifest>',
                )
                chapter = CHAPTER.replace(
                    "</body>",
                    f'<a href="{name}.bin">resource</a></body>',
                )
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={f"EPUB/{name}.bin": b"x"},
                    )
                    self.assert_same_diagnostics(path)

    def test_reference_resolution_context_matrix_matches_java(self) -> None:
        cases = {
            "encoded-manifest": (
                PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="%63hapter.xhtml"',
                ),
                CHAPTER,
            ),
            "uppercase-manifest": (
                PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="CHAPTER.XHTML"',
                ),
                CHAPTER,
            ),
            "manifest-fragment": (
                PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="chapter.xhtml#"',
                ),
                CHAPTER,
            ),
            "nav-target": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<a href="nav.xhtml#toc">navigation</a></body>',
                ),
            ),
            "remote-anchor": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<a href="https://example.com">remote</a></body>',
                ),
            ),
            "remote-image": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<img src="https://example.com" alt="remote"/></body>',
                ),
            ),
            "image-fragment": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<img src="#missing" alt="fragment"/></body>',
                ),
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, chapter) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, chapter=chapter)
                    self.assert_same_result(path)

    def test_archive_structure_and_encoding_edges_match_java(self) -> None:
        second_root = CONTAINER.replace(
            "</rootfiles>",
            '<rootfile full-path="EPUB/second.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles>',
        )
        cases = {
            "missing-rootfile": {
                "container": second_root,
            },
            "invalid-encoding": {
                "package": PACKAGE.replace(
                    'encoding="UTF-8"', 'encoding="ISO-8859-1"'
                ).replace(
                    '<?xml version="1.0"?>',
                    '<?xml version="1.0" encoding="ISO-8859-1"?>',
                ),
            },
            "absolute-manifest-href": {
                "package": PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="/EPUB/chapter.xhtml"',
                ),
            },
            "trailing-slash-manifest-href": {
                "package": PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="chapter.xhtml/"',
                ),
            },
            "backslash-manifest-href": {
                "package": PACKAGE.replace(
                    'href="chapter.xhtml"',
                    r'href="chapter\thesis.xhtml"',
                ),
                "extra": {"EPUB/chapter\\thesis.xhtml": CHAPTER},
            },
            "unicode-manifest-href": {
                "package": PACKAGE.replace(
                    'href="chapter.xhtml"',
                    'href="caf%C3%A9.xhtml"',
                ),
                "extra": {"EPUB/café.xhtml": CHAPTER},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, options in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, **options)
                    self.assert_same_diagnostics(path)
            path = Path(directory) / "duplicate-entry.epub"
            create_epub(path)
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr("EPUB/chapter.xhtml", b"duplicate")
            self.assert_same_diagnostics(path)

    def test_portable_package_diagnostics_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)

            bad_header = directory_path / "bad-header.epub"
            bad_header.write_bytes(b"X" * 58)
            self.assert_same_diagnostics(bad_header)

            unicode_name = directory_path / "unicode-name.epub"
            create_epub(
                unicode_name,
                extra={"EPUB/café.xhtml": CHAPTER},
            )
            java, _ = self.run_checker(unicode_name, "--usage")
            self.assertIn("PKG-012", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(unicode_name, "--usage")

            second_root = CONTAINER.replace(
                "</rootfiles>",
                '<rootfile full-path="EPUB/package2.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles>',
            )
            package2 = PACKAGE.replace('version="3.0"', 'version="2.0"').replace(
                '<item id="nav" href="nav.xhtml" '
                'media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" '
                'media-type="application/x-dtbncx+xml"/>',
            ).replace("<spine>", '<spine toc="ncx">').replace(
                '<meta property="dcterms:modified">'
                "2025-01-01T00:00:00Z</meta>",
                "",
            )
            multiple = directory_path / "multiple-renditions.epub"
            create_epub(
                multiple,
                package=package2,
                container=second_root,
                nav=None,
                extra={
                    "EPUB/package2.opf": package2,
                    "EPUB/toc.ncx": """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="chapter"><navLabel><text>Chapter</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>""",
                },
            )
            java, _ = self.run_checker(multiple)
            self.assertIn("PKG-013", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(multiple)

            meta_inf = directory_path / "meta-inf-resource.epub"
            create_epub(
                meta_inf,
                package=PACKAGE.replace(
                    "</manifest>",
                    '<item id="metadata-resource" href="../META-INF/data.txt" '
                    'media-type="text/plain"/></manifest>',
                ),
                extra={"META-INF/data.txt": "x"},
            )
            java, _ = self.run_checker(meta_inf)
            self.assertIn("PKG-025", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(meta_inf)

            invalid_encoding = directory_path / "invalid-name-encoding.epub"
            create_epub(
                invalid_encoding,
                extra={"EPUB/café.xhtml": CHAPTER},
            )
            data = bytearray(invalid_encoding.read_bytes()).replace(
                b"caf\xc3\xa9.xhtml", b"caf\xc3\xff.xhtml"
            )
            for signature in (b"PK\x03\x04", b"PK\x01\x02"):
                offset = 0
                while True:
                    index = data.find(signature, offset)
                    if index < 0:
                        break
                    flags_offset = 8 if signature == b"PK\x03\x04" else 10
                    flags = struct.unpack_from("<H", data, index + flags_offset)[0]
                    struct.pack_into(
                        "<H", data, index + flags_offset, flags & ~0x800
                    )
                    offset = index + 4
            invalid_encoding.write_bytes(data)
            java, _ = self.run_checker(invalid_encoding, "--usage")
            self.assertIn("PKG-027", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(invalid_encoding, "--usage")

    def test_container_and_encryption_diagnostics_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)
            no_package_root = directory_path / "no-package-root.epub"
            create_epub(
                no_package_root,
                container=CONTAINER.replace(
                    "application/oebps-package+xml", "application/xml"
                ),
            )
            java, _ = self.run_checker(no_package_root)
            self.assertIn("RSC-003", [item[1] for item in diagnostics(java)])
            self.assert_same_diagnostics(no_package_root)

            encryption = """<?xml version="1.0"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
 xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://example.com/unsupported"/>
    <enc:CipherData>
      <enc:CipherReference URI="EPUB/chapter.xhtml"/>
    </enc:CipherData>
  </enc:EncryptedData>
</encryption>"""
            encrypted = directory_path / "encrypted-resource.epub"
            create_epub(
                encrypted,
                extra={"META-INF/encryption.xml": encryption},
            )
            java, python = self.run_checker(encrypted, "--info")
            self.assertIn("RSC-004", java.stdout + java.stderr)
            self.assertIn("RSC-004", python.stdout + python.stderr)
            self.assert_same_result(encrypted, "--info")

    def test_package_and_html_schema_edges_match_java(self) -> None:
        cases = {
            "unsupported-version": (
                PACKAGE.replace('version="3.0"', 'version="3.1"'),
                CHAPTER,
            ),
            "empty-spine-properties": (
                PACKAGE.replace(
                    '<itemref idref="chapter"/>',
                    '<itemref idref="chapter" properties=""/>',
                ),
                CHAPTER,
            ),
            "dtbook-wrong-root": (
                PACKAGE.replace(
                    '<item id="chapter" href="chapter.xhtml" '
                    'media-type="application/xhtml+xml"/>',
                    '<item id="chapter" href="chapter.xhtml" '
                    'media-type="application/x-dtbook+xml"/>',
                ),
                CHAPTER,
            ),
            "invalid-html-attributes": (
                PACKAGE,
                CHAPTER.replace(
                    "<h1>Chapter</h1>",
                    '<h1 role="unknown" aria-hidden="x" '
                    'dir="sideways">Chapter</h1>',
                ),
            ),
            "empty-image-source": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<img src=" " alt="empty"/></body>',
                ),
            ),
            "malformed-nav-list": (
                PACKAGE,
                CHAPTER,
            ),
            "invalid-source-parent": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<source src="missing.mp4"/></body>',
                ),
            ),
            "invalid-less-than-in-attribute": (
                PACKAGE,
                CHAPTER.replace(
                    "</body>",
                    '<a href="data:text/html,<p>x</p>">data</a></body>',
                ),
            ),
        }
        malformed_nav = NAV.replace(
            '<ol><li><a href="chapter.xhtml">Chapter</a></li></ol>',
            "<ol></ol>",
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, chapter) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        nav=malformed_nav if name == "malformed-nav-list" else NAV,
                    )
                    self.assert_same_diagnostics(path)

    def test_dictionary_content_type_and_search_map_name_match_java(self) -> None:
        chapter = CHAPTER.replace(
            "<body>",
            '<body epub:type="dictionary" '
            'xmlns:epub="http://www.idpf.org/2007/ops">'
            "<article><dfn>term</dfn></article>",
        )
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="map" href="map.bin" '
            'media-type="application/vnd.epub.search-key-map+xml" '
            'properties="dictionary search-key-map"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dictionary-content.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={
                    "EPUB/map.bin": (
                        '<search-key-map xmlns="http://www.idpf.org/2007/ops" '
                        'xml:lang="en"><search-key-group href="chapter.xhtml">'
                        '<match value="term"/></search-key-group>'
                        "</search-key-map>"
                    )
                },
            )
            self.assert_same_diagnostics(path)

    def test_dictionary_collection_cardinality_matches_java(self) -> None:
        base = PACKAGE.replace(
            "<dc:language>en</dc:language>",
            "<dc:type>dictionary</dc:type>"
            '<meta property="source-language">en</meta>'
            '<meta property="target-language">ja</meta>'
            "<dc:language>en</dc:language><dc:language>ja</dc:language>",
        ).replace(
            "</manifest>",
            '<item id="map" href="map.xml" '
            'media-type="application/vnd.epub.search-key-map+xml" '
            'properties="search-key-map dictionary"/>'
            '<item id="m1" href="m1.xml" '
            'media-type="application/vnd.epub.search-key-map+xml" '
            'properties="search-key-map dictionary"/>'
            '<item id="m2" href="m2.xml" '
            'media-type="application/vnd.epub.search-key-map+xml" '
            'properties="search-key-map dictionary"/>'
            '<item id="asset" href="asset.bin" '
            'media-type="application/octet-stream"/></manifest>',
        )
        cases = {
            "none": '<collection role="dictionary"></collection>',
            "two": (
                '<collection role="dictionary">'
                '<link href="m1.xml" '
                'media-type="application/vnd.epub.search-key-map+xml"/>'
                '<link href="m2.xml" '
                'media-type="application/vnd.epub.search-key-map+xml"/>'
                '<link href="chapter.xhtml" media-type="application/xhtml+xml"/>'
                "</collection>"
            ),
            "missing": (
                '<collection role="dictionary">'
                '<link href="missing.xml" '
                'media-type="application/vnd.epub.search-key-map+xml"/>'
                '<link href="chapter.xhtml" media-type="application/xhtml+xml"/>'
                "</collection>"
            ),
            "invalid": (
                '<collection role="dictionary">'
                '<link href="asset.bin" '
                'media-type="application/octet-stream"/>'
                '<link href="map.xml" '
                'media-type="application/vnd.epub.search-key-map+xml"/>'
                "</collection>"
            ),
        }
        map_xml = (
            '<search-key-map xmlns="http://www.idpf.org/2007/ops" '
            'xml:lang="en"><search-key-group href="chapter.xhtml">'
            '<match value="term"/></search-key-group></search-key-map>'
        )
        with tempfile.TemporaryDirectory() as directory:
            for name, collection in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=base.replace(
                            "</package>", collection + "</package>"
                        ),
                        chapter=CHAPTER.replace(
                            "<body>",
                            '<body epub:type="dictionary" '
                            'xmlns:epub="http://www.idpf.org/2007/ops">'
                            "<article><dfn>term</dfn></article>",
                        ),
                        extra={
                            "EPUB/map.xml": map_xml,
                            "EPUB/m1.xml": map_xml,
                            "EPUB/m2.xml": map_xml,
                            "EPUB/asset.bin": b"x",
                        },
                    )
                    self.assert_same_diagnostics(path, "--profile", "dict")

    def test_non_svg_image_fragment_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="pic" href="pic.png" media-type="image/png"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "</body>",
            '<img src="pic.png#frame" alt="frame"/></body>',
        )
        png = (
            b"\x89PNG\r\n\x1a\n"
            b"\x00\x00\x00\rIHDR"
            b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
            b"\x90wS\xde"
            b"\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image-fragment.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={"EPUB/pic.png": png},
            )
            self.assert_same_diagnostics(path)

    def test_non_svg_foreign_image_fragment_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="foreign" href="foreign.bin" '
            'media-type="application/octet-stream"/></manifest>',
        )
        chapter = CHAPTER.replace(
            "</body>",
            '<img src="foreign.bin#frame" alt="frame"/></body>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "foreign-image-fragment.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={"EPUB/foreign.bin": b"x"},
            )
            self.assert_same_diagnostics(path)

    def test_search_key_map_reference_missing_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            "<dc:type>dictionary</dc:type>"
            '<meta property="source-language">en</meta>'
            '<meta property="target-language">ja</meta>'
            "<dc:language>ja</dc:language></metadata>",
        ).replace(
            "</manifest>",
            '<item id="map" href="map.xml" '
            'media-type="application/vnd.epub.search-key-map+xml" '
            'properties="dictionary search-key-map"/></manifest>',
        )
        map_xml = (
            '<search-key-map xmlns="http://www.idpf.org/2007/ops" '
            'xml:lang="en"><search-key-group href="missing.xhtml">'
            '<match value="term"/></search-key-group></search-key-map>'
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "search-key-map-missing.epub"
            create_epub(
                path,
                package=package,
                extra={"EPUB/map.xml": map_xml},
            )
            self.assert_same_diagnostics(path, "--profile", "dict")

    def test_search_key_map_non_spine_target_matches_java(self) -> None:
        package = PACKAGE.replace(
            "<dc:language>en</dc:language>",
            "<dc:type>dictionary</dc:type>"
            '<meta property="source-language">en</meta>'
            '<meta property="target-language">ja</meta>'
            "<dc:language>en</dc:language><dc:language>ja</dc:language>",
        ).replace(
            "</manifest>",
            '<item id="map" href="map.xml" '
            'media-type="application/vnd.epub.search-key-map+xml" '
            'properties="dictionary search-key-map"/>'
            '<item id="extra" href="extra.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>',
        )
        map_xml = (
            '<search-key-map xmlns="http://www.idpf.org/2007/ops" '
            'xml:lang="en"><search-key-group href="extra.xhtml">'
            '<match value="term"/></search-key-group></search-key-map>'
        )
        chapter = CHAPTER.replace(
            "<body>",
            '<body epub:type="dictionary" '
            'xmlns:epub="http://www.idpf.org/2007/ops">'
            "<article><dfn>term</dfn></article>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "search-key-map-non-spine.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={
                    "EPUB/map.xml": map_xml,
                    "EPUB/extra.xhtml": CHAPTER,
                },
            )
            self.assert_same_diagnostics(path, "--profile", "dict")

    def test_font_obfuscation_rule_matches_java(self) -> None:
        encryption = '''<?xml version="1.0"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
 xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod
      Algorithm="http://www.idpf.org/2008/embedding"/>
    <enc:CipherData>
      <enc:CipherReference URI="EPUB/chapter.xhtml"/>
    </enc:CipherData>
  </enc:EncryptedData>
</encryption>'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "font-obfuscation.epub"
            create_epub(
                path,
                extra={"META-INF/encryption.xml": encryption},
            )
            self.assert_same_diagnostics(path)

    def test_media_overlay_schema_matches_java(self) -> None:
        smil = (
            '<?xml version="1.0"?>'
            '<smil xmlns="http://www.w3.org/ns/SMIL">'
            "<body><bogus/></body></smil>"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "overlay.smil"
            path.write_text(smil, encoding="utf-8")
            self.assert_same_diagnostics(path, "--mode", "mo", "-v", "3.0")

    def test_manifested_media_overlay_schema_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            "</manifest>",
        )
        smil = (
            '<?xml version="1.0"?>'
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0">'
            "<body><seq><par><text src=\"chapter.xhtml\"/></par></seq></body>"
            "</smil>"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "media-overlay.epub"
            create_epub(
                path,
                package=package,
                extra={"EPUB/overlay.smil": smil},
            )
            self.assert_same_diagnostics(path)

    def test_json_report_summary_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.epub"
            create_epub(path)
            java_path = Path(directory) / "java.json"
            python_path = Path(directory) / "python.json"
            java = subprocess.run(
                [
                    "java",
                    "-jar",
                    os.environ["EPUBCHECK_JAR"],
                    "--locale",
                    "en",
                    "--json",
                    str(java_path),
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            python = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "epubchecker.cli",
                    "--json",
                    str(python_path),
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(python.returncode, java.returncode)
            java_report = json.loads(java_path.read_text(encoding="utf-8"))
            python_report = json.loads(python_path.read_text(encoding="utf-8"))
            self.assertEqual(
                len(python_report["items"]), len(java_report["items"])
            )
            self.assertEqual(
                {item["fileName"] for item in python_report["items"]},
                {item["fileName"] for item in java_report["items"]},
            )
            java_items = {
                item["fileName"]: item for item in java_report["items"]
            }
            self.assertEqual(
                [item["fileName"] for item in python_report["items"]],
                [item["fileName"] for item in java_report["items"]],
            )
            for item in python_report["items"]:
                java_item = java_items[item["fileName"]]
                self.assertEqual(item["checkSum"], java_item["checkSum"])
                self.assertEqual(set(item), set(java_item))
                for field in (
                    "isSpineItem",
                    "spineIndex",
                    "isLinear",
                    "isFixedFormat",
                    "referencedItems",
                ):
                    self.assertEqual(item[field], java_item[field], field)
            for field in ("title", "date", "language", "charsCount", "nSpines"):
                self.assertEqual(
                    python_report["publication"][field],
                    java_report["publication"][field],
                    field,
                )

    def test_json_report_rich_resource_metadata_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            '<meta property="rendition:layout">pre-paginated</meta>'
            "</metadata>",
        ).replace(
            "</manifest>",
            '<item id="z-audio" href="audio.mp3" media-type="audio/mpeg"/>'
            '<item id="font" href="font.woff" media-type="font/woff"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "</body>",
            '<img src="https://z.example/image.png" alt="remote"/>'
            '<img src="https://a.example/image.png" alt="remote"/>'
            "</body>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report-rich.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={
                    "EPUB/audio.mp3": b"ID3",
                    "EPUB/font.woff": b"wOFF",
                },
            )
            java_path = Path(directory) / "java.json"
            python_path = Path(directory) / "python.json"
            java = subprocess.run(
                [
                    "java",
                    "-jar",
                    os.environ["EPUBCHECK_JAR"],
                    "--locale",
                    "en",
                    "--json",
                    str(java_path),
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            python = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "epubchecker.cli",
                    "--json",
                    str(python_path),
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(python.returncode, java.returncode)
            java_report = json.loads(java_path.read_text(encoding="utf-8"))
            python_report = json.loads(python_path.read_text(encoding="utf-8"))
            self.assertEqual(
                python_report["publication"]["renditionLayout"],
                java_report["publication"]["renditionLayout"],
            )
            self.assertEqual(
                [item["fileName"] for item in python_report["items"]],
                [item["fileName"] for item in java_report["items"]],
            )
            python_chapter = next(
                item
                for item in python_report["items"]
                if item["fileName"] == "EPUB/chapter.xhtml"
            )
            java_chapter = next(
                item
                for item in java_report["items"]
                if item["fileName"] == "EPUB/chapter.xhtml"
            )
            self.assertEqual(
                python_chapter["referencedItems"],
                java_chapter["referencedItems"],
            )

    def test_nested_collection_schema_and_state_match_java(self) -> None:
        package = PACKAGE.replace(
            "</package>",
            '<collection role="preview">'
            '<collection role="manifest"/>'
            '<link href="chapter.xhtml"/>'
            "</collection>"
            '<collection role="other">'
            '<metadata><meta property="x">y</meta></metadata>'
            "</collection></package>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "collections.epub"
            create_epub(path, package=package)
            self.assert_same_diagnostics(path)

    def test_repeated_smil_text_target_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"',
            'href="chapter.xhtml" media-overlay="overlay"',
        ).replace(
            "</manifest>",
            '<item id="overlay" href="overlay.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="overlay2" href="overlay2.smil" '
            'media-type="application/smil+xml"/>'
            '<item id="overlay3" href="overlay3.smil" '
            'media-type="application/smil+xml"/>'
            "</manifest>",
        )
        smil = (
            '<smil xmlns="http://www.w3.org/ns/SMIL" '
            'xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">'
            '<body><seq epub:textref="chapter.xhtml#p1"><par>'
            '<text src="chapter.xhtml#p1"/>'
            '<text src="chapter.xhtml#p1"/>'
            "</par></seq></body></smil>"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repeated-smil-target.epub"
            create_epub(
                path,
                package=package,
                chapter=CHAPTER.replace(
                    "<body>", '<body><p id="p1">One</p>'
                ),
                extra={
                    "EPUB/overlay.smil": smil,
                    "EPUB/overlay2.smil": smil,
                    "EPUB/overlay3.smil": smil,
                },
            )
            self.assert_same_diagnostics(path)

    def test_additional_usage_rules_match_java(self) -> None:
        cases = []
        cases.append((
            "reflow-viewport",
            PACKAGE,
            CHAPTER.replace(
                "</head>",
                '<meta name="viewport" content="width=device-width"/>'
                "</head>",
            ),
            {},
        ))
        css_package = PACKAGE.replace(
            "</manifest>",
            '<item id="css" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        cases.append((
            "stylesheet-fragment",
            css_package,
            CHAPTER.replace(
                "</head>",
                '<link rel="stylesheet" href="style.css#x"/></head>',
            ),
            {"EPUB/style.css": "p{}"},
        ))
        svg_package = PACKAGE.replace(
            "</manifest>",
            '<item id="svg" href="image.svg" media-type="image/svg+xml"/>'
            "</manifest>",
        )
        cases.append((
            "svg-use-fragment-required",
            svg_package,
            CHAPTER.replace(
                "</body>",
                '<svg xmlns="http://www.w3.org/2000/svg">'
                '<use href="image.svg"/></svg></body>',
            ),
            {
                "EPUB/image.svg": (
                    '<svg xmlns="http://www.w3.org/2000/svg"/>'
                ),
            },
        ))
        binary_package = PACKAGE.replace(
            "</manifest>",
            '<item id="binary" href="data.bin" '
            'media-type="application/octet-stream" fallback="chapter"/>'
            "</manifest>",
        )
        cases.append((
            "svg-use-resource-type",
            binary_package,
            CHAPTER.replace(
                "</body>",
                '<svg xmlns="http://www.w3.org/2000/svg">'
                '<use href="data.bin#x"/></svg></body>',
            ),
            {"EPUB/data.bin": b"x"},
        ))
        cases.append((
            "font-face-usage",
            css_package.replace(
                "</manifest>",
                '<item id="font" href="font.woff" '
                'media-type="font/woff"/></manifest>',
            ),
            CHAPTER.replace(
                "</head>",
                '<link rel="stylesheet" href="style.css"/></head>',
            ),
            {
                "EPUB/style.css": (
                    '@font-face{font-family:x;src:url(font.woff)}'
                ),
                "EPUB/font.woff": b"wOFF",
            },
        ))
        cases.append((
            "obsolete-collection",
            PACKAGE.replace(
                "</package>",
                '<collection role="foo"/></package>',
            ),
            CHAPTER,
            {},
        ))
        cases.append((
            "deprecated-rendition-property",
            PACKAGE.replace(
                "</metadata>",
                '<meta property="rendition:orientation">'
                "landscape</meta></metadata>",
            ),
            CHAPTER,
            {},
        ))
        cases.append((
            "deprecated-viewport-property",
            PACKAGE.replace(
                "</metadata>",
                '<meta property="rendition:viewport">'
                "width=100</meta></metadata>",
            ),
            CHAPTER,
            {},
        ))
        cases.append((
            "deprecated-epub-type",
            PACKAGE,
            CHAPTER.replace(
                "<h1>Chapter</h1>",
                "".join(
                    '<span xmlns:epub="http://www.idpf.org/2007/ops" '
                    f'epub:type="{term}">{term}</span>'
                    for term in (
                        "annoref",
                        "annotation",
                        "endnote",
                        "help",
                        "marginalia",
                        "note",
                        "rearnote",
                        "rearnotes",
                        "sidebar",
                        "warning",
                    )
                ),
            ),
            {},
        ))
        cases.append((
            "unusual-epub-namespace",
            PACKAGE,
            CHAPTER.replace(
                "<html xmlns=\"http://www.w3.org/1999/xhtml\">",
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://example.com/epub">',
            ),
            {},
        ))
        cases.append((
            "obsolete-html-element",
            PACKAGE,
            CHAPTER.replace(
                "<h1>Chapter</h1>",
                "<center>Chapter</center>",
            ),
            {},
        ))
        cases.append((
            "missing-viewport-content",
            PACKAGE,
            CHAPTER.replace(
                "</head>", '<meta name="viewport"/></head>'
            ),
            {},
        ))
        cases.append((
            "namespace-comment",
            PACKAGE,
            CHAPTER.replace(
                "<body>", '<!-- xmlns:epub="http://bad" --><body>'
            ),
            {},
        ))
        cases.append((
            "inline-svg-use",
            PACKAGE,
            CHAPTER.replace(
                "</body>",
                '<svg xmlns="http://www.w3.org/2000/svg">'
                '<g id="x"/><use href="#x"/></svg></body>',
            ),
            {},
        ))
        cases.append((
            "css-anchor-is-not-stylesheet",
            css_package,
            CHAPTER.replace(
                "</body>", '<a href="style.css#x">CSS</a></body>'
            ),
            {"EPUB/style.css": "p{}"},
        ))
        with tempfile.TemporaryDirectory() as directory:
            for name, package, chapter, extra in cases:
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra=extra,
                    )
                    if name == "namespace-comment":
                        self.assert_same_result(path, "--usage")
                    else:
                        self.assert_same_diagnostics(path, "--usage")

    def test_xml_and_xmp_reports_match_java_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.epub"
            create_epub(path)
            for report_format in ("xml", "xmp"):
                with self.subTest(format=report_format):
                    option = "--out" if report_format == "xml" else "--xmp"
                    java_path = Path(directory) / f"java.{report_format}"
                    python_path = Path(directory) / f"python.{report_format}"
                    java = subprocess.run(
                        [
                            "java",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            option,
                            str(java_path),
                            "--locale",
                            "en",
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            option,
                            str(python_path),
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    java_root = ET.parse(java_path).getroot()
                    python_root = ET.parse(python_path).getroot()
                    if report_format == "xml":
                        namespace = {
                            "j": "http://schema.openpreservation.org/ois/xml/ns/jhove"
                        }
                        for field in ("format", "version", "status", "mimeType"):
                            self.assertEqual(
                                python_root.findtext(f".//j:{field}", namespaces=namespace),
                                java_root.findtext(f".//j:{field}", namespaces=namespace),
                                field,
                            )
                    else:
                        description = (
                            "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                            "Description",
                        )
                        java_description = java_root.find(
                            ".//{%s}%s" % description
                        )
                        python_description = python_root.find(
                            ".//{%s}%s" % description
                        )
                        self.assertIsNotNone(java_description)
                        self.assertIsNotNone(python_description)
                        for attribute in (
                            "format",
                            "identifier",
                            "language",
                        ):
                            name = (
                                "{http://purl.org/dc/elements/1.1/}"
                                f"{attribute}"
                            )
                            self.assertEqual(
                                python_description.get(name),
                                java_description.get(name),
                                attribute,
                            )
                        java_created = java_description.get(
                            "{http://ns.adobe.com/xap/1.0/}CreateDate"
                        )
                        python_created = python_description.get(
                            "{http://ns.adobe.com/xap/1.0/}CreateDate"
                        )
                        self.assertIsNotNone(java_created)
                        self.assertIsNotNone(python_created)
                        self.assertTrue(java_created.endswith("Z"))
                        self.assertTrue(python_created.endswith("Z"))

    def test_non_linear_item_report_matches_java(self) -> None:
        package = PACKAGE.replace(
            '<itemref idref="chapter"/>',
            '<itemref idref="chapter" linear="no"/>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "non-linear.epub"
            create_epub(path, package=package)
            java_path = Path(directory) / "java.json"
            python_path = Path(directory) / "python.json"
            for output, command in (
                (
                    java_path,
                    [
                        "java",
                        "-jar",
                        os.environ["EPUBCHECK_JAR"],
                        "--locale",
                        "en",
                    ],
                ),
                (
                    python_path,
                    [sys.executable, "-m", "epubchecker.cli"],
                ),
            ):
                subprocess.run(
                    command + ["--json", str(output), str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            java_items = {
                item["id"]: item
                for item in json.loads(java_path.read_text(encoding="utf-8"))["items"]
            }
            python_items = {
                item["id"]: item
                for item in json.loads(python_path.read_text(encoding="utf-8"))[
                    "items"
                ]
            }
            self.assertEqual(
                python_items["chapter"]["isLinear"],
                java_items["chapter"]["isLinear"],
            )

    def test_custom_message_errors_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-messages.epub"
            create_epub(path)
            overrides = {
                "unknown-id": "BOGUS-999\tWARNING\n",
                "unknown-severity": "PKG-006\tBOGUS\n",
            }
            for name, content in overrides.items():
                with self.subTest(case=name):
                    custom = Path(directory) / f"{name}.txt"
                    custom.write_text(content, encoding="utf-8")
                    self.assert_same_diagnostics(
                        path, "--customMessages", str(custom)
                    )

    def test_missing_custom_message_file_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing-custom.epub"
            create_epub(path)
            self.assert_same_diagnostics(
                path,
                "--customMessages",
                str(Path(directory) / "missing.txt"),
            )

    def test_unparseable_custom_parameter_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid-custom-parameter.epub"
            create_epub(path)
            custom = Path(directory) / "custom.txt"
            custom.write_text(
                "OPF-001\tERROR\t%999999999999999999999$s\n",
                encoding="utf-8",
            )
            self.assert_same_diagnostics(
                path, "--customMessages", str(custom)
            )

    def test_catalog_preset_matches_java_with_or_without_trigger(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            preset = Path(directory) / "preset.txt"
            generated = subprocess.run(
                [
                    "java",
                    "-Duser.language=en",
                    "-Duser.country=US",
                    "-jar",
                    os.environ["EPUBCHECK_JAR"],
                    "--locale",
                    "en",
                    "--listChecks",
                    str(preset),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr)
            for name, package in (
                ("clean.epub", PACKAGE),
                (
                    "triggering.epub",
                    PACKAGE.replace(
                        'href="chapter.xhtml"', 'href="missing.xhtml"'
                    ),
                ),
            ):
                with self.subTest(book=name):
                    path = Path(directory) / name
                    create_epub(path, package=package)
                    if name == "clean.epub":
                        self.assert_same_result(
                            path, "--customMessages", str(preset)
                        )
                    else:
                        java, python = self.run_checker(
                            path, "--customMessages", str(preset)
                        )
                        self.assertEqual(python.returncode, java.returncode)
                        self.assertEqual(diagnostics(python), diagnostics(java))

    def test_suppressed_message_override_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty-anchor.xhtml"
            path.write_text(
                CHAPTER.replace(
                    "<body><h1>Chapter</h1></body>",
                    '<body><a href="chapter.xhtml"></a></body>',
                ),
                encoding="utf-8",
            )
            custom = Path(directory) / "custom.txt"
            custom.write_text("ACC-004\tUSAGE\n", encoding="utf-8")
            self.assert_same_diagnostics(
                path,
                "--mode",
                "xhtml",
                "-v",
                "3.0",
                "--usage",
                "--customMessages",
                str(custom),
            )

    def test_additional_suppressed_accessibility_checks_match_java(self) -> None:
        chapter = CHAPTER.replace(
            "<body><h1>Chapter</h1></body>",
            "<body><h1>Chapter</h1>"
            "<table><tr><td>Cell</td></tr></table>"
            "</body>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "accessibility.epub"
            custom = Path(directory) / "custom.txt"
            custom.write_text(
                "ACC-005\tWARNING\n"
                "ACC-006\tWARNING\n"
                "ACC-007\tWARNING\n"
                "ACC-012\tWARNING\n",
                encoding="utf-8",
            )
            create_epub(path, chapter=chapter)
            self.assert_same_diagnostics(
                path, "--usage", "--customMessages", str(custom)
            )

    def test_new_css_checks_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="style" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        cases = {
            "alternate-conflict": (
                package,
                CHAPTER.replace(
                    "</head>",
                    '<link rel="alternate stylesheet" href="style.css" '
                    'title="Night" class="vertical horizontal day night"/>'
                    "</head>",
                ),
                "p {}",
            ),
            "overlay-classes": (
                package,
                CHAPTER.replace(
                    "</head>",
                    '<link rel="stylesheet" href="style.css"/></head>',
                ),
                ".-epub-media-overlay-active { color: red; }"
                ".-epub-media-overlay-playing { color: blue; }",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (case_package, chapter, style) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=case_package,
                        chapter=chapter,
                        extra={"EPUB/style.css": style},
                    )
                    self.assert_same_diagnostics(path, "--usage")

    def test_css_nonstandard_font_message_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="style" href="style.css" media-type="text/css"/>'
            '<item id="font" href="font.bin" '
            'media-type="application/octet-stream"/></manifest>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "font.epub"
            create_epub(
                path,
                package=package,
                extra={
                    "EPUB/style.css":
                    "@font-face {font-family:f;src:url(font.bin);}",
                    "EPUB/font.bin": b"font",
                },
            )
            java, python = self.run_checker(path, "--usage")
            java_diagnostics = diagnostics(java)
            python_diagnostics = diagnostics(python)
            font_messages = []
            for result in (java, python):
                output = result.stdout + "\n" + result.stderr
                font_message = re.findall(
                    r"^INFO\(CSS-007\): .+?: "
                    r"(Font-face reference .+)$",
                    output,
                    re.MULTILINE,
                )
                font_messages.append(
                    [
                        re.sub(
                            r'(?<=reference ")[^"]+(?=" refers)',
                            "<font-url>",
                            message,
                        )
                        for message in font_message
                    ]
                )
            for result in (java_diagnostics, python_diagnostics):
                result[:] = [
                    (
                        severity,
                        message_id,
                        re.sub(
                            r'(?<=reference ")[^"]+(?=" refers)',
                            "<font-url>",
                            message,
                        ),
                    )
                    for severity, message_id, message in result
                ]
            self.assertEqual(python.returncode, java.returncode)
            self.assertEqual(python_diagnostics, java_diagnostics)
            self.assertEqual(font_messages[1], font_messages[0])
            self.assertEqual(len(font_messages[0]), 1)

    def test_discouraged_html_element_matches_java(self) -> None:
        chapter = CHAPTER.replace(
            "</head>",
            '<base href="."/></head>',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "discouraged.epub"
            create_epub(path, chapter=chapter)
            self.assert_same_diagnostics(path, "--usage")

    def test_valid_svg_gradient_and_text_elements_match_java(self) -> None:
        svg = (
            '<?xml version="1.0"?>'
            '<svg xmlns="http://www.w3.org/2000/svg">'
            "<defs><linearGradient id=\"g\"><stop offset=\"0\"/>"
            "</linearGradient></defs>"
            "<text><tspan>Text</tspan></text>"
            "</svg>"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid.svg"
            path.write_text(svg, encoding="utf-8")
            self.assert_same_result(path, "--mode", "svg", "-v", "3.0", "--usage")

    def test_edupub_full_heading_navigation_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            "<dc:type>edupub</dc:type>"
            '<meta property="schema:accessibilityFeature">'
            "structuralNavigation</meta></metadata>",
        )
        chapter = CHAPTER.replace(
            "<body><h1>Chapter</h1></body>",
            "<body><h1>One</h1>"
            "<section><h2>Two</h2></section></body>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "edupub.epub"
            create_epub(path, package=package, chapter=chapter)
            self.assert_same_diagnostics(
                path, "--profile", "edupub", "--usage"
            )

    def test_css_implemented_not_observed_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="style" href="style.css" media-type="text/css"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "</head>",
            '<link rel="stylesheet" href="style.css"/></head>',
        )
        cases = {
            "legacy-encoding": (b'@charset "windows-1252";\np { color: red; }', ()),
            "fixed-position": (b"p { position: fixed; }", ("--usage",)),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (style, arguments) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=package,
                        chapter=chapter,
                        extra={"EPUB/style.css": style},
                    )
                    self.assert_same_diagnostics(path, *arguments)

    def test_html_implemented_not_observed_matches_java(self) -> None:
        cases = {
            "external-entity": """<?xml version="1.0"?>
<!DOCTYPE html [<!ENTITY ext SYSTEM "ext.dtd">]>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>Entity</title></head><body><p>Entity</p></body></html>""",
            "empty-href": CHAPTER.replace(
                "<body><h1>Chapter</h1></body>",
                '<body><a href="">Chapter</a></body>',
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, chapter in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.xhtml"
                    path.write_text(chapter, encoding="utf-8")
                    self.assert_same_diagnostics(
                        path,
                        "--mode",
                        "xhtml",
                        "-v",
                        "3.0",
                        "--usage",
                    )

    def test_viewport_implemented_not_observed_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</metadata>",
            '<meta property="rendition:layout">pre-paginated</meta>'
            "</metadata>",
        )
        cases = {
            "missing": "width=100",
            "duplicate": "width=100,width=200,height=100",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, content in cases.items():
                with self.subTest(case=name):
                    chapter = CHAPTER.replace(
                        "</head>",
                        f'<meta name="viewport" content="{content}"/></head>',
                    )
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package, chapter=chapter)
                    self.assert_same_diagnostics(path)

    def test_picture_source_without_type_matches_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="foreign" href="foreign.bin" '
            'media-type="image/x-example"/>'
            '<item id="image" href="image.png" media-type="image/png"/>'
            "</manifest>",
        )
        chapter = CHAPTER.replace(
            "<body><h1>Chapter</h1></body>",
            '<body><picture><source srcset="foreign.bin"/>'
            '<img src="image.png" alt="Chapter"/>'
            "</picture></body>",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "picture-source.epub"
            create_epub(
                path,
                package=package,
                chapter=chapter,
                extra={
                    "EPUB/foreign.bin": b"foreign",
                    "EPUB/image.png": (
                        b"\x89PNG\r\n\x1a\n"
                        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01"
                        b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f"
                        b"\x15\xc4\x89\x00\x00\x00\x00IEND\xaeB`\x82"
                    ),
                },
            )
            self.assert_same_diagnostics(path)

    def test_ncx_implemented_not_observed_matches_java(self) -> None:
        package = (
            PACKAGE.replace('version="3.0"', 'version="2.0"')
            .replace(
                '<item id="nav" href="nav.xhtml" '
                'media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" '
                'media-type="application/x-dtbncx+xml"/>',
            )
            .replace("<spine>", '<spine toc="ncx">')
            .replace(
                '<meta property="dcterms:modified">'
                "2025-01-01T00:00:00Z</meta>",
                "",
            )
        )
        ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head><meta name="dtb:uid" content=" book-id "/></head>
<docTitle><text>Test</text></docTitle>
<navMap><navPoint id="chapter"><navLabel><text> </text></navLabel>
<content src="chapter.xhtml"/></navPoint></navMap></ncx>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ncx.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path, "--usage")

    def test_opf_implemented_not_observed_matches_java(self) -> None:
        cases = {
            "page-spread-conflict": PACKAGE.replace(
                '<itemref idref="chapter"/>',
                '<itemref idref="chapter" '
                'properties="page-spread-left page-spread-right"/>',
            ),
            "declared-remote-unused": PACKAGE.replace(
                '<item id="chapter" href="chapter.xhtml" '
                'media-type="application/xhtml+xml"/>',
                '<item id="chapter" href="chapter.xhtml" '
                'media-type="application/xhtml+xml" '
                'properties="remote-resources"/>',
            ),
            "no-linear": PACKAGE.replace(
                '<itemref idref="chapter"/>',
                '<itemref idref="chapter" linear="no"/>',
            ),
            "invalid-uuid": PACKAGE.replace(
                ">book-id</dc:identifier>",
                ">urn:uuid:not-a-uuid</dc:identifier>",
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path, "--usage")

    def test_container_implemented_not_observed_matches_java(self) -> None:
        cases = {
            "missing-full-path": CONTAINER.replace(
                ' full-path="EPUB/package.opf"', ""
            ),
            "empty-full-path": CONTAINER.replace(
                'full-path="EPUB/package.opf"', 'full-path="   "'
            ),
            "wrong-media-type": CONTAINER.replace(
                "application/oebps-package+xml", "application/xml"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, container in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, container=container)
                    self.assert_same_diagnostics(path)

    def test_opf_metadata_and_doctype_implemented_not_observed_match_java(
        self,
    ) -> None:
        package_v2 = (
            PACKAGE.replace('version="3.0"', 'version="2.0"')
            .replace(
                '<item id="nav" href="nav.xhtml" '
                'media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" '
                'media-type="application/x-dtbncx+xml"/>',
            )
            .replace("<spine>", '<spine toc="ncx">')
            .replace(
                '<meta property="dcterms:modified">'
                "2025-01-01T00:00:00Z</meta>",
                "<dc:creator> </dc:creator>",
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty-creator.epub"
            ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head><meta name="dtb:uid" content="book-id"/></head>
<docTitle><text>Test</text></docTitle>
<navMap><navPoint id="p"><navLabel><text>Test</text></navLabel>
<content src="chapter.xhtml"/></navPoint></navMap></ncx>"""
            create_epub(
                path,
                package=package_v2,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path, "--usage")

            path = Path(directory) / "external-doctype.opf"
            path.write_text(
                PACKAGE.replace(
                    '<?xml version="1.0"?>',
                    '<?xml version="1.0"?>\n'
                    '<!DOCTYPE package SYSTEM "package.dtd">',
                ),
                encoding="utf-8",
            )
            self.assert_same_diagnostics(
                path, "--mode", "opf", "-v", "3.0"
            )

    def test_archive_implemented_not_observed_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad-header.epub"
            create_epub(path)
            data = bytearray(path.read_bytes())
            data[0:2] = b"ZZ"
            path.write_bytes(data)
            self.assert_same_diagnostics(path)

            path = Path(directory) / "non-ascii.epub"
            create_epub(path, extra={"EPUB/café.xhtml": CHAPTER})
            self.assert_same_diagnostics(path, "--usage")

    def test_multiple_epub2_renditions_match_java(self) -> None:
        package_v2 = (
            PACKAGE.replace('version="3.0"', 'version="2.0"')
            .replace(
                '<item id="nav" href="nav.xhtml" '
                'media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" '
                'media-type="application/x-dtbncx+xml"/>',
            )
            .replace("<spine>", '<spine toc="ncx">')
            .replace(
                '<meta property="dcterms:modified">'
                "2025-01-01T00:00:00Z</meta>",
                "",
            )
        )
        container = CONTAINER.replace(
            "</rootfiles>",
            '<rootfile full-path="EPUB/package2.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles>',
        )
        ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head><meta name="dtb:uid" content="book-id"/></head>
<docTitle><text>Test</text></docTitle>
<navMap><navPoint id="p"><navLabel><text>Test</text></navLabel>
<content src="chapter.xhtml"/></navPoint></navMap></ncx>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "multiple-renditions.epub"
            create_epub(
                path,
                package=package_v2,
                container=container,
                nav=None,
                extra={
                    "EPUB/package2.opf": package_v2,
                    "EPUB/toc.ncx": ncx,
                },
            )
            self.assert_same_diagnostics(path)

    def test_metainf_resource_and_encryption_match_java(self) -> None:
        package = PACKAGE.replace(
            "</manifest>",
            '<item id="secret" href="../META-INF/secret.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>',
        )
        encryption = """<?xml version="1.0"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
 xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod
     Algorithm="http://www.w3.org/2001/04/xmlenc#aes256-cbc"/>
    <enc:CipherData><enc:CipherReference
     URI="EPUB/chapter.xhtml"/></enc:CipherData>
  </enc:EncryptedData>
</encryption>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "encrypted.epub"
            create_epub(
                path,
                package=package,
                extra={
                    "META-INF/secret.xhtml": CHAPTER,
                    "META-INF/encryption.xml": encryption,
                },
            )
            self.assert_same_diagnostics(path)

    def test_duplicate_custom_message_id_first_wins_like_java(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate-custom.epub"
            create_epub(path, include_mimetype=False)
            custom = Path(directory) / "custom.txt"
            custom.write_text(
                "PKG-006\tWARNING\nPKG-006\tERROR\n",
                encoding="utf-8",
            )
            self.assert_same_diagnostics(
                path, "--customMessages", str(custom)
            )

    def test_custom_message_format_limits_match_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-format.epub"
            create_epub(path, include_mimetype=False)
            cases = {
                "message-too-many": "PKG-006\tWARNING\t%1$s %2$s\n",
                "suggestion-too-many": (
                    "PKG-006\tWARNING\tCustom\t%1$s %2$s\n"
                ),
                "custom-valid": "PKG-006\tWARNING\tCustom message\tHint\n",
            }
            for name, content in cases.items():
                with self.subTest(case=name):
                    custom = Path(directory) / f"{name}.txt"
                    custom.write_text(content, encoding="utf-8")
                    self.assert_same_diagnostics(
                        path, "--customMessages", str(custom)
                    )

    def test_custom_parser_diagnostics_precede_publication_errors_like_java(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "custom-order.epub"
            create_epub(path, include_mimetype=False)
            cases = {
                "unknown-id": "UNKNOWN-999\tERROR\n",
                "bad-severity": "PKG-006\tBAD\n",
                "too-many": "PKG-006\tWARNING\t%999$s\n",
            }
            for name, content in cases.items():
                with self.subTest(case=name):
                    custom = Path(directory) / f"{name}.txt"
                    custom.write_text(content, encoding="utf-8")
                    self.assert_same_diagnostics(
                        path, "--customMessages", str(custom)
                    )

    def test_valid_custom_severity_override_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "severity.epub"
            create_epub(path, include_mimetype=False)
            custom = Path(directory) / "custom.txt"
            custom.write_text("PKG-006\tWARNING\n", encoding="utf-8")
            for arguments in (
                ("--customMessages", str(custom)),
                (
                    "--customMessages",
                    str(custom),
                    "--failonwarnings",
                ),
            ):
                with self.subTest(arguments=arguments):
                    java, python = self.run_checker(path, *arguments)
                    self.assertEqual(python.returncode, java.returncode)
                    self.assertEqual(
                        diagnostics(python), diagnostics(java)
                    )

    def test_check_catalog_matches_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            java_path = Path(directory) / "java-checks.tsv"
            python_path = Path(directory) / "python-checks.tsv"
            java = subprocess.run(
                [
                    "java",
                    "-jar",
                    os.environ["EPUBCHECK_JAR"],
                    "--locale",
                    "en",
                    "--listChecks",
                    str(java_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            python = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "epubchecker.cli",
                    "--listChecks",
                    str(python_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(python.returncode, java.returncode)

            def catalog(path: Path) -> dict[str, tuple[str, str]]:
                rows = {}
                for line in path.read_text(encoding="utf-8").splitlines()[1:]:
                    fields = line.split("\t")
                    if len(fields) >= 4:
                        rows[fields[0].replace("_", "-")] = (
                            fields[1],
                            fields[2],
                        )
                return rows

            self.assertEqual(catalog(python_path), catalog(java_path))

    def test_report_message_limit_matches_java(self) -> None:
        package = PACKAGE.replace(
            'href="chapter.xhtml"', 'href="missing.xhtml"'
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "message-limit.epub"
            create_epub(path, package=package)
            for limit in ("1", "2", "unlimited"):
                with self.subTest(limit=limit):
                    java_path = Path(directory) / "java-limit.json"
                    python_path = Path(directory) / "python-limit.json"
                    java = subprocess.run(
                        [
                            "java",
                            "-jar",
                            os.environ["EPUBCHECK_JAR"],
                            "--locale",
                            "en",
                            "--json",
                            str(java_path),
                            "--maxOfEachMessage",
                            limit,
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    python = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "epubchecker.cli",
                            "--json",
                            str(python_path),
                            "--maxOfEachMessage",
                            limit,
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(python.returncode, java.returncode)
                    java_ids = [
                        item["ID"]
                        for item in json.loads(
                            java_path.read_text(encoding="utf-8")
                        )["messages"]
                    ]
                    python_ids = [
                        item["ID"]
                        for item in json.loads(
                            python_path.read_text(encoding="utf-8")
                        )["messages"]
                    ]
                    self.assertEqual(python_ids, java_ids)

    def test_epub_cli_ignores_single_file_options_like_java(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "options.epub"
            create_epub(path)
            self.assert_same_result(path, "--mode", "xhtml")
            self.assert_same_result(path, "-v", "2.0")
            self.assert_same_result(path, "-m", "bogus")
            self.assert_same_result(path, "-m", "nav", "-v", "2.0")

    def test_additional_opf_prefix_diagnostics_match_java(self) -> None:
        cases = {
            "004b": "1bad: http://example.com/",
            "004e": "foo:&#x9;http://example.com/",
            "004f": "foo: http://a/&#xA0;bar: http://b/",
            "007b": "foo: http://idpf.org/epub/vocab/package/item/#",
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, prefix in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path,
                        package=PACKAGE.replace(
                            "<package ",
                            f'<package prefix="{prefix}" ',
                        ),
                    )
                    self.assert_same_diagnostics(path)

    def test_additional_opf_mime_and_property_diagnostics_match_java(
        self,
    ) -> None:
        cases = {
            "mime": (
                PACKAGE.replace(
                    '<item id="chapter"',
                    '<item id="audio" href="a.mp3" '
                    'media-type="audio/mp3"/>'
                    '<item id="chapter"',
                ),
                CHAPTER.replace(
                    "<h1>",
                    '<audio><source src="a.mp3" '
                    'type="audio/ogg"/></audio><h1>',
                ),
                {"EPUB/a.mp3": b"ID3"},
            ),
            "malformed-property": (
                PACKAGE.replace(
                    "<package ",
                    '<package prefix="foo: http://example.com/" ',
                ).replace(
                    '<itemref idref="chapter"/>',
                    '<itemref idref="chapter" properties="foo:"/>',
                ),
                CHAPTER,
                {},
            ),
            "remote-scripted": (
                PACKAGE.replace(
                    'id="chapter" href=',
                    'id="chapter" properties="remote-resources scripted" href=',
                ),
                CHAPTER.replace("<h1>", "<script/> <h1>"),
                {},
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (package, chapter, extra) in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(
                        path, package=package, chapter=chapter, extra=extra
                    )
                    self.assert_same_diagnostics(path, "-u")

    def test_oebps_12_opf_diagnostics_match_java(self) -> None:
        package = """<?xml version="1.0"?>
<package xmlns="http://openebook.org/namespaces/oeb-package/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/" unique-identifier="uid">
  <metadata><dc-metadata>
    <dc:Identifier id="uid">id</dc:Identifier>
    <dc:Title>T</dc:Title><dc:Language>en</dc:Language>
  </dc-metadata></metadata>
  <manifest>
    <item id="c" href="chapter.xhtml" media-type="application/xhtml+xml"/>
    <item id="s" href="s.css" media-type="text/css"/>
  </manifest>
  <spine><itemref idref="c"/></spine>
</package>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oebps.opf"
            path.write_text(package, encoding="utf-8")
            self.assert_same_diagnostics(
                path, "-m", "opf", "-v", "2.0", "-u"
            )

    def test_epub2_empty_dc_title_diagnostic_matches_java(self) -> None:
        package = PACKAGE.replace('version="3.0"', 'version="2.0"').replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace("<spine>", '<spine toc="ncx">').replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        ).replace(
            "<dc:title>Compatibility Test</dc:title>", "<dc:title/>"
        )
        ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="n"><navLabel><text>C</text></navLabel>
  <content src="chapter.xhtml"/></navPoint></navMap>
</ncx>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty-title.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={"EPUB/toc.ncx": ncx},
            )
            self.assert_same_diagnostics(path)

    def test_profile_collection_and_semantic_opf_diagnostics_match_java(
        self,
    ) -> None:
        cases = {
            "profile": PACKAGE.replace(
                "</metadata>", "<dc:type>preview</dc:type></metadata>"
            ),
            "collection-role": PACKAGE.replace(
                "</spine>",
                '</spine><collection role="http://[">'
                '<link href="chapter.xhtml"/></collection>',
            ),
            "deprecated-prefix": PACKAGE.replace(
                "<package ",
                '<package prefix="xsd: http://www.w3.org/2001/XMLSchema#" ',
            ).replace(
                "</metadata>",
                '<meta property="xsd:foo">x</meta></metadata>',
            ),
            "prepaginated": PACKAGE.replace(
                '<itemref idref="chapter"/>',
                '<itemref idref="chapter" '
                'properties="page-spread-left"/>',
            ),
        }
        chapters = {
            "epub-type": CHAPTER.replace(
                '<html xmlns="http://www.w3.org/1999/xhtml">',
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops">',
            ).replace(
                "<h1>", '<div epub:type="figure">x</div><h1>'
            ),
            "nonlinear-scripted": CHAPTER.replace(
                "<h1>", "<script/> <h1>"
            ),
            "deprecated-content-prefix": CHAPTER.replace(
                '<html xmlns="http://www.w3.org/1999/xhtml">',
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops">',
            ).replace(
                "<h1>", '<div epub:type="prism:foo">x</div><h1>'
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, package in cases.items():
                with self.subTest(case=name):
                    path = Path(directory) / f"{name}.epub"
                    create_epub(path, package=package)
                    self.assert_same_diagnostics(path, "-u")
            path = Path(directory) / "epub-type.epub"
            create_epub(path, chapter=chapters["epub-type"])
            self.assert_same_diagnostics(path, "-u")
            path = Path(directory) / "deprecated-content-prefix.epub"
            create_epub(
                path, chapter=chapters["deprecated-content-prefix"]
            )
            self.assert_same_diagnostics(path, "-u")
            path = Path(directory) / "nonlinear-scripted.epub"
            package = PACKAGE.replace(
                'id="chapter" href="chapter.xhtml"',
                'id="chapter" href="chapter.xhtml"',
            ).replace(
                'media-type="application/xhtml+xml"/>',
                'media-type="application/xhtml+xml" properties="scripted"/>'
                '<item id="nl" href="nl.xhtml" '
                'media-type="application/xhtml+xml"/>',
                1,
            ).replace(
                "</spine>",
                '<itemref idref="nl" linear="no"/></spine>',
            )
            create_epub(
                path,
                package=package,
                chapter=chapters["nonlinear-scripted"],
                extra={"EPUB/nl.xhtml": CHAPTER},
            )
            self.assert_same_diagnostics(path, "-u")

    def test_dtbook_nonregistered_scheme_diagnostic_matches_java(self) -> None:
        package = PACKAGE.replace(
            'version="3.0"', 'version="2.0"'
        ).replace(
            '<item id="nav" href="nav.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>',
            '<item id="ncx" href="toc.ncx" '
            'media-type="application/x-dtbncx+xml"/>',
        ).replace("<spine>", '<spine toc="ncx">').replace(
            '<meta property="dcterms:modified">'
            "2025-01-01T00:00:00Z</meta>",
            "",
        ).replace(
            'id="chapter" href="chapter.xhtml" '
            'media-type="application/xhtml+xml"',
            'id="chapter" href="chapter.xml" '
            'media-type="application/x-dtbook+xml"',
        )
        dtbook = """<?xml version="1.0"?>
<dtbook xmlns="http://www.daisy.org/z3986/2005/dtbook/" version="2005-2">
  <head><meta name="dtb:uid" content="x"/></head>
  <book><frontmatter><doctitle>T</doctitle><docauthor>A</docauthor></frontmatter>
  <bodymatter><level1><h1>T</h1>
  <p><a href="foo:bar" external="true">x</a></p>
  </level1></bodymatter></book>
</dtbook>"""
        ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="book-id"/></head>
  <docTitle><text>Test</text></docTitle>
  <navMap><navPoint id="n"><navLabel><text>C</text></navLabel>
  <content src="chapter.xml"/></navPoint></navMap>
</ncx>"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dtbook.epub"
            create_epub(
                path,
                package=package,
                nav=None,
                extra={
                    "EPUB/chapter.xml": dtbook,
                    "EPUB/toc.ncx": ncx,
                },
            )
            self.assert_same_diagnostics(path, "-u")


if __name__ == "__main__":
    unittest.main()
