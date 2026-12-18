#!/bin/bash
set -euo pipefail
python_bin=$1
requirements=$2

# Each registered listener owns its home. Publish only a complete wheel set.
# No virtual environment or executable is shared between runner accounts.
hash=(sha256sum)
if ! command -v sha256sum >/dev/null; then hash=(shasum -a 256); fi
key=$({
    "$python_bin" --version
    uname -sm
    if [[ -f /etc/os-release ]]; then cat /etc/os-release; fi
    cat "$requirements"
} | "${hash[@]}" | cut -d' ' -f1)
root="$HOME/.cache/hapsic/wheels-v1"
dir="$root/$key"
export PIP_DISABLE_PIP_VERSION_CHECK=1
if [[ ! -d "$dir" ]]; then
    mkdir -p "$root"
    stage=$(mktemp -d "$root/.stage.XXXXXXXX")
    "$python_bin" -m pip wheel --wheel-dir "$stage" -r "$requirements"
    (cd "$stage" && "${hash[@]}" ./*.whl > SHA256SUMS)
    mv "$stage" "$dir"
fi
(cd "$dir" && "${hash[@]}" -c SHA256SUMS >/dev/null)
"$python_bin" -m pip install --no-index --find-links "$dir" -r "$requirements"
