# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""``xtm-one-trainer version | preflight | train --config PATH``."""

from __future__ import annotations

import argparse
import sys

from xtm_one_trainer import __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xtm-one-trainer")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the trainer version")
    sub.add_parser("preflight", help="check the GPU stack; JSON on stdout, exit 1 when not ready")
    train = sub.add_parser("train", help="run one job")
    train.add_argument("--config", default="/work/config.json")
    args = parser.parse_args(argv)

    if args.command == "version":
        print(__version__)
        return 0
    if args.command == "preflight":
        from xtm_one_trainer.preflight import main as preflight_main

        return preflight_main()

    from xtm_one_trainer.config import ConfigError, load_config
    from xtm_one_trainer.events import emit

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        emit("finished", status="failed", error=f"invalid configuration: {exc}")
        return 1
    from xtm_one_trainer.train import run_training

    return run_training(config)


if __name__ == "__main__":
    sys.exit(main())
