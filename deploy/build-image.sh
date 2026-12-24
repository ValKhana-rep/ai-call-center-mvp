#!/usr/bin/env bash
set -euo pipefail

# Build the pinned Frappe v16 image (image.tag in deploy/pins.json, e.g. ai-call-center-frappe:v16.65.0) from deploy/pins.json.
#
#   bash deploy/build-image.sh [-- <extra docker buildx build args, e.g. --cache-from ...>]
#
# Every upstream input is verified by the shared helper deploy/lib/pins.py (also used by CI):
#   1. pins.json schema + the Containerfile `# syntax=` frontend digest match pins.json.
#   2. frappe_docker checkout: HEAD == pinned SHA and `git status --porcelain --ignored` empty;
#      the build reads a `git archive` of that commit, and Compose reads the same verified tree.
#   3. Inside the build: frappe and every app are fetched BY COMMIT SHA and `rev-parse HEAD` is
#      asserted before any of their code runs, then re-asserted in apps/<app> before `.git` removal.
#   4. Bench (hash-locked), Node, Yarn and wkhtmltopdf are checksum-verified inside the build.
#   5. Smoke test: `bench --version`, `bench version` app versions, node and yarn versions, `bash -n` on
#      both repo-owned entrypoints, and `getent hosts localhost` (the resolver the frontend wait uses).
#   6. Offline proof (deploy/check-image-offline.sh, `docker run --network none`): `ps` exists, and the NLTK
#      data that Helpdesk checks resolves with no network. The brown and punkt_tab zips are placeholders.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PINS=(python3 "${REPO_ROOT}/deploy/lib/pins.py" --pins "${REPO_ROOT}/deploy/pins.json")
CONTAINERFILE="${REPO_ROOT}/deploy/compose/Containerfile.ai-call-center"
FRAPPE_DOCKER_DIR="${FRAPPE_DOCKER_DIR:-/opt/frappe_docker}"

