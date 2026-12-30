#!/usr/bin/env python3
import argparse
import ast
import csv
import hashlib
import os
from pathlib import Path
import re
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
MESSAGE_PATTERN = re.compile(
    r"^([A-Z]{3}_[0-9]+[a-z]?)=(.*)$"
)
ID_PATTERN = re.compile(
    r"^[A-Z]{3}[-_][0-9]+[a-z]?$"
)
INFO_DIAGNOSTIC_PATTERN = re.compile(
    r"^(FATAL|ERROR|WARNING|INFO|USAGE)"
    r"\(([A-Z]{3}[-_][0-9]+[a-z]?)\): "
    r".*?\([+-]?\d+,[+-]?\d+\): (.*)$",
    re.MULTILINE,
)
JAVA_UNREACHABLE = {
    "HTM-002": "No EPUBCheck 5.4.0 Java bytecode consumer.",
    "HTM-005": "No EPUBCheck 5.4.0 Java bytecode consumer.",
    "HTM-009": "No stock CLI/API context reaches the emitter.",
    "HTM-011": "The XML parser reports RSC-016 before this callback.",
    "HTM-044": "No EPUBCheck 5.4.0 Java bytecode consumer.",
    "INF-001": "Catalogue entry with no stock rule trigger.",
    "NAV-001": "EPUB2 nav mode is rejected before NavChecker construction.",
    "OPF-010": "No EPUBCheck 5.4.0 Java bytecode consumer.",
    "OPF-011": "Java 5.4.0 reports RSC-005/OPF-100 instead; no emitter.",
    "OPF-036": "No EPUBCheck 5.4.0 Java bytecode consumer.",
    "PKG-001": "Requires a direct OCF API version context; archive CLI cannot trigger it.",
    "PKG-015": "No EPUBCheck 5.4.0 Java bytecode consumer.",
    "PKG-017": "CLI rejects a non-EPUB extension before this API-only check.",
    "PKG-018": "CLI reports File not found outside PKG-018; direct File API only.",
    "PKG-020": "Direct OPF checker context only; archive flow stops at OPF-002.",
    "PKG-024": "EPUB3 extension warning is not reachable through the CLI.",
    "RSC-022": "Requires an image-codec LinkageError in the Java runtime.",
    "RSC-024": "Requires a Jing informative warning callback; no stable stock fixture.",
    "RSC-036": "No failing stock Schematron rule reaches this callback.",
}


def normalize(message_id: str) -> str:
    return message_id.replace("_", "-")


def catalogue() -> dict[str, str]:
    path = ROOT / "src/epubchecker/data/MessageBundle.properties"
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = MESSAGE_PATTERN.match(line)
        if match:
            result[normalize(match.group(1))] = match.group(2).rstrip()
    return result


def severities() -> dict[str, str]:
    path = ROOT / "src/epubchecker/data/DefaultSeverities.txt"
    result = {}
    pattern = re.compile(
        r"severities\.put\(MessageId\.([A-Z0-9_]+[a-z]?),\s*"
        r"Severity\.([A-Z]+)\)"
    )
    for message_id, severity in pattern.findall(
        path.read_text(encoding="utf-8")
    ):
        result[normalize(message_id)] = severity
    return result


