# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
# 全国の pbf から目印の候補を抽出するコンテナ。osmium-tool の CLI と python3 だけを持つ。
# 使うのは justfile の vocab-landmarks-image と vocab-landmarks-extract の2レシピだけで、
# 中で走るのは landmarks.py の extract である。
#
# base は digest で固定する。値は docker pull debian:bookworm-slim の後に
# docker inspect --format '{{index .RepoDigests 0}}' debian:bookworm-slim で読んだもの
# （2026-11-09）。推測で書き換えないこと。
FROM debian:bookworm-slim@sha256:734a72b3d6142a71993b4bc580ca01d8ca687f77a2c422d96a961d3376b179bc

RUN apt-get update \
    && apt-get install -y --no-install-recommends osmium-tool python3 \
    && rm -rf /var/lib/apt/lists/*

# /work は読み取り専用で mount する。__pycache__ を書こうとして落ちないようにする。
ENV PYTHONDONTWRITEBYTECODE=1
