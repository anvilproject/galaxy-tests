#!/usr/bin/env bash
# Installs the galaxy-tool-test client from Galaxy source at one ref (a
# branch, tag or commit), resolved to a single commit up front so all three
# packages come from the same revision. galaxy-util and galaxy-tool-util-models
# must match galaxy-tool-util: the client uses helpers absent from their
# published releases.
#
# The ref comes from the instance config (instances/<name>.yml,
# test_client_ref). Track the release branch of the instance's Galaxy server,
# and move it when the server moves to a new release line.
#
# extended-assertions covers BAM and image assertions; HDF5 needs h5py.
set -euo pipefail

ref="${1:?usage: install_tool_test_client.sh <galaxy ref>}"
repo=https://github.com/galaxyproject/galaxy.git

if [[ "$ref" =~ ^[0-9a-f]{40}$ ]]; then
  commit="$ref"
else
  commit=$(git ls-remote --exit-code "$repo" "refs/heads/$ref" "refs/tags/$ref" | head -1 | cut -f1) || {
    echo "::error::No branch or tag '$ref' in $repo"
    exit 1
  }
fi
echo "galaxy-tool-test client: $ref -> $commit"

source="git+$repo@$commit"
python -m pip install \
  "galaxy-util @ $source#subdirectory=packages/util" \
  "galaxy-tool-util-models @ $source#subdirectory=packages/tool_util_models" \
  "galaxy-tool-util[extended-assertions] @ $source#subdirectory=packages/tool_util" \
  bioblend h5py

# Refs older than the release_26.2 line lack the connection handling the
# harness's parallel runs depend on.
python - "$ref" "$commit" <<'EOF'
import json
import sys
from importlib.metadata import distribution, version

import galaxy.tool_util.verify.interactor as interactor

ref, commit = sys.argv[1:]
for package in ("galaxy-util", "galaxy-tool-util-models", "galaxy-tool-util"):
    direct_url = json.loads(distribution(package).read_text("direct_url.json"))
    installed = direct_url["vcs_info"]["commit_id"]
    assert installed == commit, f"{package} installed from {installed}, expected {commit}"
assert hasattr(interactor, "CONNECT_TIMEOUT") and hasattr(
    interactor.GalaxyInteractorApi, "_session"
), f"client at {ref} lacks required connection handling"
print("galaxy-tool-util", version("galaxy-tool-util"), f"({ref}, {commit[:10]}):", interactor.__file__)

import h5py, numpy, pysam, tifffile  # noqa: E401,F401
from PIL import Image  # noqa: F401

print(
    "Assertion dependencies:",
    {p: version(p) for p in ("numpy", "pysam", "Pillow", "tifffile", "h5py")},
)
EOF

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  echo "galaxy-tool-test client: \`$ref\` at \`$commit\`" >> "$GITHUB_STEP_SUMMARY"
fi
