#!/usr/bin/env bash
# Run every tests/test_*.py with python3 -I. See --help.
set -u

usage() {
    cat <<'EOF'
NAME
    run_all.sh - run Joi's and mesh's standalone test scripts

SYNOPSIS
    tests/run_all.sh DEPS_DIR
    tests/run_all.sh --help

DESCRIPTION
    Runs every tests/test_*.py with "python3 -I" against the code in this
    checkout, then prints a pass/fail summary.

    The scripts need third-party packages, installed with "pip --target"
    into two folders below DEPS_DIR. Mesh and Joi need different httpx
    versions, so they are kept apart:

      DEPS_DIR/mesh   flask, waitress, httpx 0.27.2, python-json-logger
                      (as in sysprep/mesh/requirements.txt)
      DEPS_DIR/joi    fastapi, httpx 0.28.1 (pydantic, starlette come with it)

    A missing folder is created and filled on the first run (needs network
    access). Delete a folder to reinstall it.

    Each script reads its folder from an environment variable, which this
    runner sets: JOI_TEST_DEPS_MESH for mesh scripts, JOI_TEST_DEPS_JOI for
    Joi scripts. Scripts that need no packages get neither.

    Each script's output goes to DEPS_DIR/logs/<script>.log. The tail of a
    failing script's log is printed.

ARGUMENTS
    DEPS_DIR
        Folder for the packages and logs. Keep it outside the repo so the
        packages are never committed; a folder inside the repo gets a warning.

OPTIONS
    -h, --help
        Show this help and exit.

EXIT STATUS
    0   every script passed
    1   at least one script failed (or timed out)
    2   bad usage, or the packages could not be installed

EXAMPLES
    tests/run_all.sh ~/joi-test-deps
    tests/run_all.sh /var/tmp/joi-test-deps

    Run one script by hand, after run_all.sh has installed the packages:
    JOI_TEST_DEPS_JOI=~/joi-test-deps/joi python3 -I tests/test_back_online.py
EOF
}

case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    "") usage >&2; exit 2 ;;
esac
[ $# -eq 1 ] || { echo "run_all.sh: expected exactly one argument, DEPS_DIR (see --help)" >&2; exit 2; }

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$TESTS_DIR")"
mkdir -p "$1" || exit 2
DEPS="$(cd "$1" && pwd)"
case "$DEPS/" in
    "$REPO_DIR"/*) echo "run_all.sh: warning: $DEPS is inside the repo; never commit it" >&2 ;;
esac

# Pinned to the versions the scripts were written and last run with
MESH_PKGS=("flask==3.1.3" "waitress==3.0.2" "httpx==0.27.2" "python-json-logger==4.2.0")
# opentelemetry-api: fastapi pulls it in; 1.46.2 warns on import, which test_lifespan.py treats as a failure
JOI_PKGS=("fastapi==0.165.0" "httpx==0.28.1" "opentelemetry-api==1.45.2")

install() {  # install <name> <packages...>: into DEPS/<name>, only if it is missing
    local name="$1"; shift
    [ -d "$DEPS/$name" ] && return 0
    echo "Installing $name test packages into $DEPS/$name ..."
    rm -rf "$DEPS/$name.partial"
    if ! python3 -m pip install --quiet --disable-pip-version-check --target "$DEPS/$name.partial" "$@"; then
        rm -rf "$DEPS/$name.partial"
        echo "run_all.sh: pip install for $name failed" >&2
        exit 2
    fi
    mv "$DEPS/$name.partial" "$DEPS/$name"
}
install mesh "${MESH_PKGS[@]}"
install joi "${JOI_PKGS[@]}"

LOGS="$DEPS/logs"
mkdir -p "$LOGS" || exit 2
WORK="$(mktemp -d)"   # neutral working directory for the scripts
trap 'rm -rf "$WORK"' EXIT

passed=()
failed=()
for t in "$TESTS_DIR"/test_*.py; do
    name="$(basename "$t")"
    envs=()
    grep -q "JOI_TEST_DEPS_MESH" "$t" && envs+=("JOI_TEST_DEPS_MESH=$DEPS/mesh")
    grep -q "JOI_TEST_DEPS_JOI" "$t" && envs+=("JOI_TEST_DEPS_JOI=$DEPS/joi")
    log="$LOGS/${name%.py}.log"
    start=$SECONDS
    (cd "$WORK" && env ${envs[@]+"${envs[@]}"} timeout 900 python3 -I "$t") > "$log" 2>&1
    rc=$?
    secs=$((SECONDS - start))
    oks=$(grep -c "^ok " "$log")
    bads=$(grep -c "^BAD" "$log")
    if [ $rc -eq 0 ]; then
        passed+=("$name")
        printf "PASS  %-34s %4s ok  %3ss\n" "$name" "$oks" "$secs"
    else
        failed+=("$name")
        [ $rc -eq 124 ] && why="timed out" || why="exit $rc"
        printf "FAIL  %-34s %4s ok  %3s BAD  (%s)  log: %s\n" "$name" "$oks" "$bads" "$why" "$log"
        tail -n 15 "$log" | sed 's/^/      | /'
    fi
done

echo
echo "Summary: ${#passed[@]} passed, ${#failed[@]} failed"
if [ ${#failed[@]} -gt 0 ]; then
    printf "  failed: %s\n" "${failed[@]}"
    exit 1
fi
exit 0
