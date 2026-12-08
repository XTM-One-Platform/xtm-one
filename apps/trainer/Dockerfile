# XTM One trainer - container image, published as xtmone/trainer.
#
# Build context: apps/trainer:
#   docker buildx build -f apps/trainer/Dockerfile --platform linux/amd64,linux/arm64 \
#     --build-arg XTM_TRAINER_VERSION=1.261202.1 -t xtmone/trainer:1.261202.1 apps/trainer
#
# A runner installs it by digest, checks it with `xtm-one-trainer preflight`
# under `--gpus all`, and runs one job per container:
#   docker run --rm --gpus all -v <job dir>:/work xtmone/trainer train --config /work/config.json
# Contract: dev-docs/training.md.
#
# One base per architecture: the PyTorch image is amd64 only, so the arm64 leg
# (DGX Spark, Grace Hopper) starts from NVIDIA's NGC PyTorch image. torch comes
# from the base on both; the `gpu` extra adds TRL, PEFT and their pins.
# Both carry torch 2.15 and triton 3.9: the hub kernels transformers loads for
# linear attention (kernels-community/fla, Qwen4's Gated DeltaNet) need the
# newer triton, and CUDA 13 needs an NVIDIA driver from the 580 branch.
FROM docker.io/pytorch/pytorch:2.15.0-cuda13.2-cudnn9-runtime AS base-amd64
FROM nvcr.io/nvidia/pytorch:26.11-py3 AS base-arm64
# hadolint ignore=DL3006
FROM base-${TARGETARCH}

ARG XTM_TRAINER_VERSION=0.0.0-dev
ENV XTM_TRAINER_VERSION=${XTM_TRAINER_VERSION} \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/cache/huggingface

LABEL org.opencontainers.image.title="XTM One trainer" \
      org.opencontainers.image.description="SFT and DPO fine-tuning driven by an XTM One runner" \
      org.opencontainers.image.version="${XTM_TRAINER_VERSION}" \
      org.opencontainers.image.source="https://github.com/XTM-One-Platform/xtm-one" \
      org.opencontainers.image.licenses="LicenseRef-XTM-One-Enterprise-Edition" \
      one.xtm.trainer.protocol="1"

WORKDIR /opt/xtm-one-trainer
COPY pyproject.toml copyright.md ./
COPY src ./src
# NGC pins its own packages through PIP_CONSTRAINT: the trainer pins its own.
# The PyTorch image's torch is in Ubuntu's Python, which refuses pip (PEP 668)
# unless told: this image is that Python's only user.
# NGC also ships a torchao older than the one transformers imports when it finds
# one (`import transformers` then fails); 4-bit goes through bitsandbytes here.
RUN export PIP_CONSTRAINT= PIP_BREAK_SYSTEM_PACKAGES=1 \
    && pip install ".[gpu]" && (pip uninstall -y torchao || true) && useradd --create-home --uid 10001 trainer \
    && mkdir -p /work /cache/huggingface && chown -R trainer /work /cache

USER trainer
WORKDIR /work
# exec form: Python is PID 1 and receives docker stop's SIGTERM (the Cancel).
ENTRYPOINT ["xtm-one-trainer"]
CMD ["version"]
