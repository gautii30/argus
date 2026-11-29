#!/usr/bin/env bash
set -euo pipefail

readonly TAU2_COMMIT="989d3285ae669e49503324bdb9981bf14fccedeb"
readonly TAU2_DIR=".third_party/tau2-bench"

if [[ -d "${TAU2_DIR}/.git" ]]; then
  actual_commit="$(git -C "${TAU2_DIR}" rev-parse HEAD)"
  if [[ "${actual_commit}" != "${TAU2_COMMIT}" ]]; then
    echo "Refusing to overwrite ${TAU2_DIR}: expected ${TAU2_COMMIT}, found ${actual_commit}" >&2
    exit 1
  fi
  echo "Official tau-bench checkout already pinned at ${TAU2_COMMIT}"
  exit 0
fi

if [[ -e "${TAU2_DIR}" ]]; then
  echo "Refusing to overwrite existing ${TAU2_DIR}" >&2
  exit 1
fi

mkdir -p .third_party
git clone --filter=blob:none --no-checkout https://github.com/sierra-research/tau2-bench.git "${TAU2_DIR}"
git -C "${TAU2_DIR}" fetch --depth 1 origin "${TAU2_COMMIT}"
git -C "${TAU2_DIR}" checkout --detach "${TAU2_COMMIT}"
actual_commit="$(git -C "${TAU2_DIR}" rev-parse HEAD)"
[[ "${actual_commit}" == "${TAU2_COMMIT}" ]]
echo "Installed official tau-bench data at ${TAU2_COMMIT}"
