import csv
from pathlib import Path
import re
import unittest

from tools.generate_compatibility_matrix import (
    evidence_revision,
    implementation_locations,
    method_test_references,
    paired_observation_ids,
)


ROOT = Path(__file__).resolve().parents[1]


class CompatibilityMatrixTests(unittest.TestCase):
    def test_catalogue_is_fully_represented(self) -> None:
        matrix_path = ROOT / "tests/compatibility_matrix.csv"
        with matrix_path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        matrix_ids = {row["id"] for row in rows}
        bundle_ids = set()
        for line in (
            ROOT / "src/epubchecker/data/MessageBundle.properties"
        ).read_text(encoding="utf-8").splitlines():
            if match := re.match(
                r"^([A-Z]{3}_[0-9]+[a-z]?)=", line
            ):
                bundle_ids.add(match.group(1).replace("_", "-"))
        self.assertEqual(matrix_ids, bundle_ids)
        self.assertEqual(len(rows), len(matrix_ids))
        self.assertNotIn("UNKNOWN", {row["severity"] for row in rows})

    def test_matrix_references_exist(self) -> None:
        matrix_path = ROOT / "tests/compatibility_matrix.csv"
        with matrix_path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        allowed_statuses = {
            "runtime_verified",
            "implemented_explicit_test",
            "implemented_not_observed",
            "suppressed_not_implemented",
            "not_implemented",
            "java_unreachable",
        }
        for row in rows:
            self.assertIn(row["status"], allowed_statuses)
            for reference in row["implementation_locations"].split(" | "):
                if not reference:
                    continue
                path, line = reference.rsplit(":", 1)
                self.assertTrue((ROOT / path).is_file(), reference)
                self.assertGreater(int(line), 0)

    def test_matrix_references_are_current(self) -> None:
        matrix_path = ROOT / "tests/compatibility_matrix.csv"
        with matrix_path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        implementations = implementation_locations()
        explicit_tests = method_test_references()
        for row in rows:
            message_id = row["id"]
            self.assertEqual(
                row["implementation_locations"].split(" | ")
                if row["implementation_locations"]
                else [],
                sorted(implementations.get(message_id, set())),
                message_id,
            )
            self.assertEqual(
                row["explicit_test_methods"].split(" | ")
                if row["explicit_test_methods"]
                else [],
                sorted(explicit_tests.get(message_id, set())),
                message_id,
            )

    def test_runtime_evidence_has_revision_metadata(self) -> None:
        matrix_path = ROOT / "tests/compatibility_matrix.csv"
        with matrix_path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertTrue(rows)
        revision = evidence_revision()
        for row in rows:
            self.assertEqual(row["runtime_revision"], revision, row["id"])
            self.assertRegex(
                row["runtime_jar_revision"],
                r"^[0-9a-f]{64}$",
                row["id"],
            )
            if row["status"] == "runtime_verified":
                self.assertTrue(row["java_test_methods"], row["id"])
            else:
                self.assertFalse(row["java_test_methods"], row["id"])

    def test_runtime_observations_require_matching_diagnostics(self) -> None:
        package_id = f"PKG-{6:03d}"
        resource_id = f"RSC-{4:03d}"
        information_id = f"INF-{1:03d}"
        java = (
            f"ERROR({package_id}): book.epub(-1,-1): missing\n"
            f"INFO({resource_id}): "
            "book.epub/chapter.xhtml(1,2): encrypted\n"
        )
        python = (
            f"ERROR(PKG_{6:03d}): book.epub(-1,-1): missing\n"
            f"WARNING({package_id}): book.epub(-1,-1): missing\n"
            f"INFO({resource_id}): "
            "book.epub/chapter.xhtml(1,2): encrypted\n"
            f"INFO({information_id}): book.epub(-1,-1): python only\n"
        )
        self.assertEqual(
            paired_observation_ids(java, python),
            {package_id, resource_id},
        )


if __name__ == "__main__":
    unittest.main()
