from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
import zipfile

from .checker import check
from .diagnostic import Location, Report
from .messages import messages
from .reports import (
    CHECKER_VERSION,
    report_json,
    report_xml,
    report_xmp,
    write_console,
)


@dataclass
class Options:
    path: str | None = None
    mode: str | None = None
    version: str = "3.0"
    profile: str = "default"
    output: str | None = None
    output_format: str | None = None
    quiet: bool = False
    fail_on_warnings: bool = False
    reporting_level: str = "INFO"
    usage: bool = False
    max_messages: int = 25
    save: bool = False
    list_checks: bool = False
    custom_messages: str | None = None
    list_checks_file: str | None = None
    version_explicit: bool = False


def _help() -> str:
    return messages.cli_format("help_text", CHECKER_VERSION)


def _next(argv: list[str], index: int, key: str) -> tuple[str, int]:
    if index + 1 >= len(argv):
        raise ValueError(messages.cli_format(key))
    return argv[index + 1], index + 1


def parse_args(argv: list[str]) -> tuple[Options | None, int]:
    if not argv:
        print(messages.cli["argument_needed"], file=sys.stderr)
        return None, 1
    options = Options(custom_messages=os.environ.get("ePubCheckCustomMessageFile"))
    i = 0
    formats = set()
    try:
        while i < len(argv):
            argument = argv[i]
            if argument.startswith("-") and argument != "-":
                name = argument.lstrip("-")
                if name in ("h", "?", "help"):
                    print(_help(), end="")
                    return None, 0
                if name == "version":
                    print(f"EPUBCheck v{CHECKER_VERSION}")
                    if len(argv) == 1:
                        return None, 0
                if name in ("m", "mode"):
                    options.mode, i = _next(argv, i, "mode_argument_expected")
                elif name == "v":
                    value, i = _next(argv, i, "version_argument_expected")
                    if value not in ("2", "2.0", "3", "3.0"):
                        print(messages.cli["display_help"])
                        raise ValueError(f"Invalid EPUB version: {value}")
                    options.version = "2.0" if value.startswith("2") else "3.0"
                    options.version_explicit = True
                elif name in ("p", "profile"):
                    value, i = _next(argv, i, "profile_argument_expected")
                    if value.lower() not in {"default", "dict", "edupub", "idx", "preview"}:
                        print(
                            f'Unknown profile "{value}", using default validation profile.',
                            file=sys.stderr,
                        )
                        value = "default"
                    options.profile = value.lower()
                elif name in ("s", "save"):
                    options.save = True
                elif name in ("q", "quiet"):
                    options.quiet = True
                elif name == "failonwarnings":
                    options.fail_on_warnings = True
                elif name in ("f", "fatal"):
                    options.reporting_level = "FATAL"
                elif name in ("e", "error"):
                    options.reporting_level = "ERROR"
                elif name in ("w", "warn"):
                    options.reporting_level = "WARNING"
                elif name in ("i", "info"):
                    options.reporting_level = "INFO"
                elif name in ("u", "usage"):
                    options.reporting_level = "USAGE"
                    options.usage = True
                elif name in ("o", "out", "x", "xmp", "j", "json"):
                    kind = "xml" if name in ("o", "out") else "xmp" if name in ("x", "xmp") else "json"
                    formats.add(kind)
                    options.output_format = kind
                    if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                        options.output, i = argv[i + 1], i + 1
                    elif i + 1 < len(argv) and argv[i + 1] == "-":
                        options.output, i = "-", i + 1
                    else:
                        options.output = "__auto__"
                elif name in ("l", "listChecks", "listchecks"):
                    options.list_checks = True
                    if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                        options.list_checks_file, i = argv[i + 1], i + 1
                elif name in ("c", "customMessages", "custommessages"):
                    if i + 1 < len(argv) and argv[i + 1].lower() == "none":
                        options.custom_messages = None
                        i += 1
                    elif i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                        options.custom_messages = argv[i + 1]
                        i += 1
                    else:
                        print(f'Expected the Custom message file name, but found "{argv[i+1] if i+1 < len(argv) else ""}"', file=sys.stderr)
                        print(_help(), end="")
                        return None, 1
                elif name == "locale":
                    value, i = _next(argv, i, "missing_locale")
                elif name in ("maxOfEachMessage", "maxofeachmessage"):
                    value, i = _next(argv, i, "missing_maxofeach")
                    try:
                        options.max_messages = -1 if value == "unlimited" else int(value)
                    except ValueError:
                        print(
                            messages.cli_format("incorrect_maxofeach", value),
                            file=sys.stderr,
                        )
                        print(_help(), end="")
                        return None, 1
                elif name in ("r", "redir"):
                    options.output, i = _next(argv, i, "no_file_specified")
                    options.output_format = "text"
                else:
                    print(f'Unrecognized argument: "{argument}"', file=sys.stderr)
                    print(_help(), end="")
                    return None, 1
            else:
                if options.path is not None:
                    print(f'Unrecognized argument: "{argument}"', file=sys.stderr)
                    print(_help(), end="")
                    return None, 1
                options.path = argument.replace("\\", "/")
            i += 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return None, 1
    if len(formats) > 1:
        print(messages.cli["output_type_conflict"], file=sys.stderr)
        return None, 1
    if options.path is None and not options.list_checks:
        print(messages.cli["no_file_specified"], file=sys.stderr)
        return None, 1
    if options.path and options.path.lower().endswith(".epub"):
        if options.mode or options.version_explicit:
            print(messages.cli["mode_version_ignored"], file=sys.stderr)
            options.mode = None
    elif options.path and options.mode is None and options.profile == "default" and not options.list_checks:
        print(messages.cli["mode_required"])
        return None, 1
    return options, 0


