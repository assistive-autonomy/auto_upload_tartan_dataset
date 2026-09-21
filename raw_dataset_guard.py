#!/usr/bin/env python3
"""Guard and verify the exact unlabeled raw-data sample set for one batch."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import traceback
from pathlib import Path
from types import ModuleType
from typing import Any


def load_module(path: Path, name: str) -> ModuleType:
    path = path.resolve(strict=True)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def read_manifest(path: Path) -> dict[str, Any]:
    with path.resolve(strict=True).open(encoding="utf-8") as stream:
        manifest = json.load(stream)
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError(f"invalid batch manifest: {path}")
    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("batch manifest contains no items")
    names = [str(item.get("sample_name", "")) for item in items]
    if any(not name for name in names) or len(names) != len(set(names)):
        raise ValueError("batch manifest has empty or duplicate sample names")
    return manifest


def all_remote_samples(client: Any, dataset_id: str) -> list[Any]:
    samples: list[Any] = []
    page = 1
    while True:
        batch = list(client.get_samples(dataset_id, per_page=1000, page=page))
        if not batch:
            break
        samples.extend(batch)
        if len(batch) < 1000:
            break
        page += 1
    return samples


def unique_samples(samples: list[Any], dataset_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    duplicates: set[str] = set()
    for sample in samples:
        name = str(sample.name)
        if name in result:
            duplicates.add(name)
        else:
            result[name] = sample
    if duplicates:
        raise RuntimeError(
            f"remote dataset contains duplicate sample names in {dataset_id}: "
            f"{sorted(duplicates)}"
        )
    return result


def context(
    args: argparse.Namespace,
) -> tuple[Any, Any, Any, Any, dict[str, Any]]:
    manifest = read_manifest(args.manifest)
    raw = load_module(args.raw_adapter, "auto_upload_raw_adapter")
    upstream = raw.load_wrapper(args.wrapper_root.resolve(strict=True))
    first_bag = Path(manifest["items"][0]["associated_bag"])
    settings = raw.load_raw_settings(
        upstream,
        args.config.resolve(strict=True),
        str(manifest["dataset"]),
        first_bag,
        args.api_key_file.resolve(strict=True),
        args.state_dir.resolve(strict=False),
        args.work_dir.resolve(strict=False),
    )
    if settings.dataset_id != manifest.get("dataset_id"):
        raise RuntimeError(
            f"dataset mismatch: settings={settings.dataset_id}, "
            f"manifest={manifest.get('dataset_id')}"
        )
    api_key = upstream.read_api_key(settings.api_key_file)
    client = upstream.make_client(api_key)
    return raw, upstream, settings, client, manifest


def prepare_dataset(args: argparse.Namespace) -> None:
    _raw, upstream, settings, client, manifest = context(args)
    upstream.ensure_dataset(settings, client)
    expected = {str(item["sample_name"]) for item in manifest["items"]}
    by_name = unique_samples(
        all_remote_samples(client, settings.dataset_id), settings.dataset_id
    )
    extras = sorted(set(by_name) - expected)
    if extras:
        raise RuntimeError(
            "target dataset already contains samples outside this bags_lists.txt; "
            f"refusing to mix batches: {extras}"
        )
    print(
        f"Dataset ready: {settings.dataset_id} "
        f"({len(by_name)} existing expected samples, {len(expected)} intended)"
    )


def verify_dataset(args: argparse.Namespace) -> None:
    raw, upstream, settings, client, manifest = context(args)
    upstream.ensure_dataset(settings, client, allow_create=False)
    expected = {str(item["sample_name"]) for item in manifest["items"]}
    by_name = unique_samples(
        all_remote_samples(client, settings.dataset_id), settings.dataset_id
    )
    missing = sorted(expected - set(by_name))
    extras = sorted(set(by_name) - expected)
    if missing or extras:
        raise RuntimeError(
            f"remote raw-data sample set mismatch; missing={missing}, extras={extras}"
        )
    for item in manifest["items"]:
        name = str(item["sample_name"])
        bag_dir = Path(item["associated_bag"]).resolve(strict=True)
        if bag_dir.name != name:
            raise RuntimeError(f"sample/bag name mismatch: {name} != {bag_dir.name}")
        mcap = raw.one_mcap(bag_dir)
        raw.verify_raw_sample(upstream, client, settings, by_name[name], mcap)
        print(f"  verified raw_data: {name} [{by_name[name].uuid}]")
    print(f"Verified exactly {len(expected)} raw_data samples in {settings.dataset_id}")


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--raw-adapter", type=Path, required=True)
    parser.add_argument("--wrapper-root", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("prepare", allow_abbrev=False)
    add_common(command)
    command.set_defaults(function=prepare_dataset)
    command = commands.add_parser("verify", allow_abbrev=False)
    add_common(command)
    command.set_defaults(function=verify_dataset)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        args.function(args)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
