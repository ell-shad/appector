#!/bin/sh
# Verify the built .deb the way an installation would be trusted (A-02/Phase 6):
# the helper must be at the path the client and polkit annotations use, owned
# by root, executable and not writable by anyone else; the polkit policy must
# be root-owned and not writable either; and the package must ship no build
# artefacts.
#
# Usage: scripts/verify-deb-package.sh [path/to/appector_*.deb]
#        With no argument the newest package in dist/ is checked.
set -eu

ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
PACKAGE=${1:-}

if [ -z "$PACKAGE" ]; then
    PACKAGE=$(find "$ROOT/dist" -maxdepth 1 -name '*.deb' -print 2>/dev/null | sort | tail -n 1)
fi

if [ -z "$PACKAGE" ] || [ ! -f "$PACKAGE" ]; then
    echo "verify-deb-package: no package to verify (build one or pass a path)" >&2
    exit 1
fi

CONTENTS=$(dpkg-deb --contents "$PACKAGE")

fail() {
    echo "verify-deb-package: $*" >&2
    exit 1
}

# expect_entry <path as printed by dpkg-deb> <mode> [owner]
expect_entry() {
    path=$1
    mode=$2
    owner=${3:-root/root}

    line=$(printf '%s\n' "$CONTENTS" | awk -v p="$path" '$NF == p { print; exit }')
    [ -n "$line" ] || fail "missing $path"

    actual_mode=$(printf '%s\n' "$line" | awk '{ print $1 }')
    actual_owner=$(printf '%s\n' "$line" | awk '{ print $2 }')

    [ "$actual_mode" = "$mode" ] \
        || fail "$path has mode $actual_mode, expected $mode"
    [ "$actual_owner" = "$owner" ] \
        || fail "$path is owned by $actual_owner, expected $owner"
}

# The helper path is a contract: helper_client.HELPER_PATH and every polkit
# exec.path annotation point here.
expect_entry ./usr/lib/appector/appector-helper -rwxr-xr-x
expect_entry ./usr/bin/appector -rwxr-xr-x
expect_entry ./usr/share/polkit-1/actions/com.appector.appector.policy -rw-r--r--

# No group/other write permission anywhere: an installed package must not let
# an unprivileged user modify code that the launcher or helper executes.
printf '%s\n' "$CONTENTS" | awk '
    NF >= 6 && $1 ~ /^[-d]/ {
        mode = $1
        if (substr(mode, 6, 1) == "w" || substr(mode, 9, 1) == "w") {
            print "verify-deb-package: group/other-writable entry: " $0 > "/dev/stderr"
            bad = 1
        }
    }
    END { exit bad ? 1 : 0 }
' || fail "the package contains group- or world-writable entries"

# Build artefacts must not ship.
if printf '%s\n' "$CONTENTS" | grep -Eq '__pycache__|\.pyc$|\.part$|/\.git/'; then
    fail "the package contains build artefacts"
fi

# The installed helper and policy must be the reviewed source files, not a
# rebuilt or edited copy.
TEMP=$(mktemp -d)
trap 'rm -rf "$TEMP"' EXIT INT TERM
dpkg-deb --extract "$PACKAGE" "$TEMP"

cmp -s "$TEMP/usr/lib/appector/appector-helper" "$ROOT/helper/appector-helper" \
    || fail "the packaged helper differs from helper/appector-helper"
cmp -s "$TEMP/usr/share/polkit-1/actions/com.appector.appector.policy" \
    "$ROOT/helper/com.appector.appector.policy" \
    || fail "the packaged polkit policy differs from the source policy"

# The launcher must run the packaged package, not a source checkout, and
# must not leave bytecode caches in the dpkg-owned /usr/lib/appector.
grep -q 'exec /usr/bin/python3 -m appector' "$TEMP/usr/bin/appector" \
    || fail "/usr/bin/appector does not exec the installed package"
grep -q 'PYTHONDONTWRITEBYTECODE=1' "$TEMP/usr/bin/appector" \
    || fail "/usr/bin/appector would write .pyc files into /usr/lib/appector"

printf 'verify-deb-package: %s is consistent\n' "$PACKAGE"