def _list_checks(path: str | None) -> None:
    rows = ["ID\tSeverity\tMessage\tSuggestion"]
    message_ids = list(messages.severities)
    for message_id in message_ids:
        validation_key = message_id.replace("-", "_")
        rows.append(
            "\t".join(
                (
                    message_id,
                    messages.severity(message_id),
                    messages.validation.get(validation_key, ""),
                    messages.validation.get(validation_key + "_SUG", ""),
                )
            )
        )
    content = "\n".join(rows) + "\n"
    if path:
        Path(path).write_text(content, encoding="utf-8")
    else:
        sys.stdout.write(content)


def _apply_custom(path: str, report: Report) -> None:
    try:
        lines = Path(path).read_text("utf-8").splitlines()
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        report.add("CHK-001", Location(path))
        return
    except OSError as exc:
        report.add("CHK-007", Location(path), path, str(exc))
        return
    overrides: dict[str, tuple[str, str | None, str | None]] = {}
    for line_number, line in enumerate(lines, 1):
        if line_number == 1 and line.lower().startswith("id"):
            continue
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 2:
            fields = line.split("=", 1)
        if len(fields) < 2:
            continue
        input_message_id = fields[0].strip()
        message_id = input_message_id.replace("_", "-")
        severity = fields[1].strip().upper()
        custom_text = fields[2] if len(fields) > 2 else None
        custom_suggestion = fields[3] if len(fields) > 3 else None
        if message_id not in messages.severities:
            report.add(
                "CHK-002",
                Location(path, line_number, 0),
                input_message_id,
                path,
            )
            continue
        if severity not in {
            "FATAL", "ERROR", "WARNING", "INFO", "USAGE", "SUPPRESSED"
        }:
            report.add(
                "CHK-003",
                Location(path, line_number, line.find(fields[1].strip())),
                severity,
                path,
            )
            continue
        message_parameter_count = messages.parameter_count(message_id)
        suggestion_parameter_count = messages.parameter_count(
            message_id, suggestion=True
        )
        text_start = len(message_id) + 1 + len(fields[1]) + 1
        text_indexes, invalid_text = _custom_format_indexes(
            custom_text, path, line_number, text_start, report
        )
        if custom_text is not None and any(
            index > message_parameter_count for index in text_indexes
        ):
            report.add("CHK-004", Location(path, line_number, 0), path)
            report.diagnostics.insert(0, report.diagnostics.pop())
            continue
        suggestion_start = text_start + len(custom_text or "") + 1
        suggestion_indexes, invalid_suggestion = _custom_format_indexes(
            custom_suggestion,
            path,
            line_number,
            suggestion_start,
            report,
        )
        if invalid_text or invalid_suggestion:
            report.diagnostics.insert(0, report.diagnostics.pop())
            continue
        if custom_suggestion is not None and any(
            index > suggestion_parameter_count
            for index in suggestion_indexes
        ):
            report.add("CHK-005", Location(path, line_number, 0), path)
            report.diagnostics.insert(0, report.diagnostics.pop())
            continue
        overrides.setdefault(
            message_id,
            (severity, custom_text, custom_suggestion),
        )
    valid = {"FATAL", "ERROR", "WARNING", "INFO", "USAGE", "SUPPRESSED"}
    all_diagnostics = report.all_diagnostics + report.suppressed
    for diagnostic in all_diagnostics:
        override = overrides.get(diagnostic.message_id)
        if override is None:
            continue
        severity, custom_text, custom_suggestion = override
        if severity in valid:
            original = diagnostic.severity
            if severity != original:
                diagnostic.text = (
                    f" (severity overridden from {original}) {diagnostic.text}"
                )
            if custom_text is not None:
                diagnostic.text = messages.custom_format(
                    custom_text, *diagnostic.arguments
                )
                if severity != original:
                    diagnostic.text = (
                        f" (severity overridden from {original}) "
                        f"{diagnostic.text}"
                    )
            if custom_suggestion is not None:
                diagnostic.suggestion = messages.custom_format(
                    custom_suggestion, *diagnostic.arguments
                )
            report.reclassify(diagnostic, severity)
    report.diagnostics[:] = sorted(
        report.diagnostics,
        key=lambda item: not item.message_id.startswith("CHK-"),
    )
    report.diagnostics[:] = [
        item for item in report.diagnostics if item.severity != "SUPPRESSED"
    ]
    report.usage[:] = [item for item in report.usage if item.severity != "SUPPRESSED"]
    report.metadata["customMessageFileName"] = path


