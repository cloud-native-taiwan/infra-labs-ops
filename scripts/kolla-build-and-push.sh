#!/bin/bash
#
# Build Kolla images, push the per-arch tag, then create and push
# multi-arch manifests. Manifests are created for the images
# in kolla-build's summary of this run.
#
# Run on the kolla build host. Adjust REGISTRY/TAG below as needed.
# Extra arguments go to kolla-build, and the :${TAG} manifests are refreshed:
#   kolla-build-and-push.sh                        # all images
#   kolla-build-and-push.sh --profile infra_labs   # only what this cloud runs
#   kolla-build-and-push.sh '^skyline-apiserver$'  # one image and its parents
# Do not pass --skip-existing: images it skips keep their old :${TAG} manifest.

set -euo pipefail

REGISTRY="registry.cloudnative.tw"
NAMESPACE="kolla"
BASE="ubuntu"
TAG="2026.2"
KOLLA_MAJOR="23"  # kolla release series that builds ${TAG}
ARCH="amd64"
ARCH_TAG="${TAG}-${ARCH}"
VENV="/home/debian/dev/bin/activate"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Passed via --config-file on purpose; see the header of kolla/kolla-build.conf.
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
BUILD_CONF="${REPO_ROOT}/kolla/kolla-build.conf"
# Ceph-consuming images that must carry aes256k-capable client libs
# (>= 20.2.4, CVE-2025-30156) before the :${TAG} manifests are published.
CEPH_IMAGES=(glance-api cinder-volume cinder-backup nova-compute nova-libvirt gnocchi-api manila-share)
CEPH_MIN="20.2.4"

# shellcheck disable=SC1090
source "$VENV"

kolla_version="$(python3 -c 'import importlib.metadata as m; print(m.version("kolla"))')"
if [[ "$kolla_version" != "${KOLLA_MAJOR}."* ]]; then
  echo "ERROR: kolla ${kolla_version} in ${VENV}; tag ${TAG} needs kolla ${KOLLA_MAJOR}.x" >&2
  exit 1
fi

# kolla-build.conf uses repo-relative paths for the apt/template overrides.
cd "$REPO_ROOT"

command -v jq >/dev/null || { echo "ERROR: jq is required" >&2; exit 1; }
SUMMARY="$(mktemp)"
trap 'rm -f "$SUMMARY"' EXIT

echo "==> Building and pushing ${REGISTRY}/${NAMESPACE}/*:${ARCH_TAG}"
# "$@" comes first so that it cannot override the image names published below.
kolla-build "$@" --config-file "$BUILD_CONF" -b "$BASE" --registry "$REGISTRY" --namespace "$NAMESPACE" \
  --push --tag "$ARCH_TAG" --summary-json-file "$SUMMARY"

# Not `docker images`: an aborted run leaves images behind that must not be published.
mapfile -t IMAGES < <(jq -r '.built[].name' "$SUMMARY")

if [[ ${#IMAGES[@]} -eq 0 ]]; then
  echo "ERROR: kolla-build reported no built images" >&2
  exit 1
fi

echo "==> Checking Ceph client libs (librados2 >= ${CEPH_MIN})"
for img in "${CEPH_IMAGES[@]}"; do
  [[ " ${IMAGES[*]} " == *" ${img} "* ]] || continue
  ver="$(docker run --rm --entrypoint dpkg-query "${REGISTRY}/${NAMESPACE}/${img}:${ARCH_TAG}" \
    -W -f '${Version}' librados2 || true)"
  if [[ -z "$ver" ]] || ! dpkg --compare-versions "$ver" ge "$CEPH_MIN"; then
    echo "ERROR: ${img} has librados2 '${ver:-missing}', need >= ${CEPH_MIN}; not publishing :${TAG}" >&2
    exit 1
  fi
  echo "    ${img}: librados2 ${ver}"
done

echo "==> Found ${#IMAGES[@]} image(s); building multi-arch manifests for tag :${TAG}"
for img in "${IMAGES[@]}"; do
  ref="${REGISTRY}/${NAMESPACE}/${img}:${TAG}"
  arch_ref="${REGISTRY}/${NAMESPACE}/${img}:${ARCH_TAG}"

  # Remove any stale local manifest list; ignore if it does not exist yet.
  docker manifest rm "$ref" >/dev/null 2>&1 || true

  docker manifest create "$ref" --amend "$arch_ref"
  docker manifest push "$ref"
done

echo "==> Pruning dangling and unused images"
docker image prune -a -f

echo "==> Done. Pushed ${#IMAGES[@]} manifest(s) at tag :${TAG}"
