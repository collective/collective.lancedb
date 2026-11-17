#!/usr/bin/env bash
# Run one probe for one pair. Used by `make probe-container`, inside the CI
# image, from the repository root of a fresh clone.
set -euo pipefail
probe="$1"
pair="$2"
uv=".tools/bin/uv"
run=("$uv" run --project probes --group "pair-$pair" --python "${PYTHON_VERSION:-3.13}" python)

case "$probe" in
  s4)
    # strace is only needed by this probe and is not part of the CI image.
    apt-get update -qq > /dev/null && apt-get install -y -qq strace > /dev/null
    work="$(mktemp -d)"
    "${run[@]}" -c "import lancedb" > /dev/null  # create the environment first
    strace -f -e trace=link,linkat,rename,renameat,renameat2 -o "$work/trace.txt" \
      "${run[@]}" probes/s4_internals.py --write "$work/db"
    "${run[@]}" probes/s4_internals.py --trace "$work/trace.txt"
    ;;
  s5_fsync)
    apt-get update -qq > /dev/null && apt-get install -y -qq strace > /dev/null
    work="$(mktemp -d)"
    "${run[@]}" -c "import lancedb" > /dev/null  # create the environment first
    for option in unset false true lance-true control; do
      strace -f -e trace=fsync,fdatasync -o "$work/trace-$option.txt" \
        "${run[@]}" probes/s5_fsync.py --write "$work/db-$option" --option "$option"
    done
    "${run[@]}" probes/s5_fsync.py --summarize "$work"
    ;;
  *)
    "${run[@]}" "probes/${probe}.py"
    ;;
esac