def _custom_format_indexes(
    value: str | None,
    path: str,
    line: int,
    column: int,
    report: Report,
) -> tuple[list[int], bool]:
    if value is None:
        return [], False
    indexes = []
    invalid = False
    for match in re.finditer(r"%(\d+)\$s", value):
        try:
            index = int(match.group(1))
            if index < 1 or index > 2_147_483_647:
                raise ValueError
            indexes.append(index)
        except ValueError:
            report.add(
                "CHK-006",
                Location(path, line, column + match.start()),
                path,
            )
            invalid = True
    return indexes, invalid


def _save_expanded(path: str) -> Path:
    root = Path(path)
    target = root.with_suffix(".epub")
    with zipfile.ZipFile(target, "w") as archive:
        mimetype = root / "mimetype"
        if mimetype.exists():
            archive.write(mimetype, "mimetype", compress_type=zipfile.ZIP_STORED)
        for item in sorted(root.rglob("*")):
            if item.is_file() and item != mimetype:
                archive.write(item, item.relative_to(root).as_posix(), compress_type=zipfile.ZIP_DEFLATED)
    return target


def _output_path(options: Options) -> str:
    if options.output != "__auto__":
        assert options.output is not None
        return options.output
    assert options.output_format is not None
    assert options.path is not None
    path = Path(options.path)
    if path.is_dir():
        return str(path.parent / f"{path.name}check.{options.output_format}")
    return f"{options.path}check.{options.output_format}"


def _render_report(report: Report, options: Options) -> str:
    renderers = {
        "json": report_json,
        "xml": report_xml,
        "xmp": report_xmp,
    }
    assert options.output_format in renderers
    return renderers[options.output_format](
        report, options.reporting_level, options.max_messages
    )


def _write_report(report: Report, options: Options) -> None:
    content = _render_report(report, options)
    output = _output_path(options)
    if output == "-":
        sys.stdout.write(content)
        if not options.quiet:
            if report.has_errors:
                sys.stderr.write("\nCheck finished with errors\n")
            elif report.count("WARNING"):
                sys.stderr.write("\nCheck finished with warnings\n")
    else:
        try:
            Path(output).write_text(content, encoding="utf-8")
        except OSError:
            return
        write_console(report, options.reporting_level, options.quiet)


def main(argv: list[str] | None = None) -> int:
    options, parse_status = parse_args(list(sys.argv[1:] if argv is None else argv))
    if options is None:
        return parse_status
    if options.list_checks:
        _list_checks(options.list_checks_file)
        if options.path is None:
            return 0
    assert options.path is not None
    try:
        report = check(
            options.path,
            mode=options.mode,
            version=options.version,
            profile=options.profile,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        print(_help(), end="")
        return 1
    if options.custom_messages:
        _apply_custom(options.custom_messages, report)
    if options.mode == "exp" and options.save and not report.has_errors:
        _save_expanded(options.path)
    if options.output_format in {"json", "xml", "xmp"}:
        output = _output_path(options)
        if output != "-" and (
            Path(output).is_dir()
            or not Path(output).parent.exists()
        ):
            return 1
        _write_report(report, options)
    elif options.output_format == "text" and options.output:
        with open(options.output, "w", encoding="utf-8") as stream:
            write_console(report, options.reporting_level, options.quiet, stream=stream)
    else:
        write_console(report, options.reporting_level, options.quiet)
    severity_order = {
        "FATAL": 0,
        "ERROR": 1,
        "WARNING": 2,
        "INFO": 3,
        "USAGE": 4,
    }
    ceiling = severity_order[options.reporting_level]
    selected_errors = any(
        severity_order[item.severity] <= ceiling
        and item.severity in {"FATAL", "ERROR"}
        for item in report.all_diagnostics
    )
    selected_warnings = any(
        severity_order[item.severity] <= ceiling
        and item.severity == "WARNING"
        for item in report.all_diagnostics
    )
    return (
        1
        if report.metadata.get("processError")
        or selected_errors
        or (options.fail_on_warnings and selected_warnings)
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())
