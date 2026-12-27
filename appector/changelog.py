"""Fetch the changelog behind an available update (roadmap §14 N-12).

Turns the bare "Update available" flag into a decision: before
installing, the user can read what the update actually changes.

Everything here runs as the invoking user, in-process — no helper, no
polkit: both commands are ordinary user-scope readers.

* APT: ``apt changelog <pkg>`` downloads the candidate version's
  changelog from the package's changelog server and prints it. It
  hands output to ``sensible-pager``, so ``PAGER`` is forced to
  ``cat`` — a captured pipe must never spawn an interactive pager —
  and ``-qq`` keeps apt's own acquire progress out of the text.
* Flatpak: ``flatpak remote-info --log <remote> <ref>`` prints the
  remote's commit log — the messages of the commits an update would
  bring. ``--log`` demands one exact ref, so an id with several
  branches is resolved through ``flatpak info --show-ref`` first, and
  the origin remote travels with the update (the flag's own source).
* Snap (and every other manager): snapd exposes no changelog at all,
  so :func:`supports` says so up front and the UI offers nothing
  rather than a button that can only fail.

No root, no network of our own: the package managers do the fetching
with their own configuration, mirrors and credentials.
"""

import os
import shutil
import subprocess

# The fetchers are network round-trips on the user's connection; a
# stuck mirror must not pin the pane open forever.
TIMEOUT = 60

# The id→ref probe is local (installed metadata only).
PROBE_TIMEOUT = 15

# The managers whose update carries a changelog we can show
# (upper-case: compared against the upper-cased manager name).
_SUPPORTED = {"APT", "FLATPAK"}


class ChangelogUnavailable(Exception):
    """No changelog can be shown; the message is written for a user."""


def supports(manager) -> bool:
    """True when *manager*'s updates have a changelog to offer."""
    return str(manager or "").upper() in _SUPPORTED


def flatpak_scope_flag(scope):
    """The installation flag for ``flatpak remote-info``, or ``None``.

    ``"user"``/``"system"`` are the scopes the update check reports;
    any other non-empty value is a custom installation name (the
    ``--installation=`` form), and empty means "let flatpak decide".
    """
    scope = str(scope or "").strip()
    if not scope:
        return None
    lowered = scope.lower()
    if lowered in {"user", "system"}:
        return f"--{lowered}"
    return f"--installation={scope}"


def _run(command, timeout):
    """Run *command* and return its stdout, or raise with the reason."""
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={
                **os.environ,
                "LC_ALL": "C",
                # apt changelog pages its output through
                # sensible-pager; a captured pipe must come back as
                # plain text, never as a spawned pager.
                "PAGER": "cat",
                "APT_PAGER": "cat",
            },
        )
    except subprocess.TimeoutExpired:
        raise ChangelogUnavailable(
            "The changelog fetch timed out — the package mirror did "
            "not answer in time."
        ) from None
    except OSError as error:
        raise ChangelogUnavailable(str(error)) from None

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        first_line = detail.splitlines()[0] if detail else ""
        raise ChangelogUnavailable(
            first_line or "The package manager could not fetch a changelog."
        )
    return result.stdout or ""


def _apt_changelog(binary, package_id):
    # -qq: without it apt writes its own acquire progress ("Get:1 …",
    # "Fetched …") into stdout, which would sit in the pane above the
    # changelog text. Quiet mode leaves errors on stderr untouched —
    # verified live: a missing package still exits 100 with its
    # "Unable to locate package" line intact.
    text = _run([binary, "-qq", "changelog", package_id], TIMEOUT)
    return _require_text(text)


def _flatpak_log(binary, package_id, scope, remote, ref=None):
    remote = str(remote or "").strip()
    if not remote:
        raise ChangelogUnavailable(
            "The origin remote of this Flatpak update is unknown, so "
            "its commit log cannot be fetched."
        )

    flag = flatpak_scope_flag(scope)
    # The check may hand over the exact ref; otherwise the id itself
    # may already be one. Anything else must be resolved to the ref
    # this machine actually has installed (an id published on several
    # branches — a runtime, say — is ambiguous on its own).
    target = str(ref or "").strip() or str(package_id).strip()
    if target.startswith("-") or "/" not in target:
        probe = [binary, "info", "--show-ref"]
        if flag:
            probe.append(flag)
        probe.append(str(package_id))
        resolved = _run(probe, PROBE_TIMEOUT).strip()
        if not resolved:
            raise ChangelogUnavailable(
                "Flatpak could not resolve this app to an installed ref."
            )
        target = resolved.splitlines()[-1].strip()

    command = [binary, "remote-info", "--log"]
    if flag:
        command.append(flag)
    command.extend([remote, target])
    return _require_text(_run(command, TIMEOUT))


def _require_text(text):
    text = (text or "").strip()
    if not text:
        raise ChangelogUnavailable(
            "The package manager returned no changelog text for this "
            "update."
        )
    return text


def fetch(manager, package_id, scope=None, remote=None, ref=None) -> str:
    """The changelog text for *package_id*'s pending update.

    ``scope`` is the Flatpak installation (``"user"``/``"system"`` or a
    custom name), ``remote`` its origin remote, and ``ref`` the exact
    ref the update check read from ``remote-ls`` (when known — it
    spares the id→ref probe). Raises :class:`ChangelogUnavailable`
    with a sentence fit for the pane when the manager has no
    changelog, a tool is missing, a command fails or comes back empty.
    """
    manager = str(manager or "").upper()
    package_id = str(package_id or "")

    # argv is a list, so nothing here can reach a shell — but an
    # option-shaped id would still be parsed as an option by apt.
    if not package_id or package_id.startswith("-"):
        raise ChangelogUnavailable(
            f"{package_id or 'this item'} is not a package name this "
            "program may query."
        )

    if manager == "APT":
        binary = shutil.which("apt") or shutil.which("apt-get")
        if not binary:
            raise ChangelogUnavailable(
                "APT is not installed on this system, so its changelog "
                "cannot be fetched."
            )
        return _apt_changelog(binary, package_id)

    if manager == "FLATPAK":
        binary = shutil.which("flatpak")
        if not binary:
            raise ChangelogUnavailable(
                "Flatpak is not installed on this system, so its "
                "commit log cannot be fetched."
            )
        return _flatpak_log(binary, package_id, scope, remote, ref)

    raise ChangelogUnavailable(
        f"{manager or 'This manager'} updates do not carry a "
        "changelog Appector could show."
    )
