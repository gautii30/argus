#!/bin/bash
# Run the audit regression tests that ship INSIDE an argus-python image against that image's own
# code, in a throwaway container. It never touches the live stack: no compose network, no env file,
# an in-memory SQLite database per test, and --rm. pytest (and, for MEASURE, tau2's runtime
# dependencies) are installed into the container's /tmp only, so it needs outbound HTTPS to PyPI.
#   deploy/ec2/verify-image-fixes.sh <image tag> [tau2 src dir]
# CONTROL + LEARN (F1-F3, F7, F8) always run. MEASURE (F5, F6) needs the pinned tau2 source, which
# is not in the image; pass .third_party/tau2-bench/src to include it (read-only mount).
set -euo pipefail
tag=${1:?usage: verify-image-fixes.sh <image tag> [tau2 src dir]}
tau2_src=${2:-}
image=argus-python:$tag
echo "image=$image id=$(docker image inspect "$image" --format '{{.Id}}')"

pythonpath=/app/apps/api:/app/apps/worker:/app/apps/demo-agent:/app/packages/argus-sdk/src:/app/tests
tests="tests/audit/test_audit_control.py tests/audit/test_audit_learn.py"
mount=()
extra=""
if [ -n "$tau2_src" ]; then
  mount=(-v "$(cd "$tau2_src" && pwd):/tau2src:ro")
  pythonpath=$pythonpath:/tau2src
  tests="$tests tests/audit/test_audit_measure.py"
  # tau2's runtime dependencies at the versions in uv.lock (fastapi/httpx/uvicorn come from the image).
  extra="--with addict==2.4.0 --with deepdiff==9.1.0 --with docstring-parser==0.18.0 --with litellm==1.82.6
    --with loguru==0.7.3 --with numpy==2.5.4 --with pandas==3.1.0 --with psutil==7.2.2
    --with python-dotenv==1.2.4 --with rich==15.0.0 --with tabulate==0.10.0 --with tenacity==9.2.1
    --with toml==0.10.2 --with typer==0.27.3"
fi
# M05 reads experiments/results, which is excluded from the image; it is verified locally instead.
docker run --rm --network bridge "${mount[@]}" -e PYTHONPATH="$pythonpath" \
  -e ARGUS_AUDIT_RESULTS=/tmp/audit.json --entrypoint sh "$image" -c \
  "uv run --no-sync --with pytest==8.4.2 $(echo $extra) python -m pytest -p no:cacheprovider -W ignore -rA $tests -k 'not m05' 2>&1 | grep -E '^(PASSED|FAILED|ERROR)|passed|failed'"
