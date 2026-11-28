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
  s7)
    # One supported combination (S7_SERIES) with the adopted pair installed:
    # make ci, then the resolved versions.
    status=0
    make --no-print-directory ci PLONE_SERIES="$S7_SERIES" || status=$?
    venv="$(make --no-print-directory -s print-venv PLONE_SERIES="$S7_SERIES")"
    plone="$(make --no-print-directory -s print-plone-version PLONE_SERIES="$S7_SERIES")"
    "$venv/bin/python" probes/env_versions.py "s7-plone-$plone" "$status"
    exit "$status"
    ;;
  s6)
    # Python 3.14 with Plone 6.2: make ci, the resolved versions, then S1/S2.
    status=0
    make --no-print-directory ci PLONE_SERIES=6.2 PYTHON_VERSION=3.14 || status=$?
    .venv/bin/python probes/env_versions.py "s6-plone-6.2-python-3.14" "$status"
    PYTHON_VERSION=3.14 "$uv" run --project probes --group "pair-$pair" --python 3.14 \
      python probes/s1_behaviours.py --name s6-s1-s2-python-3.14 || status=$?
    exit "$status"
    ;;
  b_shared_backend)
    # The shared-backend spike (C1): one data set, then each item in its own
    # process; B3 runs each form three times. A process that outlives the
    # item budget is stopped and recorded as cut off.
    work="$(mktemp -d)"
    "${run[@]}" probes/b_shared_backend.py build "$work"
    for item in B1 B2a B2b B3-i B3-i B3-i B3-ii B3-ii B3-ii B3-iii B3-iii B3-iii \
        B4 B4-prime B5a B5b B6 B7; do
      echo "== $item $(date -u +%H:%M:%S)"
      timeout 960 "${run[@]}" probes/b_shared_backend.py item "$item" "$work" \
        || echo "item $item exited with $?"
    done
    "${run[@]}" probes/b_shared_backend.py summarize "$work"
    ;;
  b_shared_backend_b3cache)
    # B3 again with cache limits on the connection, three runs (path (1) of
    # the pre-registered handling of a B3 failure).
    work="$(mktemp -d)"
    "${run[@]}" probes/b_shared_backend.py build "$work"
    for item in B3-i-cache B3-i-cache B3-i-cache; do
      echo "== $item $(date -u +%H:%M:%S)"
      timeout 960 "${run[@]}" probes/b_shared_backend.py item "$item" "$work" \
        || echo "item $item exited with $?"
    done
    SUMMARY_NAME="shared-backend-B3-cache" "${run[@]}" probes/b_shared_backend.py summarize "$work"
    ;;
  b_shared_backend_b3q)
    # B3 again in form (q), three runs (path (2) of the pre-registered
    # handling of a B3 failure).
    work="$(mktemp -d)"
    "${run[@]}" probes/b_shared_backend.py build "$work"
    for item in B3-q B3-q B3-q; do
      echo "== $item $(date -u +%H:%M:%S)"
      timeout 960 "${run[@]}" probes/b_shared_backend.py item "$item" "$work" \
        || echo "item $item exited with $?"
    done
    SUMMARY_NAME="shared-backend-B3-q" "${run[@]}" probes/b_shared_backend.py summarize "$work"
    ;;
  b_shared_backend_b3)
    # B3 under the revised budget: the three forms, three runs each, each
    # run in a new process; the control is measured in the same run.
    work="$(mktemp -d)"
    "${run[@]}" probes/b_shared_backend.py build "$work"
    for item in B3-i B3-i B3-i B3-ii B3-ii B3-ii B3-iii B3-iii B3-iii; do
      echo "== $item $(date -u +%H:%M:%S)"
      timeout 960 "${run[@]}" probes/b_shared_backend.py item "$item" "$work" \
        || echo "item $item exited with $?"
    done
    SUMMARY_NAME="shared-backend-B3-formal" "${run[@]}" probes/b_shared_backend.py summarize "$work"
    ;;
  b_shared_backend_one)
    # One item of the shared-backend spike on a fresh data set (ITEM=...),
    # recorded under its own name.
    work="$(mktemp -d)"
    "${run[@]}" probes/b_shared_backend.py build "$work"
    echo "== $ITEM $(date -u +%H:%M:%S)"
    timeout 960 "${run[@]}" probes/b_shared_backend.py item "$ITEM" "$work" \
      || echo "item $ITEM exited with $?"
    SUMMARY_NAME="shared-backend-$ITEM" "${run[@]}" probes/b_shared_backend.py summarize "$work"
    ;;
  g_timing_gate)
    # The timing gate needs Plone: the package's environment, on one core.
    make --no-print-directory install > /dev/null
    taskset -c 0 .venv/bin/python probes/g_timing_gate.py
    ;;
  *)
    "${run[@]}" "probes/${probe}.py"
    ;;
esac
