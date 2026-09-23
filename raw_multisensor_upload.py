#!/usr/bin/env python3
"""Upload one associated FAST_LIO bag as an unlabeled multisensor sample.

The pinned segment_ai_wrapper exporter is reused for LiDAR deskewing, camera
selection/calibration, ego poses, TF preservation, asset upload, and dataset
validation.  Its tracked-only export contract is satisfied with in-memory
DELETEALL MarkerArray records; those records are never written to the bag or
uploaded, and this program never creates or modifies a Segments.ai label.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import yaml


ORGANIZATION = "UniversityofEdinburgh"
RAW_SUFFIX = "_raw_data"
RAW_UPLOAD_PROFILE = "slam_segment_ai_raw_multisensor_v1"
SYNTHETIC_TRACKING_TOPIC = "/slam_segment_ai/internal_empty_tracks"


def load_wrapper(wrapper_root: Path) -> ModuleType:
    source = wrapper_root / "upload_segments_multisensor.py"
    if not source.is_file():
        raise FileNotFoundError(f"multisensor uploader is missing: {source}")
    sys.path.insert(0, str(wrapper_root))
    spec = importlib.util.spec_from_file_location("slam_segment_ai_upstream", source)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load multisensor uploader: {source}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.UPLOAD_PROFILE = RAW_UPLOAD_PROFILE
    return module


def normalize_dataset(value: str) -> str:
    name = value.strip()
    while name.endswith(RAW_SUFFIX):
        name = name[: -len(RAW_SUFFIX)]
    if not name:
        raise ValueError(f"dataset needs a name before {RAW_SUFFIX}")
    if "/" in name or "\n" in name or "\r" in name:
        raise ValueError("dataset must be a name, not an owner/name")
    return f"{name}{RAW_SUFFIX}"


def one_mcap(bag_dir: Path) -> Path:
    if not bag_dir.is_dir() or bag_dir.is_symlink():
        raise ValueError(f"associated bag must be a regular directory: {bag_dir}")
    mcaps = sorted(
        item.resolve()
        for item in bag_dir.iterdir()
        if item.is_file() and not item.is_symlink() and item.suffix == ".mcap"
    )
    if len(mcaps) != 1:
        raise RuntimeError(
            f"expected exactly one immediate MCAP in {bag_dir}, found {len(mcaps)}"
        )
    if mcaps[0].stat().st_size <= 0:
        raise RuntimeError(f"associated MCAP is empty: {mcaps[0]}")
    return mcaps[0]


def load_raw_settings(
    upstream: ModuleType,
    config_path: Path,
    dataset: str,
    bag_dir: Path,
    api_key_file: Path,
    state_dir: Path,
    work_dir: Path,
) -> Any:
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError(f"configuration must be a YAML mapping: {config_path}")
    segments = config.setdefault("segments_ai", {})
    rosbag = config.setdefault("rosbag", {})
    upload = config.setdefault("upload", {})
    if not all(isinstance(item, dict) for item in (segments, rosbag, upload)):
        raise ValueError("segments_ai, rosbag, and upload must be YAML mappings")

    if segments.get("organization") != ORGANIZATION:
        raise ValueError(
            f"segments_ai.organization must remain {ORGANIZATION!r}"
        )
    segments.update(
        {
            "api_key_file": str(api_key_file),
            "dataset": dataset,
            "labelset": "ground-truth",
            "create_dataset": True,
        }
    )
    rosbag.update(
        {
            "root": str(bag_dir.parent),
            "bag_glob": bag_dir.name,
            "tracking_boxes_topic": SYNTHETIC_TRACKING_TOPIC,
            "tracking_group_offset_tolerance_ms": 1.0,
        }
    )
    # These two values only let the pinned tracked exporter parse its Settings
    # object. No label is built or sent by this raw-data adapter.
    upload.update(
        {
            "upload_labels": True,
            "label_status": "prelabeled",
            "state_dir": str(state_dir),
            "work_dir": str(work_dir),
        }
    )

    descriptor, temporary_name = tempfile.mkstemp(
        prefix="slam-segment-ai-effective-", suffix=".yaml"
    )
    effective = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            yaml.safe_dump(config, stream, sort_keys=False)
        os.chmod(effective, 0o600)
        settings = upstream.load_settings(effective)
    finally:
        effective.unlink(missing_ok=True)
    return replace(settings, config_path=config_path)


def synthetic_tracking_records(upstream: ModuleType, settings: Any, mcap: Path) -> list[tuple[str, bytes, int]]:
    from rclpy.serialization import serialize_message
    from visualization_msgs.msg import Marker, MarkerArray

    types = upstream.topic_types(mcap)
    groups = upstream.read_association_groups(settings, mcap, types)
    records: list[tuple[str, bytes, int]] = []
    for index, group in enumerate(groups):
        timestamp_ns = int(group.timestamp_ns)
        marker = Marker()
        marker.header.frame_id = settings.world_frame
        marker.header.stamp.sec, marker.header.stamp.nanosec = divmod(
            timestamp_ns, 1_000_000_000
        )
        marker.ns = "slam_segment_ai_raw_data"
        marker.id = index
        marker.action = Marker.DELETEALL
        message = MarkerArray()
        message.markers = [marker]
        records.append(
            (
                settings.tracking_topic,
                bytes(serialize_message(message)),
                timestamp_ns,
            )
        )
    return records


class SyntheticTrackingReader:
    def __init__(self, source: Any, records: list[tuple[str, bytes, int]], topic_type: str) -> None:
        self._source = source
        self._records = records
        self._index = 0
        self._source_exhausted = False
        self._topic_type = topic_type

    def get_all_topics_and_types(self) -> list[Any]:
        topics = list(self._source.get_all_topics_and_types())
        topics.append(
            SimpleNamespace(name=SYNTHETIC_TRACKING_TOPIC, type=self._topic_type)
        )
        return topics

    def has_next(self) -> bool:
        if not self._source_exhausted:
            if self._source.has_next():
                return True
            self._source_exhausted = True
        return self._index < len(self._records)

    def read_next(self) -> tuple[str, bytes, int]:
        if not self._source_exhausted:
            if self._source.has_next():
                return self._source.read_next()
            self._source_exhausted = True
        if self._index >= len(self._records):
            raise RuntimeError("synthetic tracking reader is exhausted")
        record = self._records[self._index]
        self._index += 1
        return record


def export_raw(
    upstream: ModuleType,
    settings: Any,
    sample_name: str,
    bag_dir: Path,
    mcap: Path,
    staging: Path,
    write_assets: bool,
) -> Any:
    records = synthetic_tracking_records(upstream, settings, mcap)
    if not records:
        raise RuntimeError("associated bag contains no association groups")
    original_reader = upstream._reader

    def reader(path: Path) -> SyntheticTrackingReader:
        return SyntheticTrackingReader(
            original_reader(path), records, upstream.EXPECTED_TRACK_TYPE
        )

    upstream._reader = reader
    try:
        result = upstream.export_bag(
            settings,
            sample_name,
            bag_dir,
            mcap,
            staging,
            write_assets,
        )
    finally:
        upstream._reader = original_reader
    if any(result.tracking_frames):
        raise RuntimeError("internal raw export unexpectedly produced annotations")
    return result


def validate_sample_schema(attributes: dict[str, Any]) -> None:
    from pydantic import TypeAdapter
    from segments.typing import SampleAttributes

    TypeAdapter(SampleAttributes).validate_python(attributes)


def summarize_raw_export(settings: Any, result: Any) -> None:
    print(f"  Association groups: {len(result.groups)}")
    for sensor in settings.lidars:
        frames = result.lidar_frames[sensor.name]
        unique_sources = len({item.asset_key for item in frames})
        print(
            f"  LiDAR {sensor.name}: {len(frames)} group frames, "
            f"{unique_sources} source records, "
            f"{result.lidar_output_point_counts[sensor.name]} deskewed points"
        )
    for sensor in settings.cameras:
        frames = result.camera_frames[sensor.name]
        unique_sources = len({item.asset_key for item in frames})
        calibration = result.camera_calibrations[sensor.name]
        print(
            f"  Camera {sensor.name}: {len(frames)} group frames, "
            f"{unique_sources} original JPEG records, "
            f"{calibration.width}x{calibration.height} with CameraInfo/TF"
        )
    print(
        f"  TF: {result.tf_message_counts} messages, "
        f"{result.tf_transform_count} transforms, {len(result.tf_edges)} edges"
    )
    print("  Labels: none (raw_data)")


def raw_metadata(upstream: ModuleType, settings: Any, result: Any, tf_url: str) -> dict[str, Any]:
    metadata = upstream.sample_metadata(settings, result, tf_url)
    for key in (
        "tracking_topic",
        "tracking_frame_count",
        "tracking_group_offset_ns",
        "tracking_group_offset_tolerance_ns",
        "tracking_cuboid_count",
        "unique_track_count",
        "tracking_class_counts",
    ):
        metadata.pop(key, None)
    metadata.update(
        {
            "data_status": "raw_data",
            "contains_labels": False,
            "upload_profile": RAW_UPLOAD_PROFILE,
            "camera_annotation_note": (
                "Raw association-selected images with native calibration; "
                "no BEV, tracking, or label was generated"
            ),
        }
    )
    return metadata


def verify_raw_sample(
    upstream: ModuleType,
    client: Any,
    settings: Any,
    sample: Any,
    mcap: Path,
) -> None:
    from segments.exceptions import NotFoundError

    try:
        label = client.get_label(sample.uuid, settings.labelset)
    except NotFoundError:
        label = None
    if label is not None:
        raise RuntimeError(
            f"sample {sample.name} has a label; raw_data samples must be unlabeled"
        )

    attributes = upstream.plain(sample.attributes) or {}
    metadata = upstream.plain(sample.metadata) or {}
    if not attributes.get("sensors") or not metadata:
        sample = client.get_sample(sample.uuid)
        attributes = upstream.plain(sample.attributes) or {}
        metadata = upstream.plain(sample.metadata) or {}
    upstream.validate_remote_source(sample, mcap)

    expected_names = [
        item.name for item in (*settings.lidars, *settings.cameras)
    ]
    expected_tasks = ["pointcloud-cuboid-sequence"] * len(settings.lidars) + [
        "image-vector-sequence"
    ] * len(settings.cameras)
    sensors = attributes.get("sensors", [])
    if [item.get("name") for item in sensors] != expected_names:
        raise RuntimeError(f"remote raw sensor order mismatch for {sample.name}")
    if [item.get("task_type") for item in sensors] != expected_tasks:
        raise RuntimeError(f"remote raw sensor task types mismatch for {sample.name}")

    group_count = int(metadata.get("association_group_count", 0))
    if metadata.get("data_status") != "raw_data" or metadata.get("contains_labels") is not False:
        raise RuntimeError(f"remote sample is not versioned raw_data: {sample.name}")
    if metadata.get("upload_profile") != RAW_UPLOAD_PROFILE:
        raise RuntimeError(f"remote raw upload profile mismatch for {sample.name}")
    if metadata.get("lidar_geometry") != upstream.LIDAR_DESKEW_METHOD:
        raise RuntimeError(f"remote LiDAR geometry mismatch for {sample.name}")
    if int(metadata.get("lidar_pose_extrapolation_limit_ns", -1)) != settings.max_pose_extrapolation_ns:
        raise RuntimeError(f"remote LiDAR extrapolation limit mismatch for {sample.name}")
    if metadata.get("lidar_startup_pose_hold_method") != upstream.STARTUP_POSE_HOLD_METHOD:
        raise RuntimeError(f"remote startup pose-hold method mismatch for {sample.name}")
    if int(metadata.get("lidar_startup_pose_hold_limit_ns", -1)) != settings.max_startup_pose_hold_ns:
        raise RuntimeError(f"remote startup pose-hold limit mismatch for {sample.name}")
    if any(
        len(item.get("attributes", {}).get("frames", [])) != group_count
        for item in sensors
    ):
        raise RuntimeError(f"remote raw frame counts mismatch for {sample.name}")

    upstream.verify_remote_camera_geometry(
        settings, str(sample.name), sensors, metadata, group_count
    )
    lidar_names = {item.name for item in settings.lidars}
    point_counts = {
        str(name): int(count)
        for name, count in (metadata.get("lidar_output_point_counts") or {}).items()
    }
    if set(point_counts) != lidar_names or any(count <= 0 for count in point_counts.values()):
        raise RuntimeError(f"remote raw LiDAR point counts are invalid for {sample.name}")
    if not metadata.get("tf_sidecar_url") or int(metadata.get("tf_transform_count", 0)) < 1:
        raise RuntimeError(f"remote raw sample lacks the complete TF sidecar: {sample.name}")
    if list(metadata.get("tf_topics", [])) != list(settings.tf_topics):
        raise RuntimeError(f"remote raw TF topics mismatch for {sample.name}")
    if any(key.startswith("tracking_") for key in metadata):
        raise RuntimeError(f"remote raw sample contains tracking metadata: {sample.name}")


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    result.add_argument("--wrapper-root", type=Path, required=True)
    result.add_argument("--config", type=Path, required=True)
    result.add_argument("--bag-dir", type=Path, required=True)
    result.add_argument("--dataset", required=True)
    result.add_argument("--api-key-file", type=Path, required=True)
    result.add_argument("--state-dir", type=Path, required=True)
    result.add_argument("--work-dir", type=Path, required=True)
    result.add_argument("--preflight-only", action="store_true")
    return result


def repair_legacy_geometry(upstream, client, settings, existing, mcap):
    """Migrate only this selected legacy sample; retain assets and raw status."""
    existing = client.get_sample(existing.uuid)
    metadata = upstream.plain(existing.metadata) or {}
    if metadata.get("camera_geometry") != "ros_rectified_camera_info_tf_v1":
        return existing
    upstream.validate_remote_source(existing, mcap)
    snapshot = upstream.plain(existing)
    if (snapshot.get("dataset_full_name") != settings.dataset_id
            or snapshot.get("name") != mcap.parent.name
            or metadata.get("upload_profile") != RAW_UPLOAD_PROFILE
            or metadata.get("data_status") != "raw_data"
            or metadata.get("contains_labels") is not False):
        raise RuntimeError("legacy geometry repair requires the exact selected raw sample")
    from repair_camera_geometry import prepare, apply_candidate, read_ground_truth
    if read_ground_truth(client, existing.uuid) is not None:
        raise RuntimeError("existing sample has a label; automatic raw repair is refused")
    repair_root = settings.state_dir / "camera_geometry_repairs"
    repair_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if repair_root.is_symlink():
        raise RuntimeError("camera repair backup directory must not be a symbolic link")
    backup = Path(tempfile.mkdtemp(prefix=f"{existing.uuid}.", dir=repair_root))
    print(f"Updating camera geometry in place for {existing.name}; rollback backup: {backup}", flush=True)
    prepare(snapshot, backup)
    return apply_candidate(client, str(existing.uuid), settings.dataset_id, backup)


def main() -> int:
    args = parser().parse_args()
    wrapper_root = args.wrapper_root.resolve(strict=True)
    config_path = args.config.resolve(strict=True)
    bag_dir = args.bag_dir.resolve(strict=True)
    api_key_file = args.api_key_file.resolve(strict=not args.preflight_only)
    state_dir = args.state_dir.resolve()
    work_dir = args.work_dir.resolve()
    dataset = normalize_dataset(args.dataset)
    sample_name = bag_dir.name
    if not sample_name.endswith("_fastlio_associated"):
        raise ValueError(
            "associated bag directory must end with _fastlio_associated"
        )
    mcap = one_mcap(bag_dir)

    upstream = load_wrapper(wrapper_root)
    settings = load_raw_settings(
        upstream,
        config_path,
        dataset,
        bag_dir,
        api_key_file,
        state_dir,
        work_dir,
    )
    print(f"Dataset: {settings.dataset_id}")
    print(f"Sample:  {sample_name}")
    print("Mode:    raw_data (sample only; no Segments.ai label)")
    print("Sensors: 4 LiDAR + 8 calibrated association-selected cameras + TF")

    staging = work_dir / sample_name
    if args.preflight_only:
        result = export_raw(
            upstream,
            settings,
            sample_name,
            bag_dir,
            mcap,
            staging,
            write_assets=False,
        )
        summarize_raw_export(settings, result)
        validate_sample_schema(
            upstream.sample_attributes(settings, result, placeholders=True)
        )
        print("Raw-data preflight complete; nothing was uploaded.")
        return 0

    api_key = upstream.read_api_key(api_key_file)
    client = upstream.make_client(api_key)
    upstream.ensure_dataset(settings, client)
    state_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    manifest = upstream.Manifest(
        state_dir / f"{sample_name}.json", sample_name, mcap
    )

    existing = upstream.exact_remote_sample(
        client, settings.dataset_id, sample_name
    )
    if existing is not None:
        existing = repair_legacy_geometry(upstream, client, settings, existing, mcap)
        verify_raw_sample(upstream, client, settings, existing, mcap)
        manifest.save_sample(str(existing.uuid))
        print(f"Verified existing raw_data sample; skipping upload: {sample_name}")
        return 0

    result = export_raw(
        upstream,
        settings,
        sample_name,
        bag_dir,
        mcap,
        staging,
        write_assets=True,
    )
    summarize_raw_export(settings, result)
    placeholder = upstream.sample_attributes(
        settings, result, placeholders=True
    )
    validate_sample_schema(placeholder)
    urls, tf_url = upstream.upload_assets(settings, result, manifest, api_key)
    upstream.apply_asset_urls(result, urls)
    attributes = upstream.sample_attributes(settings, result)
    validate_sample_schema(attributes)
    metadata = raw_metadata(upstream, settings, result, tf_url)

    print(f"Creating unlabeled raw_data sample {sample_name}")
    sample = client.add_sample(
        settings.dataset_id, sample_name, attributes, metadata=metadata
    )
    manifest.save_sample(str(sample.uuid))
    verify_raw_sample(upstream, client, settings, sample, mcap)
    print(f"Verified raw_data sample: {sample_name} [{sample.uuid}]")
    print(
        f"https://app.segments.ai/{settings.organization}/"
        f"{settings.dataset}/samples"
    )
    if not settings.keep_staging:
        shutil.rmtree(staging, ignore_errors=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted; completed asset uploads remain resumable", file=sys.stderr)
        raise SystemExit(130)
