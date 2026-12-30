# epubchecker

A pure-Python EPUB validator implementing the common validation behavior and
command-line interface of EPUBCheck 5.4.0.

The package installs both `epubchecker` and `epunchecker` commands. English
messages use EPUBCheck diagnostic IDs and wording from EPUBCheck 5.4.0.

Python 3.11 or newer is required. The validator has no runtime dependencies.
CI tests run on Python 3.11 through 3.15.

## Command-line usage

```text
Usage: epubchecker [options] file
```

```console
epubchecker book.epub
epunchecker book.epub
```

The exit status is `0` when no errors are found and `1` when errors are found.
Like EPUBCheck, warnings do not affect the status unless `--failonwarnings` is
specified.

```console
epubchecker --failonwarnings book.epub
epubchecker --json report.json book.epub
epubchecker --out - book.epub
epubchecker --xmp report.xmp book.epub
epubchecker -m exp expanded-book
epubchecker -m xhtml -v 3.0 chapter.xhtml
```

Supported single-file modes are `opf`, `xhtml`, `svg`, `nav`, and `mo`. Expanded
EPUB directories use `-m exp`; `--save` creates an EPUB archive after a
successful validation.

Options, in the same order as `epubchecker --help`:

| Option | Description |
| --- | --- |
| `-m`, `--mode` | Select `opf`, `xhtml`, `svg`, `nav`, `mo`, or `exp`. |
| `-v` | Select EPUB `2.0` or `3.0` rules for a single file. |
| `-p`, `--profile` | Select `default`, `dict`, `edupub`, `idx`, or `preview` validation, including profile-required metadata and content checks. |
| `-s`, `--save` | Save an archive created from a valid expanded EPUB. |
| `-o`, `--out` | Write an XML assessment report; use `-` for stdout. |
| `-x`, `--xmp` | Write an XMP assessment report; use `-` for stdout. |
| `-j`, `--json` | Write a JSON assessment report; use `-` for stdout. |
| `--maxOfEachMessage` | Limit repeated diagnostics in XML, XMP, and JSON reports. |
| `-f`, `-e`, `-w`, `-i`, `-u` | Select the reporting level (`INFO` is the default). |
| `-q`, `--quiet` | Suppress summaries and normal console output. |
| `--failonwarnings` | Return status 1 for warnings as well as errors. |
| `-l`, `--listChecks` | List diagnostic IDs and default severities. |
| `-c`, `--customMessages` | Load diagnostic severity overrides. |
| `-r`, `--redir` | Write console output to a file. |
| `--locale` | Accepted for EPUBCheck compatibility; diagnostic output is English. |
| `--version` | Display the EPUBCheck compatibility version. |
| `-h`, `-?`, `--help` | Display command help. |

Run `epubchecker --help` for the complete command-line reference.

## Exit status

| Status | Meaning |
| --- | --- |
| `0` | No fatal errors or errors; warnings are allowed by default. |
| `1` | A fatal error, error, invalid command-line input, or missing file was found. |

With `--failonwarnings`, warnings also produce status `1`.

## Python API

The Python API is also available:

```python
from epubchecker import check

report = check("book.epub")
for diagnostic in report.diagnostics:
    print(
        diagnostic.message_id,
        diagnostic.severity,
        diagnostic.location.path,
        diagnostic.text,
    )
```

The `check(source, *, mode=None, version="3.0", profile="default")` arguments are:

| Argument | Description |
| --- | --- |
| `source` | A `str` or `Path` for an EPUB archive, expanded EPUB directory, or single resource. An `io.BytesIO` may be used for an in-memory EPUB archive or single resource. |
| `mode` | `None` validates an EPUB archive. `"exp"` validates an expanded EPUB directory. `"opf"`, `"xhtml"`, `"svg"`, `"nav"`, and `"mo"` validate a single Package Document, XHTML document, SVG, Navigation Document, or Media Overlay/SMIL resource. `"exp"` cannot be combined with `BytesIO`. |
| `version` | EPUB rules used for single-resource validation: `"2.0"` or `"3.0"`; the default is `"3.0"`. EPUB archives and expanded EPUBs detect the version from their Package Document. |
| `profile` | Validation profile: `"default"`, `"dict"`, `"edupub"`, `"idx"`, or `"preview"`; the default is `"default"`. |