def literal_id_references(path: Path) -> dict[str, set[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    result: dict[str, set[str]] = {}
    relative = path.relative_to(ROOT).as_posix()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not node.args:
            continue
        value = node.args[0]
        if not isinstance(value, ast.Constant) or not isinstance(
            value.value, str
        ):
            continue
        message_id = value.value
        if not ID_PATTERN.fullmatch(message_id):
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "add":
            continue
        result.setdefault(normalize(message_id), set()).add(
            f"{relative}:{node.lineno}"
        )
    return result


def implementation_locations() -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for path in (ROOT / "src/epubchecker").glob("*.py"):
        for message_id, locations in literal_id_references(path).items():
            result.setdefault(message_id, set()).update(locations)
    return result


def evidence_revision() -> str:
    digest = hashlib.sha256()
    inputs = [
        Path(__file__),
        ROOT / "tests/test_java_compatibility.py",
        *sorted((ROOT / "src/epubchecker").glob("*.py")),
        *sorted((ROOT / "src/epubchecker/data").iterdir()),
    ]
    for path in inputs:
        if path.is_file():
            digest.update(path.relative_to(ROOT).as_posix().encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()


def file_revision(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def method_test_references() -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            constants = {
                normalize(item.value)
                for item in ast.walk(node)
                if isinstance(item, ast.Constant)
                and isinstance(item.value, str)
                and ID_PATTERN.fullmatch(item.value)
            }
            for message_id in constants:
                result.setdefault(message_id, set()).add(node.name)
    return result


def paired_observation_ids(java_output: str, python_output: str) -> set[str]:
    observed = []
    for output in (java_output, python_output):
        observed.append(
            {
                normalize(message_id)
                for _, message_id, _ in INFO_DIAGNOSTIC_PATTERN.findall(output)
            }
        )
    return observed[0] & observed[1]


def runtime_observations(jar: Path) -> dict[str, set[str]]:
    os.environ["EPUBCHECK_JAR"] = str(jar)
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT))
    from tests import test_java_compatibility as compatibility

    current_test = ""
    observed: dict[str, set[str]] = {}
    pending: dict[str, set[str]] = {}
    original = compatibility.JavaCompatibilityTests.run_checker

    def recording_run_checker(self, path, *arguments):
        java, python = original(self, path, *arguments)
        java_output = java.stdout + "\n" + java.stderr
        python_output = python.stdout + "\n" + python.stderr
        for message_id in paired_observation_ids(java_output, python_output):
            pending.setdefault(message_id, set()).add(current_test)
        return java, python

    class RecordingResult(unittest.TextTestResult):
        def __init__(self, *arguments, **kwargs):
            super().__init__(*arguments, **kwargs)
            self.test_successful = False

        def startTest(self, test):
            nonlocal current_test
            current_test = test.id().rsplit(".", 1)[-1]
            pending.clear()
            self.test_successful = True
            super().startTest(test)

        def addSubTest(self, test, subtest, err):
            if err is not None:
                self.test_successful = False
            super().addSubTest(test, subtest, err)

        def addFailure(self, test, err):
            self.test_successful = False
            super().addFailure(test, err)

        def addError(self, test, err):
            self.test_successful = False
            super().addError(test, err)

        def addSuccess(self, test):
            if self.test_successful:
                for message_id, methods in pending.items():
                    observed.setdefault(message_id, set()).update(methods)
            super().addSuccess(test)

    compatibility.JavaCompatibilityTests.run_checker = recording_run_checker
    try:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(
            compatibility.JavaCompatibilityTests
        )
        result = unittest.TextTestRunner(
            verbosity=1,
            resultclass=RecordingResult,
        ).run(suite)
    finally:
        compatibility.JavaCompatibilityTests.run_checker = original
    if not result.wasSuccessful():
        print(
            "Warning: unsuccessful Java compatibility tests were excluded "
            "from runtime evidence",
            file=sys.stderr,
        )
    return observed


def status(
    *,
    message_id: str,
    severity: str,
    implementations: set[str],
    runtime_tests: set[str],
    explicit_tests: set[str],
) -> str:
    if runtime_tests:
        return "runtime_verified"
    if severity != "SUPPRESSED" and message_id in JAVA_UNREACHABLE:
        return "java_unreachable"
    if implementations and explicit_tests:
        return "implemented_explicit_test"
    if implementations:
        return "implemented_not_observed"
    if severity == "SUPPRESSED":
        return "suppressed_not_implemented"
    return "not_implemented"


def reused_observations(
    output: Path, revision: str
) -> dict[str, set[str]]:
    if not output.is_file():
        raise SystemExit(f"Cannot reuse observations: {output} does not exist")
    result: dict[str, set[str]] = {}
    with output.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        required = {
            "runtime_revision",
            "runtime_jar_revision",
            "java_test_methods",
        }
        if not required.issubset(reader.fieldnames or ()):
            raise SystemExit(
                "Cannot reuse observations without runtime revision metadata"
            )
        jar_revision = None
        for row in reader:
            if row["runtime_revision"] != revision:
                raise SystemExit(
                    "Cannot reuse observations from a different evidence revision"
                )
            if not re.fullmatch(r"[0-9a-f]{64}", row["runtime_jar_revision"]):
                raise SystemExit(
                    "Cannot reuse observations without a JAR revision"
                )
            if (
                jar_revision is not None
                and row["runtime_jar_revision"] != jar_revision
            ):
                raise SystemExit(
                    "Cannot reuse observations from multiple JAR revisions"
                )
            jar_revision = row["runtime_jar_revision"]
            methods = row["java_test_methods"]
            if methods:
                result[row["id"]] = set(methods.split(" | "))
    return result


def generate(
    jar: Path | None, output: Path, *, reuse_observations: bool
) -> None:
    if jar is None and not reuse_observations:
        raise SystemExit("EPUBCheck JAR is required without observation reuse")
    if jar is not None and not jar.is_file():
        raise SystemExit(f"EPUBCheck JAR does not exist: {jar}")
    revision = evidence_revision()
    messages = catalogue()
    severity_map = severities()
    implementations = implementation_locations()
    explicit_tests = method_test_references()
    observed = (
        reused_observations(output, revision)
        if reuse_observations
        else runtime_observations(jar)
    )
    jar_revision = ""
    if not reuse_observations:
        jar_revision = file_revision(jar)
    else:
        with output.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if not rows or not rows[0]["runtime_jar_revision"]:
            raise SystemExit("Cannot reuse observations without a JAR revision")
        jar_revision = rows[0]["runtime_jar_revision"]
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=(
                "id",
                "severity",
                "status",
                "implementation_locations",
                "java_test_methods",
                "explicit_test_methods",
                "message",
                "notes",
                "runtime_revision",
                "runtime_jar_revision",
            ),
            lineterminator="\n",
        )
        writer.writeheader()
        for message_id in sorted(messages):
            severity = severity_map.get(message_id, "UNKNOWN")
            runtime_tests = observed.get(message_id, set())
            implementation_refs = implementations.get(message_id, set())
            explicit = explicit_tests.get(message_id, set())
            writer.writerow(
                {
                    "id": message_id,
                    "severity": severity,
                    "status": status(
                        message_id=message_id,
                        severity=severity,
                        implementations=implementation_refs,
                        runtime_tests=runtime_tests,
                        explicit_tests=explicit,
                    ),
                    "implementation_locations": " | ".join(
                        sorted(implementation_refs)
                    ),
                    "java_test_methods": " | ".join(
                        sorted(runtime_tests)
                    ),
                    "explicit_test_methods": " | ".join(sorted(explicit)),
                    "message": messages[message_id],
                    "notes": JAVA_UNREACHABLE.get(message_id, ""),
                    "runtime_revision": revision,
                    "runtime_jar_revision": jar_revision,
                }
            )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--jar",
        default=os.environ.get("EPUBCHECK_JAR"),
        type=Path,
        help="Path to EPUBCheck 5.4.0 epubcheck.jar",
    )
    parser.add_argument(
        "--output",
        default=ROOT / "tests/compatibility_matrix.csv",
        type=Path,
    )
    parser.add_argument(
        "--reuse-observations",
        action="store_true",
        help="reuse runtime test columns from an existing output table",
    )
    arguments = parser.parse_args()
    if arguments.jar is None and not arguments.reuse_observations:
        parser.error("--jar or EPUBCHECK_JAR is required")
    generate(
        arguments.jar.resolve() if arguments.jar else None,
        arguments.output.resolve(),
        reuse_observations=arguments.reuse_observations,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
