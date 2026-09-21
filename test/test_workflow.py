from __future__ import annotations

import ast
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml


ROOT = Path(__file__).resolve().parents[1]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HELPER = load("auto_upload_workflow_helper", ROOT / "workflow_helper.py")
RAW = load("auto_upload_raw", ROOT / "raw_multisensor_upload.py")
GUARD = load("auto_upload_guard", ROOT / "raw_dataset_guard.py")


class WorkflowPreparationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        input_directory = self.root / "input"
        input_directory.mkdir()
        self.input_bag = input_directory / "example_7.mcap"
        self.input_bag.write_bytes(b"mcap")
        self.output_root = self.root / "output"
        self.bags_list = self.root / "bags_lists.txt"
        self.bags_list.write_text(f"# input\n{self.input_bag}\n", encoding="utf-8")
        self.config = self.root / "segments_upload.yaml"
        self.config.write_text(
            yaml.safe_dump(
                {
                    "segments_ai": {"organization": "UniversityofEdinburgh"},
                    "rosbag": {"bag_glob": "*_fastlio_associated"},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        self.effective = self.root / "effective.yaml"
        self.manifest = self.root / "manifest.json"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def arguments(self, dataset: str = "sample_raw_data_raw_data") -> SimpleNamespace:
        return SimpleNamespace(
            bags_list=self.bags_list,
            segments_config=self.config,
            dataset=dataset,
            output_root=str(self.output_root),
            effective_config=self.effective,
            manifest=self.manifest,
        )

    def test_prepare_creates_raw_manifest_without_mutating_source(self) -> None:
        HELPER.prepare(self.arguments())
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        self.assertEqual(
            manifest["dataset_id"], "UniversityofEdinburgh/sample_raw_data"
        )
        self.assertEqual(
            manifest["items"][0]["sample_name"],
            "example_7_fastlio_associated",
        )
        self.assertEqual(manifest["items"][0]["validation_error"], "")
        effective = yaml.safe_load(self.effective.read_text(encoding="utf-8"))
        self.assertEqual(effective["segments_ai"]["dataset"], "sample_raw_data")
        self.assertEqual(
            effective["segments_ai"]["api_key_file"],
            "/run/secrets/segments_ai_api_key",
        )
        source = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertNotIn("dataset", source["segments_ai"])
        self.assertEqual(self.effective.stat().st_mode & 0o777, 0o600)

    def test_missing_input_is_recorded_and_batch_can_continue(self) -> None:
        missing = self.root / "input/missing.mcap"
        self.bags_list.write_text(
            f"{self.input_bag}\n{missing}\n", encoding="utf-8"
        )
        HELPER.prepare(self.arguments("sample"))
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["items"]), 2)
        self.assertIn("does not exist", manifest["items"][1]["validation_error"])

    def test_duplicate_stems_and_legacy_output_directive_are_rejected(self) -> None:
        other = self.root / "other"
        other.mkdir()
        duplicate = other / self.input_bag.name
        duplicate.write_bytes(b"mcap")
        self.bags_list.write_text(
            f"{self.input_bag}\n{duplicate}\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "stem.*collides"):
            HELPER.prepare(self.arguments())
        self.bags_list.write_text(
            f'{self.input_bag}\noutput_root: "{self.output_root}"\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "remove output_root"):
            HELPER.prepare(self.arguments())

    def test_fixed_organization_and_atomic_symlink_safety(self) -> None:
        config = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        config["segments_ai"]["organization"] = "someone-else"
        self.config.write_text(yaml.safe_dump(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "UniversityofEdinburgh"):
            HELPER.prepare(self.arguments())
        target = self.root / "target"
        target.write_text("keep", encoding="utf-8")
        link = self.root / "link"
        link.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "symbolic link"):
            HELPER.atomic_write(link, b"replace")
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")


class RawAdapterTests(unittest.TestCase):
    def test_dataset_suffix_is_added_once(self) -> None:
        self.assertEqual(RAW.normalize_dataset("sample"), "sample_raw_data")
        self.assertEqual(
            RAW.normalize_dataset("sample_raw_data_raw_data"), "sample_raw_data"
        )

    def test_raw_metadata_removes_tracking_contract(self) -> None:
        upstream = SimpleNamespace(
            sample_metadata=lambda *_args: {
                "tracking_topic": "/tracks",
                "tracking_frame_count": 2,
                "tracking_class_counts": {"car": 1},
                "preserved": True,
            }
        )
        metadata = RAW.raw_metadata(upstream, object(), object(), "tf-url")
        self.assertTrue(metadata["preserved"])
        self.assertEqual(metadata["data_status"], "raw_data")
        self.assertFalse(metadata["contains_labels"])
        self.assertFalse(any(key.startswith("tracking_") for key in metadata))

    def test_raw_adapter_never_calls_add_label(self) -> None:
        tree = ast.parse((ROOT / "raw_multisensor_upload.py").read_text())
        called_attributes = [
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        ]
        self.assertIn("add_sample", called_attributes)
        self.assertNotIn("add_label", called_attributes)


class DatasetGuardTests(unittest.TestCase):
    def test_remote_pagination_and_duplicate_detection(self) -> None:
        pages = {
            1: [SimpleNamespace(name=f"sample_{index}") for index in range(1000)],
            2: [SimpleNamespace(name="last")],
        }
        client = SimpleNamespace(
            get_samples=lambda _dataset, *, per_page, page: pages.get(page, [])
        )
        samples = GUARD.all_remote_samples(client, "owner/data")
        self.assertEqual(len(samples), 1001)
        by_name = GUARD.unique_samples(samples, "owner/data")
        self.assertIn("last", by_name)
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            GUARD.unique_samples(
                [SimpleNamespace(name="same"), SimpleNamespace(name="same")],
                "owner/data",
            )

    def test_repository_has_no_build_or_submodule_contract(self) -> None:
        combined = "\n".join(
            (ROOT / path).read_text(encoding="utf-8")
            for path in ("setup.sh", "run_all.sh", "docker/run_container.sh")
        )
        self.assertNotIn("docker build", combined)
        self.assertNotIn("docker pull", combined)
        self.assertNotIn("--rebuild", combined)
        self.assertFalse((ROOT / ".gitmodules").exists())


if __name__ == "__main__":
    unittest.main()