`check()` returns a `Report` containing `diagnostics`, `usage`, `metadata`, and
`items`. A `Diagnostic` includes the EPUBCheck message ID, severity, English
text, source location, and optional suggestion. Processing failures such as a
missing file are represented in `report.metadata["processError"]` and do not
raise an exception. Passing unsupported options, or `BytesIO` with
`mode="exp"`, raises `ValueError`.

To validate an EPUB already held in memory, pass an `io.BytesIO` instance as
the sole `source` argument to `check()`. No filename or temporary path is
required. It returns the same `Report` object as a file path, without writing a
temporary file:

```python
from io import BytesIO

from epubchecker import check

epub = BytesIO(epub_bytes)
report = check(epub)

for diagnostic in report.diagnostics:
    print(
        diagnostic.severity,
        diagnostic.message_id,
        diagnostic.text,
        diagnostic.location.path,
    )
```

The diagnostics list is empty when no fatal, error, warning, or info results
were found. Usage diagnostics remain available in `report.usage`. The stream's
original position is restored before the function returns. `mode="exp"` is not
available for `BytesIO`, but single-file modes such as `mode="xhtml"` are
supported.

## Validation coverage

The checker validates:

- ZIP structure, mimetype, duplicate entries, OCF file names, and UTF-8 paths
- `META-INF/container.xml` and package roots
- EPUB 2 and EPUB 3 package metadata, manifests, spines, fallbacks, and guides
- XHTML, SVG, SMIL, NCX, CSS, image signatures, and XML parsing
- resource references, remote resources, fragments, and manifest declarations
- navigation and manifest property consistency
- console, JSON, XML, and XMP reports

Custom message-severity files and `--listChecks` are supported.

The implementation targets EPUBCheck 5.4.0 behavior for common publication
validation and preserves its diagnostic IDs and English wording. It is not
based on the Java EPUBCheck runtime and does not bundle Java dependencies.

The check-by-check correspondence with the EPUBCheck 5.4.0 message
catalogue is tracked in [`tests/compatibility_matrix.csv`](tests/compatibility_matrix.csv).
Each row records the diagnostic ID, severity, implementation locations,
Java differential-test methods, and whether the check is runtime-verified,
implemented but not yet observed, suppressed, or not implemented.
Checks that cannot be reached through EPUBCheck 5.4.0's stock CLI/API/schema
paths are marked `java_unreachable` with a reason instead of being assigned a
fabricated Python-only behavior.

## Development

Create an editable install and run the test suite:

```console
python3 -m pip install -e .
python3 -m unittest discover -s tests -v
```

Without installing the package, set `PYTHONPATH`:

```console
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

To regenerate the compatibility matrix against a local EPUBCheck 5.4.0 JAR:

```console
EPUBCHECK_JAR=/path/to/epubcheck.jar \
  python3 tools/generate_compatibility_matrix.py
```

The English message and severity data in `src/epubchecker/data` comes from
EPUBCheck 5.4.0 and remains under the upstream license included alongside it.

## License and attribution

This project is licensed under the [BSD 3-Clause License](LICENSE).

The message, severity, and validation compatibility data copied from
[EPUBCheck 5.4.0](https://github.com/w3c/epubcheck/tree/v5.4.0) is copyrighted
by Adobe Systems Incorporated, IDPF, and W3C and is covered by the bundled
[EPUBCheck BSD 3-Clause license](src/epubchecker/data/EPUBCHECK-LICENSE.txt).
That notice is included in source and binary distributions as required by the
upstream license.