EXTRA_BUILD_ARGS=()
if [[ $# -gt 0 ]]; then
  if [[ "$1" != "--" ]]; then
    echo "Usage: $0 [-- <extra docker buildx build args>]" >&2
    exit 2
  fi
  shift
  EXTRA_BUILD_ARGS=("$@")
fi

pin() { "${PINS[@]}" get "$1"; }

echo "=== Validating deploy/pins.json and Containerfile frontend pin ==="
"${PINS[@]}" validate --containerfile "${CONTAINERFILE}"

FD_URL="$(pin frappe_docker.url)"
FD_SHA="$(pin frappe_docker.commit_sha)"
if [[ ! -e "${FRAPPE_DOCKER_DIR}" ]]; then
  echo "=== Fetching frappe_docker ${FD_SHA} into ${FRAPPE_DOCKER_DIR} (by commit SHA) ==="
  git init -q "${FRAPPE_DOCKER_DIR}"
  git -C "${FRAPPE_DOCKER_DIR}" fetch -q --depth 1 --no-tags "${FD_URL}" "${FD_SHA}"
  git -C "${FRAPPE_DOCKER_DIR}" -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
fi
echo "=== Verifying frappe_docker checkout (HEAD + clean tree incl. ignored files) ==="
"${PINS[@]}" verify-frappe-docker "${FRAPPE_DOCKER_DIR}"

FD_CONTEXT="$(mktemp -d "${TMPDIR:-/tmp}/frappe_docker.XXXXXX")"
trap 'rm -rf "${FD_CONTEXT}"' EXIT
git -C "${FRAPPE_DOCKER_DIR}" archive --format=tar "${FD_SHA}" | tar -x -C "${FD_CONTEXT}"

IMAGE_TAG="$(pin image.tag)"
BUILD_ARGS=(
  "--build-arg=PYTHON_BASE=$(pin image.python_base)"
  "--build-arg=NODE_VERSION=$(pin image.node_version)"
  "--build-arg=NODE_SHA256_LINUX_X64=$(pin image.node_sha256_linux_x64)"
  "--build-arg=NODE_SHA256_LINUX_ARM64=$(pin image.node_sha256_linux_arm64)"
  "--build-arg=YARN_VERSION=$(pin image.yarn_version)"
  "--build-arg=YARN_SHA512_BASE64=$(pin image.yarn_sha512_base64)"
  "--build-arg=WKHTMLTOPDF_VERSION=$(pin image.wkhtmltopdf_version)"
  "--build-arg=WKHTMLTOPDF_DISTRO=$(pin image.wkhtmltopdf_distro)"
  "--build-arg=WKHTMLTOPDF_SHA256_AMD64=$(pin image.wkhtmltopdf_sha256_amd64)"
  "--build-arg=WKHTMLTOPDF_SHA256_ARM64=$(pin image.wkhtmltopdf_sha256_arm64)"
  "--build-arg=BENCH_VERSION=$(pin bench.version)"
  "--build-arg=NLTK_DATA_COMMIT=$(pin image.nltk_data_commit)"
  "--build-arg=NLTK_SHA256_AVERAGED_PERCEPTRON_TAGGER_ENG=$(pin image.nltk_data_sha256_averaged_perceptron_tagger_eng)"
)

echo "=== Building ${IMAGE_TAG} ==="
docker buildx build \
  --load \
  --progress=plain \
  --file="${CONTAINERFILE}" \
  --build-context="frappe_docker=${FD_CONTEXT}" \
  "${BUILD_ARGS[@]}" \
  --tag="${IMAGE_TAG}" \
  "${EXTRA_BUILD_ARGS[@]}" \
  "${REPO_ROOT}"

echo "=== Image ID ==="
docker image inspect "${IMAGE_TAG}" --format '{{.Id}}'

echo "=== Smoke test: Bench, Node, Yarn and app versions inside the image ==="
bench_cli="$(docker run --rm --entrypoint bench "${IMAGE_TAG}" --version)"
echo "bench --version -> ${bench_cli}"
if [[ "${bench_cli}" != "$(pin bench.version)" ]]; then
  echo "Error: image Bench ${bench_cli} != pinned $(pin bench.version)" >&2
  exit 1
fi
node_v="$(docker run --rm --entrypoint node "${IMAGE_TAG}" --version)"
yarn_v="$(docker run --rm --entrypoint yarn "${IMAGE_TAG}" --version)"
echo "node ${node_v}, yarn ${yarn_v}"
[[ "${node_v}" == "v$(pin image.node_version)" ]] || { echo "Error: node ${node_v}" >&2; exit 1; }
[[ "${yarn_v}" == "$(pin image.yarn_version)" ]] || { echo "Error: yarn ${yarn_v}" >&2; exit 1; }
# The smoke runs above bypass the image entrypoint, so check the two repo-owned entrypoints parse and that
# getent (used by the frontend DNS wait) works inside the image.
docker run --rm --entrypoint bash "${IMAGE_TAG}" -c \
  'bash -n /usr/local/bin/entrypoint.sh && bash -n /usr/local/bin/nginx-entrypoint.sh' \
  || { echo "Error: an entrypoint script in the image does not parse" >&2; exit 1; }
echo "bash -n entrypoint.sh, nginx-entrypoint.sh -> ok"
getent_out="$(docker run --rm --entrypoint getent "${IMAGE_TAG}" hosts localhost)" \
  || { echo "Error: getent hosts localhost failed inside the image" >&2; exit 1; }
echo "getent hosts localhost -> ${getent_out}"
# Hash-locked Flow package (deploy/requirements-flow.txt, Council D1). Flow is not started here: only its version is checked.
FLOW_VERSION="0.1.30"
flow_v="$(docker run --rm --entrypoint /home/frappe/frappe-bench/env/bin/python "${IMAGE_TAG}" -c 'import importlib.metadata as m; print(m.version("frappe-flow"))')"
echo "frappe-flow ${flow_v}"
[[ "${flow_v}" == "${FLOW_VERSION}" ]] || { echo "Error: frappe-flow ${flow_v} != ${FLOW_VERSION}" >&2; exit 1; }
# Offline proof (P-104, P-121, P-131): `ps` exists, and the NLTK data helpdesk checks resolves with --network none.
bash "${SCRIPT_DIR}/check-image-offline.sh" "${IMAGE_TAG}"

version_out="$(docker run --rm --entrypoint bench "${IMAGE_TAG}" version)"
echo "${version_out}"
python3 - "${version_out}" "$("${PINS[@]}" versions)" <<'PY'
import json
import re
import sys

out, expected = sys.argv[1], json.loads(sys.argv[2])
expected["ai_call_center"] = "0.0.1"
found = {}
for line in out.splitlines():
    # bench prints "<app> <version>" optionally followed by "(<branch/commit>)".
    m = re.match(r"^\s*([A-Za-z0-9_]+)\s+(\S+)(?:\s+\([^)]*\))?\s*$", line)
    if m:
        found[m.group(1)] = m.group(2)
if found != expected:
    sys.exit(f"Error: image app versions {found} != pinned {expected}")
print(f"Verified image app versions: {found}")
PY
