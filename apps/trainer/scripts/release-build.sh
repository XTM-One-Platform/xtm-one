#!/usr/bin/env bash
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

# Builds the fine-tuning trainer image (#3428) for one trainer version and
# pushes it as <image>:<version>, stamped with that version in the
# org.opencontainers.image.version label the runner checks after its pull
# (dev-docs/training.md > Version management on the runner). Prints the pushed
# digest, to set as TRAINER_IMAGE_DIGEST where an instance pins it.
#
#   release-build.sh <version> [image, default docker.io/xtmone/trainer]
#
# Run from the repository root, logged in to the registry, by hand for a
# mirror: <version> is the trainer version the platform expects (Training >
# Trainer on runners), not the platform version. The release workflow (XTM-One-Platform/release) builds the same image
# with the same build argument, only when apps/trainer changed.
set -euo pipefail

version="${1:?usage: release-build.sh <version> [image]}"
image="${2:-docker.io/xtmone/trainer}"

if [[ ! "$version" =~ ^[0-9A-Za-z][0-9A-Za-z._-]*$ ]]; then
  echo "release-build.sh: '$version' is not a version" >&2
  exit 2
fi

docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --build-arg "XTM_TRAINER_VERSION=$version" \
  --tag "$image:$version" \
  --push \
  --metadata-file trainer-metadata.json \
  apps/trainer

digest="$(jq -r '."containerimage.digest"' trainer-metadata.json)"
echo "trainer $image:$version $digest"
