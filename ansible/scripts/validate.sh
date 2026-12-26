#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_ROOT="$(cd "${ROOT_DIR}/.." && pwd)"
VENV_BIN="${REPO_ROOT}/.venv/bin"

# tests/test_prometheus_rules.py skips its promtool cases when it is missing.
if ! command -v promtool >/dev/null; then
  echo "validate.sh: promtool not found on PATH; install Prometheus tooling (macOS: brew install prometheus)" >&2
  exit 1
fi

mkdir -p "${REPO_ROOT}/.ansible/tmp"
mkdir -p "${REPO_ROOT}/.cache"

export XDG_CACHE_HOME="${REPO_ROOT}/.cache"
export ANSIBLE_LOCAL_TEMP="${REPO_ROOT}/.ansible/tmp"
export ANSIBLE_CONFIG="${ROOT_DIR}/ansible.cfg"
export ANSIBLE_GALAXY_CACHE_DIR="${REPO_ROOT}/.cache/galaxy"

mkdir -p "${ANSIBLE_GALAXY_CACHE_DIR}"

cd "${ROOT_DIR}"

if [ ! -d "${ROOT_DIR}/collections/ansible_collections/community/docker" ]; then
  "${VENV_BIN}/ansible-galaxy" collection install -r "${ROOT_DIR}/collections/requirements.yml" -p "${ROOT_DIR}/collections"
fi

"${VENV_BIN}/yamllint" .
"${VENV_BIN}/ansible-lint" playbooks/*.y*ml
"${VENV_BIN}/python" scripts/validate_inventory.py
"${VENV_BIN}/python" scripts/render_templates.py
"${VENV_BIN}/python" -m pytest tests -v

for tool_dir in "${REPO_ROOT}"/tools/*/; do
  [ -f "${tool_dir}/pyproject.toml" ] || continue
  tool_name="$(basename "${tool_dir}")"
  echo "=== Validating tool: ${tool_name} ==="

  tool_venv="${tool_dir}/.venv"
  common_dir="${REPO_ROOT}/tools/infra_labs_common"
  if [ ! -d "${tool_venv}" ] \
      || [ "${tool_dir}/pyproject.toml" -nt "${tool_venv}/.install-stamp" ] \
      || [ "${common_dir}/pyproject.toml" -nt "${tool_venv}/.install-stamp" ]; then
    python3 -m venv "${tool_venv}"
    "${tool_venv}/bin/pip" install -e "${tool_dir}[dev]" --quiet
    if [ "${tool_name}" != "infra_labs_common" ]; then
      # infra_labs_common is deliberately absent from every tool's pyproject
      # and lockfile (it is vendored into the images with --no-deps; see
      # .github/workflows/build-tools.yml). Install it by path so the tools'
      # imports resolve in their dev venvs too.
      "${tool_venv}/bin/pip" install --no-deps -e "${common_dir}" --quiet
    fi
    touch "${tool_venv}/.install-stamp"
  fi

  (cd "${tool_dir}" && "${tool_venv}/bin/python" -m pytest -v)
  "${tool_venv}/bin/ruff" check "${tool_dir}/src" "${tool_dir}/tests"
done
