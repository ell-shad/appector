#!/usr/bin/env python3
"""Release register, release decisions and release metadata preparation.

Three workflow steps share this one implementation so they cannot
disagree with each other:

  record    The release-register workflow appends every pull request
            merged into main to .github/release-register.json,
            classified from its labels first and its title second.
  classify  Prints the classification for a title/label pair; the
            register workflow also uses it to label the merged pull
            request with its own classification.
  decide    The automatic-release workflow asks whether enough has
            changed since the last release tag to cut a new one, and
            which version that would be.
  prepare   Rewrites the four files a release commit touches —
            appector/__init__.py, CHANGELOG.md, the AppStream metainfo
            and SECURITY.md — for the version `decide` picked. Every
            rewrite is idempotent, so a run that stopped halfway can be
            re-run and will finish the remaining files.

The release threshold (also documented in auto-release.yml and
CONTRIBUTING.md): at least three qualifying changes — feature, gui,
fix or serious-fix — merged since the last release tag *and* within the
last seven days, and at least one of them substantive (feature, gui or
serious-fix). Any feature or gui entry in the batch bumps the minor
version; a fixes-only batch bumps the patch version.

Classification prefers explicit labels (a merged pull request usually
has none, so the title is the fallback): `serious`/`security`/
`regression` label, then `enhancement`, `gui`, `bug`, `documentation`,
`github_actions`/`dependencies`, then title prefixes — with a fix title
naming a crash, hang, data loss or dead feature treated as a serious
fix even without the label, because that is exactly the class the
threshold counts as substantive. Anything unrecognised is a chore and
never counts toward a release: under-counting delays a release, while
over-counting would ship one on a rename.
"""

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTER_RELATIVE = Path(".github") / "release-register.json"

WINDOW_DAYS = 7
THRESHOLD_QUALIFYING = 3
THRESHOLD_SUBSTANTIVE = 1

QUALIFYING_KINDS = frozenset({"feature", "gui", "fix", "serious-fix"})
SUBSTANTIVE_KINDS = frozenset({"feature", "gui", "serious-fix"})
MINOR_KINDS = frozenset({"feature", "gui"})

# Label precedence: the first matching group decides.
SEVERE_LABELS = frozenset({"serious", "security", "regression"})
FEATURE_LABELS = frozenset({"enhancement", "feature"})
GUI_LABELS = frozenset({"gui", "ui", "design", "accessibility"})
BUG_LABELS = frozenset({"bug"})
DOC_LABELS = frozenset({"documentation"})
CHORE_LABELS = frozenset({"dependencies", "github_actions"})

# A fix title naming one of these is a serious fix even without the
# `serious` label: a crash, a hang, data loss or a feature that stopped
# working is the class the threshold treats as substantive.
SERIOUS_TITLE_MARKERS = (
    "crash",
    "hang",
    "freeze",
    "data loss",
    "deadlock",
    "dead ",
    "dead-",
    "regression",
    "security",
    "vulnerab",
    "segfault",
    "corrupt",
    "stuck",
)

FIX_FIRST_WORDS = frozenset(
    {
        "fix",
        "fixes",
        "fixing",
        "bugfix",
        "bugfixes",
        "hotfix",
        "hotfixes",
        "repair",
        "repairs",
        "repairing",
        "restore",
        "restores",
        "restoring",
        "correct",
        "corrects",
        "correcting",
    }
)
FEATURE_FIRST_WORDS = frozenset(
    {
        "feat",
        "feature",
        "features",
        "add",
        "adds",
        "adding",
        "added",
        "support",
        "supports",
        "implement",
        "implements",
        "implementing",
        "introduce",
        "introduces",
        "enable",
        "enables",
        "enabling",
        "allow",
        "allows",
    }
)
DOC_FIRST_WORDS = frozenset(
    {
        "docs",
        "doc",
        "documentation",
        "document",
        "documents",
        "documenting",
        "typo",
        "typos",
        "readme",
    }
)
CHORE_FIRST_WORDS = frozenset(
    {
        "test",
        "tests",
        "testing",
        "ci",
        "chore",
        "refactor",
        "refactors",
        "style",
        "build",
        "bump",
        "bumps",
        "lint",
        "revert",
        "rename",
        "update",
        "updates",
        "updating",
        "cleanup",
        "tidy",
        "move",
        "moves",
        "drop",
        "drops",
    }
)

