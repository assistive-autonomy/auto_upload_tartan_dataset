from __future__ import annotations

import ast
import importlib.util
import json
import tempfile
import sys
import unittest
from unittest.mock import Mock, patch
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


class CameraMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.mcap = self.root / "bag_fastlio_associated" / "bag_0.mcap"
        self.settings = SimpleNamespace(state_dir=self.root / "state", dataset_id="owner/raw_data")
        self.metadata = {"camera_geometry": "ros_rectified_camera_info_tf_v1",
                         "upload_profile": RAW.RAW_UPLOAD_PROFILE,
                         "data_status": "raw_data", "contains_labels": False}
        self.snapshot = {"name": self.mcap.parent.name, "dataset_full_name": self.settings.dataset_id,
                         "metadata": self.metadata}
        self.existing = SimpleNamespace(uuid="exact-uuid", name=self.mcap.parent.name, metadata=self.metadata)
        self.client = SimpleNamespace(get_sample=Mock(return_value=self.existing))
        self.upstream = SimpleNamespace(validate_remote_source=Mock(),
            plain=lambda value: self.snapshot if value is self.existing else value)
        self.repair = SimpleNamespace(prepare=Mock(), apply_candidate=Mock(return_value="repaired"),
                                      read_ground_truth=Mock(return_value=None))

    def run_repair(self):
        with patch.dict(sys.modules, {"repair_camera_geometry": self.repair}):
            return RAW.repair_legacy_geometry(self.upstream, self.client, self.settings, self.existing, self.mcap)

    def test_legacy_migrates_only_exact_sample_and_saves_private_backup(self):
        self.assertEqual(self.run_repair(), "repaired")
        self.upstream.validate_remote_source.assert_called_once_with(self.existing, self.mcap)
        self.repair.prepare.assert_called_once()
        backup = self.repair.prepare.call_args.args[1]
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        self.repair.apply_candidate.assert_called_once_with(self.client, "exact-uuid", "owner/raw_data", backup)

    def test_corrected_sample_never_repaired_again(self):
        self.metadata["camera_geometry"] = "ros_rectified_camera_info_tf_scan_phase_v2"
        self.assertIs(self.run_repair(), self.existing)
        self.repair.prepare.assert_not_called()

    def test_wrong_dataset_and_labeled_sample_are_refused(self):
        self.snapshot["dataset_full_name"] = "other/dataset"
        with self.assertRaisesRegex(RuntimeError, "exact selected"):
            self.run_repair()
        self.snapshot["dataset_full_name"] = self.settings.dataset_id
        self.repair.read_ground_truth.return_value = {"human_label": True}
        with self.assertRaisesRegex(RuntimeError, "has a label"):
            self.run_repair()
        self.repair.prepare.assert_not_called()

    def test_all_launchers_use_canonical_images_and_pin_guarded_snapshot(self):
        for file in ("run_all.sh", "setup.sh", "docker/run_container.sh"):
            text = (ROOT / file).read_text()
            self.assertIn('readonly SEGMENTS_IMAGE="${AUTO_UPLOAD_SEGMENTS_IMAGE:-run-all-segments-uploader:local}"', text)
            self.assertIn('readonly FAST_LIO_IMAGE="${AUTO_UPLOAD_FAST_LIO_IMAGE:-run-all-fast-lio:local}"', text)
            if file != "docker/run_container.sh":
                self.assertIn('readonly ORCHESTRATOR_IMAGE="${AUTO_UPLOAD_ORCHESTRATOR_IMAGE:-run-all-orchestrator:local}"', text)
            if file != "run_all.sh":
                self.assertIn("EXPECTED_WRAPPER_SHA=60628458bf096d54099a7fbedca325736ddf9f60f175bbaa5699853f8055d104", text)
                self.assertIn("EXPECTED_CAMERA_MOTION_SHA=", text)
                self.assertIn("EXPECTED_REPAIR_SHA=", text)
                self.assertIn("EXPECTED_TRAJECTORY_QUALITY_SHA=d771e1a52b56621d03718491341afb9ee3eaabb455889bd6eff1983ff2324668", text)
                self.assertIn("sha256sum /opt/segment_ai_wrapper/trajectory_quality.py", text)
                self.assertRegex(text, r'"\$(?:quality_sha|quality)" == "\$5"')
                self.assertIn('"${EXPECTED_TRAJECTORY_QUALITY_SHA}" ||', text)

    def test_readme_documents_canonical_shared_images(self):
        text = (ROOT / "README.md").read_text()
        for image in ("run-all-orchestrator", "run-all-fast-lio", "run-all-segments-uploader"):
            self.assertIn(f"- `{image}:local`", text)


if __name__ == "__main__":
    unittest.main()
