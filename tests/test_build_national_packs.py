import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from types import ModuleType
from unittest.mock import patch
from urllib.error import HTTPError


if importlib.util.find_spec("openpyxl") is None:
    openpyxl_stub = ModuleType("openpyxl")
    openpyxl_stub.load_workbook = lambda *args, **kwargs: None
    sys.modules["openpyxl"] = openpyxl_stub

SCRIPT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "scripts",
    "build_national_packs.py",
)
sys.path.insert(0, os.path.dirname(SCRIPT_PATH))
SPEC = importlib.util.spec_from_file_location("build_national_packs", SCRIPT_PATH)
national = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(national)


class RetryTests(unittest.TestCase):
    def test_fetch_json_retries_503_then_succeeds(self):
        response = io.BytesIO(b'{"datasetVersion": {"files": []}}')
        response.close = lambda: None

        class ResponseContext:
            def __enter__(self):
                return response

            def __exit__(self, *args):
                return False

        error = HTTPError("https://example.test", 503, "Unavailable", {}, io.BytesIO())
        with patch.object(national, "urlopen", side_effect=[error, ResponseContext()]), \
             patch.object(national.time, "sleep", return_value=None):
            payload = national.fetch_json("https://example.test")

        self.assertEqual(payload["datasetVersion"]["files"], [])

    def test_fetch_json_does_not_retry_404(self):
        error = HTTPError("https://example.test", 404, "Missing", {}, io.BytesIO())
        with patch.object(national, "urlopen", side_effect=error), \
             patch.object(national.time, "sleep", return_value=None) as sleep:
            with self.assertRaises(HTTPError):
                national.fetch_json("https://example.test")

        sleep.assert_not_called()

    def test_fetch_json_respects_retry_after(self):
        headers = {"Retry-After": "7"}
        error = HTTPError(
            "https://example.test", 429, "Too Many Requests", headers, io.BytesIO()
        )
        response = io.BytesIO(b'{"ok": true}')
        response.close = lambda: None

        class ResponseContext:
            def __enter__(self):
                return response

            def __exit__(self, *args):
                return False

        with patch.object(national, "urlopen", side_effect=[error, ResponseContext()]), \
             patch.object(national.time, "sleep", return_value=None) as sleep:
            self.assertEqual(national.fetch_json("https://example.test"), {"ok": True})

        sleep.assert_called_once_with(7.0)

    def test_fetch_json_exhausts_retries_for_503(self):
        error = HTTPError("https://example.test", 503, "Unavailable", {}, io.BytesIO())
        with patch.object(national, "urlopen", side_effect=[error] * national.MAX_RETRIES), \
             patch.object(national.time, "sleep", return_value=None) as sleep:
            with self.assertRaises(HTTPError):
                national.fetch_json("https://example.test")

        self.assertEqual(sleep.call_count, national.MAX_RETRIES - 1)


