# Automatic TartanDataset raw upload

Processes each listed MCAP through FAST_LIO, sensor association, and an
immediate Segments.ai `raw_data` upload. A failed bag is logged and the batch
continues. BEVFusion and tracking are never run.

Prerequisites: Docker access, readable input bags below `/mnt/data`, and these
shared VM images:

- `run-all-orchestrator:local`
- `run-all-fast-lio:local`
- `run-all-segments-uploader:motion-guard-v1`

There are no submodules or workspace-source dependencies.

## One-time user setup

```bash
git clone git@github.com:assistive-autonomy/auto_upload_tartan_dataset.git
cd auto_upload_tartan_dataset
./setup.sh
```

`setup.sh` checks Docker and the three existing images, then securely creates
`$HOME/segments_ai_api_key`, prompting only when the key is missing. It never
builds, rebuilds, pulls, or downloads images.

## Prepare each batch

Edit `bags_lists.txt` and put one absolute input MCAP path on each line:

```text
/mnt/data/input/bag_0.mcap
/mnt/data/input/bag_1.mcap
```

`segments_upload.yaml` already defines `UniversityofEdinburgh`, four LiDARs,
eight calibrated cameras, deskewing, ego poses, and TF upload. It contains no
API key, dataset, or output-directory value and normally needs no editing.

## Run

```bash
session="raw_upload_$(date -u +%Y%m%dT%H%M%SZ)"
tmux new-session -s "$session" -c "$PWD" \
  './run_all.sh; rc=$?; echo "Pipeline finished with exit code: $rc"; exec bash'
```

Enter only:

1. The Segments.ai dataset name. `_raw_data` is added exactly once.
2. An output directory below `/mnt/data`; it is created when missing.

Detach with `Ctrl+B`, then `D`. If already inside tmux, run `./run_all.sh`
directly in the current session.

Each input produces:

```text
<output>/<input-stem>/<input-stem>_fastlio
<output>/<input-stem>/<input-stem>_fastlio_associated
```

The associated bag becomes one unlabeled Segments.ai sample with the same
`*_fastlio_associated` name. Logs and `summary.tsv` are stored below
`<output>/run_all_logs/<run-id>/`.

To retry the same bags, use the same dataset and output directory. Completed
SLAM/association bags are reused after validation. Older selected raw samples
receive the camera-motion correction in place, preserving their UUIDs, images,
point clouds and unlabeled status. Private rollback snapshots are kept below
`<output>/.auto_upload_state/`. Corrected samples are verified and skipped;
unrelated samples are never repaired or deleted. No rebuild is needed.

The shared FAST_LIO image supports moving-start initialization; the uploader
checks its trajectory against recorded IMU motion. To replace results from
the old moving-start SLAM, choose a **new output directory and dataset**:
camera-only repair cannot fix an incorrect SLAM trajectory. Existing remote
data is not deleted.

Optional local preflight without processing or uploading:

```bash
./run_all.sh --check
```