# The changelog section each qualifying kind is written under.
KIND_SECTIONS = {
    "feature": "Added",
    "gui": "Changed",
    "fix": "Fixed",
    "serious-fix": "Fixed",
}


def classify(title, labels):
    """Return the register kind for a pull request title and labels."""
    if isinstance(labels, str):
        label_set = {
            part.strip().lower() for part in labels.split(",") if part.strip()
        }
    else:
        label_set = {str(item).strip().lower() for item in labels if str(item).strip()}

    head = " ".join(str(title).lower().split())
    first = head.split()[0].rstrip(":") if head else ""

    if first == "release":
        return "release"
    if label_set & SEVERE_LABELS:
        return "serious-fix"
    if label_set & FEATURE_LABELS:
        return "feature"
    if label_set & GUI_LABELS:
        return "gui"
    if label_set & BUG_LABELS:
        return _fix_kind(head)
    if label_set & DOC_LABELS:
        return "docs"
    if label_set & CHORE_LABELS:
        return "chore"
    if first in FIX_FIRST_WORDS:
        return _fix_kind(head)
    if first in FEATURE_FIRST_WORDS:
        return "feature"
    if first in DOC_FIRST_WORDS:
        return "docs"
    if first in CHORE_FIRST_WORDS:
        return "chore"
    return "chore"


def _fix_kind(head):
    """A fix becomes a serious fix when the title names the serious class."""
    if any(marker in head for marker in SERIOUS_TITLE_MARKERS):
        return "serious-fix"
    return "fix"


def parse_timestamp(text):
    """Parse an ISO-8601 timestamp (Z or offset) into aware UTC."""
    try:
        value = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(f"error: cannot parse timestamp {text!r}") from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def load_register(path):
    """Read the register file, or an empty one when it does not exist yet."""
    if not path.exists():
        return {"schema": 1, "entries": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data.get("entries"), list):
        raise SystemExit(f"error: {path} has no entries list")
    return data


