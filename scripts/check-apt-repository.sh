#!/bin/sh
# Build, sign, verify and consume the APT repository the way apt does.
#
# The other checks prove the repository is internally consistent. This one
# proves a client can actually use it: it runs the same build and verify
# scripts the workflows run, then drives a real apt client against the
# result in an isolated apt root. A repository whose Release omits an
# architecture apt asks for (GitHub issue #30) or whose backfill cannot
# produce the newest release (issue #29) fails here, before a user ever
# runs `apt update`.
#
# Usage:
#   scripts/check-apt-repository.sh [DIST_DIR] [WORK_DIR]
#
# DIST_DIR defaults to ./dist (produce it with scripts/build-deb.sh).
# WORK_DIR defaults to a fresh temporary directory, which is removed on
# exit; a directory given on the command line is left alone.
#
# APPECTOR_GPG_KEY supplies the signing secret. When it is not set a
# throwaway key is generated for the check, so this can run in CI where the
# release key exists only as a repository secret.
#
# Needs no root: the apt client runs against a private Dir= tree and never
# touches the host's apt state.

set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)

DIST_DIR=${1:-"$ROOT/dist"}
if [ $# -ge 2 ]; then
    WORK_DIR=$2
    cleanup() { :; }
else
    WORK_DIR=$(mktemp -d)
    cleanup() { rm -rf "$WORK_DIR"; }
fi
REPO_DIR="$WORK_DIR/apt-repo"

log() { printf '%s\n' "$*" >&2; }
fail() { log "error: $*"; exit 1; }

trap cleanup EXIT INT TERM

command -v apt-get  >/dev/null 2>&1 || fail "apt-get is required"
command -v apt-cache >/dev/null 2>&1 || fail "apt-cache is required"
command -v gpg      >/dev/null 2>&1 || fail "gpg is required"
command -v diff     >/dev/null 2>&1 || fail "diff is required"
[ -d "$DIST_DIR" ] || fail "package directory not found: $DIST_DIR"

# A signing key, so the check exercises the signed path apt requires.
if [ -z "${APPECTOR_GPG_KEY:-}" ]; then
    log "no APPECTOR_GPG_KEY supplied: generating a throwaway key for this check"
    export GNUPGHOME="$WORK_DIR/gnupg"
    mkdir -p "$GNUPGHOME"
    chmod 700 "$GNUPGHOME"
    gpg --batch --quiet --pinentry-mode loopback --passphrase '' \
        --quick-generate-key 'Appector CI Check <ci@appector.invalid>' \
        default default never >/dev/null 2>&1
    APPECTOR_GPG_KEY=$(gpg --batch --yes --pinentry-mode loopback \
        --passphrase '' --armor --export-secret-keys)
    export APPECTOR_GPG_KEY
fi

log "building a signed repository from $DIST_DIR"
sh "$SCRIPT_DIR/build-apt-repo.sh" "$DIST_DIR" "$REPO_DIR" >/dev/null

log "verifying signatures and Release checksums"
sh "$SCRIPT_DIR/verify-apt-repo.sh" "$REPO_DIR" >/dev/null

# ---------------------------------------------------------------------------
# The layout apt requires
# ---------------------------------------------------------------------------
RELEASE="$REPO_DIR/dists/stable/Release"
ARCHITECTURES=$(sed -n 's/^Architectures: //p' "$RELEASE")
[ "$ARCHITECTURES" = "all amd64" ] \
    || fail "Release advertises '$ARCHITECTURES', expected 'all amd64'"
[ -f "$REPO_DIR/dists/stable/main/binary-amd64/Packages" ] \
    || fail "main/binary-amd64/Packages is missing"
[ -f "$REPO_DIR/dists/stable/main/binary-amd64/Packages.gz" ] \
    || fail "main/binary-amd64/Packages.gz is missing"
diff -q "$REPO_DIR/dists/stable/main/binary-all/Packages" \
        "$REPO_DIR/dists/stable/main/binary-amd64/Packages" >/dev/null \
    || fail "binary-amd64 must serve the same index as binary-all"
log "Release advertises: $ARCHITECTURES"

# ---------------------------------------------------------------------------
# What apt does with it
# ---------------------------------------------------------------------------
APT_ROOT="$WORK_DIR/apt-root"
mkdir -p "$APT_ROOT/etc/apt/sources.list.d" "$APT_ROOT/etc/apt/preferences.d" \
         "$APT_ROOT/var/lib/apt/lists/partial" \
         "$APT_ROOT/var/cache/apt/archives/partial" \
         "$APT_ROOT/var/lib/dpkg"
: > "$APT_ROOT/var/lib/dpkg/status"
cp "$REPO_DIR/appector-archive-keyring.asc" "$APT_ROOT/archive-keyring.asc"
printf 'deb [signed-by=%s] file://%s stable main\n' \
    "$APT_ROOT/archive-keyring.asc" "$REPO_DIR" \
    > "$APT_ROOT/etc/apt/sources.list.d/appector.list"

run_apt() {
    apt-get -o "Dir=$APT_ROOT" -o Debug::NoLocking=1 \
        -o APT::Get::List-Cleanup=0 "$@"
}

run_apt_cache() {
    apt-cache -o "Dir=$APT_ROOT" -o Debug::NoLocking=1 "$@"
}

update_log="$WORK_DIR/apt-update.log"
if ! run_apt update >"$update_log" 2>&1; then
    cat "$update_log" >&2
    fail "apt-get update failed against the built repository"
fi
cat "$update_log" >&2

if grep -qE "Skipping acquire|doesn't support architecture" "$update_log"; then
    cat "$update_log" >&2
    fail "apt warned that the repository does not support a requested architecture"
fi
grep -q "stable/main amd64 Packages" "$update_log" \
    || fail "apt did not fetch main/binary-amd64/Packages"

policy=$(run_apt_cache policy appector) \
    || fail "apt-cache policy appector failed"
printf '%s\n' "$policy" >&2
printf '%s\n' "$policy" | grep -q "Candidate:" \
    || fail "apt sees no candidate for appector"

log "apt fetched every advertised architecture and resolves appector"