class PackIsolationTests(unittest.TestCase):
    def setUp(self):
        self.original_output_root = national.OUTPUT_ROOT
        national.OUTPUT_ROOT = tempfile.mkdtemp(prefix="national_packs_test_")

    def tearDown(self):
        import shutil
        shutil.rmtree(national.OUTPUT_ROOT)
        national.OUTPUT_ROOT = self.original_output_root

    def test_empty_pack_does_not_replace_existing_pack(self):
        country_dir = os.path.join(national.OUTPUT_ROOT, "FR")
        os.makedirs(country_dir)
        existing = [{"name": "existing", "calories": 100, "protein": 10,
                     "carbs": 20, "fat": 5}]
        with open(os.path.join(country_dir, "national.json"), "w", encoding="utf-8") as f:
            json.dump(existing, f)

        with self.assertRaisesRegex(RuntimeError, "generated pack is empty"):
            national.write_national_pack("FR", [], {"countryIso2": "FR"})

        with open(os.path.join(country_dir, "national.json"), "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), existing)

    def test_non_finite_pack_does_not_replace_existing_pack(self):
        country_dir = os.path.join(national.OUTPUT_ROOT, "FR")
        os.makedirs(country_dir)
        existing = [{"name": "existing", "calories": 100, "protein": 10,
                     "carbs": 20, "fat": 5}]
        with open(os.path.join(country_dir, "national.json"), "w", encoding="utf-8") as f:
            json.dump(existing, f)

        invalid = [{"name": "broken", "calories": float("inf"), "protein": 1,
                    "carbs": 1, "fat": 1}]
        with self.assertRaisesRegex(RuntimeError, "invalid calories"):
            national.write_national_pack("FR", invalid, {"countryIso2": "FR"})

        with open(os.path.join(country_dir, "national.json"), "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), existing)

    def test_germany_manifest_hash_matches_published_pack(self):
        headers = (
            "BLS Code",
            "Lebensmittelbezeichnung",
            "Food name",
            "ENERCC Energie (Kilokalorien) (kcal)",
            "PROT625 Protein (g)",
            "FAT Fett (g)",
            "CHO Kohlenhydrate, verfügbar (g)",
        )
        row = ("A1", "Test food", "Test food", 100, 5, 2, 10)

        class Sheet:
            def iter_rows(self, values_only):
                return iter((headers, row))

        class Workbook:
            active = Sheet()

        source_fd, source_path = tempfile.mkstemp()
        os.close(source_fd)
        original_source = national.DE_BLS_SOURCE
        national.DE_BLS_SOURCE = source_path
        try:
            with patch.object(national, "load_workbook", return_value=Workbook()):
                self.assertEqual(national.build_germany_bls(), 1)
        finally:
            national.DE_BLS_SOURCE = original_source
            os.remove(source_path)

        pack_path = os.path.join(national.OUTPUT_ROOT, "DE", "national.json")
        manifest_path = os.path.join(
            national.OUTPUT_ROOT, "DE", "national_manifest.json"
        )
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        file_info = manifest["files"][0]
        self.assertEqual(file_info["sha256"], national.build_file_entry(
            file_path=pack_path,
            relative_path="countries/DE/national.json",
            kind="national",
            record_count=1,
        )["sha256"])

    def test_main_isolates_one_country_and_preserves_existing_pack(self):
        country_dir = os.path.join(national.OUTPUT_ROOT, "FR")
        os.makedirs(country_dir)
        existing = [
            {"name": f"existing-{index}", "calories": 100, "protein": 10,
             "carbs": 20, "fat": 5}
            for index in range(10)
        ]
        with open(os.path.join(country_dir, "national.json"), "w", encoding="utf-8") as f:
            json.dump(existing, f)

        fi_dir = os.path.join(national.OUTPUT_ROOT, "FI")
        os.makedirs(fi_dir)
        fi_pack = [{"name": "finland-food", "calories": 100, "protein": 10,
                    "carbs": 20, "fat": 5}]
        with open(os.path.join(fi_dir, "national.json"), "w", encoding="utf-8") as f:
            json.dump(fi_pack, f)

        def fail_fr():
            raise HTTPError(
                "https://example.test",
                503,
                "Service Unavailable",
                {},
                io.BytesIO(),
            )

        builders = [
            ("DE", "germany_bls", lambda: 7112),
            ("FR", "france_ciqual", fail_fr),
            ("CA", "canada_cnf", lambda: 350),
            ("GB", "uk_cofid", lambda: 2800),
        ]

        with patch.object(national, "build_germany_bls", builders[0][2]), \
             patch.object(national, "build_france_ciqual", builders[1][2]), \
             patch.object(national, "build_canada_cnf", builders[2][2]), \
             patch.object(national, "build_united_kingdom_cofid", builders[3][2]):
            exit_code = national.main()

        self.assertEqual(exit_code, 1)
        with open(os.path.join(country_dir, "national.json"), "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), existing)

        with open(os.path.join(national.OUTPUT_ROOT, "national_build_summary.json"),
                  "r", encoding="utf-8") as f:
            summary = json.load(f)

        self.assertEqual(len(summary["successful"]), 3)
        self.assertEqual(summary["failed"][0]["countryIso2"], "FR")
        self.assertEqual(summary["failed"][0]["httpStatus"], 503)
        self.assertTrue(summary["failed"][0]["retainedExistingPack"])
        self.assertEqual(summary["availableNationalDatabases"], 2)

    def test_all_country_builds_can_succeed(self):
        def build(country):
            def builder():
                items = [{
                    "name": country,
                    "calories": 100,
                    "protein": 10,
                    "carbs": 20,
                    "fat": 5,
                }]
                national.write_national_pack(
                    country, items, {"countryIso2": country}
                )
                return len(items)
            return builder

        with patch.object(national, "build_germany_bls", build("DE")), \
             patch.object(national, "build_france_ciqual", build("FR")), \
             patch.object(national, "build_canada_cnf", build("CA")), \
             patch.object(national, "build_united_kingdom_cofid", build("GB")):
            self.assertEqual(national.main(), 0)

        with open(os.path.join(national.OUTPUT_ROOT, "national_build_summary.json"),
                  "r", encoding="utf-8") as f:
            summary = json.load(f)

        self.assertEqual(len(summary["successful"]), 4)
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["availableNationalDatabases"], 4)

    def test_main_records_all_country_failures(self):
        def fail_all():
            raise RuntimeError("external source unavailable")

        with patch.object(national, "build_germany_bls", fail_all), \
             patch.object(national, "build_france_ciqual", fail_all), \
             patch.object(national, "build_canada_cnf", fail_all), \
             patch.object(national, "build_united_kingdom_cofid", fail_all):
            exit_code = national.main()

        self.assertEqual(exit_code, 1)
        with open(os.path.join(national.OUTPUT_ROOT, "national_build_summary.json"),
                  "r", encoding="utf-8") as f:
            summary = json.load(f)

        self.assertEqual(summary["successful"], [])
        self.assertEqual(len(summary["failed"]), 4)
        self.assertEqual(summary["published"], [])
        self.assertEqual(summary["availableNationalDatabases"], 0)


if __name__ == "__main__":
    unittest.main()
