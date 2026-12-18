#!/usr/bin/env bash
set -euo pipefail

# Build the pinned voice worker image (receptionist.tag in deploy/pins.json) from agent/ and
# deploy/compose/Containerfile.receptionist. Every pin is read through deploy/lib/pins.py.
#
#   bash deploy/build-receptionist.sh
#
# Prints the image reference to use as RECEPTIONIST_IMAGE for deploy/compose/compose.receptionist.yaml.
# Nothing is deployed and no secret is read: the image carries code and pinned tools only.
#
# Checks: pins.json schema and the Containerfile `# syntax=` digest; the build fetches uv by its pinned
# SHA-256 (inside the build); the smoke test asserts the uv version and that the worker package imports.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PINS=(python3 "${REPO_ROOT}/deploy/lib/pins.py" --pins "${REPO_ROOT}/deploy/pins.json")
CONTAINERFILE="${REPO_ROOT}/deploy/compose/Containerfile.receptionist"

pin() { "${PINS[@]}" get "$1"; }

echo "=== Validating deploy/pins.json and the receptionist Containerfile frontend pin ==="
"${PINS[@]}" validate --containerfile "${CONTAINERFILE}"

IMAGE_TAG="$(pin receptionist.tag)"
UV_VERSION="$(pin receptionist.uv_version)"

BUILD_ARGS=(
  "--build-arg=PYTHON_BASE=$(pin image.python_base)"
  "--build-arg=UV_VERSION=${UV_VERSION}"
  "--build-arg=UV_SHA256_LINUX_X64=$(pin receptionist.uv_sha256_linux_x64)"
  "--build-arg=UV_SHA256_LINUX_ARM64=$(pin receptionist.uv_sha256_linux_arm64)"
)

echo "=== Building ${IMAGE_TAG} ==="
docker buildx build \
  --load \
  --progress=plain \
  --file="${CONTAINERFILE}" \
  "${BUILD_ARGS[@]}" \
  --tag="${IMAGE_TAG}" \
  "${REPO_ROOT}"

echo "=== Smoke test: uv version and worker import inside the image ==="
uv_v="$(docker run --rm --entrypoint uv "${IMAGE_TAG}" --version | awk '{print $2}')"
if [[ "${uv_v}" != "${UV_VERSION}" ]]; then
  echo "Error: image uv ${uv_v} != pinned ${UV_VERSION}" >&2
  exit 1
fi
docker run --rm --entrypoint python "${IMAGE_TAG}" -c 'import receptionist.handoff_endpoint' \
  || { echo "Error: the worker package does not import inside the image" >&2; exit 1; }

echo "=== Image reference (set RECEPTIONIST_IMAGE to this) ==="
docker image inspect "${IMAGE_TAG}" --format '{{.Id}}'
echo "RECEPTIONIST_IMAGE=${IMAGE_TAG}"
