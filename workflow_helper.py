#!/usr/bin/env python3
"""Prepare and validate a portable SLAM-to-Segments batch manifest."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml


DATASET_SUFFIX = "_raw_data"
ASSOCIATED_BAG_SUFFIX = "_fastlio_associated"
SEGMENTS_ORGANIZATION = "UniversityofEdinburgh"
CONTAINER_API_KEY_FILE = "/run/secrets/segments_ai_api_key"


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise RuntimeError(f"refusing to replace a symbolic link: {path}")
    path = path.resolve(strict=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.auto-upload-", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def load_mapping(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"YAML document must be a mapping: {path}")
    return value


def normalize_dataset(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Segments.ai dataset must be a non-empty string")
    name = value.strip()
    while name.endswith(DATASET_SUFFIX):
        name = name[: -len(DATASET_SUFFIX)]
    if not name:
        raise ValueError(f"dataset needs a name before {DATASET_SUFFIX}")
    if "/" in name or "\n" in name or "\r" in name:
        raise ValueError("dataset must be a name, not organization/name")
    return f"{name}{DATASET_SUFFIX}"


def parse_bags(path: Path, output_root: Path) -> list[dict[str, Any]]:
    raw_inputs: list[tuple[int, str]] = []
    with path.open(encoding="utf-8") as stream:
        for line_number, raw_line in enumerate(stream, start=1):
            line = raw_line.rstrip("\r\n").strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("output_root:"):
                raise ValueError(
                    f"{path}:{line_number}: remove output_root; run_all.sh asks "
                    "for it at run time"
                )
            raw_inputs.append((line_number, line))
    if not raw_inputs:
        raise ValueError(f"{path}: no input MCAP paths were found")

    seen_paths: dict[Path, int] = {}
    seen_stems: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for line_number, input_value in raw_inputs:
        error = ""
        if not input_value.startswith("/"):
            error = "input MCAP path is not absolute"
        elif any(
            character in input_value
            for character in ("\0", "\n", "\r", "\t", "|", ":", ",")
        ):
            error = "input MCAP path contains an unsupported character"
        elif not input_value.lower().endswith(".mcap"):
            error = "input path does not end in .mcap"

        input_path = Path(os.path.realpath(input_value))
        filename = input_path.name
        stem = filename[:-5] if filename.lower().endswith(".mcap") else filename
        if not stem or stem in {".", ".."} or stem.startswith("."):
            error = error or "input MCAP has an unsafe filename stem"
        elif stem in {"run_all_logs", ".auto_upload_state"}:
            error = error or f"input stem is reserved: {stem}"

        if input_path in seen_paths:
            raise ValueError(
                f"{path}:{line_number}: duplicate input also listed on line "
                f"{seen_paths[input_path]}: {input_path}"
            )
        if stem in seen_stems:
            raise ValueError(
                f"{path}:{line_number}: input stem {stem!r} collides with line "
                f"{seen_stems[stem]}"
            )
        seen_paths[input_path] = line_number
        seen_stems[stem] = line_number

        if not error:
            if not input_path.exists():
                error = "input MCAP does not exist"
            elif not input_path.is_file():
                error = "input MCAP is not a regular file"
            elif not os.access(input_path, os.R_OK):
                error = "input MCAP is not readable"

        result_directory = output_root / stem
        associated_bag = result_directory / f"{stem}{ASSOCIATED_BAG_SUFFIX}"
        items.append(
            {
                "line_number": line_number,
                "input_bag": str(input_path),
                "input_stem": stem,
                "result_directory": str(result_directory),
                "associated_bag": str(associated_bag),
                "sample_name": associated_bag.name,
                "validation_error": error,
            }
        )
    if len(items) > 1000:
        raise ValueError("a batch is limited to 1000 input bags")
    return items


def prepare(args: argparse.Namespace) -> None:
    bags_list = args.bags_list.resolve(strict=True)
    source_config = args.segments_config.resolve(strict=True)
    if not args.output_root.startswith("/"):
        raise ValueError("output root must be absolute")
    if any(c in args.output_root for c in ("\0", "\n", "\r", ":", ",")):
        raise ValueError("output root contains an unsupported character")
    output_root = Path(os.path.realpath(args.output_root))
    if output_root == Path("/"):
        raise ValueError("refusing to use the filesystem root as output root")

    dataset = normalize_dataset(args.dataset)
    items = parse_bags(bags_list, output_root)
    config = load_mapping(source_config)
    segments = config.get("segments_ai")
    rosbag = config.get("rosbag")
    if not isinstance(segments, dict) or not isinstance(rosbag, dict):
        raise ValueError("segments_upload.yaml requires segments_ai and rosbag mappings")
    if segments.get("organization") != SEGMENTS_ORGANIZATION:
        raise ValueError(
            f"segments_ai.organization must remain {SEGMENTS_ORGANIZATION!r}"
        )
    segments.update(
        {
            "dataset": dataset,
            "api_key_file": CONTAINER_API_KEY_FILE,
            "create_dataset": True,
        }
    )
    rosbag["root"] = str(output_root)
    pattern = rosbag.get("bag_glob")
    if (
        not isinstance(pattern, str)
        or not pattern
        or pattern in {".", ".."}
        or "/" in pattern
        or "\\" in pattern
    ):
        raise ValueError("rosbag.bag_glob must be a directory-name pattern")
    unmatched = [
        item["sample_name"]
        for item in items
        if not fnmatch.fnmatchcase(item["sample_name"], pattern)
    ]
    if unmatched:
        raise ValueError(
            f"rosbag.bag_glob={pattern!r} does not match samples: {unmatched}"
        )

    dataset_id = f"{SEGMENTS_ORGANIZATION}/{dataset}"
    digest = hashlib.sha256(dataset_id.encode()).hexdigest()[:12]
    readable = re.sub(r"[^A-Za-z0-9_.-]+", "_", dataset_id)[:48].strip("._-")
    manifest = {
        "version": 1,
        "bags_list": str(bags_list),
        "segments_config": str(source_config),
        "output_root": str(output_root),
        "organization": SEGMENTS_ORGANIZATION,
        "dataset": dataset,
        "dataset_id": dataset_id,
        "dataset_key": f"{readable or 'dataset'}_{digest}",
        "items": items,
    }
    atomic_write(
        args.effective_config,
        yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode(),
    )
    atomic_write(
        args.manifest,
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(),
    )


def read_manifest(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError(f"invalid batch manifest: {path}")
    return value


def emit_manifest(args: argparse.Namespace) -> None:
    manifest = read_manifest(args.manifest)
    values = [
        str(manifest["output_root"]),
        str(manifest["organization"]),
        str(manifest["dataset"]),
        str(manifest["dataset_id"]),
        str(manifest["dataset_key"]),
        str(len(manifest["items"])),
    ]
    for item in manifest["items"]:
        values.extend(
            str(item[key])
            for key in (
                "input_bag",
                "input_stem",
                "result_directory",
                "associated_bag",
                "sample_name",
                "validation_error",
            )
        )
    sys.stdout.buffer.write(
        b"".join(value.encode("utf-8") + b"\0" for value in values)
    )


def write_expected_names(args: argparse.Namespace) -> None:
    manifest = read_manifest(args.manifest)
    content = "".join(f"{item['sample_name']}\n" for item in manifest["items"])
    atomic_write(args.output, content.encode())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("prepare", allow_abbrev=False)
    command.add_argument("--bags-list", type=Path, required=True)
    command.add_argument("--segments-config", type=Path, required=True)
    command.add_argument("--dataset", required=True)
    command.add_argument("--output-root", required=True)
    command.add_argument("--effective-config", type=Path, required=True)
    command.add_argument("--manifest", type=Path, required=True)
    command.set_defaults(function=prepare)

    command = commands.add_parser("emit-manifest", allow_abbrev=False)
    command.add_argument("--manifest", type=Path, required=True)
    command.set_defaults(function=emit_manifest)

    command = commands.add_parser("write-expected-names", allow_abbrev=False)
    command.add_argument("--manifest", type=Path, required=True)
    command.add_argument("--output", type=Path, required=True)
    command.set_defaults(function=write_expected_names)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        args.function(args)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