def current_version(repo_root):
    """Read __version__ from appector/__init__.py — the release source."""
    source = (repo_root / "appector" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"', source, re.MULTILINE)
    if not match:
        raise SystemExit("error: appector/__init__.py states no __version__")
    return match.group(1)


def select_batch(entries, last_release, now):
    """Entries merged after the last release and inside the window."""
    cutoff = now - timedelta(days=WINDOW_DAYS)
    batch = []
    for entry in entries:
        merged = parse_timestamp(entry["merged_at"])
        if merged > last_release and merged > cutoff:
            batch.append(entry)
    return batch


def bump_version(version, bump):
    """Bump an X.Y.Z version: minor resets patch, patch increments it."""
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        raise SystemExit(f"error: cannot bump non X.Y.Z version {version!r}")
    major, minor, patch = (int(part) for part in match.groups())
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    if bump == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise SystemExit(f"error: unknown bump {bump!r}")


def render_changelog_section(version, date, entries):
    """The Keep-a-Changelog section for a batch of qualifying entries."""
    groups = {"Added": [], "Changed": [], "Fixed": []}
    for entry in entries:
        title = str(entry["title"]).strip().rstrip(".")
        groups[KIND_SECTIONS[entry["kind"]]].append(
            f"- {title} (#{entry['number']})."
        )
    lines = [f"## [{version}] - {date}", ""]
    for name in ("Added", "Changed", "Fixed"):
        if groups[name]:
            lines.extend([f"### {name}", ""])
            lines.extend(groups[name])
            lines.append("")
    return "\n".join(lines).rstrip("\n")


def render_version(source, version, date, entries):
    """Point __version__ at the new version, or None when already there."""
    match = re.search(r'^__version__ = "([^"]*)"', source, re.MULTILINE)
    if not match:
        raise SystemExit("error: appector/__init__.py states no __version__")
    if match.group(1) == version:
        return None
    return source[: match.start(1)] + version + source[match.end(1) :]


def render_changelog(source, version, date, entries):
    """Insert the new section above the previous releases, or None."""
    if re.search(rf"^## \[{re.escape(version)}\]", source, re.MULTILINE):
        return None
    section = render_changelog_section(version, date, entries)
    for match in re.finditer(r"^## \[.*$", source, re.MULTILINE):
        if not match.group(0).startswith("## [Unreleased]"):
            return source[: match.start()] + section + "\n\n" + source[match.start() :]
    # Only an Unreleased heading (or none at all): append at the end.
    return source.rstrip("\n") + "\n\n" + section + "\n"


def render_security(source, version, date, entries):
    """Move SECURITY.md's supported version forward, or None."""
    pattern = re.compile(r"(newest published release is\s*\*\*)v[^*]+(\*\*)")
    match = pattern.search(source)
    if not match:
        raise SystemExit(
            "error: SECURITY.md does not state the newest published release"
        )
    if match.group(0).endswith(f"v{version}**"):
        return None
    return pattern.sub(
        lambda found: found.group(1) + f"v{version}" + found.group(2),
        source,
        count=1,
    )


def _plural(count, singular, plural=None):
    if count == 1:
        return f"{count} {singular}"
    return f"{count} {plural or singular + 's'}"


def render_release_block(version, date, entries):
    """The <release> element describing a batch, newest release first."""
    counts = Counter(entry["kind"] for entry in entries)
    parts = []
    if counts["feature"]:
        parts.append(_plural(counts["feature"], "new feature"))
    if counts["gui"]:
        parts.append(_plural(counts["gui"], "interface change"))
    fixes = counts["fix"] + counts["serious-fix"]
    if fixes:
        parts.append(_plural(fixes, "fix", "fixes"))
    summary = escape(", ".join(parts) + ".")
    items = "\n".join(
        f"          <li>{escape(str(entry['title']).strip().rstrip('.'))}"
        f" (#{entry['number']}).</li>"
        for entry in entries
    )
    return (
        f'    <release version="{version}" date="{date}">\n'
        "      <description>\n"
        f"        <p>{summary}</p>\n"
        "        <ul>\n"
        f"{items}\n"
        "        </ul>\n"
        "      </description>\n"
        "    </release>\n"
    )


def render_metainfo(source, version, date, entries):
    """Prepend the new AppStream release, or None when already present."""
    if f'version="{version}"' in source:
        return None
    marker = "  <releases>\n"
    if marker not in source:
        raise SystemExit("error: the metainfo file has no <releases> element")
    updated = source.replace(
        marker, marker + render_release_block(version, date, entries), 1
    )
    try:
        # S314: the text is generated two lines above from this
        # repository's own metainfo template, not read from a request or
        # a package; no external entities are resolved by ElementTree.
        ET.fromstring(updated)  # noqa: S314
    except ET.ParseError as error:
        raise SystemExit(
            f"error: the prepared metainfo is not well-formed: {error}"
        ) from None
    return updated


RENDERERS = (
    ("appector/__init__.py", render_version),
    ("CHANGELOG.md", render_changelog),
    ("SECURITY.md", render_security),
    ("assets/metainfo/com.appector.appector.metainfo.xml", render_metainfo),
)


def cmd_record(args):
    """Append one merged pull request to the register (idempotent)."""
    repo_root = Path(args.repo_root) if args.repo_root else REPO_ROOT
    register_path = (
        Path(args.register) if args.register else repo_root / REGISTER_RELATIVE
    )
    parse_timestamp(args.merged_at)  # fail early on a malformed timestamp

    register = load_register(register_path)
    entry = next(
        (
            item
            for item in register["entries"]
            if item["number"] == args.number
        ),
        None,
    )
    if entry is None:
        entry = {
            "number": args.number,
            "title": args.title,
            "html_url": args.html_url,
            "merged_at": args.merged_at,
            "kind": classify(args.title, args.labels),
            "labels": [
                part.strip()
                for part in str(args.labels).split(",")
                if part.strip()
            ],
        }
        register["entries"].append(entry)
        register_path.parent.mkdir(parents=True, exist_ok=True)
        register_path.write_text(
            json.dumps(register, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(entry, ensure_ascii=False))
    return entry


def cmd_classify(args):
    """Print the classification for a title/label pair."""
    kind = classify(args.title, args.labels)
    print(kind)
    return kind


def cmd_decide(args):
    """Print the release decision for the current register as JSON."""
    repo_root = Path(args.repo_root) if args.repo_root else REPO_ROOT
    register_path = (
        Path(args.register) if args.register else repo_root / REGISTER_RELATIVE
    )
    now = parse_timestamp(args.now) if args.now else datetime.now(timezone.utc)
    last_release = parse_timestamp(args.last_release_date)

    register = load_register(register_path)
    batch = select_batch(register["entries"], last_release, now)
    qualifying = [
        entry for entry in batch if entry["kind"] in QUALIFYING_KINDS
    ]
    substantive = [
        entry for entry in batch if entry["kind"] in SUBSTANTIVE_KINDS
    ]
    should_release = (
        len(qualifying) >= THRESHOLD_QUALIFYING
        and len(substantive) >= THRESHOLD_SUBSTANTIVE
    )

    decision = {
        "should_release": should_release,
        "current_version": current_version(repo_root),
        "version": None,
        "bump": None,
        "last_release_date": last_release.isoformat(),
        "generated_at": now.isoformat(),
        "counts": {
            "batch": len(batch),
            "qualifying": len(qualifying),
            "substantive": len(substantive),
        },
        "entries": qualifying if should_release else [],
    }
    if should_release:
        bump = (
            "minor"
            if any(entry["kind"] in MINOR_KINDS for entry in qualifying)
            else "patch"
        )
        decision["bump"] = bump
        decision["version"] = bump_version(decision["current_version"], bump)
    print(json.dumps(decision, indent=2, ensure_ascii=False))
    return decision


def cmd_prepare(args):
    """Rewrite the four release-metadata files for the decided version."""
    repo_root = Path(args.repo_root) if args.repo_root else REPO_ROOT
    decision = json.loads(Path(args.decision).read_text(encoding="utf-8"))
    version = decision.get("version")
    entries = decision.get("entries") or []
    if not decision.get("should_release") or not version:
        raise SystemExit("error: the decision does not call for a release")
    if not entries:
        raise SystemExit(
            "error: the decision carries no entries to write notes from"
        )
    try:
        datetime.strptime(args.date, "%Y-%m-%d")
    except ValueError:
        raise SystemExit(
            f"error: --date must be YYYY-MM-DD, not {args.date!r}"
        ) from None

    # Render every file first; a failure anywhere leaves the tree untouched.
    updates = []
    for relative, renderer in RENDERERS:
        path = repo_root / relative
        source = path.read_text(encoding="utf-8")
        updates.append((path, renderer(source, version, args.date, entries)))

    changed = 0
    for path, updated in updates:
        if updated is None:
            print(f"already prepared: {path.name}")
            continue
        path.write_text(updated, encoding="utf-8")
        changed += 1
        print(f"updated: {path.name}")
    if changed == 0:
        print(f"Release {version} metadata was already prepared.")
    else:
        print(f"Prepared release {version} ({changed} file(s) updated).")
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    record = subparsers.add_parser(
        "record", help="append one merged pull request to the register"
    )
    record.add_argument("--number", type=int, required=True)
    record.add_argument("--title", required=True)
    record.add_argument("--labels", default="")
    record.add_argument("--merged-at", required=True)
    record.add_argument("--html-url", default="")
    record.add_argument("--register", default=None)
    record.add_argument("--repo-root", default=None)

    classify_parser = subparsers.add_parser(
        "classify", help="print the classification for a title/label pair"
    )
    classify_parser.add_argument("--title", required=True)
    classify_parser.add_argument("--labels", default="")

    decide = subparsers.add_parser(
        "decide", help="print the release decision as JSON"
    )
    decide.add_argument("--last-release-date", required=True)
    decide.add_argument("--now", default=None)
    decide.add_argument("--register", default=None)
    decide.add_argument("--repo-root", default=None)

    prepare = subparsers.add_parser(
        "prepare", help="rewrite the release metadata for a decision"
    )
    prepare.add_argument("--decision", required=True)
    prepare.add_argument("--date", required=True)
    prepare.add_argument("--repo-root", default=None)

    args = parser.parse_args(argv)
    {
        "record": cmd_record,
        "classify": cmd_classify,
        "decide": cmd_decide,
        "prepare": cmd_prepare,
    }[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
