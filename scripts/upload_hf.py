#!/usr/bin/env python3
"""Upload a local folder to the Anilili index Hugging Face dataset.

The token comes from the HF_TOKEN environment variable only (a GitHub
Actions secret in CI) -- never pass it on the command line, never commit
it. If HF_TOKEN is missing this exits with code 2 and a clear message;
the workflow treats that as "fall back to a workflow artifact".

Requires huggingface_hub (pip-installed by the workflow).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

DEFAULT_DATASET = "my4nk/anilili-index"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Upload a folder to the Hugging Face dataset.")
    parser.add_argument("--folder", default="out",
                        help="local folder to upload (default: out)")
    parser.add_argument("--path-in-repo", default="",
                        help="destination path inside the dataset repo "
                             "(default: repo root)")
    parser.add_argument("--commit-message", default="Update dataset",
                        help="commit message for the upload")
    parser.add_argument("--repo-id", default=None,
                        help="dataset repo id (default: $HF_DATASET or "
                             f"{DEFAULT_DATASET})")
    args = parser.parse_args(argv)

    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        print("HF_TOKEN is not set: skipping Hugging Face upload. "
              "Add a write token as the HF_TOKEN secret (repo Settings -> "
              "Secrets and variables -> Actions) to enable uploads.",
              file=sys.stderr)
        return 2

    folder = Path(args.folder)
    if not folder.is_dir():
        print(f"error: folder to upload does not exist: {folder}",
              file=sys.stderr)
        return 1

    repo_id = args.repo_id or os.environ.get("HF_DATASET") or DEFAULT_DATASET
    path_in_repo = args.path_in_repo.strip("/")
    if path_in_repo == ".":
        path_in_repo = ""

    try:
        from huggingface_hub import HfApi
    except ImportError:
        print("error: huggingface_hub is not installed "
              "(pip install huggingface_hub)", file=sys.stderr)
        return 1

    api = HfApi(token=token)
    print(f"uploading {folder}/ -> datasets/{repo_id}"
          f"{'/' + path_in_repo if path_in_repo else ''} ...")
    api.upload_folder(
        folder_path=str(folder),
        path_in_repo=path_in_repo,
        repo_id=repo_id,
        repo_type="dataset",
        ignore_patterns=["**/lili.json", "lili.json"],
        token=token,
        commit_message=args.commit_message,
    )
    print(f"uploaded: https://huggingface.co/datasets/{repo_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
