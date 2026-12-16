#!/bin/sh
# Install the tau launcher for this checkout.
#
# Copies tools/launcher/tau to <agent dir>/bin/tau and writes the <agent
# dir>/port-tau pointer file with this checkout's venv tau path, so the
# launcher resolves the Python port without any hardcoded location.
#
# The agent dir defaults to ~/.tau/agent and follows $TAU_CODING_AGENT_DIR,
# the same override the Python build itself honors.
set -e

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(CDPATH= cd -- "$script_dir/../.." && pwd)

tau_py="$repo_root/.venv/bin/tau"
if [ ! -x "$tau_py" ]; then
    printf 'No venv tau at %s. Create the venv and install first (see README).\n' "$tau_py" >&2
    exit 1
fi

agent_dir="${TAU_CODING_AGENT_DIR:-$HOME/.tau/agent}"
bin_dir="$agent_dir/bin"
mkdir -p "$bin_dir"
install -m 0755 "$script_dir/tau" "$bin_dir/tau"
printf '%s\n' "$tau_py" > "$agent_dir/port-tau"

printf 'Installed %s/tau -> %s\n' "$bin_dir" "$tau_py"