"""beets import integration and staging pre-flight.

``beets_import_paths`` resolves the Python environment that owns Beets and
launches it through this package's isolated bridge.

Two non-obvious behaviours kept here:

- The on-disk override yaml is removed on every exit path (success,
  failure, KeyboardInterrupt). Otherwise a leftover override could
  silently affect a manual ``beet`` invocation later.
- ``clear_scan_caches()`` runs after import so post-import path lookups
  see the file move beets just performed (the in-memory listing cache
  would otherwise still point at the empty staging dir).
"""

import codecs
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

from qobuz_librarian import beets_db, disk_support
from qobuz_librarian import config as cfg
from qobuz_librarian.api.auth import detect_disk_full
from qobuz_librarian.completion import (
    ManagedImportEvidence,
    ManagedMapping,
    RecoveryOwner,
)
from qobuz_librarian.file_exclusion import acquire_inode_write_exclusion
from qobuz_librarian.integrations import lyric_fetch
from qobuz_librarian.integrations import staging as staging_mod
from qobuz_librarian.interrupts import run_sigint_deferred
from qobuz_librarian.library import tags as tags_mod
from qobuz_librarian.library.post_import_relocation_db import deleted_from_library
from qobuz_librarian.library.scanner import (
    clear_scan_caches,
    is_library_system_folder,
)
from qobuz_librarian.recovery import (
    decode_recovery_json,
    is_hex64,
    normalise_recovery_owner,
)
from qobuz_librarian.safefile import (
    AT_FDCWD,
    delete_verified,
    fsync_dir,
    named_entry_matches,
    named_entry_missing,
    rename_noreplace,
    write_json,
)
from qobuz_librarian.safefile import identity_record as _ownership_identity
from qobuz_librarian.safefile import stat_identity as _staged_identity
from qobuz_librarian.ui_cli import errors
from qobuz_librarian.ui_cli.ask import ask
from qobuz_librarian.ui_cli.colors import C, fmt
from qobuz_librarian.ui_cli.errors import EXIT_GENERAL, die
from qobuz_librarian.ui_cli.logging import (
    log,
    report_progress,
    vlog,
    wrap_thread_target,
)

_SYSTEM_POPEN = subprocess.Popen
_MANAGED_CARRIER_RETIREMENT_LOCK = threading.RLock()

# Told when the beets import starts and stops. The import runs to its own end,
# so a stop asked for inside that window cannot be honoured; the Web UI uses
# this to withdraw the offer rather than accept a cancel it will ignore.
_import_window_reporter = None


def set_import_window_reporter(fn):
    global _import_window_reporter
    _import_window_reporter = fn


def _report_import_window(active):
    if _import_window_reporter is not None:
        try:
            _import_window_reporter(bool(active))
        except Exception:
            pass


def unsafe_path_template(value: str) -> str:
    """Why a beets path template would write outside the music library, or ""
    when it stays inside. beets joins these to the library folder, and it
    parses almost anything, so nothing else catches an absolute template."""
    value = str(value or "").strip()
    if not value:
        return ""
    parts = value.replace("\\", "/").split("/")
    first = parts[0]
    if (value.startswith(("/", "\\")) or first.startswith("~")
            or (len(first) > 1 and first[1] == ":")):
        return "absolute"
    if any(part == ".." for part in parts):
        return "climbs"
    return ""


def unfinished_path_template(value: str) -> bool:
    """Whether a beets path template has a brace that pairs with nothing or a
    %function with no {arguments}. beets keeps such a part as typed, and the
    rest of the template too after a stray }, so it lands in folder names. A
    plain { is ordinary text to beets."""
    text = str(value or "")
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "$":
            if text[index + 1:index + 2] in ("$", "%", "}", ","):
                index += 2
                continue
            if text[index + 1:index + 2] == "{":
                field = re.match(r"\w*\}", text[index + 2:])
                if not field:
                    return True
                index += 2 + field.end()
                continue
        elif char == "%":
            name = re.match(r"\w+", text[index + 1:])
            if name:
                index += 1 + name.end()
                if text[index:index + 1] != "{":
                    return True
                depth += 1
        elif char == "}":
            if not depth:
                return True
            depth -= 1
        index += 1
    return depth > 0


def _template_components(template):
    """Split a beets path template at the slashes outside function braces."""
    components = []
    current = []
    depth = 0
    index = 0
    while index < len(template):
        char = template[index]
        if char == "$" and template[index + 1:index + 2] in ("$", "%", "}", ","):
            current.append(template[index:index + 2])
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}" and depth:
            depth -= 1
        elif char == "/" and not depth:
            components.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    components.append("".join(current))
    return components


def _template_uses(component, fields):
    unescaped = re.sub(r"\$[$%},]", "", component)
    return any(
        re.search(rf"\$(?:\{{{field}\}}|{field}(?![A-Za-z0-9_]))", unescaped)
        for field in fields
    )


def _effective_path_templates(plugin_config):
    """The album path templates an import runs with: Settings first, then the
    user's config.yaml, keyed like beets' ``paths:``."""
    templates = dict((plugin_config or {}).get("paths") or {})
    for name, template in (("default", cfg.BEETS_PATH_DEFAULT),
                           ("comp", cfg.BEETS_PATH_COMP)):
        if template and not unsafe_path_template(template):
            templates[name] = template
    templates.pop("singleton", None)
    return templates


_DISC_FIELDS = ("disc", "disctitle")


def _disc_folders(components):
    """How many of a template's last folders are disc folders under the album:
    they name the disc and not the album."""
    count = 0
    for component in reversed(components):
        if (
            not _template_uses(component, _DISC_FIELDS)
            or _template_uses(component, ("album",))
        ):
            break
        count += 1
    return count


def _files_albums_apart(template):
    """True when the template's album folder names the album and not a disc:
    an album folder that names a disc, like "Album [Disc 1]", leaves the
    artist's folder as the one its discs share."""
    folders = _template_components(template)[:-1]
    album = folders[:len(folders) - _disc_folders(folders)]
    return any(_template_uses(part, ("album",)) for part in album) and not any(
        _template_uses(part, _DISC_FIELDS) for part in album
    )


def path_templates_give_albums_own_folders(plugin_config):
    """True unless a path template files several albums in one folder."""
    return all(
        _files_albums_apart(template)
        for template in _effective_path_templates(plugin_config).values()
    )


# The Linux values, for Python builds that leave the memfd seal names out of
# fcntl, as some standalone builds do.
_F_ADD_SEALS = getattr(fcntl, "F_ADD_SEALS", 1033)
_F_GET_SEALS = getattr(fcntl, "F_GET_SEALS", 1034)
_REQUIRED_SEALS = (getattr(fcntl, "F_SEAL_SEAL", 0x1)
                   | getattr(fcntl, "F_SEAL_SHRINK", 0x2)
                   | getattr(fcntl, "F_SEAL_GROW", 0x4)
                   | getattr(fcntl, "F_SEAL_WRITE", 0x8))


def _yaml_sq(value):
    """Emit *value* as a safe YAML single-quoted scalar."""
    s = str(value).replace("\r", " ").replace("\n", " ")
    return "'" + s.replace("'", "''") + "'"


def _merge_relative_parts(root, value):
    root = Path(os.path.abspath(os.fspath(root)))
    value = Path(os.path.abspath(os.fspath(value)))
    try:
        relative = value.relative_to(root)
    except ValueError:
        return None
    if not relative.parts or any(part in ("", ".", "..") for part in relative.parts):
        return None
    return tuple(relative.parts)


def _merge_directory_matches(directory_fd, parent_fd, name, expected=None):
    try:
        held = os.fstat(directory_fd)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISDIR(held.st_mode) or not stat.S_ISDIR(named.st_mode):
        return False
    held_identity = _ownership_identity(held)
    if held_identity != _ownership_identity(named):
        return False
    return expected is None or (
        stat.S_ISDIR(expected.st_mode) and held_identity == _ownership_identity(expected)
    )


def _open_exact_merge_dir(parent_fd, name, expected=None):
    child = _open_ownership_dir(name, dir_fd=parent_fd)
    if _merge_directory_matches(child, parent_fd, name, expected):
        return child
    os.close(child)
    raise OSError("split-folder directory changed while it was opened")


def _remove_empty_dir(name, *, dir_fd=None):
    """Remove one folder with a plain rmdir, which refuses one holding anything."""
    try:
        os.rmdir(name, dir_fd=dir_fd)
    except OSError:
        return False
    return True


def _open_merge_chain(root_fd, parts, *, create=False, required_device=None):
    """Open one root-relative directory chain without following symlinks."""
    chain = [os.dup(root_fd)]
    created = [False]
    try:
        for part in parts:
            if required_device is not None and int(os.fstat(chain[-1]).st_dev) != int(
                required_device
            ):
                raise OSError(errno.EXDEV, "directory chain crosses filesystems")
            was_created = False
            try:
                child = _open_exact_merge_dir(chain[-1], part)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o755, dir_fd=chain[-1])
                child = _open_exact_merge_dir(chain[-1], part)
                os.fsync(chain[-1])
                was_created = True
            if required_device is not None and int(os.fstat(child).st_dev) != int(required_device):
                os.close(child)
                raise OSError(errno.EXDEV, "directory chain crosses filesystems")
            chain.append(child)
            created.append(was_created)
        return chain, created
    except BaseException:
        for descriptor in reversed(chain):
            try:
                os.close(descriptor)
            except OSError:
                pass
        raise


def _merge_chain_is_named(chain, names):
    if len(chain) != len(names) + 1:
        return False
    try:
        for index, name in enumerate(names):
            held = os.fstat(chain[index + 1])
            named = os.stat(name, dir_fd=chain[index], follow_symlinks=False)
            if (
                not stat.S_ISDIR(held.st_mode)
                or not stat.S_ISDIR(named.st_mode)
                or (int(held.st_dev), int(held.st_ino)) != (int(named.st_dev), int(named.st_ino))
            ):
                return False
    except OSError:
        return False
    return True


def _merge_absolute_parts(value):
    raw = os.fspath(value)
    if isinstance(raw, bytes):
        raw = os.fsdecode(raw)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise OSError("invalid absolute path")
    absolute = Path(os.path.abspath(raw))
    try:
        relative = absolute.relative_to(Path(os.path.sep))
    except ValueError:
        raise OSError("path has no stable filesystem anchor") from None
    return absolute, tuple(relative.parts)


def _open_absolute_merge_chain(value, *, create=False):
    """Hold every no-follow component from `/` through one directory."""
    _absolute, names = _merge_absolute_parts(value)
    anchor = _open_ownership_dir(os.path.sep)
    try:
        chain, _created = _open_merge_chain(anchor, names, create=create)
    finally:
        os.close(anchor)
    if not _merge_chain_is_named(chain, names):
        for descriptor in reversed(chain):
            os.close(descriptor)
        raise OSError("absolute directory chain changed while it was opened")
    return chain, names


def _under_retry_dir(p):
    """True when p sits under STAGING_DIR/<BEETS_RETRY_DIR>/. Used to skip
    the parked-album quarantine when sweeping or counting staging."""
    try:
        rel = p.relative_to(cfg.STAGING_DIR)
    except ValueError:
        return False
    return rel.parts and rel.parts[0] == cfg.BEETS_RETRY_DIR


def _is_isolated_run_name(name):
    prefix = ".qobuz-run-"
    nonce = name[len(prefix) :] if name.startswith(prefix) else ""
    return len(nonce) == 24 and all(char in "0123456789abcdef" for char in nonce)


def _under_isolated_run(p):
    """True for a per-rip hidden root that bulk staging work must ignore."""
    try:
        first = p.relative_to(cfg.STAGING_DIR).parts[0]
    except (IndexError, ValueError):
        return False
    return _is_isolated_run_name(first)


def _under_kept_run(p):
    """True under a finished --no-import download; only the manual import
    picks it up."""
    try:
        first = p.relative_to(cfg.STAGING_DIR).parts[0]
    except (IndexError, ValueError):
        return False
    return staging_mod.is_kept_staging_run_name(first)


# Finder, Explorer and Synology write these into folders they browse or index,
# and a stopped disk check can leave its own behind.
_SYSTEM_FILE_NAMES = frozenset({".DS_Store", "Thumbs.db", "@eaDir"})


def is_system_file(name):
    return (name in _SYSTEM_FILE_NAMES or name.startswith("._")
            or disk_support.is_probe_name(name))


def staging_leftovers(first_each=False):
    """Files in staging outside the retry folder, run roots and kept
    --no-import downloads, apart from system files: what staging_preflight
    holds downloads back for. With first_each, one file is enough for each
    top-level entry."""

    def counted(path):
        return not (is_system_file(path.name) or _under_retry_dir(path)
                    or _under_isolated_run(path) or _under_kept_run(path))

    found = []
    held = set()
    for parent, dirs, names in os.walk(cfg.STAGING_DIR):
        entry = Path(parent).relative_to(cfg.STAGING_DIR).parts[:1]
        if entry and entry[0] in held:
            dirs[:] = []
            continue
        dirs[:] = [name for name in dirs if counted(Path(parent, name))]
        files = [path for path in (Path(parent, name) for name in names)
                 if counted(path) and path.is_file()]
        if first_each and entry and files:
            held.add(entry[0])
            dirs[:] = []
        found.extend(files)
    return found


def staging_leftover_entries(files=None):
    """Names of the top-level staging entries holding those files."""
    if files is None:
        files = staging_leftovers(first_each=True)
    return sorted({f.relative_to(cfg.STAGING_DIR).parts[0] for f in files})


class StagingNotEmpty(SystemExit):
    """Downloads refused because staging holds files no download is using."""

    def __init__(self, entries):
        super().__init__(EXIT_GENERAL)
        self.entries = list(entries)

    def __str__(self):
        shown = ", ".join(self.entries[:3])
        if len(self.entries) > 3:
            shown += f" and {len(self.entries) - 3} more"
        one = len(self.entries) == 1
        return (f"Staging holds files no download is using: {shown}. "
                f"Downloads will not start until {'it is' if one else 'they are'} "
                "moved out of staging.")


def _beets_progress_album(line, staging_root):
    stripped = line.strip()
    prefix = os.fspath(staging_root).rstrip("/") + "/"
    if not stripped.startswith(prefix):
        return None
    parts = stripped[len(prefix) :].split("/")
    if parts and _is_isolated_run_name(parts[0]):
        parts = parts[1:]
    album = parts[0].split(" (", 1)[0].strip() if parts else ""
    if not album or album in (".", "..") or _is_isolated_run_name(album):
        return "Importing album"
    return album


def _traceback_line(line, before):
    """What part of a Python traceback a line beets printed is, given what
    the line before it was: True for a frame, "error" for the closing line
    naming the error, False outside one."""
    if line.startswith("Traceback (most recent call last)"):
        return True
    if before is True:
        return True if line[:1].isspace() else "error"
    if before == "error" and line.startswith((
            "During handling of the above exception",
            "The above exception was the direct cause")):
        return True
    return False


def _log_beets_output(text, part):
    """Log a line beets printed. A traceback goes to the log file only; the
    failure report names its error in one line."""
    if part:
        log.info(text, extra={"file_only": True})
    else:
        log.info(text)


def _prepare_staging_tags(
    roots=None,
    *,
    managed_bindings=None,
    allow_managed_rewrite=False,
    authority_check=None,
    album_title=None,
    album_tags=None,
):
    """Set aside untagged FLACs and clean the survivors' path tags in a
    single pass, so each file is opened by mutagen once rather than twice.
    ``album_tags`` (from fill_album_tags) overrides the album-level tags.

    Unreadable or untagged files move by exact identity to private staging
    recovery, never to an inferred public pathname. The rest get whitespace
    and quotes trimmed from the tags Beets uses to build library paths.
    Returns the list of original paths that were set aside.

    ``roots`` scopes the scan to those directories; None scans the whole
    STAGING_DIR for the preflight-driven full-batch import.
    """
    moved = []
    if allow_managed_rewrite and managed_bindings is None:
        raise ValueError("managed tag rewrites require exact bindings")
    if authority_check is not None and not callable(authority_check):
        raise ValueError("managed tag rewrite authority check must be callable")
    if authority_check is not None:
        authority_check()
    from mutagen.flac import FLAC

    managed_by_path = None
    refreshed = []
    if managed_bindings is not None:
        managed_by_path = {record["path"]: record for record in managed_bindings}
        if len(managed_by_path) != len(managed_bindings):
            raise ValueError("managed beets bindings are not unique")
    scan_roots = roots if roots else [cfg.STAGING_DIR]
    try:
        flacs = []
        for r in scan_roots:
            flacs.extend(r.rglob("*.flac", case_sensitive=False))
        # Parked albums waiting on a manual retry shouldn't be re-quarantined
        # or re-tag-cleaned on every batch.
        flacs = [f for f in flacs if not _under_retry_dir(f)]
    except OSError:
        return moved
    uncertain_quarantines = 0
    # Beets embeds art only when it may write tags, which the import forbids,
    # so the cover the download saved goes into tracks that lack one here.
    embed_art = getattr(cfg, "ARTWORK", "sidecar") in ("embed", "both")
    pictures = {}
    for f in flacs:
        if authority_check is not None:
            authority_check()
        managed = managed_by_path.get(str(Path(f))) if managed_by_path is not None else None
        if managed_by_path is not None and managed is None:
            raise OSError("managed beets preflight found unbound audio")
        receipt = staging_mod.capture_file(
            f,
            expected=(tuple(managed["identity"]) if managed is not None else None),
        )
        if receipt is None:
            if managed is not None:
                raise OSError("managed beets source changed during preflight")
            continue
        inspection_chain = []
        inspection_fd = None
        try:
            if managed is None:
                tags = FLAC(str(f))
            else:
                inspection_chain, inspection_names = _open_absolute_merge_chain(Path(f).parent)
                inspection_fd = os.open(
                    Path(f).name,
                    os.O_RDONLY
                    | os.O_NOFOLLOW
                    | os.O_NONBLOCK
                    | os.O_CLOEXEC,
                    dir_fd=inspection_chain[-1],
                )
                if _staged_identity(os.fstat(inspection_fd)) != receipt.identity:
                    raise OSError("managed beets source changed before inspection")
                tags = FLAC(f"/proc/self/fd/{inspection_fd}")
                if (
                    _staged_identity(os.fstat(inspection_fd)) != receipt.identity
                    or not _merge_chain_is_named(inspection_chain, inspection_names)
                    or not named_entry_matches(
                        inspection_chain[-1],
                        Path(f).name,
                        inspection_fd,
                        directory=False,
                    )
                ):
                    raise OSError("managed beets source changed during inspection")
        except Exception as exc:
            if managed is not None:
                raise OSError("managed beets source failed tag inspection") from exc
            tags = None
        finally:
            if inspection_fd is not None:
                os.close(inspection_fd)
            for descriptor in reversed(inspection_chain):
                os.close(descriptor)
        aa = al = ""
        if tags is not None:
            aa = (tags.get("albumartist") or tags.get("artist") or [""])[0].strip()
            al = (tags.get("album") or [""])[0].strip()
        if tags is None or not aa or not al:
            if managed is not None:
                raise OSError("managed beets source failed tag preflight")
            try:
                dest = staging_mod.quarantine_file(receipt, ".untagged")
                if dest is not None:
                    moved.append(f)
                    if not dest.durable:
                        uncertain_quarantines += 1
                else:
                    vlog(f"couldn't quarantine {f.name}: it changed")
            except OSError as e:
                vlog(f"couldn't quarantine {f.name}: {e}")
            continue
        changed = False
        if album_title and list(tags.get("album") or []) != [album_title]:
            tags["album"] = [album_title]
            changed = True
        for key, value in (album_tags or {}).items():
            if type(value) is int:
                value = [str(max(value, _tag_number(tags.get("discnumber")) or 1))]
            if (key == "disctotal" and value is not None
                    and _tag_number(tags.get(key)) == _tag_number(value)):
                continue
            if value is None and key in tags:
                del tags[key]
                changed = True
            elif value is not None and list(tags.get(key) or []) != value:
                tags[key] = value
                changed = True
        for key in ("album", "albumartist", "artist", "title"):
            vals = tags.get(key)
            if not vals:
                continue
            cleaned = [tags_mod.clean_qobuz_string(v) for v in vals]
            if cleaned != list(vals):
                tags[key] = cleaned
                changed = True
        if embed_art and not tags.pictures:
            picture = _staged_cover_picture(f, pictures)
            if picture is not None:
                tags.add_picture(picture)
                changed = True
        if changed and managed is not None and not allow_managed_rewrite:
            raise OSError("managed beets source requires a tag-clean rewrite")
        if changed:
            # Mutagen may shift audio frames when a larger comment block no
            # longer fits its padding. Use the shared durable replacement so
            # the staged copy is flushed before the import can move it.
            expected_identity = {
                "device": receipt.identity[0],
                "inode": receipt.identity[1],
                "size": receipt.identity[3],
                "modified_ns": receipt.identity[4],
                "changed_ns": receipt.identity[5],
            }
            try:

                def authorised_commit():
                    if authority_check is not None:
                        authority_check()
                    return True

                if authority_check is not None:
                    authority_check()
                lyric_fetch.save_flac_tags(
                    tags,
                    f,
                    expected_identity=expected_identity,
                    commit_guard=authorised_commit if managed is not None else None,
                )
                if authority_check is not None:
                    authority_check()
            except Exception as e:
                if managed is not None or album_title is not None or album_tags:
                    raise OSError("beets tag-clean rewrite failed") from e
                vlog(f"couldn't rewrite cleaned tags on {f.name}: {e}")
        if managed is not None:
            refreshed_receipt = staging_mod.capture_file(
                f,
                expected=None if changed else receipt.identity,
            )
            if refreshed_receipt is None:
                raise OSError("managed beets source changed during preflight")
            refreshed.append(
                {
                    "slot": managed["slot"],
                    "path": str(refreshed_receipt.path),
                    "identity": list(refreshed_receipt.identity),
                }
            )
    if moved:
        log.info(
            fmt(
                C.YELLOW,
                f"  ⚠  Set aside {errors.plural(len(moved), 'untagged file')} in private "
                "staging recovery.\n"
                "     (each file has its own recovery record; cancelled-rip "
                "leftovers and files needing a manual retag were not deleted).",
            )
        )
        if uncertain_quarantines:
            log.info(
                fmt(
                    C.YELLOW,
                    f"  ⚠  Directory sync could not be confirmed for "
                    f"{errors.plural(uncertain_quarantines, 'recovery file')}; "
                    "each one's private location is still recorded.",
                )
            )
    if managed_by_path is not None:
        for record in managed_by_path.values():
            if Path(record["path"]).suffix.lower() == ".flac":
                continue
            receipt = staging_mod.capture_file(record["path"], expected=tuple(record["identity"]))
            if receipt is None:
                raise OSError("managed beets source changed during preflight")
            refreshed.append(
                {
                    "slot": record["slot"],
                    "path": str(receipt.path),
                    "identity": list(receipt.identity),
                }
            )
        if len(refreshed) != len(managed_by_path):
            raise OSError("managed beets preflight did not bind every source")
        # The scan walks the staging tree in directory order; the caller
        # compares this against the catalogue-ordered bindings, so return the
        # records in the order they were handed in rather than readdir order.
        order = {record["slot"]: index
                 for index, record in enumerate(managed_bindings)}
        refreshed.sort(key=lambda record: order[record["slot"]])
        return tuple(refreshed)
    return moved


def _tag_number(values):
    """The leading number of a tag such as a disc number, "2" or "2/3"."""
    try:
        return int(str((values or [""])[0]).split("/")[0].strip())
    except ValueError:
        return None


# The tags beets reads into an album's entry rather than a track's, by their
# Vorbis comment names.
_ALBUM_TAG_KEYS = (
    "album", "albumartist", "albumartistsort", "date", "year", "originaldate",
    "genre", "compilation", "label", "organization", "catalognumber",
    "barcode", "upc", "releasecountry", "releasetype", "releasestatus",
    "musicbrainz_albumid", "musicbrainz_albumartistid",
    "musicbrainz_releasegroupid",
)


def tracks_sit_flat(album_dir):
    """True when an album folder holds tracks itself rather than only in
    disc folders below it."""
    try:
        return any(
            entry.is_file() and Path(entry.name).suffix.lower() in cfg.AUDIO_EXTS
            and not is_library_system_folder(entry.name)
            for entry in os.scandir(album_dir))
    except OSError:
        return False


def fill_album_tags(album_dir):
    """The album-level tags tracks added to ``album_dir`` need to join its
    album: each tag in _ALBUM_TAG_KEYS its tracks share, as a list of values,
    or None for one none of them carries, and their disc count.

    A track fetched on its own carries its release's bare title, date and a
    disc count of one, so beets would list it as another album. In an album
    kept in disc folders the disc count is a number the track's own disc
    raises, so beets files it into its disc folder; an album kept flat gives
    the count its tracks share. None when the folder's tracks disagree on the
    album or can't be read; an empty dict when it holds none.
    """
    import mutagen

    try:
        tracks = sorted(
            path for path in Path(album_dir).rglob("*")
            if path.suffix.lower() in cfg.AUDIO_EXTS and path.is_file()
            and not is_library_system_folder(path.name))
    except OSError:
        return None
    if not tracks:
        return {}
    values = {key: set() for key in _ALBUM_TAG_KEYS}
    discs = set()
    written = set()
    for path in tracks:
        try:
            parsed = mutagen.File(os.fspath(path), easy=True)
        except Exception:
            return None
        tags = (parsed.tags if parsed is not None else None) or {}
        for key in _ALBUM_TAG_KEYS:
            values[key].add(tuple(str(value) for value in tags.get(key) or ()))
        total = _tag_number(tags.get("disctotal") or tags.get("totaldiscs"))
        written.add(tuple(tags.get("disctotal") or tags.get("totaldiscs") or ()))
        if total is None and "/" in str((tags.get("discnumber") or [""])[0]):
            total = _tag_number([str(tags["discnumber"][0]).split("/")[1]])
        discs.add(total)
    albums = values["album"]
    if len(albums) != 1 or not "".join(next(iter(albums))).strip():
        return None
    found = {}
    for key, seen in values.items():
        if len(seen) == 1:
            found[key] = list(seen.pop()) or None
    if not tracks_sit_flat(album_dir):
        found["disctotal"] = max(total or 1 for total in discs)
    elif len(discs) == 1:
        total = discs.pop()
        shared = written.pop() if len(written) == 1 else ()
        found["disctotal"] = (
            None if total is None else list(shared) or [str(total)])
    return found


def _staged_cover_picture(flac, pictures):
    """The cover streamrip saved for ``flac``'s album, as a FLAC picture.

    It sits beside the tracks, or in the album folder above a disc folder, or
    beside the first disc's tracks once moved there for fetchart.
    """
    from mutagen.flac import Picture

    directory = Path(flac).parent
    places = [directory]
    if re.fullmatch(r"(?i)(disc|cd)\s*\d+", directory.name):
        try:
            places += [directory.parent, *sorted(
                entry for entry in directory.parent.iterdir()
                if entry.is_dir() and entry != directory
            )]
        except OSError:
            pass
    for place in places:
        for stem in ("cover", "folder", "front"):
            for suffix in (".jpg", ".jpeg", ".png"):
                cover = place / f"{stem}{suffix}"
                if cover in pictures:
                    return pictures[cover]
                try:
                    if not cover.is_file():
                        continue
                    data = cover.read_bytes()
                except OSError:
                    continue
                picture = Picture()
                picture.type = 3
                picture.mime = "image/png" if suffix == ".png" else "image/jpeg"
                picture.data = data
                pictures[cover] = picture
                return picture
    return None


def prepare_managed_staging_tags(
    roots,
    bindings,
    *,
    authority_check,
    album_title=None,
):
    """Clean exact staged path tags before managed Beets carrier creation."""
    if not callable(authority_check):
        raise ValueError("managed tag rewrite requires an authority check")
    return _prepare_staging_tags(
        roots,
        managed_bindings=bindings,
        allow_managed_rewrite=True,
        authority_check=authority_check,
        album_title=album_title,
    )


_OWNERSHIP_PLUGIN = "qobuz_ownership"
_ART_GUARD_PLUGIN = "qobuz_art_guard"
# The art guard's path template function that keeps only the file name of
# what it wraps, dropping any disc folders.
_FILE_NAME_FUNCTION = "qobuz_file_name"
_OWNERSHIP_FD_ENV = "QOBUZ_LIBRARIAN_OWNERSHIP_FD"
_OWNERSHIP_NONCE_ENV = "QOBUZ_LIBRARIAN_OWNERSHIP_NONCE"
_OWNERSHIP_SOURCE_ROOTS_ENV = "QOBUZ_LIBRARIAN_OWNERSHIP_SOURCE_ROOTS"
_OWNERSHIP_MODE_ENV = "QOBUZ_LIBRARIAN_OWNERSHIP_MODE"
_OWNERSHIP_ENV_KEYS = (
    _OWNERSHIP_FD_ENV,
    _OWNERSHIP_NONCE_ENV,
    _OWNERSHIP_SOURCE_ROOTS_ENV,
    _OWNERSHIP_MODE_ENV,
)
_MANAGED_OWNERSHIP_MODE = "managed-v3"
_MANAGED_SNAPSHOT_VERSION = 3
_OWNERSHIP_MAX_SOURCE_ROOTS = 16
_OWNERSHIP_MAX_BYTES = 64 * 1024 * 1024
_OWNERSHIP_MARKER = ".qobuz-librarian-owner"
_OWNERSHIP_IDENTITY_FIELDS = (
    "device",
    "inode",
    "size",
    "modified_ns",
    "changed_ns",
)


@dataclass(frozen=True)
class ManagedBeetsImportResult:
    kind: str
    carrier: dict | None
    evidence: dict | None = None
    spawned: bool = False
    reservation: dict | None = None
    replaced_entries: dict | None = None
    disk_full: bool = False
    permission_denied: str | None = None


def _valid_ownership_identity(value):
    return isinstance(value, dict) and all(
        type(value.get(field)) is int for field in _OWNERSHIP_IDENTITY_FIELDS
    )


def _valid_staged_identity(value):
    return (
        isinstance(value, list)
        and len(value) == 6
        and all(type(part) is int and part >= 0 for part in value)
    )


def _valid_managed_ownership_identity(value):
    return (
        type(value) is dict
        and set(value) == set(_OWNERSHIP_IDENTITY_FIELDS)
        and all(
            type(value[field]) is int and value[field] >= 0 for field in _OWNERSHIP_IDENTITY_FIELDS
        )
    )


def _canonical_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"),
                      sort_keys=True).encode("ascii")


def _managed_payload_hash(payload):
    unsigned = dict(payload)
    unsigned.pop("hash", None)
    encoded = _canonical_bytes(unsigned)
    return hashlib.sha256(encoded).hexdigest()


def _valid_managed_binding(value):
    return (
        type(value) is dict
        and set(value) == {"slot", "path", "identity"}
        and isinstance(value.get("slot"), str)
        and 0 < len(value["slot"]) <= 256
        and "\x00" not in value["slot"]
        and isinstance(value.get("path"), str)
        and bool(value["path"])
        and "\x00" not in value["path"]
        and os.path.isabs(value["path"])
        and _valid_staged_identity(value.get("identity"))
    )


def _normalise_managed_roots(album_dirs):
    try:
        values = tuple(album_dirs)
    except Exception:
        return None
    if not 0 < len(values) <= _OWNERSHIP_MAX_SOURCE_ROOTS:
        return None
    roots = []
    for value in values:
        try:
            raw = os.fspath(value)
            if isinstance(raw, bytes):
                raw = os.fsdecode(raw)
        except (TypeError, UnicodeError, ValueError):
            return None
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            return None
        root = Path(os.path.abspath(raw))
        if root == root.parent:
            return None
        roots.append(root)
    for index, root in enumerate(roots):
        for other in roots[:index]:
            if root == other or root in other.parents or other in root.parents:
                return None
    return tuple(roots)


def _normalise_managed_bindings(bindings, roots):
    if not isinstance(bindings, (list, tuple)) or not bindings:
        raise ValueError("managed beets bindings are unavailable")
    records = []
    slots = set()
    paths = set()
    nodes = set()
    for value in bindings:
        if not _valid_managed_binding(value):
            raise ValueError("managed beets binding is malformed")
        frozen = tuple(value["identity"])
        receipt = staging_mod.capture_file(value["path"], expected=frozen)
        if receipt is None or receipt.identity != frozen:
            raise OSError("managed beets source changed")
        record = {
            "slot": value["slot"],
            "path": str(receipt.path),
            "identity": list(receipt.identity),
        }
        node = tuple(record["identity"][:2])
        if record["slot"] in slots or record["path"] in paths or node in nodes:
            raise ValueError("managed beets bindings are not unique")
        slots.add(record["slot"])
        paths.add(record["path"])
        nodes.add(node)
        records.append(record)

    audio = {}
    for root in roots:
        tree = staging_mod.capture_tree(root)
        if tree is None:
            raise OSError("managed beets source tree changed")
        for relative, identity in tree.files:
            path = tree.path / relative
            if path.suffix.lower() not in cfg.AUDIO_EXTS:
                continue
            absolute = str(path)
            if absolute in audio:
                raise ValueError("managed beets roots overlap")
            audio[absolute] = identity
    expected = {record["path"]: tuple(record["identity"]) for record in records}
    if audio != expected:
        raise OSError("managed beets sources are incomplete or unbound")
    return tuple(records)


def _valid_managed_cleanup_record(value):
    return (
        type(value) is dict
        and set(value)
        == {
            "relative",
            "temporary_relative",
            "directory",
            "marker",
        }
        and _ownership_relative_parts(value.get("relative")) is not None
        and _ownership_relative_parts(value.get("temporary_relative")) is not None
        and _valid_managed_ownership_identity(value.get("directory"))
        and (value.get("marker") is None or _valid_managed_ownership_identity(value.get("marker")))
    )


def _valid_managed_mapping(value):
    return (
        type(value) is dict
        and set(value) == {"slot", "source", "destination"}
        and isinstance(value.get("slot"), str)
        and _valid_managed_binding(
            {
                "slot": value.get("slot"),
                **(value.get("source") if type(value.get("source")) is dict else {}),
            }
        )
        and type(value.get("source")) is dict
        and set(value["source"]) == {"path", "identity"}
        and type(value.get("destination")) is dict
        and set(value["destination"]) == {"path", "identity"}
        and _ownership_relative_parts(value["destination"].get("path")) is not None
        and _valid_managed_ownership_identity(value["destination"].get("identity"))
    )


def _valid_managed_moves(value):
    """Where an unsealed snapshot says Beets is about to file each track."""
    if type(value.get("moves")) is not list or value.get("sealed") is not False:
        return False
    slots = {item["slot"] for item in value["intent"]}
    named = set()
    for move in value["moves"]:
        if (
            type(move) is not dict
            or set(move) != {"slot", "path"}
            or move["slot"] not in slots
            or move["slot"] in named
            or _ownership_relative_parts(move["path"]) is None
        ):
            return False
        named.add(move["slot"])
    return True


def _valid_managed_snapshot(value):
    fields = {
        "version",
        "generation",
        "previous_hash",
        "hash",
        "nonce",
        "owner",
        "root",
        "root_identity",
        "sealed",
        "intent",
        "mappings",
        "cleanup_directories",
    }
    try:
        owner = normalise_recovery_owner(value.get("owner"))
    except (AttributeError, ValueError):
        return False
    return (
        type(value) is dict
        and set(value) in (
            fields, fields | {"replaced_entries"}, fields | {"moves"})
        and ("replaced_entries" not in value or (
            value.get("generation") in (0, 1)
            and _beets_snapshot_from_record(value["replaced_entries"]) is not None
        ))
        and value.get("version") == _MANAGED_SNAPSHOT_VERSION
        and type(value.get("version")) is int
        and type(value.get("generation")) is int
        and value["generation"] >= 0
        and (
            value.get("previous_hash") is None
            or is_hex64(value.get("previous_hash"))
        )
        and is_hex64(value.get("hash"))
        and value["hash"] == _managed_payload_hash(value)
        and is_hex64(value.get("nonce"))
        and owner is not None
        and value["owner"] == owner
        and isinstance(value.get("root"), str)
        and "\x00" not in value["root"]
        and os.path.isabs(value["root"])
        and os.path.abspath(value["root"]) == value["root"]
        and _valid_managed_ownership_identity(value.get("root_identity"))
        and type(value.get("sealed")) is bool
        and isinstance(value.get("intent"), list)
        and bool(value["intent"])
        and all(_valid_managed_binding(item) for item in value["intent"])
        and ("moves" not in value or _valid_managed_moves(value))
        and isinstance(value.get("mappings"), list)
        and all(_valid_managed_mapping(item) for item in value["mappings"])
        and isinstance(value.get("cleanup_directories"), list)
        and all(_valid_managed_cleanup_record(item) for item in value["cleanup_directories"])
    )


def _ownership_relative_parts(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    raw = os.fsencode(value)
    if os.path.isabs(raw):
        return None
    parts = raw.split(os.fsencode(os.sep))
    if len(parts) > 32 or any(part in (b"", b".", b"..") or b"\x00" in part for part in parts):
        return None
    return parts


def _open_ownership_dir(path, *, dir_fd=None):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC
    return os.open(path, flags, dir_fd=dir_fd)


def _ownership_marker_token(nonce, relative):
    return hashlib.sha256(nonce.encode("ascii") + b"\0" + os.fsencode(relative)).hexdigest()


def _write_managed_snapshot(descriptor, payload):
    payload = dict(payload)
    payload["hash"] = _managed_payload_hash(payload)
    encoded = (
        _canonical_bytes(payload)
        + b"\n"
    )
    current_size = os.fstat(descriptor).st_size
    if current_size + len(encoded) > _OWNERSHIP_MAX_BYTES:
        raise OSError("managed beets evidence is too large")
    try:
        offset = 0
        while offset < len(encoded):
            written = os.pwrite(descriptor, encoded[offset:], current_size + offset)
            if written <= 0:
                raise OSError("managed beets evidence write failed")
            offset += written
        os.fsync(descriptor)
    except BaseException:
        # A line that did not reach the disk whole is taken back, so the
        # next one follows the last that did.
        try:
            os.ftruncate(descriptor, current_size)
            os.fsync(descriptor)
        except OSError:
            pass
        raise
    return payload["hash"]


def _managed_carrier_reference(capture):
    return {
        "version": 2,
        "path": str(capture["path"]),
        "device": capture["device"],
        "inode": capture["inode"],
        "parent_device": capture["parent_device"],
        "parent_inode": capture["parent_inode"],
        "nonce": capture["nonce"],
        "owner": dict(capture["owner"]),
    }


def _managed_carrier_reservation(capture):
    return {
        "version": 1,
        "path": str(capture["path"]),
        "parent_device": capture["parent_device"],
        "parent_inode": capture["parent_inode"],
        "nonce": capture["nonce"],
        "owner": dict(capture["owner"]),
    }


def _prepare_managed_override(capture, plugin_config, *, album_folder=None):
    """Create a sealed anonymous config that cannot survive this process."""
    required = (
        "memfd_create",
        "MFD_CLOEXEC",
        "MFD_ALLOW_SEALING",
    )
    if any(not hasattr(os, name) for name in required):
        raise OSError("anonymous managed Beets configuration is unavailable")
    if any(not hasattr(fcntl, name) for name in ("F_GETFD", "FD_CLOEXEC")):
        raise OSError("sealed managed Beets configuration is unavailable")

    base_flags = os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING
    descriptor = None
    try:
        try:
            descriptor = os.memfd_create(
                "qobuz-managed-beets-config",
                flags=base_flags | 0x0008,  # Linux MFD_NOEXEC_SEAL.
            )
        except OSError as exc:
            if exc.errno != errno.EINVAL:
                raise
            descriptor = os.memfd_create(
                "qobuz-managed-beets-config",
                flags=base_flags,
            )
        if descriptor < 3:
            raise OSError("managed Beets configuration requires standard descriptors")
        payload = _build_import_override_yaml(
            plugin_config,
            ownership_enabled=True,
            album_folder=album_folder,
            compilation=_staged_compilation(
                Path(record["path"]) for record in capture.get("intent") or ()
            ),
        ).encode("utf-8")
        offset = 0
        while offset < len(payload):
            written = os.pwrite(descriptor, payload[offset:], offset)
            if written <= 0:
                raise OSError("managed Beets configuration write failed")
            offset += written
        os.fchmod(descriptor, 0o400)
        if os.pread(descriptor, len(payload) + 1, 0) != payload:
            raise OSError("managed Beets configuration changed while writing")
        seals = _REQUIRED_SEALS
        fcntl.fcntl(descriptor, _F_ADD_SEALS, seals)
        held = os.fstat(descriptor)
        actual_seals = fcntl.fcntl(descriptor, _F_GET_SEALS)
        if (
            not stat.S_ISREG(held.st_mode)
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o400
            or held.st_size != len(payload)
            or actual_seals & seals != seals
            or fcntl.fcntl(descriptor, fcntl.F_GETFD) & fcntl.FD_CLOEXEC != fcntl.FD_CLOEXEC
            or os.pread(descriptor, len(payload) + 1, 0) != payload
        ):
            raise OSError("managed Beets configuration could not be sealed")
        override_path = Path(f"/proc/self/fd/{descriptor}")
        capture["_override_fd"] = descriptor
        return override_path
    except BaseException:
        if capture.get("_override_fd") == descriptor:
            capture["_override_fd"] = None
        if descriptor is not None:
            os.close(descriptor)
        raise


def _managed_parent_namespace_matches(capture):
    """Prove the held carrier parent still has its complete absolute name."""
    try:
        chain = capture["_parent_chain"]
        names = capture["_parent_names"]
        if (
            not isinstance(chain, (list, tuple))
            or not chain
            or not isinstance(names, tuple)
            or len(chain) != len(names) + 1
        ):
            return False
        _parent, expected_names = _merge_absolute_parts(capture["parent"])
        parent_stat = os.fstat(chain[-1])
        return (
            names == expected_names
            and int(parent_stat.st_dev) == capture["parent_device"]
            and int(parent_stat.st_ino) == capture["parent_inode"]
            and _merge_chain_is_named(chain, names)
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def _managed_carrier_namespace_matches(capture):
    """Prove the held carrier still has its complete public absolute name."""
    try:
        carrier = Path(os.path.abspath(os.fspath(capture["path"])))
        manifest = capture["_file"]
        return (
            carrier.parent == Path(capture["parent"])
            and _managed_parent_namespace_matches(capture)
            and named_entry_matches(
                capture["_parent_chain"][-1],
                carrier.name,
                manifest.fileno(),
                directory=False,
            )
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def _managed_root_namespace_matches(capture):
    """Prove the held library root still has its complete absolute name."""
    try:
        chain = capture["_root_chain"]
        names = capture["_root_names"]
        if (
            not isinstance(chain, (list, tuple))
            or not chain
            or not isinstance(names, tuple)
            or len(chain) != len(names) + 1
        ):
            return False
        root, expected_names = _merge_absolute_parts(capture["root"])
        held = os.fstat(chain[-1])
        return (
            root == Path(capture["root"])
            and names == expected_names
            and stat.S_ISDIR(held.st_mode)
            and int(held.st_dev) == capture["root_identity"]["device"]
            and int(held.st_ino) == capture["root_identity"]["inode"]
            and _merge_chain_is_named(chain, names)
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def _managed_destination_matches(root, root_identity, destination):
    chain = []
    leaf_fd = None
    try:
        chain, root_names = _open_absolute_merge_chain(root)
        held_root = os.fstat(chain[-1])
        if (
            not stat.S_ISDIR(held_root.st_mode)
            or int(held_root.st_dev) != root_identity["device"]
            or int(held_root.st_ino) != root_identity["inode"]
        ):
            return False
        parts = _ownership_relative_parts(destination["path"])
        if not parts:
            return False
        for part in parts[:-1]:
            chain.append(_open_ownership_dir(part, dir_fd=chain[-1]))
        leaf_fd = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=chain[-1],
        )
        held = os.fstat(leaf_fd)
        expected = destination["identity"]
        return (
            stat.S_ISREG(held.st_mode)
            and _ownership_identity(held) == expected
            and _merge_chain_is_named(chain, (*root_names, *parts[:-1]))
            and named_entry_matches(chain[-1], parts[-1], leaf_fd, directory=False)
        )
    except (OSError, TypeError, ValueError):
        return False
    finally:
        if leaf_fd is not None:
            try:
                os.close(leaf_fd)
            except OSError:
                pass
        for descriptor in reversed(chain):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _managed_album_directory_identity(root, root_identity, relative):
    chain = []
    try:
        chain, root_names = _open_absolute_merge_chain(root)
        held_root = os.fstat(chain[-1])
        if (
            not stat.S_ISDIR(held_root.st_mode)
            or int(held_root.st_dev) != root_identity["device"]
            or int(held_root.st_ino) != root_identity["inode"]
        ):
            return None
        parts = _ownership_relative_parts(relative)
        if not parts:
            return None
        for part in parts:
            chain.append(_open_ownership_dir(part, dir_fd=chain[-1]))
        held = os.fstat(chain[-1])
        if not stat.S_ISDIR(held.st_mode) or not _merge_chain_is_named(
            chain, (*root_names, *parts)
        ):
            return None
        identity = _ownership_identity(held)
        return tuple(identity[field] for field in _OWNERSHIP_IDENTITY_FIELDS)
    except (OSError, TypeError, ValueError):
        return None
    finally:
        for descriptor in reversed(chain):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _managed_catalogue_album(connection, destinations, root, *, replaced_entries=None,
                              allow_overlap=False):
    """Identify the one album with one row for every managed destination."""
    item_columns = {row[1] for row in connection.execute("PRAGMA table_info(items)")}
    album_columns = {row[1] for row in connection.execute("PRAGMA table_info(albums)")}
    if not {"id", "path", "album_id"}.issubset(item_columns) or "id" not in album_columns:
        return None
    destinations = frozenset(destinations)
    if not destinations or any(
        type(destination) is not str or not destination
        for destination in destinations
    ):
        return None
    root_path = os.path.abspath(root)
    ignored = (_captured_beets_item_ids(connection, replaced_entries)
               if replaced_entries is not None else frozenset())
    destination_counts = {}
    album_paths = {}
    # A library imported in place elsewhere keeps rows outside the music
    # folder. They can't be a destination, only a reason to distrust an album
    # that also holds one.
    outside_albums = set()
    for item_id, raw, album_id in connection.execute("SELECT id, path, album_id FROM items"):
        if item_id in ignored:
            continue
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            return None
        absolute = os.path.abspath(
            raw if os.path.isabs(raw) else os.path.join(root_path, raw)
        )
        try:
            relative = Path(absolute).relative_to(root_path).as_posix()
        except ValueError:
            outside_albums.add(album_id)
            continue
        valid_album_id = type(album_id) is int and album_id > 0
        if relative in destinations and not valid_album_id:
            return None
        if valid_album_id:
            album_paths.setdefault(album_id, []).append(relative)
            if relative in destinations:
                counts = destination_counts.setdefault(album_id, {})
                counts[relative] = counts.get(relative, 0) + 1
    if any(
        count > 1
        for counts in destination_counts.values()
        for count in counts.values()
    ):
        return None
    if not allow_overlap and any(
            sum(counts.get(path, 0) for counts in destination_counts.values()) != 1
            for path in destinations):
        return None
    candidates = [
        album_id
        for album_id, counts in destination_counts.items()
        if set(counts) == destinations
        and all(count == 1 for count in counts.values())
    ]
    if len(candidates) != 1 or candidates[0] in outside_albums:
        return None
    album_id = candidates[0]
    album_rows = connection.execute(
        "SELECT id FROM albums WHERE id = ?", (album_id,)
    ).fetchall()
    if album_rows != [(album_id,)]:
        return None
    paths = album_paths.get(album_id)
    if not paths or len(paths) != len(set(paths)):
        return None
    return album_id, tuple(paths)


def _managed_album_boundary(destinations, root, root_identity, *, replaced_entries=None):
    """Bind imported destinations to one live Beets album directory."""

    def inspect(connection):
        root_path = os.path.abspath(root)
        catalogue_album = _managed_catalogue_album(
            connection, destinations, root_path, replaced_entries=replaced_entries,
        )
        if catalogue_album is None:
            return None
        _album_id, paths = catalogue_album
        # The album folder is wherever the user's path template put this
        # album's tracks: their deepest shared folder, so disc folders of
        # any name below it stay inside it. A template that names the
        # disc in the album's own folder takes the standard import.
        album_path = os.path.commonpath(
            [os.path.dirname(relative) for relative in paths]
        )
        if album_path in ("", "."):
            return None
        album_identity = _managed_album_directory_identity(root_path, root_identity, album_path)
        if album_identity is None:
            return None
        return album_path, album_identity

    database = beets_db.path()
    if database is None:
        return None
    try:
        return beets_db.read(database, inspect)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


def _managed_database_matches(destinations, root, *, replaced_entries=None):
    database = beets_db.path()
    if database is None:
        return False
    try:
        return bool(
            beets_db.read(
                database,
                lambda connection: _managed_catalogue_album(
                    connection, destinations, root, replaced_entries=replaced_entries,
                )
                is not None,
            )
        )
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def _read_managed_ownership_evidence(capture):
    if not isinstance(capture, dict):
        return None
    manifest = capture.get("_file")
    try:
        descriptor = manifest.fileno()
        held = os.fstat(descriptor)
        if not _managed_carrier_namespace_matches(capture) or not _managed_root_namespace_matches(
            capture
        ):
            return None
        if (
            not stat.S_ISREG(held.st_mode)
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o600
            or int(held.st_dev) != capture.get("device")
            or int(held.st_ino) != capture.get("inode")
            or held.st_size <= 0
            or held.st_size > _OWNERSHIP_MAX_BYTES
        ):
            return None
        raw = os.pread(descriptor, held.st_size + 1, 0)
        if len(raw) != held.st_size or not raw.endswith(b"\n"):
            return None
        lines = raw.splitlines()
        if not lines or len(lines) > 10_000 or any(not line for line in lines):
            return None
        snapshots = [decode_recovery_json(line, max_bytes=_OWNERSHIP_MAX_BYTES) for line in lines]
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    if not all(_valid_managed_snapshot(item) for item in snapshots):
        return None
    for line, snapshot in zip(lines, snapshots):
        canonical = _canonical_bytes(snapshot)
        if line != canonical:
            return None
    first = snapshots[0]
    if (
        first["generation"] != 0
        or first["previous_hash"] is not None
        or first["sealed"] is not False
        or first["mappings"]
        or first["cleanup_directories"]
        or first["nonce"] != capture.get("nonce")
        or first["owner"] != capture.get("owner")
        or first["root"] != capture.get("root")
        or first["root_identity"] != capture.get("root_identity")
        or first["intent"] != capture.get("intent")
        or first.get("replaced_entries") != capture.get("replaced_entries")
    ):
        return None
    intent_slots = set()
    intent_paths = set()
    intent_nodes = set()
    for binding in first["intent"]:
        node = tuple(binding["identity"][:2])
        if (
            binding["slot"] in intent_slots
            or binding["path"] in intent_paths
            or node in intent_nodes
        ):
            return None
        intent_slots.add(binding["slot"])
        intent_paths.add(binding["path"])
        intent_nodes.add(node)
    declarations = {item["slot"]: item for item in first["intent"]}
    previous = None
    prior_mappings = {}
    for generation, snapshot in enumerate(snapshots):
        if (
            snapshot["generation"] != generation
            or snapshot["previous_hash"] != previous
            or snapshot["nonce"] != first["nonce"]
            or snapshot["owner"] != first["owner"]
            or snapshot["root"] != first["root"]
            or snapshot["root_identity"] != first["root_identity"]
            or snapshot["intent"] != first["intent"]
            or (generation == 1 and "replaced_entries" in snapshot
                and snapshot["replaced_entries"]
                != first.get("replaced_entries"))
            or (snapshot["sealed"] and snapshot is not snapshots[-1])
        ):
            return None
        current_mappings = {}
        destination_paths = set()
        destination_nodes = set()
        for mapping in snapshot["mappings"]:
            destination = mapping["destination"]
            node = (
                destination["identity"]["device"],
                destination["identity"]["inode"],
            )
            if (
                mapping["slot"] in current_mappings
                or destination["path"] in destination_paths
                or node in destination_nodes
                or declarations.get(mapping["slot"])
                != {
                    "slot": mapping["slot"],
                    **mapping["source"],
                }
            ):
                return None
            current_mappings[mapping["slot"]] = mapping
            destination_paths.add(destination["path"])
            destination_nodes.add(node)
        cleanup_paths = set()
        temporary_paths = set()
        cleanup_nodes = set()
        for record in snapshot["cleanup_directories"]:
            node = (
                record["directory"]["device"],
                record["directory"]["inode"],
            )
            if (
                record["relative"] == record["temporary_relative"]
                or record["relative"] in cleanup_paths
                or record["temporary_relative"] in temporary_paths
                or node in cleanup_nodes
            ):
                return None
            cleanup_paths.add(record["relative"])
            temporary_paths.add(record["temporary_relative"])
            cleanup_nodes.add(node)
        if any(current_mappings.get(slot) != mapping for slot, mapping in prior_mappings.items()):
            return None
        prior_mappings = current_mappings
        previous = snapshot["hash"]
    final = snapshots[-1]
    if final["sealed"] is not True:
        return None
    mapping_slots = set()
    destinations = set()
    destination_nodes = set()
    for mapping in final["mappings"]:
        destination = mapping["destination"]
        node = (
            destination["identity"]["device"],
            destination["identity"]["inode"],
        )
        if (
            mapping["slot"] in mapping_slots
            or destination["path"] in destinations
            or node in destination_nodes
            or declarations.get(mapping["slot"])
            != {
                "slot": mapping["slot"],
                **mapping["source"],
            }
            or not _managed_destination_matches(final["root"], final["root_identity"], destination)
        ):
            return None
        mapping_slots.add(mapping["slot"])
        destinations.add(destination["path"])
        destination_nodes.add(node)
    if mapping_slots != intent_slots or len(final["mappings"]) != len(first["intent"]):
        return None
    for source in first["intent"]:
        try:
            os.stat(source["path"], follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        return None
    replaced = (_beets_snapshot_from_record(first["replaced_entries"])
                if "replaced_entries" in first else None)
    if not _managed_database_matches(destinations, final["root"], replaced_entries=replaced):
        return None
    return (
        final
        if (
            _managed_carrier_namespace_matches(capture) and _managed_root_namespace_matches(capture)
        )
        else None
    )


def _managed_completion_from_snapshot(carrier, evidence, *, replaced_entries=None):
    try:
        if (
            type(carrier) is not dict
            or type(evidence) is not dict
            or not _valid_managed_snapshot(evidence)
            or evidence.get("sealed") is not True
            or set(carrier)
            != {
                "version",
                "path",
                "device",
                "inode",
                "parent_device",
                "parent_inode",
                "nonce",
                "owner",
            }
            or carrier["version"] != 2
            or type(carrier["version"]) is not int
            or not isinstance(carrier["path"], str)
            or not os.path.isabs(carrier["path"])
            or os.path.abspath(carrier["path"]) != carrier["path"]
            or any(
                type(carrier[field]) is not int or carrier[field] < 0
                for field in (
                    "device",
                    "inode",
                    "parent_device",
                    "parent_inode",
                )
            )
            or carrier["nonce"] != evidence["nonce"]
            or carrier["owner"] != evidence["owner"]
            or Path(carrier["path"]).name != f".qobuz-managed-beets-{carrier['nonce']}.jsonl"
        ):
            return None
        owner = normalise_recovery_owner(evidence["owner"])
        if owner is None:
            return None
        root_identity = evidence["root_identity"]
        immutable_owner = RecoveryOwner(
            operation_id=owner["operation_id"],
            item_id=owner["item_id"],
        )
        mappings = []
        slots = set()
        source_paths = set()
        source_nodes = set()
        destination_paths = set()
        destination_nodes = set()
        declarations = {binding["slot"]: binding for binding in evidence["intent"]}
        if len(declarations) != len(evidence["intent"]):
            return None
        for value in evidence["mappings"]:
            source = value["source"]
            destination = value["destination"]
            source_identity = tuple(source["identity"])
            destination_identity = destination["identity"]
            destination_node = (
                destination_identity["device"],
                destination_identity["inode"],
            )
            if (
                value["slot"] in slots
                or source["path"] in source_paths
                or source_identity[:2] in source_nodes
                or destination["path"] in destination_paths
                or destination_node in destination_nodes
                or declarations.get(value["slot"])
                != {
                    "slot": value["slot"],
                    **source,
                }
            ):
                return None
            slots.add(value["slot"])
            source_paths.add(source["path"])
            source_nodes.add(source_identity[:2])
            destination_paths.add(destination["path"])
            destination_nodes.add(destination_node)
            mappings.append(
                ManagedMapping(
                    slot=value["slot"],
                    source_path=source["path"],
                    source_identity=source_identity,
                    destination_path=destination["path"],
                    destination_identity=(
                        destination_identity["device"],
                        destination_identity["inode"],
                        destination_identity["size"],
                        destination_identity["modified_ns"],
                        destination_identity["changed_ns"],
                    ),
                )
            )
        if slots != set(declarations):
            return None
        album_boundary = _managed_album_boundary(
            destination_paths,
            evidence["root"],
            root_identity,
            replaced_entries=replaced_entries,
        )
        if album_boundary is None:
            return None
        album_path, album_identity = album_boundary
        return ManagedImportEvidence(
            owner=immutable_owner,
            library_root=evidence["root"],
            library_root_identity=(
                root_identity["device"],
                root_identity["inode"],
                root_identity["size"],
                root_identity["modified_ns"],
                root_identity["changed_ns"],
            ),
            album_path=album_path,
            album_identity=album_identity,
            manifest_hash=evidence["hash"],
            mappings=tuple(mappings),
        )
    except (KeyError, TypeError, ValueError):
        return None


def managed_completion_evidence(result):
    """Copy one accepted sealed managed result into immutable proof input."""
    if (
        type(result) is not ManagedBeetsImportResult
        or result.kind != "ok"
        or result.spawned is not True
    ):
        return None
    replaced = (_beets_snapshot_from_record(result.replaced_entries)
                if result.replaced_entries is not None else None)
    if result.replaced_entries is not None and replaced is None:
        return None
    return _managed_completion_from_snapshot(
        result.carrier, result.evidence, replaced_entries=replaced,
    )


class ManagedEvidenceUnavailable(OSError):
    """A persisted managed import cannot provide live completion authority."""


class ManagedCarrierInspectionOutcome(str, Enum):
    SEALED = "sealed"
    UNSEALED_ORIGIN = "unsealed_origin"
    UNSEALED_ACTIVITY = "unsealed_activity"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ManagedCarrierInspectionResult:
    outcome: ManagedCarrierInspectionOutcome
    manifest_hash: str | None = None
    snapshot: dict | None = None


class ManagedReservationInspectionOutcome(str, Enum):
    ABSENT = "absent"
    ORIGIN = "origin"
    ACTIVITY = "activity"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ManagedReservationInspectionResult:
    outcome: ManagedReservationInspectionOutcome
    carrier: dict | None = None
    manifest_hash: str | None = None


class ManagedCarrierRetirementOutcome(str, Enum):
    RETIRED = "retired"
    ALREADY_ABSENT = "already_absent"
    REFUSED = "refused"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class ManagedCarrierRetirementResult:
    outcome: ManagedCarrierRetirementOutcome
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class _ManagedCarrierHistory:
    final_snapshot: dict
    generation_count: int
    intent_slots: frozenset
    mapped_slots: frozenset


def _managed_carrier_stat(manifest):
    value = os.fstat(manifest.fileno())
    return (
        int(value.st_dev),
        int(value.st_ino),
        int(value.st_mode),
        int(value.st_uid),
        int(value.st_nlink),
        int(value.st_size),
        int(value.st_mtime_ns),
        int(value.st_ctime_ns),
    )


def _close_managed_descriptor(descriptor):
    os.close(descriptor)


def _open_managed_carrier_file(parent_fd, name):

    def opener(_path, flags):
        return os.open(
            name,
            flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )

    return open(name, "rb", buffering=0, opener=opener)


def _whole_managed_lines(raw):
    """The carrier's lines up to the last newline. A stop part way through
    an append leaves the start of one more line, which is dropped; the
    history is what was written whole before it."""
    whole, newline, torn = raw.rpartition(b"\n")
    if torn and (not torn.startswith(b"{") or not torn.isascii()):
        return []
    return (whole + newline).splitlines()


def _managed_carrier_history(
    manifest,
    *,
    parent_fd,
    name,
    reference,
    expected_owner,
):
    """Validate canonical history without consulting mutable landings."""
    try:
        descriptor = manifest.fileno()
        before = _managed_carrier_stat(manifest)
        if (
            not stat.S_ISREG(before[2])
            or before[3] != os.geteuid()
            or stat.S_IMODE(before[2]) != 0o600
            or before[4] != 1
            or before[0] != reference["device"]
            or before[1] != reference["inode"]
            or before[5] <= 0
            or before[5] > _OWNERSHIP_MAX_BYTES
            or not named_entry_matches(parent_fd, name, descriptor, directory=False)
        ):
            return None
        raw = os.pread(descriptor, before[5] + 1, 0)
        after = _managed_carrier_stat(manifest)
        if before != after or len(raw) != before[5]:
            return None
        lines = _whole_managed_lines(raw)
        if not lines or len(lines) > 10_000 or any(not line for line in lines):
            return None
        snapshots = [decode_recovery_json(line, max_bytes=_OWNERSHIP_MAX_BYTES) for line in lines]
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    if not all(_valid_managed_snapshot(snapshot) for snapshot in snapshots):
        return None
    for line, snapshot in zip(lines, snapshots):
        canonical = _canonical_bytes(snapshot)
        if line != canonical:
            return None
    first = snapshots[0]
    if (
        first["generation"] != 0
        or first["previous_hash"] is not None
        or first["sealed"] is not False
        or first["mappings"]
        or first["cleanup_directories"]
        or first["nonce"] != reference["nonce"]
        or first["owner"] != expected_owner
    ):
        return None
    intent_slots = set()
    intent_paths = set()
    intent_nodes = set()
    for binding in first["intent"]:
        node = tuple(binding["identity"][:2])
        if (
            binding["slot"] in intent_slots
            or binding["path"] in intent_paths
            or node in intent_nodes
        ):
            return None
        intent_slots.add(binding["slot"])
        intent_paths.add(binding["path"])
        intent_nodes.add(node)
    declarations = {item["slot"]: item for item in first["intent"]}
    previous_hash = None
    previous_mappings = {}
    for generation, snapshot in enumerate(snapshots):
        if (
            snapshot["generation"] != generation
            or snapshot["version"] != first["version"]
            or snapshot["previous_hash"] != previous_hash
            or snapshot["nonce"] != first["nonce"]
            or snapshot["owner"] != first["owner"]
            or snapshot["root"] != first["root"]
            or snapshot["root_identity"] != first["root_identity"]
            or snapshot["intent"] != first["intent"]
            or snapshot["sealed"]
            and snapshot is not snapshots[-1]
            or (generation == 1 and "replaced_entries" in snapshot
                and snapshot["replaced_entries"]
                != first.get("replaced_entries"))
        ):
            return None
        current_mappings = {}
        destination_paths = set()
        destination_nodes = set()
        for mapping in snapshot["mappings"]:
            destination = mapping["destination"]
            node = (
                destination["identity"]["device"],
                destination["identity"]["inode"],
            )
            if (
                mapping["slot"] in current_mappings
                or destination["path"] in destination_paths
                or node in destination_nodes
                or declarations.get(mapping["slot"])
                != {
                    "slot": mapping["slot"],
                    **mapping["source"],
                }
            ):
                return None
            current_mappings[mapping["slot"]] = mapping
            destination_paths.add(destination["path"])
            destination_nodes.add(node)
        cleanup_paths = set()
        temporary_paths = set()
        cleanup_nodes = set()
        for record in snapshot["cleanup_directories"]:
            node = (
                record["directory"]["device"],
                record["directory"]["inode"],
            )
            if (
                record["relative"] == record["temporary_relative"]
                or record["relative"] in cleanup_paths
                or record["temporary_relative"] in temporary_paths
                or node in cleanup_nodes
            ):
                return None
            cleanup_paths.add(record["relative"])
            temporary_paths.add(record["temporary_relative"])
            cleanup_nodes.add(node)
        if any(
            current_mappings.get(slot) != mapping for slot, mapping in previous_mappings.items()
        ):
            return None
        previous_mappings = current_mappings
        previous_hash = snapshot["hash"]
    if len(snapshots) > 1:
        launch = snapshots[1]
        if launch["sealed"] is not False or launch["mappings"] or launch["cleanup_directories"]:
            return None
    return _ManagedCarrierHistory(
        final_snapshot=snapshots[-1],
        generation_count=len(snapshots),
        intent_slots=frozenset(intent_slots),
        mapped_slots=frozenset(previous_mappings),
    )


def _managed_retirement_history(
    manifest,
    *,
    parent_fd,
    name,
    reference,
    expected_owner,
    expected_manifest_hash,
):
    history = _managed_carrier_history(
        manifest,
        parent_fd=parent_fd,
        name=name,
        reference=reference,
        expected_owner=expected_owner,
    )
    if history is None:
        return None
    final = history.final_snapshot
    if (
        final["sealed"] is not True
        or final["hash"] != expected_manifest_hash
        or history.mapped_slots != history.intent_slots
        or len(final["mappings"]) != len(final["intent"])
    ):
        return None
    return final


def _managed_prelaunch_retirement_history(
    manifest,
    *,
    parent_fd,
    name,
    reference,
    expected_owner,
    expected_manifest_hash,
):
    history = _managed_carrier_history(
        manifest,
        parent_fd=parent_fd,
        name=name,
        reference=reference,
        expected_owner=expected_owner,
    )
    if history is None:
        return None
    final = history.final_snapshot
    if final["hash"] != expected_manifest_hash:
        return None
    if final["sealed"] is True:
        # Settled on the user's word after Beets finished: what it filed
        # stays in the library.
        if (
            history.mapped_slots != history.intent_slots
            or len(final["mappings"]) != len(final["intent"])
        ):
            return None
        return final
    if (
        final["sealed"] is not False
        or final["mappings"]
        or history.mapped_slots
    ):
        return None
    return final


def _managed_carrier_parameters(carrier_reference, expected_owner):
    if type(expected_owner) is RecoveryOwner:
        expected_owner = expected_owner.to_record()
    try:
        expected_owner = normalise_recovery_owner(expected_owner)
    except ValueError:
        expected_owner = None
    reference_fields = {
        "version",
        "path",
        "device",
        "inode",
        "parent_device",
        "parent_inode",
        "nonce",
        "owner",
    }
    if (
        expected_owner is None
        or type(carrier_reference) is not dict
        or set(carrier_reference) != reference_fields
        or type(carrier_reference.get("version")) is not int
        or carrier_reference["version"] != 2
        or any(
            type(carrier_reference.get(field)) is not int or carrier_reference[field] < 0
            for field in (
                "device",
                "inode",
                "parent_device",
                "parent_inode",
            )
        )
        or not is_hex64(carrier_reference.get("nonce"))
    ):
        return None
    try:
        reference_owner = normalise_recovery_owner(carrier_reference.get("owner"))
    except ValueError:
        return None
    if reference_owner != expected_owner:
        return None
    raw_path = carrier_reference.get("path")
    if (
        not isinstance(raw_path, str)
        or not os.path.isabs(raw_path)
        or os.path.abspath(raw_path) != raw_path
    ):
        return None
    carrier_path = Path(raw_path)
    try:
        configured_database = os.fspath(cfg.BEETS_DB_PATH)
        if not configured_database:
            return None
        database = Path(os.path.abspath(configured_database))
    except (OSError, TypeError, ValueError):
        return None
    parent = database.parent
    if (
        carrier_path.parent != parent
        or not carrier_path.name.startswith(".qobuz-managed-beets-")
        or not carrier_path.name.endswith(".jsonl")
        or len(carrier_path.name) <= len(".qobuz-managed-beets-.jsonl")
    ):
        return None
    if carrier_path.name != f".qobuz-managed-beets-{carrier_reference['nonce']}.jsonl":
        return None
    return (
        {**carrier_reference, "owner": dict(reference_owner)},
        dict(expected_owner),
        carrier_path,
        parent,
    )


def _managed_reservation_parameters(reservation, expected_owner):
    if type(expected_owner) is RecoveryOwner:
        expected_owner = expected_owner.to_record()
    try:
        expected_owner = normalise_recovery_owner(expected_owner)
        reference_owner = normalise_recovery_owner(reservation.get("owner"))
        database = Path(os.path.abspath(os.fspath(cfg.BEETS_DB_PATH)))
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    fields = {
        "version",
        "path",
        "parent_device",
        "parent_inode",
        "nonce",
        "owner",
    }
    if (
        expected_owner is None
        or type(reservation) is not dict
        or set(reservation) != fields
        or type(reservation.get("version")) is not int
        or reservation["version"] != 1
        or any(
            type(reservation.get(field)) is not int or reservation[field] < 0
            for field in ("parent_device", "parent_inode")
        )
        or not is_hex64(reservation.get("nonce"))
        or reference_owner != expected_owner
    ):
        return None
    parent = database.parent
    path = parent / f".qobuz-managed-beets-{reservation['nonce']}.jsonl"
    if reservation.get("path") != str(path):
        return None
    return (
        {**reservation, "owner": dict(reference_owner)},
        dict(expected_owner),
        path,
        parent,
    )


def _managed_retirement_parameters(
    carrier_reference,
    expected_owner,
    expected_manifest_hash,
    quarantine_name,
):
    parameters = _managed_carrier_parameters(carrier_reference, expected_owner)
    if (
        parameters is None
        or not is_hex64(expected_manifest_hash)
    ):
        return None
    prefix = ".qobuz-retire-managed-beets-"
    if (
        not isinstance(quarantine_name, str)
        or not quarantine_name.startswith(prefix)
        or len(quarantine_name) != len(prefix) + 64
        or any(value not in "0123456789abcdef" for value in quarantine_name[len(prefix) :])
    ):
        return None
    return parameters


def _inspect_managed_carrier_with_interrupts_deferred(
    carrier_reference,
    expected_owner,
):
    unavailable = ManagedCarrierInspectionResult(ManagedCarrierInspectionOutcome.UNAVAILABLE)
    parameters = _managed_carrier_parameters(carrier_reference, expected_owner)
    if parameters is None:
        return unavailable
    reference, owner, carrier_path, parent = parameters
    parent_chain = []
    parent_names = ()
    carrier = None
    exclusion = None
    caught = None

    def finish_cleanup():
        error = None

        def remember(exc):
            nonlocal error
            error = _prefer_managed_cleanup_error(error, exc)

        nonlocal exclusion
        current_exclusion = exclusion
        exclusion = None
        if current_exclusion is not None:
            try:
                current_exclusion.close()
            except BaseException as exc:
                remember(exc)
        nonlocal carrier
        current_carrier = carrier
        carrier = None
        if current_carrier is not None:
            try:
                current_carrier.close()
            except BaseException as exc:
                remember(exc)
        for descriptor in reversed(parent_chain):
            try:
                _close_managed_descriptor(descriptor)
            except BaseException as exc:
                remember(exc)
        parent_chain.clear()
        return error

    try:
        parent_chain, parent_names = _open_absolute_merge_chain(parent)
        parent_stat = os.fstat(parent_chain[-1])
        if (
            int(parent_stat.st_dev) != reference["parent_device"]
            or int(parent_stat.st_ino) != reference["parent_inode"]
        ):
            return unavailable
        carrier = _open_managed_carrier_file(parent_chain[-1], carrier_path.name)
        exclusion = acquire_inode_write_exclusion(carrier.fileno())
        if exclusion is None or not exclusion.intact():
            return unavailable
        history = _managed_carrier_history(
            carrier,
            parent_fd=parent_chain[-1],
            name=carrier_path.name,
            reference=reference,
            expected_owner=owner,
        )
        if history is None or not exclusion.intact():
            return unavailable
        final = history.final_snapshot
        if final["sealed"] is True:
            if history.mapped_slots != history.intent_slots or len(final["mappings"]) != len(
                final["intent"]
            ):
                return unavailable
            outcome = ManagedCarrierInspectionOutcome.SEALED
        elif history.generation_count == 1:
            outcome = ManagedCarrierInspectionOutcome.UNSEALED_ORIGIN
        else:
            outcome = ManagedCarrierInspectionOutcome.UNSEALED_ACTIVITY
        held = os.fstat(carrier.fileno())
        if (
            not exclusion.intact()
            or not _merge_chain_is_named(parent_chain, parent_names)
            or int(held.st_dev) != reference["device"]
            or int(held.st_ino) != reference["inode"]
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o600
            or held.st_nlink != 1
            or not named_entry_matches(
                parent_chain[-1], carrier_path.name, carrier.fileno(), directory=False
            )
        ):
            return unavailable
        return ManagedCarrierInspectionResult(outcome, final["hash"], final)
    except (OSError, TypeError, ValueError):
        return unavailable
    except BaseException as exc:
        caught = exc
        raise
    finally:
        try:
            cleanup_error = _run_managed_sigint_deferred(finish_cleanup)
        except BaseException as exc:
            cleanup_error = exc
        if cleanup_error is not None:
            if caught is None:
                raise cleanup_error.with_traceback(cleanup_error.__traceback__)
            if not isinstance(cleanup_error, Exception):
                cleanup_error.add_note(f"managed carrier inspection also failed: {caught}")
                raise cleanup_error.with_traceback(cleanup_error.__traceback__)
            caught.add_note(f"managed carrier cleanup also failed: {cleanup_error}")


def inspect_managed_carrier(carrier_reference, expected_owner):
    """Classify one exact carrier without changing persisted state."""
    with _MANAGED_CARRIER_RETIREMENT_LOCK:
        return _run_managed_sigint_deferred(
            lambda: _inspect_managed_carrier_with_interrupts_deferred(
                carrier_reference, expected_owner
            )
        )


def _inspect_managed_reservation_with_interrupts_deferred(reservation, expected_owner):
    unavailable = ManagedReservationInspectionResult(
        ManagedReservationInspectionOutcome.UNAVAILABLE
    )
    parameters = _managed_reservation_parameters(reservation, expected_owner)
    if parameters is None:
        return unavailable
    reservation, owner, carrier_path, parent = parameters
    parent_chain = []
    carrier = None
    try:
        parent_chain, parent_names = _open_absolute_merge_chain(parent)
        parent_stat = os.fstat(parent_chain[-1])
        if (
            int(parent_stat.st_dev) != reservation["parent_device"]
            or int(parent_stat.st_ino) != reservation["parent_inode"]
            or not _merge_chain_is_named(parent_chain, parent_names)
        ):
            return unavailable
        try:
            carrier = _open_managed_carrier_file(parent_chain[-1], carrier_path.name)
        except FileNotFoundError:
            quarantine_name = f".qobuz-retire-managed-beets-{reservation['nonce']}"
            if _merge_chain_is_named(parent_chain, parent_names) and named_entry_missing(
                parent_chain[-1], quarantine_name
            ):
                return ManagedReservationInspectionResult(
                    ManagedReservationInspectionOutcome.ABSENT
                )
            return unavailable
        held = os.fstat(carrier.fileno())
        if (
            not stat.S_ISREG(held.st_mode)
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o600
            or held.st_nlink != 1
            or not _merge_chain_is_named(parent_chain, parent_names)
            or not named_entry_matches(
                parent_chain[-1], carrier_path.name, carrier.fileno(), directory=False
            )
        ):
            return unavailable
        reference = {
            "version": 2,
            "path": str(carrier_path),
            "device": int(held.st_dev),
            "inode": int(held.st_ino),
            "parent_device": reservation["parent_device"],
            "parent_inode": reservation["parent_inode"],
            "nonce": reservation["nonce"],
            "owner": dict(owner),
        }
    except (OSError, TypeError, ValueError):
        return unavailable
    finally:
        if carrier is not None:
            carrier.close()
        for descriptor in reversed(parent_chain):
            os.close(descriptor)

    inspected = inspect_managed_carrier(reference, owner)
    if inspected.outcome is ManagedCarrierInspectionOutcome.UNSEALED_ORIGIN:
        outcome = ManagedReservationInspectionOutcome.ORIGIN
    elif inspected.outcome in {
        ManagedCarrierInspectionOutcome.UNSEALED_ACTIVITY,
        ManagedCarrierInspectionOutcome.SEALED,
    }:
        outcome = ManagedReservationInspectionOutcome.ACTIVITY
    else:
        return unavailable
    return ManagedReservationInspectionResult(
        outcome,
        reference,
        inspected.manifest_hash,
    )


def inspect_managed_reservation(reservation, expected_owner):
    """Classify the exact reserved carrier name without adopting neighbours."""
    with _MANAGED_CARRIER_RETIREMENT_LOCK:
        try:
            return _run_managed_sigint_deferred(
                lambda: _inspect_managed_reservation_with_interrupts_deferred(
                    reservation, expected_owner
                )
            )
        except (OSError, TypeError, ValueError):
            return ManagedReservationInspectionResult(
                ManagedReservationInspectionOutcome.UNAVAILABLE
            )


def _remove_unwritten_managed_carrier(reservation, expected_owner):
    parameters = _managed_reservation_parameters(reservation, expected_owner)
    if parameters is None:
        return False
    reservation, _owner, carrier_path, parent = parameters
    parent_chain = []
    carrier = None
    try:
        parent_chain, parent_names = _open_absolute_merge_chain(parent)
        parent_stat = os.fstat(parent_chain[-1])
        if (
            int(parent_stat.st_dev) != reservation["parent_device"]
            or int(parent_stat.st_ino) != reservation["parent_inode"]
            or not _merge_chain_is_named(parent_chain, parent_names)
        ):
            return False
        carrier = _open_managed_carrier_file(parent_chain[-1], carrier_path.name)
        held = os.fstat(carrier.fileno())
        if (
            not stat.S_ISREG(held.st_mode)
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o600
            or held.st_nlink != 1
            or held.st_size > _OWNERSHIP_MAX_BYTES
        ):
            return False
        raw = os.pread(carrier.fileno(), held.st_size + 1, 0)
        if (
            len(raw) != held.st_size
            or b"\n" in raw
            or raw and not (raw.startswith(b"{") and raw.isascii())
            or os.fstat(carrier.fileno()).st_size != held.st_size
            or not named_entry_matches(
                parent_chain[-1], carrier_path.name, carrier.fileno(), directory=False
            )
        ):
            return False
        os.unlink(carrier_path.name, dir_fd=parent_chain[-1])
        os.fsync(parent_chain[-1])
        return True
    except (OSError, TypeError, ValueError):
        return False
    finally:
        if carrier is not None:
            carrier.close()
        for descriptor in reversed(parent_chain):
            os.close(descriptor)


def remove_unwritten_managed_carrier(reservation, expected_owner):
    """Remove the reserved carrier a stop left before its first line was
    whole: empty, or the start of one line. Beets cannot have started from
    it. True once it is gone."""
    with _MANAGED_CARRIER_RETIREMENT_LOCK:
        return _run_managed_sigint_deferred(
            lambda: _remove_unwritten_managed_carrier(reservation, expected_owner)
        )


def _retire_managed_carrier(
    carrier_reference,
    expected_owner,
    expected_manifest_hash,
    quarantine_name,
    *,
    prelaunch=False,
):
    """Unlink one settled carrier once it is proved to be the recorded one.

    Earlier versions moved the carrier into the quarantine folder first, so a
    stop could leave it there or leave that folder empty; both finish here."""
    parameters = _managed_retirement_parameters(
        carrier_reference,
        expected_owner,
        expected_manifest_hash,
        quarantine_name,
    )
    if parameters is None:
        return ManagedCarrierRetirementResult(
            ManagedCarrierRetirementOutcome.REFUSED,
            "managed carrier retirement input is malformed",
        )
    reference, owner, carrier_path, parent = parameters
    validator = _managed_prelaunch_retirement_history if prelaunch else _managed_retirement_history
    legacy_name = "carrier.jsonl"
    parent_chain = []
    legacy_fd = None
    opened = []

    def refused(reason):
        return ManagedCarrierRetirementResult(ManagedCarrierRetirementOutcome.REFUSED, reason)

    try:
        parent_chain, parent_names = _open_absolute_merge_chain(parent)
        parent_fd = parent_chain[-1]
        held = os.fstat(parent_fd)
        if (int(held.st_dev), int(held.st_ino)) != (
            reference["parent_device"],
            reference["parent_inode"],
        ):
            return refused("managed carrier parent changed")
        try:
            legacy_fd = _open_exact_merge_dir(parent_fd, quarantine_name)
        except FileNotFoundError:
            pass
        if legacy_fd is not None and not set(os.listdir(legacy_fd)) <= {legacy_name}:
            return refused("managed carrier quarantine holds other files")
        found = []
        for directory, name in ((parent_fd, carrier_path.name), (legacy_fd, legacy_name)):
            if directory is None:
                continue
            try:
                carrier = _open_managed_carrier_file(directory, name)
            except FileNotFoundError:
                continue
            opened.append(carrier)
            found.append((directory, name, carrier))
        if len(found) > 1:
            return refused("managed carrier is at both names")
        if not found:
            if legacy_fd is not None:
                os.rmdir(quarantine_name, dir_fd=parent_fd)
                try:
                    os.fsync(parent_fd)
                except OSError:
                    return ManagedCarrierRetirementResult(
                        ManagedCarrierRetirementOutcome.UNCERTAIN,
                        "managed carrier quarantine removal could not be committed",
                    )
            return ManagedCarrierRetirementResult(ManagedCarrierRetirementOutcome.ALREADY_ABSENT)
        directory, name, carrier = found[0]
        before = _managed_carrier_stat(carrier)
        history = validator(
            carrier,
            parent_fd=directory,
            name=name,
            reference=reference,
            expected_owner=owner,
            expected_manifest_hash=expected_manifest_hash,
        )
        if history is None:
            return refused("managed carrier history changed")
        if (
            _managed_carrier_stat(carrier) != before
            or not named_entry_matches(directory, name, carrier.fileno(), directory=False)
            or not _merge_chain_is_named(parent_chain, parent_names)
        ):
            return refused("managed carrier changed since it was checked")
        os.unlink(name, dir_fd=directory)
        try:
            if legacy_fd is not None:
                os.rmdir(quarantine_name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except OSError:
            return ManagedCarrierRetirementResult(
                ManagedCarrierRetirementOutcome.UNCERTAIN,
                "managed carrier unlink could not be committed",
            )
        return ManagedCarrierRetirementResult(ManagedCarrierRetirementOutcome.RETIRED)
    except (OSError, TypeError, ValueError):
        return refused("managed carrier retirement could not be opened")
    finally:
        for carrier in opened:
            carrier.close()
        if legacy_fd is not None:
            os.close(legacy_fd)
        for descriptor in reversed(parent_chain):
            os.close(descriptor)


def retire_managed_carrier(
    carrier_reference,
    expected_owner,
    expected_manifest_hash,
    quarantine_name,
):
    """Retire one exact sealed carrier, retaining ambiguity for recovery."""
    with _MANAGED_CARRIER_RETIREMENT_LOCK:
        return _retire_managed_carrier(
            carrier_reference,
            expected_owner,
            expected_manifest_hash,
            quarantine_name,
        )


def clear_stopped_import_folders(snapshot):
    """Take back what a stopped managed import left in the library besides
    tracks: folders it made that stayed empty, and its marker in the ones
    that hold tracks. True once none of either is left."""
    root_fd = None
    try:
        records = snapshot["cleanup_directories"]
        nonce = snapshot["nonce"]
        root_identity = snapshot["root_identity"]
        root_fd = _open_ownership_dir(cfg.MUSIC_ROOT)
        held = os.fstat(root_fd)
        if (
            int(held.st_dev) != root_identity["device"]
            or int(held.st_ino) != root_identity["inode"]
        ):
            return False
        _reclaim_ownership_directories(root_fd, records, nonce)
        _strip_ownership_markers(root_fd, records, nonce)
        for record in records:
            parts = _ownership_relative_parts(record["relative"])
            temporary = _ownership_relative_parts(record["temporary_relative"])
            if not parts or not temporary:
                return False
            try:
                parent_fd = _open_ownership_parent(root_fd, parts)
            except FileNotFoundError:
                continue
            try:
                if not named_entry_missing(parent_fd, temporary[-1]):
                    return False
                try:
                    directory_fd = _open_ownership_dir(parts[-1], dir_fd=parent_fd)
                except FileNotFoundError:
                    continue
                try:
                    if _read_ownership_marker(
                        directory_fd,
                        _ownership_marker_token(nonce, record["relative"]),
                    ):
                        return False
                finally:
                    os.close(directory_fd)
            finally:
                os.close(parent_fd)
        return True
    except (KeyError, OSError, TypeError, ValueError):
        return False
    finally:
        if root_fd is not None:
            os.close(root_fd)


def moved_import_tracks(snapshot):
    """(staged path, library path) for each track a stopped import moved
    into the library, as far as its record can tell."""
    planned = {move["slot"]: move["path"] for move in snapshot.get("moves", ())}
    moved = []
    for record in snapshot["intent"]:
        relative = planned.get(record["slot"])
        if relative is None or os.path.lexists(record["path"]):
            continue
        path = Path(snapshot["root"]) / relative
        if path.is_file() and not path.is_symlink():
            moved.append((record["path"], path))
    return moved


def remove_stopped_import_partials(snapshot):
    """Remove the partial copies a stopped import left of the tracks still
    staged, beside where it was filing them."""
    planned = {move["slot"]: move["path"] for move in snapshot.get("moves", ())}
    staged = [record for record in snapshot["intent"]
              if os.path.lexists(record["path"])]
    remove_partial_copies(
        {os.path.dirname(record["path"]) for record in staged},
        {(Path(snapshot["root"]) / planned[record["slot"]]).parent
         for record in staged if record["slot"] in planned})


def refile_moved_beets_rows(moved):
    """Point the rows of tracks a stopped import moved at the library.

    Beets saves a track's new path only after its file has moved, so a stop
    in between leaves the row on staging. Returns how many of ``moved`` Beets
    then lists in the library.
    """
    database = beets_db.path()
    if not moved or database is None or not database.is_file():
        return 0
    try:
        root = _catalogue_item_path(Path(cfg.MUSIC_ROOT) / "placeholder").parent
        with beets_db.transaction(database) as connection:
            rows = {}
            for item_id, raw_path in connection.execute("SELECT id, path FROM items"):
                try:
                    path = _catalogue_item_path(raw_path, allow_external=True)
                except (OSError, TypeError, ValueError):
                    continue
                rows.setdefault(path, []).append(item_id)
            listed = 0
            for staged, path in moved:
                ids = rows.get(Path(staged), ())
                if len(ids) == 1:
                    connection.execute(
                        "UPDATE items SET path = ? WHERE id = ?",
                        (os.fsencode(path.relative_to(root)), ids[0]))
                    listed += 1
                elif not ids and path in rows:
                    listed += 1
            return listed
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        log.info(fmt(
            C.YELLOW,
            f"  ⚠  Couldn't point Beets at the tracks it had moved ({exc}).",
        ))
        return 0


def managed_sources_untouched(snapshot):
    """True when a started import moved no file: nothing mapped, no folder of
    its own left behind, and every declared source still where it was. Beets
    may still have added rows for those sources."""
    try:
        return (
            snapshot["sealed"] is False
            and not snapshot["mappings"]
            and not snapshot["cleanup_directories"]
            and all(
                staging_mod.capture_file(
                    record["path"], expected=tuple(record["identity"])
                )
                is not None
                for record in snapshot["intent"]
            )
        )
    except (KeyError, TypeError, ValueError):
        return False


def retire_prelaunch_managed_carrier(
    carrier_reference,
    expected_owner,
    expected_manifest_hash,
):
    """Retire an exact carrier whose settlement the user already decided.

    The settlement is only begun for a carrier from before launch, one whose
    import moved no file and whose rows were dropped, one whose stopped
    import was cleared out of the library's way, or a sealed one whose files
    the user chose to keep; the hash binds it to that inspected state.
    """
    try:
        nonce = carrier_reference["nonce"]
    except (KeyError, TypeError):
        nonce = None
    quarantine_name = f".qobuz-retire-managed-beets-{nonce}" if isinstance(nonce, str) else ""
    with _MANAGED_CARRIER_RETIREMENT_LOCK:
        return _retire_managed_carrier(
            carrier_reference,
            expected_owner,
            expected_manifest_hash,
            quarantine_name,
            prelaunch=True,
        )


def _prefer_managed_cleanup_error(current, candidate):
    if candidate is None:
        return current
    if current is None or (isinstance(current, Exception) and not isinstance(candidate, Exception)):
        return candidate
    return current


def _run_managed_sigint_deferred(callback):
    """Run one raw-descriptor ownership handoff before delivering Ctrl-C."""
    return run_sigint_deferred(
        callback, unavailable=ManagedEvidenceUnavailable,
        detail="interrupt-safe managed completion access is unavailable")


class _ManagedEvidenceLifetime:
    """One-shot owner for every resource held by a restart proof."""

    def __init__(
        self,
        *,
        capture,
        root_chain,
        parent_chain,
    ):
        self.capture = capture
        self.root_chain = root_chain
        self.parent_chain = parent_chain
        self.closed = False

    def close(self):
        if self.closed:
            return None
        error = None

        def remember(exc):
            nonlocal error
            error = _prefer_managed_cleanup_error(error, exc)

        carrier = self.capture.get("_file")
        self.capture["_file"] = None
        if carrier is not None:
            try:
                carrier.close()
            except BaseException as exc:
                remember(exc)

        descriptors = tuple(reversed(self.root_chain))
        self.root_chain.clear()
        for descriptor in descriptors:
            try:
                _close_managed_descriptor(descriptor)
            except BaseException as exc:
                remember(exc)

        descriptors = tuple(reversed(self.parent_chain))
        self.parent_chain.clear()
        for descriptor in descriptors:
            try:
                _close_managed_descriptor(descriptor)
            except BaseException as exc:
                remember(exc)

        # Ownership is retired before every potentially interruptible close.
        # A real POSIX close may have succeeded before delivering an async
        # exception, so retrying the same raw fd could close an unrelated,
        # subsequently reused descriptor.
        self.closed = True
        return error


def _finalize_managed_evidence_lifetime(lifetime):
    try:
        _run_managed_sigint_deferred(lifetime.close)
    except Exception:
        pass


class ManagedEvidenceLease:
    """Keep restart evidence and its filesystem anchors live."""

    def __init__(
        self,
        *,
        carrier,
        capture,
        root_chain,
        parent_chain,
    ):
        self._carrier = carrier
        self._capture = capture
        self._root_chain = root_chain
        self._parent_chain = parent_chain
        lifetime = _ManagedEvidenceLifetime(
            capture=capture,
            root_chain=root_chain,
            parent_chain=parent_chain,
        )
        self._lifetime = lifetime
        self._finalizer = weakref.finalize(self, _finalize_managed_evidence_lifetime, lifetime)
        self._closed = False
        self._closing = False
        self._failed = False
        self._evidence = None

    @property
    def evidence(self):
        if self._closed or self._closing or self._failed or self._evidence is None:
            raise ManagedEvidenceUnavailable("managed completion evidence is not available")
        return self._evidence

    def revalidate(self):
        """Repeat the full carrier, destination, database, and album proof."""
        if self._closed or self._closing or self._failed:
            raise ManagedEvidenceUnavailable("managed completion evidence lease is unavailable")
        try:
            return self._revalidate_once()
        except BaseException:
            self._failed = True
            raise

    def _revalidate_once(self):
        before = _managed_carrier_stat(self._capture["_file"])
        if before[4] != 1:
            raise ManagedEvidenceUnavailable("managed completion carrier has another public link")
        snapshot = _read_managed_ownership_evidence(self._capture)
        if snapshot is None:
            raise ManagedEvidenceUnavailable(
                "managed completion evidence changed while it was read"
            )
        evidence = _managed_completion_from_snapshot(
            self._carrier,
            snapshot,
            replaced_entries=_beets_snapshot_from_record(
                self._capture["replaced_entries"])
                if "replaced_entries" in self._capture else None,
        )
        after = _managed_carrier_stat(self._capture["_file"])
        if before != after:
            raise ManagedEvidenceUnavailable(
                "managed completion evidence changed while it was verified"
            )
        if evidence is None:
            raise ManagedEvidenceUnavailable("managed completion evidence could not be verified")
        if self._evidence is not None and evidence != self._evidence:
            raise ManagedEvidenceUnavailable("managed completion evidence changed during recovery")
        self._evidence = evidence
        return evidence

    def close(self):
        if self._closed:
            return
        # Revoke authority before the potentially interruptible cleanup call.
        # The lifetime remains finalised if control leaves here.
        self._closing = True
        error = None
        try:
            error = _run_managed_sigint_deferred(self._lifetime.close)
        finally:
            self._closed = self._lifetime.closed
            if self._closed and self._finalizer.alive:
                self._finalizer.detach()
        if error is not None:
            raise error.with_traceback(error.__traceback__)


def _open_managed_evidence_lease_with_interrupts_deferred(carrier_reference, expected_owner):
    parent_chain = []
    root_chain = []
    carrier_file = None
    lease = None
    try:
        if type(expected_owner) is RecoveryOwner:
            expected_owner = expected_owner.to_record()
        expected_owner = normalise_recovery_owner(expected_owner)
        if (
            expected_owner is None
            or type(carrier_reference) is not dict
            or set(carrier_reference)
            != {
                "version",
                "path",
                "device",
                "inode",
                "parent_device",
                "parent_inode",
                "nonce",
                "owner",
            }
            or type(carrier_reference.get("version")) is not int
            or carrier_reference["version"] != 2
            or any(
                type(carrier_reference.get(field)) is not int or carrier_reference[field] < 0
                for field in (
                    "device",
                    "inode",
                    "parent_device",
                    "parent_inode",
                )
            )
            or not is_hex64(carrier_reference.get("nonce"))
            or normalise_recovery_owner(carrier_reference.get("owner")) != expected_owner
        ):
            raise ManagedEvidenceUnavailable("managed completion carrier reference is malformed")

        raw_path = carrier_reference.get("path")
        if (
            not isinstance(raw_path, str)
            or not os.path.isabs(raw_path)
            or os.path.abspath(raw_path) != raw_path
        ):
            raise ManagedEvidenceUnavailable("managed completion carrier path is malformed")
        carrier_path = Path(raw_path)
        database = Path(os.path.abspath(os.fspath(cfg.BEETS_DB_PATH)))
        parent = database.parent
        if (
            carrier_path.parent != parent
            or not carrier_path.name.startswith(".qobuz-managed-beets-")
            or not carrier_path.name.endswith(".jsonl")
            or len(carrier_path.name) <= len(".qobuz-managed-beets-.jsonl")
        ):
            raise ManagedEvidenceUnavailable(
                "managed completion carrier is outside its private namespace"
            )
        if carrier_path.name != f".qobuz-managed-beets-{carrier_reference['nonce']}.jsonl":
            raise ManagedEvidenceUnavailable("managed completion carrier name is malformed")

        parent_chain, parent_names = _open_absolute_merge_chain(parent)
        parent_stat = os.fstat(parent_chain[-1])
        if (
            int(parent_stat.st_dev) != carrier_reference["parent_device"]
            or int(parent_stat.st_ino) != carrier_reference["parent_inode"]
        ):
            raise ManagedEvidenceUnavailable("managed completion carrier parent changed")
        carrier_file = _open_managed_carrier_file(parent_chain[-1], carrier_path.name)
        held_before = os.fstat(carrier_file.fileno())
        if (
            not stat.S_ISREG(held_before.st_mode)
            or held_before.st_uid != os.geteuid()
            or stat.S_IMODE(held_before.st_mode) != 0o600
            or held_before.st_nlink != 1
            or int(held_before.st_dev) != carrier_reference["device"]
            or int(held_before.st_ino) != carrier_reference["inode"]
            or held_before.st_size <= 0
            or held_before.st_size > _OWNERSHIP_MAX_BYTES
            or not named_entry_matches(
                parent_chain[-1],
                carrier_path.name,
                carrier_file.fileno(),
                directory=False,
            )
        ):
            raise ManagedEvidenceUnavailable("managed completion carrier identity changed")
        raw = os.pread(carrier_file.fileno(), held_before.st_size + 1, 0)
        held_after = os.fstat(carrier_file.fileno())
        if (
            _ownership_identity(held_before) != _ownership_identity(held_after)
            or len(raw) != held_before.st_size
            or not raw.endswith(b"\n")
        ):
            raise ManagedEvidenceUnavailable(
                "managed completion carrier changed while it was opened"
            )
        lines = raw.splitlines()
        if not lines or len(lines) > 10_000:
            raise ManagedEvidenceUnavailable("managed completion carrier history is malformed")
        first = decode_recovery_json(lines[0], max_bytes=_OWNERSHIP_MAX_BYTES)
        canonical_first = _canonical_bytes(first)
        if (
            lines[0] != canonical_first
            or not _valid_managed_snapshot(first)
            or first["generation"] != 0
            or first["previous_hash"] is not None
            or first["sealed"] is not False
            or first["mappings"]
            or first["cleanup_directories"]
            or first["nonce"] != carrier_reference["nonce"]
            or first["owner"] != expected_owner
        ):
            raise ManagedEvidenceUnavailable("managed completion carrier origin is malformed")

        configured_root = os.path.abspath(os.fspath(cfg.MUSIC_ROOT))
        if not isinstance(configured_root, str) or first["root"] != configured_root:
            raise ManagedEvidenceUnavailable("managed completion library root changed")
        root_chain, root_names = _open_absolute_merge_chain(configured_root)
        root_stat = os.fstat(root_chain[-1])
        if (
            not stat.S_ISDIR(root_stat.st_mode)
            or int(root_stat.st_dev) != first["root_identity"]["device"]
            or int(root_stat.st_ino) != first["root_identity"]["inode"]
        ):
            raise ManagedEvidenceUnavailable("managed completion library identity changed")

        capture = {
            "_file": carrier_file,
            "path": carrier_path,
            "device": carrier_reference["device"],
            "inode": carrier_reference["inode"],
            "parent": str(parent),
            "parent_device": carrier_reference["parent_device"],
            "parent_inode": carrier_reference["parent_inode"],
            "nonce": carrier_reference["nonce"],
            "owner": dict(expected_owner),
            "root": configured_root,
            "root_identity": first["root_identity"],
            "intent": first["intent"],
            "_parent_chain": parent_chain,
            "_parent_names": parent_names,
            "_root_chain": root_chain,
            "_root_names": root_names,
        }
        if "replaced_entries" in first:
            capture["replaced_entries"] = first["replaced_entries"]
        if not _managed_carrier_namespace_matches(capture) or not _managed_root_namespace_matches(
            capture
        ):
            raise ManagedEvidenceUnavailable("managed completion namespace changed")

        if not database.is_file():
            raise ManagedEvidenceUnavailable("managed completion database is unavailable")
        lease = ManagedEvidenceLease(
            carrier={
                **carrier_reference,
                "owner": dict(expected_owner),
            },
            capture=capture,
            root_chain=root_chain,
            parent_chain=parent_chain,
        )
        lease.revalidate()
        return lease
    except BaseException as exc:
        cleanup_error = None
        if lease is not None:
            try:
                lease.close()
            except BaseException as close_exc:
                cleanup_error = close_exc
        else:
            lifetime = _ManagedEvidenceLifetime(
                capture={"_file": carrier_file},
                root_chain=root_chain,
                parent_chain=parent_chain,
            )
            cleanup_error = lifetime.close()
        if cleanup_error is not None:
            exc.add_note(f"managed evidence cleanup also failed: {cleanup_error}")
        if cleanup_error is not None and not isinstance(cleanup_error, Exception):
            cleanup_error.add_note(f"managed evidence opening also failed: {exc}")
            raise cleanup_error.with_traceback(cleanup_error.__traceback__)
        if isinstance(exc, ManagedEvidenceUnavailable):
            raise
        if isinstance(exc, (OSError, sqlite3.Error, TypeError, ValueError)):
            raise ManagedEvidenceUnavailable(
                "managed completion evidence could not be reopened"
            ) from None
        raise


def _open_managed_evidence_lease(carrier_reference, expected_owner):
    """Install the lease owner before a pending Ctrl-C can take effect."""

    def open_lease():
        return _open_managed_evidence_lease_with_interrupts_deferred(
            carrier_reference, expected_owner
        )

    return _run_managed_sigint_deferred(open_lease)


@contextmanager
def reopen_managed_evidence(carrier_reference, expected_owner):
    """Hold and repeatedly validate one persisted managed import."""
    lease = _open_managed_evidence_lease(carrier_reference, expected_owner)
    caught = None
    try:
        yield lease
    except BaseException as exc:
        caught = exc
        raise
    finally:
        try:
            lease.close()
        except BaseException as exc:
            if caught is None:
                raise
            if not isinstance(exc, Exception):
                exc.add_note(f"managed evidence body also failed: {caught}")
                raise
            caught.add_note(f"managed evidence cleanup also failed: {exc}")


def _managed_generation_zero_matches(capture):
    try:
        manifest = capture["_file"]
        descriptor = manifest.fileno()
        held = os.fstat(descriptor)
        if not _managed_carrier_namespace_matches(capture) or not _managed_root_namespace_matches(
            capture
        ):
            return False
        raw = os.pread(descriptor, held.st_size + 1, 0)
        lines = raw.splitlines()
        snapshot = decode_recovery_json(lines[0], max_bytes=_OWNERSHIP_MAX_BYTES)
        return (
            len(lines) == 1
            and raw.endswith(b"\n")
            and len(raw) == held.st_size
            and stat.S_ISREG(held.st_mode)
            and held.st_uid == os.geteuid()
            and stat.S_IMODE(held.st_mode) == 0o600
            and int(held.st_dev) == capture["device"]
            and int(held.st_ino) == capture["inode"]
            and _valid_managed_snapshot(snapshot)
            and snapshot["generation"] == 0
            and snapshot["previous_hash"] is None
            and snapshot["sealed"] is False
            and not snapshot["mappings"]
            and not snapshot["cleanup_directories"]
            and snapshot["nonce"] == capture["nonce"]
            and snapshot["owner"] == capture["owner"]
            and snapshot["root"] == capture["root"]
            and snapshot["root_identity"] == capture["root_identity"]
            and snapshot["intent"] == capture["intent"]
            and snapshot.get("replaced_entries") == capture.get("replaced_entries")
            and _managed_carrier_namespace_matches(capture)
            and _managed_root_namespace_matches(capture)
        )
    except (IndexError, KeyError, OSError, TypeError, ValueError):
        return False


def _managed_launch_boundary_matches(capture):
    try:
        manifest = capture["_file"]
        descriptor = manifest.fileno()
        held = os.fstat(descriptor)
        if not _managed_carrier_namespace_matches(capture) or not _managed_root_namespace_matches(
            capture
        ):
            return False
        raw = os.pread(descriptor, held.st_size + 1, 0)
        lines = raw.splitlines()
        if (
            len(lines) != 2
            or not raw.endswith(b"\n")
            or len(raw) != held.st_size
            or not stat.S_ISREG(held.st_mode)
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(held.st_mode) != 0o600
            or int(held.st_dev) != capture["device"]
            or int(held.st_ino) != capture["inode"]
        ):
            return False
        origin, launch = (
            decode_recovery_json(line, max_bytes=_OWNERSHIP_MAX_BYTES) for line in lines
        )
        if not all(_valid_managed_snapshot(value) for value in (origin, launch)):
            return False
        expected_launch = {
            **origin,
            "generation": 1,
            "previous_hash": origin["hash"],
        }
        if "replaced_entries" not in launch:
            expected_launch.pop("replaced_entries", None)
        expected_launch["hash"] = _managed_payload_hash(expected_launch)
        return (
            origin["generation"] == 0
            and origin["previous_hash"] is None
            and origin["sealed"] is False
            and not origin["mappings"]
            and not origin["cleanup_directories"]
            and launch == expected_launch
            and launch["hash"] == capture["last_hash"]
            and origin["nonce"] == capture["nonce"]
            and origin["owner"] == capture["owner"]
            and origin["root"] == capture["root"]
            and origin["root_identity"] == capture["root_identity"]
            and origin["intent"] == capture["intent"]
            and origin.get("replaced_entries") == capture.get("replaced_entries")
            and _managed_carrier_namespace_matches(capture)
            and _managed_root_namespace_matches(capture)
        )
    except (IndexError, KeyError, OSError, TypeError, ValueError):
        return False


def _append_managed_launch_boundary(capture):
    if not _managed_generation_zero_matches(capture):
        raise OSError("managed Beets origin changed before launch")
    launch = {
        "version": _MANAGED_SNAPSHOT_VERSION,
        "generation": 1,
        "previous_hash": capture["last_hash"],
        "nonce": capture["nonce"],
        "owner": dict(capture["owner"]),
        "root": capture["root"],
        "root_identity": dict(capture["root_identity"]),
        "sealed": False,
        "intent": [dict(record) for record in capture["intent"]],
        "mappings": [],
        "cleanup_directories": [],
    }
    capture["last_hash"] = _write_managed_snapshot(capture["_file"].fileno(), launch)
    if not _managed_launch_boundary_matches(capture):
        raise OSError("managed Beets launch boundary could not be verified")


def _open_ownership_parent(root_fd, parts):
    current = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child = _open_ownership_dir(part, dir_fd=current)
            closing = current
            current = child
            os.close(closing)
        return current
    except Exception:
        os.close(current)
        raise


def _read_ownership_marker(directory_fd, expected_token, marker=None):
    if marker is not None and not _valid_ownership_identity(marker):
        return False
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        marker_fd = os.open(_OWNERSHIP_MARKER, flags, dir_fd=directory_fd)
        try:
            marker_stat = os.fstat(marker_fd)
            if not stat.S_ISREG(marker_stat.st_mode) or (
                marker is not None and _ownership_identity(marker_stat) != marker
            ):
                return False
            raw = os.pread(marker_fd, 129, 0)
            return raw == (expected_token + "\n").encode("ascii")
        finally:
            os.close(marker_fd)
    except (OSError, TypeError, ValueError):
        return False


def _remove_exact_ownership_marker(directory_fd, marker, expected_token):
    """Remove only the recorded marker from an already-proved directory."""
    if not _valid_ownership_identity(marker):
        return False
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    marker_fd = None
    try:
        marker_fd = os.open(_OWNERSHIP_MARKER, flags, dir_fd=directory_fd)
        marker_stat = os.fstat(marker_fd)
        if (
            not stat.S_ISREG(marker_stat.st_mode)
            or _ownership_identity(marker_stat) != marker
            or os.pread(marker_fd, 129, 0) != (expected_token + "\n").encode("ascii")
        ):
            return False
        named = os.stat(
            _OWNERSHIP_MARKER,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        if _ownership_identity(named) != marker:
            return False
        os.unlink(_OWNERSHIP_MARKER, dir_fd=directory_fd)
        os.fsync(directory_fd)
        return True
    except (OSError, TypeError, ValueError):
        return False
    finally:
        if marker_fd is not None:
            try:
                os.close(marker_fd)
            except OSError:
                pass


_UNPUBLISHED_OWNERSHIP_NAME = re.compile(r"\.qobuz-ownership-[0-9a-f]{16}-[0-9a-f]{32}")


def _remove_unpublished_marker(directory_fd, expected_token=None):
    """Remove the marker of a folder an import made but never renamed into
    place, proved by its token, or by holding only a token without one.
    With the token, an empty marker the import stopped before writing goes
    too. Its times are not compared: a disk that can't do that rename, such
    as rclone, reports other ones for the marker until it is written back."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        marker_fd = os.open(_OWNERSHIP_MARKER, flags, dir_fd=directory_fd)
        try:
            held = os.fstat(marker_fd)
            raw = os.pread(marker_fd, 129, 0)
        finally:
            os.close(marker_fd)
        named = os.stat(_OWNERSHIP_MARKER, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(held.st_mode)
            or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
            or not (raw in (b"", (expected_token + "\n").encode("ascii"))
                    if expected_token is not None
                    else re.fullmatch(rb"[0-9a-f]{64}\n", raw))
        ):
            return False
        os.unlink(_OWNERSHIP_MARKER, dir_fd=directory_fd)
        os.fsync(directory_fd)
        return True
    except OSError:
        return False


def remove_stale_ownership_folders():
    """Remove the hidden folders an import made at the top two levels of the
    music folder and never renamed into place, as on a disk that can't, when
    they hold nothing but their marker. Run only while no import can be.
    Returns how many."""
    removed = 0
    try:
        root = Path(os.path.abspath(os.fspath(cfg.MUSIC_ROOT)))
        parents = [root, *(entry for entry in root.iterdir()
                           if not entry.name.startswith(".")
                           and entry.is_dir() and not entry.is_symlink())]
    except OSError:
        return 0
    for parent in parents:
        try:
            names = [name for name in os.listdir(parent)
                     if _UNPUBLISHED_OWNERSHIP_NAME.fullmatch(name)]
        except OSError:
            continue
        for name in names:
            parent_fd = directory_fd = None
            try:
                parent_fd = _open_ownership_dir(os.fspath(parent))
                directory_fd = _open_ownership_dir(name, dir_fd=parent_fd)
                entries = os.listdir(directory_fd)
                if entries and (entries != [_OWNERSHIP_MARKER]
                                or not _remove_unpublished_marker(directory_fd)):
                    continue
                if _remove_empty_dir(name, dir_fd=parent_fd):
                    os.fsync(parent_fd)
                    removed += 1
            except OSError:
                pass
            finally:
                for descriptor in (directory_fd, parent_fd):
                    if descriptor is not None:
                        os.close(descriptor)
    return removed


def _reclaim_ownership_directories(root_fd, records, nonce):
    """Remove only exact, empty directories from one failed ownership run."""
    if not isinstance(records, list) or len(records) > 64:
        return 0
    prepared = []
    for record in records:
        if not isinstance(record, dict):
            continue
        relative = record.get("relative")
        parts = _ownership_relative_parts(relative)
        temporary = record.get("temporary_relative")
        temporary_parts = _ownership_relative_parts(temporary)
        identity = record.get("directory")
        marker = record.get("marker")
        if (
            not parts
            or not temporary_parts
            or parts[:-1] != temporary_parts[:-1]
            or not temporary_parts[-1].startswith(b".qobuz-ownership-")
            or not _valid_ownership_identity(identity)
            or (marker is not None and not _valid_ownership_identity(marker))
        ):
            continue
        expected_token = _ownership_marker_token(nonce, relative)
        # 1.3.3 renamed a folder to one of these while removing it.
        cleanup_names = tuple(
            os.fsencode(f".qobuz-ownership-cleanup-{phase}-{expected_token}")
            for phase in ("a", "b")
        )
        prepared.append(
            (len(parts), parts, temporary_parts, identity, marker, expected_token, cleanup_names)
        )

    removed = 0
    for _, parts, temporary_parts, identity, marker, token, cleanup_names in sorted(
        prepared, key=lambda value: value[0], reverse=True
    ):
        parent_fd = None
        directory_fd = None
        original_name = None
        try:
            parent_fd = _open_ownership_parent(root_fd, parts)
            for candidate in (parts[-1], temporary_parts[-1], *cleanup_names):
                try:
                    candidate_fd = _open_ownership_dir(candidate, dir_fd=parent_fd)
                except OSError:
                    continue
                candidate_stat = os.fstat(candidate_fd)
                if (
                    int(candidate_stat.st_dev) == identity["device"]
                    and int(candidate_stat.st_ino) == identity["inode"]
                ):
                    directory_fd = candidate_fd
                    original_name = candidate
                    break
                os.close(candidate_fd)
            if directory_fd is None:
                continue

            entries = os.listdir(directory_fd)
            if entries == [_OWNERSHIP_MARKER] and original_name == temporary_parts[-1]:
                if not _remove_unpublished_marker(directory_fd, token):
                    continue
            elif entries == [_OWNERSHIP_MARKER]:
                if not _read_ownership_marker(directory_fd, token, marker):
                    continue
                marker_identity = marker or _ownership_identity(os.stat(
                    _OWNERSHIP_MARKER, dir_fd=directory_fd, follow_symlinks=False))
                if not _remove_exact_ownership_marker(directory_fd, marker_identity, token):
                    continue
            elif entries:
                continue
            if _remove_empty_dir(original_name, dir_fd=parent_fd):
                os.fsync(parent_fd)
                removed += 1
        except (OSError, TypeError, ValueError):
            pass
        finally:
            for descriptor in (directory_fd, parent_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
    return removed


def _strip_ownership_markers(root_fd, records, nonce):
    """Strip exact run markers while preserving every other directory entry."""
    if not isinstance(records, list) or len(records) > 64:
        return 0
    prepared = []
    for record in records:
        if not isinstance(record, dict):
            continue
        relative = record.get("relative")
        parts = _ownership_relative_parts(relative)
        temporary_parts = _ownership_relative_parts(record.get("temporary_relative"))
        identity = record.get("directory")
        marker = record.get("marker")
        if (
            not parts
            or not temporary_parts
            or parts[:-1] != temporary_parts[:-1]
            or not temporary_parts[-1].startswith(b".qobuz-ownership-")
            or not _valid_ownership_identity(identity)
            or not _valid_ownership_identity(marker)
        ):
            continue
        prepared.append(
            (
                len(parts),
                parts,
                temporary_parts,
                identity,
                marker,
                _ownership_marker_token(nonce, relative),
            )
        )

    stripped = 0
    for _, parts, temporary_parts, identity, marker, token in sorted(
        prepared, key=lambda value: value[0], reverse=True
    ):
        parent_fd = None
        directory_fd = None
        try:
            parent_fd = _open_ownership_parent(root_fd, parts)
            for candidate in (parts[-1], temporary_parts[-1]):
                try:
                    candidate_fd = _open_ownership_dir(candidate, dir_fd=parent_fd)
                except OSError:
                    continue
                candidate_stat = os.fstat(candidate_fd)
                if (
                    int(candidate_stat.st_dev) == identity["device"]
                    and int(candidate_stat.st_ino) == identity["inode"]
                ):
                    directory_fd = candidate_fd
                    break
                os.close(candidate_fd)
            if directory_fd is not None and _remove_exact_ownership_marker(
                directory_fd, marker, token
            ):
                stripped += 1
        except (OSError, TypeError, ValueError):
            pass
        finally:
            for descriptor in (directory_fd, parent_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
    return stripped


_SUPPORTED_BEETS_VERSION = "2.14.1"
_BEETS_CONFIG_PROTOCOL_VERSION = 2


@dataclass(frozen=True, slots=True)
class _BeetsRuntime:
    python: str
    link_identity: tuple
    target_identity: tuple


def _beets_runtime_identity(value):
    return (
        int(value.st_dev),
        int(value.st_ino),
        int(value.st_mode),
        int(value.st_uid),
        int(value.st_size),
        int(value.st_mtime_ns),
        int(value.st_ctime_ns),
    )


def _checked_beets_runtime(value):
    try:
        raw = os.fspath(value)
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        if not isinstance(raw, str) or not os.path.isabs(raw) or "\x00" in raw:
            return None
        python = os.path.normpath(raw)
        link = os.lstat(python)
        target = os.stat(python)
        if (
            not (stat.S_ISREG(link.st_mode) or stat.S_ISLNK(link.st_mode))
            or not stat.S_ISREG(target.st_mode)
            or target.st_mode & 0o111 == 0
            or not os.access(python, os.X_OK)
        ):
            return None
        return _BeetsRuntime(
            python,
            _beets_runtime_identity(link),
            _beets_runtime_identity(target),
        )
    except (OSError, TypeError, ValueError):
        return None


def _beets_runtime_matches(runtime):
    if not isinstance(runtime, _BeetsRuntime):
        return False
    try:
        link = os.lstat(runtime.python)
        target = os.stat(runtime.python)
        return (
            _beets_runtime_identity(link) == runtime.link_identity
            and _beets_runtime_identity(target) == runtime.target_identity
            and stat.S_ISREG(target.st_mode)
            and os.access(runtime.python, os.X_OK)
        )
    except OSError:
        return False


def _append_managed_launch_boundary_for_runtime(capture):
    runtime = capture.get("_beets_runtime")
    if not _beets_runtime_matches(runtime):
        raise OSError("Beets runtime changed before launch")
    _append_managed_launch_boundary(capture)


def _require_beets_runtime(runtime):
    if not _beets_runtime_matches(runtime):
        raise OSError("Beets runtime changed before launch")


def _beets_python_from_launcher():
    configured = getattr(cfg, "BEETS_PYTHON", "")
    if configured:
        return os.fspath(configured)
    launcher = shutil.which("beet")
    if not launcher:
        return None
    descriptor = None
    try:
        script = os.path.realpath(launcher)
        descriptor = os.open(
            script,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        held = os.fstat(descriptor)
        if not stat.S_ISREG(held.st_mode):
            return None
        raw = os.pread(descriptor, 4097, 0)
        first, separator, _remainder = raw.partition(b"\n")
        if not separator or len(first) > 4096 or not first.startswith(b"#!"):
            return None
        tokens = shlex.split(first[2:].decode("utf-8", "strict"))
    except (OSError, TypeError, UnicodeError, ValueError):
        return None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if not tokens:
        return None
    if os.path.basename(tokens[0]) == "env":
        values = tokens[1:]
        if values[:1] == ["-S"]:
            values = values[1:]
        if len(values) != 1:
            return None
        return shutil.which(values[0])
    if len(tokens) != 1 or not os.path.isabs(tokens[0]):
        return None
    return tokens[0]


def _resolve_beets_runtime():
    return _checked_beets_runtime(_beets_python_from_launcher())


def beets_runtime_problem():
    """Say what stops a Beets import from running here, or None."""
    runtime = _resolve_beets_runtime()
    if runtime is None:
        if not getattr(cfg, "BEETS_PYTHON", "") and not shutil.which("beet"):
            return "`beet` is not on PATH and BEETS_PYTHON is unset."
        return (
            "The Python behind the Beets launcher could not be found or run. "
            "Set BEETS_PYTHON to the Python executable Beets is installed in."
        )
    user_config = (
        Path(os.path.abspath(os.fspath(cfg.BEETS_CONFIG_DIR))) / "config.yaml"
    )
    if not user_config.exists():
        return f"There is no Beets config at {user_config}."
    if _configured_beets_plugins(runtime) is None:
        return (
            f"{runtime.python} does not provide Beets {_SUPPORTED_BEETS_VERSION} "
            "with a readable config."
        )
    return None


def _managed_beets_entrypoint():
    return Path(os.path.abspath(__file__)).with_name("managed_beets.py")


def _configured_beets_plugins(runtime=None, folder=None):
    """Inspect config inside Beets' own environment without loading plugins.

    With ``folder``, also report the folder Beets would write for that
    literal library-relative path.
    """
    runtime = runtime or _resolve_beets_runtime()
    if runtime is None or not _beets_runtime_matches(runtime):
        return None
    config_dir = os.path.abspath(os.fspath(cfg.BEETS_CONFIG_DIR))
    environment = {**cfg.child_env(), "BEETSDIR": config_dir}
    for variable in _OWNERSHIP_ENV_KEYS:
        environment.pop(variable, None)
    try:
        completed = subprocess.run(
            [
                runtime.python,
                "-I",
                str(_managed_beets_entrypoint()),
                "--inspect-config",
                *(() if folder is None else (folder,)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            timeout=30,
            check=False,
        )
        output = completed.stdout
        if (
            completed.returncode != 0
            or not isinstance(output, bytes)
            or len(output) > 64 * 1024
            or len(output.splitlines()) != 1
        ):
            return None
        payload = json.loads(output)
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return None
    if (
        not isinstance(payload, dict)
        or set(payload)
        != {
            "version",
            "beets_version",
            "python",
            "plugins",
            "plugin_paths",
            "disabled",
            "musicbrainz_enabled",
            "paths",
            "folder",
            "migrations",
        }
        or payload["version"] != _BEETS_CONFIG_PROTOCOL_VERSION
        or payload["beets_version"] != _SUPPORTED_BEETS_VERSION
        or not isinstance(payload["python"], list)
        or len(payload["python"]) != 2
        or any(type(value) is not int for value in payload["python"])
        or tuple(payload["python"]) < (3, 12)
        or not (
            payload["musicbrainz_enabled"] is None or type(payload["musicbrainz_enabled"]) is bool
        )
        or (payload["folder"] is None) != (folder is None)
        or not (payload["folder"] is None or isinstance(payload["folder"], str))
    ):
        return None
    limits = {
        "plugins": (256, 256),
        "plugin_paths": (256, 4096),
        "disabled": (256, 256),
    }
    for key, (count, length) in limits.items():
        values = payload[key]
        if (
            not isinstance(values, list)
            or len(values) > count
            or any(not isinstance(value, str) or len(value) > length for value in values)
        ):
            return None
    migrations = payload["migrations"]
    if (
        not isinstance(migrations, list)
        or len(migrations) > 256
        or any(
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(isinstance(value, str) for value in pair)
            for pair in migrations
        )
    ):
        return None
    paths = payload["paths"]
    if (
        not isinstance(paths, dict)
        or len(paths) > 256
        or any(
            not isinstance(key, str)
            or not isinstance(value, str)
            or len(key) > 4096
            or len(value) > 4096
            for key, value in paths.items()
        )
    ):
        return None
    return {
        "plugins": payload["plugins"],
        "plugin_paths": payload["plugin_paths"],
        "disabled": payload["disabled"],
        "musicbrainz_enabled": payload["musicbrainz_enabled"],
        "paths": paths,
        "folder": payload["folder"],
        "migrations": migrations,
    }


def remove_stale_import_overrides():
    """Remove the one-shot import settings files a hard stop left beside the
    beets database. An import holds a lock on its own file while it runs, so
    that one stays. Returns how many."""
    parent = Path(os.path.abspath(os.fspath(cfg.BEETS_DB_PATH.parent)))
    try:
        names = [name for name in os.listdir(parent)
                 if name.startswith(".beets-import-") and name.endswith(".yaml")]
    except OSError:
        return 0
    removed = 0
    for name in names:
        try:
            descriptor = os.open(
                parent / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = os.fstat(descriptor)
            named = os.lstat(parent / name)
            if (stat.S_ISREG(held.st_mode)
                    and (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino)):
                os.unlink(parent / name)
                removed += 1
        except OSError:
            continue
        finally:
            os.close(descriptor)
    return removed


def _staged_compilation(paths):
    """True when every staged FLAC is tagged as a compilation or credited to
    Various Artists."""
    from mutagen.flac import FLAC

    found = False
    for path in paths:
        if Path(path).suffix.lower() != ".flac":
            continue
        try:
            tags = FLAC(str(path))
        except Exception:
            return False
        flag = (tags.get("compilation") or [""])[0].strip().lower()
        artist = (tags.get("albumartist") or tags.get("artist") or [""])[0]
        if (
            flag not in ("1", "yes", "true")
            and tags_mod.normalize(artist) not in tags_mod.VA_NORMALIZED
        ):
            return False
        found = True
    return found


def _report_renamed_folder(folder, renamed):
    log.info(fmt(
        C.RED,
        f"  ✗  Beets would file these tracks in “{renamed}”, not the album's "
        f"folder “{folder}”, so they were not imported.",
    ))
    log.info(fmt(
        C.GRAY,
        "     Beets' replace, asciify_paths and max_filename_length rules, "
        "its defaults included, change the folder's name.",
    ))


def _holds_audio(directory):
    try:
        return any(
            path.suffix.lower() in cfg.AUDIO_EXTS and path.is_file()
            for path in Path(directory).rglob("*")
        )
    except OSError:
        return True


def durable_import_possible(album_dir=None):
    """Whether the crash-safe import can file this album: the path templates
    give each album its own folder, and beets would keep the name of the
    album's existing folder. Without a readable Beets config the answer is
    True, and the import itself refuses."""
    runtime = _resolve_beets_runtime()
    if runtime is None:
        return True
    folder = None
    if album_dir is not None and Path(album_dir).is_dir():
        folder = _library_folder(album_dir)
    plugin_config = _configured_beets_plugins(runtime, folder)
    if plugin_config is None:
        return True
    return path_templates_give_albums_own_folders(plugin_config) and (
        folder is None or plugin_config["folder"] == folder
    )


def _library_folder(album_dir):
    """``album_dir`` relative to the music library, or None outside it."""
    try:
        relative = Path(os.path.abspath(album_dir)).relative_to(
            os.path.abspath(os.fspath(cfg.MUSIC_ROOT)))
    except (TypeError, ValueError):
        return None
    return relative.as_posix() if relative.parts else None


def _template_tail(template):
    """The file name part of a path template, with any disc folders above it."""
    components = _template_components(template)
    folders = components[:-1]
    return "/".join(components[len(folders) - _disc_folders(folders):])


def _template_literal(text):
    return text.replace("$", "$$").replace("%", "$%").replace("}", "$}")


def _isrc_query(isrc):
    """A beets query for the track with this normalised ISRC, however its tag
    writes it."""
    return "isrc::(?i)^" + "-?".join(isrc) + "$"


def _migration_copy_record():
    return cfg.DATA_DIR / ".beets_migration_copy.json"


def _migration_copy_rounds():
    """Which Beets migrations each kept copy was made before, by copy path."""
    try:
        rounds = json.loads(_migration_copy_record().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rounds if isinstance(rounds, dict) else {}


def _back_up_before_migrations(plugin_config, database_path):
    """Keep one copy of a database Beets is about to migrate.

    Beets copies the whole database before each migration it runs, so an older
    library would gain one copy per migration. Returns True when this copy
    stands in for them. A copy made for an earlier Beets update is replaced:
    the database has changed since.
    """
    expected = {
        tuple(pair) for pair in (plugin_config or {}).get("migrations") or ()
    }
    if not expected:
        return False
    backup = Path(f"{database_path}-before-migrations.bak")
    this_round = sorted(list(pair) for pair in expected)
    rounds = _migration_copy_rounds()
    database = beets_db.path()
    if database is None or not database.is_file():
        return False

    def inspect(connection):
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        done = set()
        if "migrations" in tables:
            done = {
                (row[0], row[1]) for row in connection.execute(
                    "SELECT name, table_name FROM migrations")
            }
        if expected <= done:
            return False
        if backup.exists():
            made_for = rounds.get(str(backup))
            if made_for is None:
                # Kept before this was recorded, by the only Beets that made it.
                made_for = this_round
                rounds[str(backup)] = made_for
                write_json(_migration_copy_record(), rounds)
            if made_for == this_round:
                return True
        # SQLite's own copy is whole whatever the journal mode.
        descriptor, temporary = tempfile.mkstemp(
            dir=backup.parent, prefix=f".{backup.name}.", suffix=".tmp")
        os.close(descriptor)
        try:
            target = sqlite3.connect(temporary)
            try:
                connection.backup(target)
            finally:
                target.close()
            descriptor = os.open(temporary, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, backup)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        fsync_dir(backup.parent)
        rounds[str(backup)] = this_round
        write_json(_migration_copy_record(), rounds)
        log.info(fmt(C.GRAY, f"  Saved a copy of the beets database at {backup} "
                             "before Beets updates it."))
        return True

    try:
        return bool(beets_db.read(database, inspect))
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def _build_import_override_yaml(
    plugin_config,
    *,
    ownership_enabled=False,
    album_folder=None,
    compilation=False,
    flat=False,
    places=None,
    disc_folders=None,
    repair_token=None,
):
    """The beets config override the import runs with, as a YAML string. Forces
    the keys the import contract depends on: library/directory, non-
    interactive, non-incremental, autotagging and tag writes off, and move on.
    It lets everything else fall through to the user's config.yaml.

    ``album_folder`` is the library-relative folder of an album the import adds
    tracks to, which every path template is pinned to; with ``flat`` the
    tracks go in it beside its others, without the templates' disc folders.
    ``places`` files the track with each ISRC at that path in the folder,
    given without its extension. ``disc_folders`` names the album's own folder
    for each disc number, which tracks of that disc go in, named by the
    templates' file names. ``compilation`` files the album as one.
    """
    import re as _re

    database_path = os.path.abspath(os.fspath(cfg.BEETS_DB_PATH))
    music_root = os.path.abspath(os.fspath(cfg.MUSIC_ROOT))
    override_yaml = (
        f"library: {_yaml_sq(database_path)}\n"
        f"directory: {_yaml_sq(music_root)}\n"
        "import:\n"
        "  quiet: yes\n"
        "  incremental: no\n"
        "  autotag: no\n"
        "  write: no\n"
        "  move: yes\n"
        # Pin duplicate_action: merge for OUR importer (separate from the
        # user's own `beet` usage, which still reads their config): a
        # `duplicate_action: remove` in config.yaml would have beets delete
        # the pre-existing album's files off disk on a gap-fill collision.
        "  duplicate_action: merge\n"
        # Each download is one album; as singletons its tracks have no album
        # for the import to be checked against.
        "  singletons: no\n"
    )
    # Beets takes an as-is album whose tracks share one album artist, as
    # Qobuz's Various Artists releases do, for a single-artist album.
    if compilation or repair_token:
        override_yaml += "  set_fields:\n"
        if compilation:
            override_yaml += "    comp: 'True'\n"
        if repair_token:
            override_yaml += f"    {_repair_import_key(repair_token)}: '1'\n"
    # Another program reading the library, such as `beet web`, can hold it
    # longer than Beets' default five seconds.
    override_yaml += f"timeout: {beets_db.timeout():g}\n"
    # A database this import creates has nothing a migration could lose, and
    # beets would leave a copy of it beside the new file for every migration.
    try:
        new_database = os.path.getsize(database_path) == 0
    except FileNotFoundError:
        new_database = True
    except OSError:
        new_database = False
    if new_database or _back_up_before_migrations(plugin_config, database_path):
        override_yaml += "create_backup_before_migrations: no\n"
    # Path templates are deployer-supplied and can contain single quotes
    # (e.g. `$albumartist's stuff/$album`); _yaml_sq keeps the scalar safe.
    # Settings refuses a template that files outside the library; one set in
    # the environment never passed through that, so check here too and fall
    # back to the user's own config.yaml rather than scattering the import.
    _paths = {}
    for _name, _template in (("default", cfg.BEETS_PATH_DEFAULT),
                             ("comp", cfg.BEETS_PATH_COMP)):
        if not _template:
            continue
        if unsafe_path_template(_template):
            log.warning(
                f"Ignoring the beets {_name} path template: it would file "
                f"imports outside {cfg.MUSIC_ROOT}. Make it relative."
            )
            continue
        _paths[_name] = _template
    if album_folder is not None:
        # Tracks added to an album go into its folder, named as the user's
        # templates name files. Beets only merges into an existing album when
        # it autotags, which this import doesn't.
        _paths = {
            _isrc_query(isrc): f"{_template_literal(album_folder)}/{_template_literal(place)}"
            for isrc, place in (places or {}).items()
        }
        _templates = _effective_path_templates(plugin_config)
        _queries = {"comp": "comp:1 ", "default": ""}
        for _disc, _disc_folder in sorted((disc_folders or {}).items()):
            for _name in sorted(_templates, key=lambda name: name in _queries):
                _file = (f"%{_FILE_NAME_FUNCTION}"
                         f"{{{_template_tail(_templates[_name])}}}")
                _paths[f"{_queries.get(_name, _name + ' ')}disc:{_disc}"] = (
                    f"{_template_literal(album_folder)}/"
                    f"{_template_literal(_disc_folder)}/{_file}")
        for _name, _template in _templates.items():
            _tail = _template_tail(_template)
            if flat:
                _tail = f"%{_FILE_NAME_FUNCTION}{{{_tail}}}"
            _paths[_name] = f"{_template_literal(album_folder)}/{_tail}"
    if album_folder is not None:
        override_yaml += (
            f"{_ART_GUARD_PLUGIN}:\n  album_folder: {_yaml_sq(album_folder)}\n"
        )
    if _paths:
        override_yaml += "paths:\n" + "".join(
            f"  {_yaml_sq(_name)}: {_yaml_sq(_template)}\n"
            for _name, _template in _paths.items()
        )

    preserve_effective_plugins = not cfg.BEETS_PLUGINS
    if preserve_effective_plugins:
        _plugins = list(plugin_config["plugins"])
    else:
        _plugins = list(cfg.BEETS_PLUGINS) if cfg.BEETS_PLUGINS else ["fetchart"]
    # filefilter drops tracks from an import, which would leave the album
    # short of what was downloaded.
    _plugins = [plugin for plugin in _plugins if plugin != "filefilter"]
    # Cover art is embedded in the staged tracks before the import, since Beets
    # only embeds when it may write tags. fetchart files the cover the download
    # saved beside them, whatever sources config.yaml lists.
    _art = getattr(cfg, "ARTWORK", "sidecar")
    if _art == "embed":
        _plugins = [plugin for plugin in _plugins if plugin != "fetchart"]
    else:
        if "fetchart" not in _plugins:
            _plugins.append("fetchart")
        override_yaml += (
            "fetchart:\n  auto: yes\n  cautious: no\n  sources: [filesystem]\n"
        )
    plugin_paths = [
        str(Path(__file__).parent / "beets_plugins"),
        *plugin_config["plugin_paths"],
    ]
    unique_paths = list(dict.fromkeys(plugin_paths))
    override_yaml += "pluginpath:\n" + "".join(f"  - {_yaml_sq(path)}\n" for path in unique_paths)
    if plugin_config["musicbrainz_enabled"] is True and "musicbrainz" not in _plugins:
        _plugins.append("musicbrainz")
    disabled = set(plugin_config["disabled"])
    disabled.discard(_ART_GUARD_PLUGIN)
    if ownership_enabled:
        disabled.discard(_OWNERSHIP_PLUGIN)
    if _art != "embed":
        disabled.discard("fetchart")
    _plugins = [plugin for plugin in _plugins if plugin not in disabled]
    override_yaml += (
        "disabled_plugins: [" + ", ".join(_yaml_sq(plugin) for plugin in sorted(disabled)) + "]\n"
    )

    # Emitting `plugins:` replaces the config.yaml list, so re-add inline;
    # the seeded path template's `multidisc` field comes from it, and dropping
    # it would flatten multi-disc albums into one folder. The art guard is
    # always loaded after fetchart; the one-run ownership hook, when requested,
    # remains last so its manifest cannot be pre-empted by another plugin.
    if not preserve_effective_plugins and "inline" not in _plugins:
        _plugins.append("inline")
    _plugins = [
        plugin for plugin in _plugins if plugin not in {_ART_GUARD_PLUGIN, _OWNERSHIP_PLUGIN}
    ]
    _plugins.append(_ART_GUARD_PLUGIN)
    if ownership_enabled:
        _plugins.append(_OWNERSHIP_PLUGIN)
    # Plugin names must be plain identifiers. Anything else would break the
    # YAML structure (and likely isn't a real beets plugin anyway).
    safe_plugins = [p for p in _plugins if _re.match(r"^[A-Za-z0-9_]+$", p)]
    if safe_plugins:
        override_yaml += f"plugins: [{', '.join(safe_plugins)}]\n"
    return override_yaml


def _prepare_for_beets_run(
    roots, ownership_out=None, source_files_out=None, album_dir=None,
    places=None,
    folder=None,
    repair_token=None,
):
    """Common setup shared by the path and per-album entry points:
    resolve Beets' own runtime, prep tags on the staged FLACs, and write the
    one-shot override yaml. Returns ``(override_path, cleanup_fn, runtime)``
    or three ``None`` values if a precondition failed. ``album_dir`` is an
    existing album the staged tracks are added to, ``places`` where in it
    the tracks with these ISRCs go; ``folder`` pins the album
    to a library folder that may not exist yet."""
    runtime = _resolve_beets_runtime()
    if runtime is None:
        log.info(fmt(C.RED, "  ✗  A supported Beets Python runtime could not be found."))
        log.info(
            fmt(
                C.GRAY,
                "     Install beets 2.14.1 or set BEETS_PYTHON to its Python executable.",
            )
        )
        return None, None, None

    config_dir = Path(os.path.abspath(os.fspath(cfg.BEETS_CONFIG_DIR)))
    user_config = config_dir / "config.yaml"
    if not user_config.exists():
        log.info(fmt(C.RED, f"  ✗  beets config not found at {user_config}."))
        log.info(
            fmt(
                C.GRAY,
                "     The container seeds a default on first start; check that the config volume is mounted writably.",
            )
        )
        return None, None, None

    album_folder = None
    if folder is not None:
        album_folder = _library_folder(folder)
    elif album_dir is not None and Path(album_dir).is_dir():
        album_folder = _library_folder(album_dir)
    plugin_config = _configured_beets_plugins(runtime, album_folder)
    if plugin_config is None:
        log.info(
            fmt(
                C.RED,
                "  ✗  The configured Python does not provide the supported Beets 2.14.1 runtime.",
            )
        )
        return None, None, None
    if album_folder is not None and plugin_config["folder"] != album_folder:
        _report_renamed_folder(album_folder, plugin_config["folder"])
        return None, None, None

    _prepare_staging_tags(roots=roots)

    if source_files_out is not None:
        source_files_out.clear()
        try:
            candidates = []
            for root in roots:
                candidates.extend(path for path in root.rglob("*") if path.is_file())
            for path in candidates:
                receipt = staging_mod.capture_file(path)
                if receipt is not None:
                    source_files_out.append(receipt)
        except OSError:
            source_files_out.clear()

    ownership_enabled = ownership_out is not None
    if ownership_out is not None:
        ownership_out.clear()

    override_path = None
    override_lock = None
    ownership_file = None
    try:
        config_parent = Path(os.path.abspath(os.fspath(cfg.BEETS_DB_PATH.parent)))
        config_parent.mkdir(parents=True, exist_ok=True)
        if ownership_enabled:
            ownership_file = tempfile.TemporaryFile(
                mode="w+b",
                prefix=".qobuz-ownership-",
                dir=config_parent,
            )
            ownership_out.update(
                {
                    "_file": ownership_file,
                    "fd": ownership_file.fileno(),
                    "nonce": secrets.token_hex(32),
                }
            )
        override_fd, override_name = tempfile.mkstemp(
            prefix=".beets-import-",
            suffix=".yaml",
            dir=config_parent,
        )
        override_path = Path(override_name)
        # Held until the import is cleaned up, so the start-up sweep of the
        # ones a hard stop left behind passes over it.
        fcntl.flock(override_fd, fcntl.LOCK_SH)
        override_lock = os.dup(override_fd)
        with os.fdopen(override_fd, "w", encoding="utf-8") as handle:
            handle.write(
                _build_import_override_yaml(
                    plugin_config,
                    ownership_enabled=ownership_enabled,
                    repair_token=repair_token,
                    album_folder=album_folder,
                    flat=(album_folder is not None and album_dir is not None
                          and tracks_sit_flat(album_dir)),
                    places=places if album_folder is not None else None,
                    disc_folders=(
                        _album_disc_folders(album_dir)
                        if album_folder is not None and album_dir is not None
                        and not tracks_sit_flat(album_dir) else None),
                    compilation=_staged_compilation(
                        path
                        for root in roots
                        for path in Path(root).rglob("*.flac", case_sensitive=False)
                        if not _under_retry_dir(path)
                    ),
                )
            )
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as e:
        log.info(fmt(C.YELLOW, f"  ⚠  Couldn't write beets override config: {e}.{errors.oserr_hint(e)}"))
        if override_path is not None:
            try:
                override_path.unlink(missing_ok=True)
            except OSError:
                pass
        if override_lock is not None:
            os.close(override_lock)
        if ownership_file is not None:
            ownership_file.close()
        if ownership_out is not None:
            ownership_out.clear()
        return None, None, None

    def _clean():
        nonlocal override_lock
        if override_path:
            try:
                override_path.unlink(missing_ok=True)
            except OSError:
                pass
        if override_lock is not None:
            descriptor, override_lock = override_lock, None
            os.close(descriptor)
        if ownership_file is not None:
            ownership_file.close()

    return override_path, _clean, runtime


class _ManagedBeetsRunLifetime:
    """One-shot owner for descriptors held across one managed Beets run."""

    def __init__(self, capture):
        self.capture = capture
        self.closed = False

    def close(self):
        if self.closed:
            return
        cleanup_error = None

        def remember(exc):
            nonlocal cleanup_error
            cleanup_error = _prefer_managed_cleanup_error(cleanup_error, exc)

        override_descriptor = self.capture.get("_override_fd")
        self.capture["_override_fd"] = None
        if override_descriptor is not None:
            try:
                os.close(override_descriptor)
            except BaseException as exc:
                remember(exc)

        result_bearing = self.capture.get("result") is not None
        namespace_checked = self.capture.get("_cleanup_namespace_checked") is True
        namespace_error = self.capture.get("_cleanup_namespace_error")
        if result_bearing and not namespace_checked:
            if not _managed_root_namespace_matches(self.capture):
                namespace_error = OSError("managed beets library root changed before cleanup")

        root_descriptors = tuple(reversed(self.capture.get("_root_chain", ())))
        self.capture["_root_chain"] = ()
        for descriptor in root_descriptors:
            try:
                os.close(descriptor)
            except BaseException as exc:
                remember(exc)

        if result_bearing and not namespace_checked:
            if not _managed_carrier_namespace_matches(self.capture):
                namespace_error = namespace_error or OSError(
                    "managed beets carrier changed before cleanup"
                )
            self.capture["_cleanup_namespace_error"] = namespace_error
            self.capture["_cleanup_namespace_checked"] = True
        if namespace_error is not None:
            remember(namespace_error)

        carrier = self.capture.get("_file")
        self.capture["_file"] = None
        if carrier is not None:
            try:
                carrier.close()
            except BaseException as exc:
                remember(exc)

        parent_descriptors = tuple(reversed(self.capture.get("_parent_chain", ())))
        self.capture["_parent_chain"] = ()
        for descriptor in parent_descriptors:
            try:
                os.close(descriptor)
            except BaseException as exc:
                remember(exc)

        self.closed = True
        if cleanup_error is not None:
            raise cleanup_error.with_traceback(cleanup_error.__traceback__)


def _finalize_managed_beets_run_lifetime(lifetime):
    try:
        _run_managed_sigint_deferred(lifetime.close)
    except Exception:
        pass


class _ManagedBeetsRunCleanup:
    """Callable cleanup whose lifetime survives an interrupted handoff."""

    def __init__(self, lifetime):
        self._lifetime = lifetime
        self._finalizer = weakref.finalize(self, _finalize_managed_beets_run_lifetime, lifetime)

    def __call__(self):
        try:
            return _run_managed_sigint_deferred(self._lifetime.close)
        finally:
            if self._lifetime.closed:
                self._finalizer.detach()


def _prepare_managed_beets_run(
    roots, bindings, owner, *, on_reservation, album_dir=None,
):
    cfg.validate_storage_roots()
    runtime = _resolve_beets_runtime()
    if runtime is None:
        return None
    config_dir = Path(os.path.abspath(os.fspath(cfg.BEETS_CONFIG_DIR)))
    user_config = config_dir / "config.yaml"
    if not user_config.exists():
        return None
    # A replacement is filed into the album's folder once its old tracks are
    # out of it. Audio still there, such as a track Qobuz doesn't list,
    # would stop the folder proving this album, so then the template decides.
    album_folder = None
    if (
        album_dir is not None
        and Path(album_dir).is_dir()
        and not _holds_audio(album_dir)
    ):
        album_folder = _library_folder(album_dir)
    plugin_config = _configured_beets_plugins(runtime, album_folder)
    if plugin_config is None:
        return None
    if album_folder is not None and plugin_config["folder"] != album_folder:
        _report_renamed_folder(album_folder, plugin_config["folder"])
        return None
    replaced = capture_beets_album_entries(album_dir) if album_dir is not None else None
    if album_dir is not None and replaced is None:
        return None

    before = _normalise_managed_bindings(bindings, roots)
    intent = _prepare_staging_tags(
        roots=roots,
        managed_bindings=before,
    )
    intent = _normalise_managed_bindings(intent, roots)
    config_parent = Path(os.path.abspath(os.fspath(cfg.BEETS_DB_PATH.parent)))
    carrier_fd = None
    carrier_file = None
    carrier_path = None
    capture = None
    root_chain = []
    root_names = ()
    parent_chain = []
    parent_names = ()
    cleanup = None
    retain_chains = False
    try:
        parent_chain, parent_names = _open_absolute_merge_chain(config_parent, create=True)
        parent_fd = parent_chain[-1]
        root = os.path.abspath(os.fspath(cfg.MUSIC_ROOT))
        root_chain, root_names = _open_absolute_merge_chain(root)
        root_fd = root_chain[-1]
        root_identity = _ownership_identity(os.fstat(root_fd))
        nonce = secrets.token_hex(32)
        carrier_path = config_parent / f".qobuz-managed-beets-{nonce}.jsonl"
        parent_stat = os.fstat(parent_fd)
        capture = {
            "_file": None,
            "_override_fd": None,
            "path": carrier_path,
            "nonce": nonce,
            "owner": dict(owner),
            "parent": str(config_parent),
            "parent_device": int(parent_stat.st_dev),
            "parent_inode": int(parent_stat.st_ino),
            "root": root,
            "root_identity": root_identity,
            "intent": [dict(record) for record in intent],
            "spawned": False,
            "_beets_runtime": runtime,
            "_parent_chain": parent_chain,
            "_parent_names": parent_names,
            "_root_chain": root_chain,
            "_root_names": root_names,
        }
        if replaced is not None:
            capture["replaced_entries"] = _beets_snapshot_record(replaced)
        reservation = _managed_carrier_reservation(capture)
        capture["reservation"] = reservation
        on_reservation(
            {
                "version": 1,
                "kind": "managed-beets-reservation",
                "owner": dict(owner),
                "reservation": {
                    **reservation,
                    "owner": dict(reservation["owner"]),
                },
            }
        )
        if not _managed_parent_namespace_matches(capture) or not _managed_root_namespace_matches(
            capture
        ):
            raise OSError("managed Beets namespace changed after reservation")
        carrier_fd = os.open(
            carrier_path.name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent_fd,
        )
        os.fchmod(carrier_fd, 0o600)
        carrier_file = os.fdopen(carrier_fd, "r+b", buffering=0)
        carrier_fd = None
        capture["_file"] = carrier_file
        held = os.fstat(carrier_file.fileno())
        capture.update(
            {
                "device": int(held.st_dev),
                "inode": int(held.st_ino),
            }
        )
        generation_zero = {
            "version": _MANAGED_SNAPSHOT_VERSION,
            "generation": 0,
            "previous_hash": None,
            "nonce": nonce,
            "owner": dict(owner),
            "root": root,
            "root_identity": root_identity,
            "sealed": False,
            "intent": [dict(record) for record in intent],
            "mappings": [],
            "cleanup_directories": [],
        }
        if "replaced_entries" in capture:
            generation_zero["replaced_entries"] = capture["replaced_entries"]
        capture["last_hash"] = _write_managed_snapshot(carrier_file.fileno(), generation_zero)

        os.fsync(parent_fd)
        named = os.stat(
            carrier_path.name,
            dir_fd=parent_fd,
            follow_symlinks=False,
        )
        held = os.fstat(carrier_file.fileno())
        if (
            not stat.S_ISREG(named.st_mode)
            or not stat.S_ISREG(held.st_mode)
            or named.st_uid != os.geteuid()
            or held.st_uid != os.geteuid()
            or stat.S_IMODE(named.st_mode) != 0o600
            or stat.S_IMODE(held.st_mode) != 0o600
            or int(named.st_dev) != capture["device"]
            or int(named.st_ino) != capture["inode"]
            or int(held.st_dev) != capture["device"]
            or int(held.st_ino) != capture["inode"]
            or not _managed_carrier_namespace_matches(capture)
            or not _managed_root_namespace_matches(capture)
        ):
            raise OSError("managed beets carrier changed before checkpoint")
        reference = _managed_carrier_reference(capture)
        capture["reference"] = reference
        lifetime = _ManagedBeetsRunLifetime(capture)
        cleanup = _ManagedBeetsRunCleanup(lifetime)
        retain_chains = True
    except BaseException:
        descriptor = carrier_file.fileno() if carrier_file is not None else carrier_fd
        if carrier_path is not None and descriptor is not None:
            try:
                held = os.fstat(descriptor)
                parent_fd = parent_chain[-1]
                named = os.stat(
                    carrier_path.name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
                if (
                    stat.S_ISREG(held.st_mode)
                    and stat.S_ISREG(named.st_mode)
                    and int(held.st_dev) == int(named.st_dev)
                    and int(held.st_ino) == int(named.st_ino)
                ):
                    os.unlink(carrier_path.name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
            except OSError:
                pass
        if carrier_file is not None:
            try:
                carrier_file.close()
            except BaseException:
                pass
        elif carrier_fd is not None:
            try:
                os.close(carrier_fd)
            except BaseException:
                pass
        raise
    finally:
        if not retain_chains:
            for descriptor in reversed((*root_chain, *parent_chain)):
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    return cleanup, capture, intent, plugin_config, album_folder


def _read_ownership_payload(capture):
    """Return a bounded manifest from our exact one-run nonce, or None."""
    if not isinstance(capture, dict):
        return None
    manifest = capture.get("_file")
    nonce = capture.get("nonce")
    if manifest is None or not isinstance(nonce, str):
        return None
    try:
        descriptor = manifest.fileno()
        manifest_stat = os.fstat(descriptor)
        if (
            not stat.S_ISREG(manifest_stat.st_mode)
            or manifest_stat.st_uid != os.geteuid()
            or manifest_stat.st_mode & 0o077
            or manifest_stat.st_size > _OWNERSHIP_MAX_BYTES
        ):
            return None
        raw = os.pread(descriptor, manifest_stat.st_size + 1, 0)
        if len(raw) != manifest_stat.st_size:
            return None
        candidates = []
        for line in reversed(raw.splitlines()):
            try:
                candidates.append(json.loads(line.decode("ascii")))
            except (UnicodeError, ValueError):
                continue
    except (AttributeError, OSError):
        return None
    expected_root = os.path.abspath(os.fspath(cfg.MUSIC_ROOT))
    for payload in candidates:
        if (
            isinstance(payload, dict)
            and type(payload.get("version")) is int
            and payload.get("version") == 1
            and payload.get("nonce") == nonce
            and type(payload.get("sealed")) is bool
            and payload.get("root") == expected_root
            and isinstance(payload.get("items"), list)
            and isinstance(payload.get("cleanup_directories", []), list)
        ):
            return payload
    return None


def _reclaim_ownership_capture(capture, payload=None):
    """Reclaim exact empty plug-in directories after an unaccepted run."""
    payload = payload or _read_ownership_payload(capture)
    if payload is None:
        return 0
    nonce = capture.get("nonce") if isinstance(capture, dict) else None
    if not isinstance(nonce, str):
        return 0
    root_fd = None
    try:
        root_fd = _open_ownership_dir(cfg.MUSIC_ROOT)
        root_stat = os.fstat(root_fd)
        root_identity = payload.get("root_identity")
        if (
            not _valid_ownership_identity(root_identity)
            or int(root_stat.st_dev) != root_identity["device"]
            or int(root_stat.st_ino) != root_identity["inode"]
        ):
            return 0
        records = payload.get("cleanup_directories", [])
        removed = _reclaim_ownership_directories(
            root_fd,
            records,
            nonce,
        )
        _strip_ownership_markers(root_fd, records, nonce)
        return removed
    except (OSError, TypeError, ValueError):
        return 0
    finally:
        if root_fd is not None:
            try:
                os.close(root_fd)
            except OSError:
                pass


# What fetchart will accept, from its own CONTENT_TYPES.
_ART_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def relocate_disc_album_artwork(album_dir) -> bool:
    """Move a staged album's root artwork beside the first disc's tracks.

    Beets gives a multi-disc album's import task the DISC directories as its
    source paths, and fetchart searches only those, so a cover sitting in the
    album root is never offered as a candidate. `beet import` moves only audio,
    so the cover is then left behind in staging. Any leftover keeps the
    download's staging run present, which the durable completion proof reads as
    a download that never finished. That stops the queue and reports the album
    as failed even though every track imported.

    The first disc folder is where Beets files this layout's album art anyway
    (Album.item_dir() is the directory of the album's first item), so moving it
    there keeps the art with the album without widening what the art guard is
    willing to publish. Single-disc albums are left alone: their album root is
    the item directory, so fetchart already sees the cover.
    """
    root = Path(album_dir)
    try:
        entries = list(root.iterdir())
    except OSError:
        return False
    if any(p.suffix.lower() in cfg.AUDIO_EXTS and p.is_file() for p in entries):
        return False
    covers = sorted(
        p for p in entries if p.suffix.lower() in _ART_EXTS and p.is_file()
    )
    if not covers:
        return False
    disc_dirs = []
    for entry in sorted(entries):
        if not entry.is_dir():
            continue
        try:
            has_audio = any(
                child.suffix.lower() in cfg.AUDIO_EXTS and child.is_file()
                for child in entry.iterdir()
            )
        except OSError:
            continue
        if has_audio:
            disc_dirs.append(entry)
    if not disc_dirs:
        return False
    target = disc_dirs[0]
    moved = False
    for cover in covers:
        try:
            rename_noreplace(AT_FDCWD, cover, AT_FDCWD, target / cover.name)
        except FileExistsError:
            continue
        except OSError as e:
            vlog(f"couldn't move {cover.name} beside the first disc: {e}")
            continue
        vlog(f"moved {cover.name} into {target.name} so beets can file it")
        moved = True
    return moved


def beets_import_paths(
    consolidate=True, *, album_dirs, source_files_out=None, album_dir=None,
    protected_paths=None, folder=None, repair_token=None, added_paths=None,
):
    """Run beets on explicit staged albums and return a success bool, or
    raise MusicDiskFull when beets stopped on a full disk.

    When supplied, ``added_paths`` receives the filed paths proved by beets.
    The fold after the import leaves ``protected_paths`` alone. ``folder`` is
    the library folder the album is filed in whether or not it exists yet.
    """
    roots = [Path(directory) for directory in album_dirs]
    if not roots:
        return True
    if album_dir is None and folder is None:
        forget_deleted_copies(roots)
    prepared_sources = source_files_out if source_files_out is not None else []
    ownership = {} if added_paths is not None else None
    override_path, cleanup, runtime = _prepare_for_beets_run(
        roots=roots, source_files_out=prepared_sources, album_dir=album_dir,
        ownership_out=ownership,
        folder=folder, **({"repair_token": repair_token} if repair_token else {}),
    )
    if cleanup is None:
        return False
    intended_audio = tuple(
        receipt for receipt in prepared_sources if receipt.path.suffix.lower() in cfg.AUDIO_EXTS
    )
    last_old_id = _highest_album_id() if album_dir is not None else None
    started_ns = time.time_ns()
    ok, kind = _beets_direct(
        override_path,
        cleanup,
        [str(directory) for directory in roots],
        intended_audio=intended_audio,
        ownership_capture=ownership,
        beets_runtime=runtime,
    )
    if not ok:
        _clean_up_failed_import(roots, (album_dir, folder), started_ns)
        _forget_failed_import_rows(roots)
    if kind == "disk_full":
        raise MusicDiskFull
    if ok and album_dir is not None and not _consolidation_path_is_protected(
            album_dir, protected_paths):
        forget_replaced_beets_entries(folder=album_dir)
    if ok and consolidate:
        _consolidate_duplicate_albums(protected_paths=protected_paths)
    elif ok and album_dir is not None:
        # Beets files tracks added to an album as an album of their own.
        _consolidate_duplicate_albums(
            protected_paths=protected_paths, folders=[album_dir],
            last_old_id=last_old_id)
    if ok and ownership:
        files, directories = {}, {}
        for item in ownership.get("result", {}).get("items", ()):
            for entry in (item, *item.get("companions", ())):
                relative = entry.get("relative")
                if _ownership_relative_parts(relative) and _valid_ownership_identity(entry.get("file")):
                    files[str(cfg.MUSIC_ROOT / relative)] = (None, entry["file"])
            for entry in item.get("created_directories", ()):
                relative = entry.get("relative")
                if _ownership_relative_parts(relative) and _valid_ownership_identity(entry):
                    directories[str(cfg.MUSIC_ROOT / relative)] = entry
        if files:
            added_paths.update(files=files, directories=directories)
    return ok


class ImportedThenInterrupted(KeyboardInterrupt):
    """Ctrl-C landed after beets had imported the album."""


class MusicDiskFull(OSError):
    """Beets stopped because the disk, or the quota, it files albums on is
    full. Every download lane stops its run on this."""

    MESSAGE = ("Out of disk space during library import. Free some space in "
               "the music folder, then retry")

    def __init__(self):
        super().__init__(errno.ENOSPC, self.MESSAGE)

    def __str__(self):
        return self.MESSAGE


def beets_import_albums(album_dirs, *, ownership_out=None, album_dir=None,
                        places=None, folder=None, failure_out=None, on_import=None):
    """Run beets import scoped to ``album_dirs`` and return one of:

    - ``"ok"``: import succeeded.
    - ``"timeout"``: the idle-timeout guard fired; the executor decides
      whether to retry based on ``cfg.BEETS_MAX_ATTEMPTS``.
    - ``"disk_full"``: beets stopped on a full disk or quota.
    - ``"error"``: any other failure (config missing, non-zero exit,
      silent skip). The executor won't retry these.

    A failed run's partial copies in the library, and the folders it made
    that are left empty, are removed.

    Consolidation is left to the caller (run once per batch instead of per
    album, since the duplicate-album fold is a library-wide pass), apart
    from the folder of an album ``album_dir`` adds tracks to. ``places``
    maps a track's ISRC to its path in that folder, without the extension.
    ``folder`` files the album in that library folder whether or not it
    exists yet. ``failure_out`` gets "permission_denied", the folder beets
    was not allowed to write in, when that stopped it.
    """
    if not album_dirs:
        return "ok"
    if album_dir is None and folder is None:
        forget_deleted_copies(album_dirs)
    prepared_sources = []
    override_path, cleanup, runtime = _prepare_for_beets_run(
        roots=album_dirs,
        ownership_out=ownership_out,
        source_files_out=prepared_sources,
        album_dir=album_dir,
        places=places,
        folder=folder,
    )
    if cleanup is None:
        return "error"
    intended_audio = tuple(
        receipt for receipt in prepared_sources if receipt.path.suffix.lower() in cfg.AUDIO_EXTS
    )
    last_old_id = _highest_album_id() if album_dir is not None else None
    started_ns = time.time_ns()
    ok, kind = _beets_direct(
        override_path,
        cleanup,
        [str(d) for d in album_dirs],
        ownership_capture=ownership_out,
        intended_audio=intended_audio,
        beets_runtime=runtime,
        failure_out=failure_out,
    )
    if not ok:
        _clean_up_failed_import(album_dirs, (album_dir, folder), started_ns)
        _forget_failed_import_rows(album_dirs)
    if ok and album_dir is not None:
        try:
            settle_tracks_added_to_album(album_dir, last_old_id)
        except KeyboardInterrupt:
            raise ImportedThenInterrupted from None
    if ok and on_import is not None and ownership_out and ownership_out.get("result"):
        on_import(ownership_out["result"])
    return "ok" if ok else kind


def settle_tracks_added_to_album(album_dir, last_old_id):
    """Drop the beets entries of tracks an import into ``album_dir`` replaced
    and join the album entry it made to the folder's own. ``last_old_id`` is
    the newest album id before that import."""
    forget_replaced_beets_entries(folder=album_dir)
    # Beets files tracks added to an album as an album of their own.
    _consolidate_duplicate_albums(folders=[album_dir], last_old_id=last_old_id)


def beets_import_managed(
    album_dirs,
    bindings,
    *,
    owner,
    on_reservation,
    on_intent,
    authority_check=None,
    album_dir=None,
):
    """Run one non-retrying import with durable slot-to-file evidence.
    ``album_dir`` is the existing folder of an album the download replaces."""
    owner = normalise_recovery_owner(owner)
    if owner is None:
        raise ValueError("managed beets import requires an owner")
    if not callable(on_reservation) or not callable(on_intent):
        raise ValueError("managed beets import requires reservation and intent checkpoints")
    if authority_check is not None and not callable(authority_check):
        raise ValueError("managed beets authority check must be callable")
    if authority_check is not None:
        authority_check()
    roots = _normalise_managed_roots(album_dirs)
    if roots is None:
        return ManagedBeetsImportResult("refused", None)
    if album_dir is None:
        forget_deleted_copies(roots)
    try:
        prepared = _run_managed_sigint_deferred(
            lambda: _prepare_managed_beets_run(
                roots,
                bindings,
                owner,
                on_reservation=on_reservation,
                album_dir=album_dir,
            )
        )
    except Exception:
        return ManagedBeetsImportResult("refused", None)
    if prepared is None:
        problem = beets_runtime_problem()
        if problem is not None:
            log.info(fmt(C.RED, f"  ✗  Beets cannot import: {problem}"))
        return ManagedBeetsImportResult("refused", None)
    cleanup, capture, intent, plugin_config, album_folder = prepared
    reference = capture["reference"]
    reservation = capture["reservation"]
    try:
        checkpoint_carrier = {
            **reference,
            "owner": dict(reference["owner"]),
        }
        on_intent(
            {
                "version": 1,
                "kind": "managed-beets",
                "owner": dict(owner),
                "carrier": checkpoint_carrier,
            }
        )
        if authority_check is not None:
            authority_check()
    except BaseException as exc:
        cleanup_error = _finish_beets_cleanup(cleanup)
        if cleanup_error is not None and not isinstance(cleanup_error, Exception):
            cleanup_error.add_note(f"beets intent callback also failed: {exc}")
            raise cleanup_error.with_traceback(cleanup_error.__traceback__)
        if isinstance(exc, Exception):
            return ManagedBeetsImportResult("refused", reference, reservation=reservation)
        if cleanup_error is not None:
            exc.add_note(f"beets intent cleanup also failed: {cleanup_error}")
        raise
    override_path = None
    try:
        current_intent = _normalise_managed_bindings(intent, roots)
        if current_intent == intent:
            override_path = _prepare_managed_override(
                capture, plugin_config, album_folder=album_folder)
    except Exception:
        current_intent = None
    except BaseException as exc:
        cleanup_error = _finish_beets_cleanup(cleanup)
        if cleanup_error is not None and not isinstance(cleanup_error, Exception):
            cleanup_error.add_note(f"beets pre-spawn validation also failed: {exc}")
            raise cleanup_error.with_traceback(cleanup_error.__traceback__)
        if cleanup_error is not None:
            exc.add_note(f"beets pre-spawn cleanup also failed: {cleanup_error}")
        raise
    if current_intent != intent:
        cleanup_error = _finish_beets_cleanup(cleanup)
        if cleanup_error is not None and not isinstance(cleanup_error, Exception):
            raise cleanup_error.with_traceback(cleanup_error.__traceback__)
        return ManagedBeetsImportResult(
            "refused",
            reference,
            spawned=False,
            reservation=reservation,
        )
    intended_audio = tuple(intent)
    started_ns = time.time_ns()
    failure = {}
    try:
        ok, kind = _beets_direct(
            override_path,
            cleanup,
            [str(directory) for directory in roots],
            intended_audio=intended_audio,
            managed_capture=capture,
            before_managed_spawn=authority_check,
            failure_out=failure,
        )
    except Exception:
        spawned = capture.get("spawned") is True
        return ManagedBeetsImportResult(
            "uncertain" if spawned else "refused",
            reference,
            spawned=spawned,
            reservation=reservation,
        )
    evidence = capture.get("result") if ok else None
    spawned = capture.get("spawned") is True
    if not ok and spawned:
        _clean_up_failed_import(roots, (album_dir,), started_ns)
    if not ok or evidence is None:
        return ManagedBeetsImportResult(
            "uncertain" if spawned else "refused",
            reference,
            spawned=spawned,
            reservation=reservation,
            disk_full=kind == "disk_full",
            permission_denied=failure.get("permission_denied"),
        )
    return ManagedBeetsImportResult(
        "ok",
        reference,
        evidence=evidence,
        spawned=spawned,
        reservation=reservation,
        replaced_entries=capture.get("replaced_entries"),
    )


def _wait_for_beets_completion(completion):
    error = None
    while True:
        try:
            if completion.is_set():
                return error
            completion.wait()
        except BaseException as exc:
            if error is None:
                error = exc


def _set_beets_event(event):
    error = None
    while True:
        try:
            event.set()
            if event.is_set():
                return error
        except BaseException as exc:
            if error is None:
                error = exc


def _finish_beets_thread(thread, completion):
    error = _wait_for_beets_completion(completion)
    while True:
        try:
            thread.join()
            return error
        except BaseException as exc:
            if error is None:
                error = exc


def _spawn_owned_beets_process(owner, args, *, before_spawn=None, **options):
    """Spawn under a guardian that remains until the child is reaped."""
    factory = subprocess.Popen
    process = None
    if factory is _SYSTEM_POPEN:
        options["start_new_session"] = True
        process = factory.__new__(factory)
        process._child_created = False

    spawn_completion = threading.Event()
    retire_request = threading.Event()
    retire_completion = threading.Event()
    owner.update(
        {
            "cancel": False,
            "error": None,
            "retired": False,
            "retirement_error": None,
            "spawn_attempted": False,
            "spawn_completion": spawn_completion,
            "retire_request": retire_request,
            "retire_completion": retire_completion,
        }
    )

    def _guardian():
        try:
            if retire_request.is_set():
                owner["cancel"] = True
            if not owner["cancel"]:
                if before_spawn is not None:
                    before_spawn()
                owner["spawn_attempted"] = True
                if process is not None:
                    factory.__init__(process, args, **options)
                else:
                    owner["process"] = factory(args, **options)
        except BaseException as exc:
            owner["error"] = exc
        finally:
            completion_error = _set_beets_event(spawn_completion)
            if owner["error"] is None:
                owner["error"] = completion_error
            elif completion_error is not None:
                owner["error"].add_note("beets spawn completion signalling also failed")

        try:
            if owner["error"] is None and not owner["cancel"]:
                wait_error = _wait_for_beets_completion(retire_request)
                if wait_error is not None:
                    owner["retirement_error"] = wait_error
            process_to_retire = owner.get("process")
            if process_to_retire is not None:
                retirement_error, _proven = _retire_beets_process_now(
                    process_to_retire,
                    spawn_attempted=owner["spawn_attempted"],
                    require_group_drain=factory is _SYSTEM_POPEN,
                )
                if owner["retirement_error"] is None:
                    owner["retirement_error"] = retirement_error
                elif retirement_error is not None:
                    owner["retirement_error"].add_note("beets process retirement also failed")
        finally:
            owner["retired"] = True
            completion_error = _set_beets_event(retire_completion)
            if owner["retirement_error"] is None:
                owner["retirement_error"] = completion_error
            elif completion_error is not None:
                owner["retirement_error"].add_note(
                    "beets retirement completion signalling also failed"
                )

    thread = threading.Thread(target=_guardian, daemon=True)
    owner["thread"] = thread
    owner["process"] = process
    start_error = None
    try:
        thread.start()
    except BaseException as exc:
        start_error = exc

    wait_error = None
    if thread.ident is not None:
        wait_error = _wait_for_beets_completion(spawn_completion)

    error = start_error or wait_error or owner["error"]
    if error is not None:
        request_error = _set_beets_event(retire_request)
        retirement_error = None
        if thread.ident is not None:
            retirement_error = _finish_beets_thread(thread, retire_completion)
        else:
            owner["process"] = None
            owner["retired"] = True
            completion_error = _set_beets_event(retire_completion)
            if retirement_error is None:
                retirement_error = completion_error
        retirement_error = retirement_error or owner["retirement_error"] or request_error
        secondary = owner["error"]
        if secondary is not None and secondary is not error:
            error.add_note(f"beets process creation also failed: {secondary}")
        if retirement_error is not None:
            error.add_note(f"beets process cleanup also failed: {retirement_error}")
        raise error.with_traceback(error.__traceback__)
    return owner.get("process")


def _kill_beets_process_group(proc):
    if isinstance(proc, _SYSTEM_POPEN):
        pid = getattr(proc, "pid", None)
        if type(pid) is int and pid > 0:
            try:
                pgid = os.getpgid(pid)
                if pgid == pid and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
                    return pgid
            except OSError:
                pass
    proc.kill()
    return None


def _process_group_has_non_zombie_member(pgid):
    try:
        entries = os.scandir("/proc")
    except OSError:
        raise
    with entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            try:
                raw = Path(entry.path, "stat").read_bytes()
            except (FileNotFoundError, ProcessLookupError):
                continue
            closing = raw.rfind(b")")
            fields = raw[closing + 1 :].split() if closing >= 0 else ()
            if len(fields) < 3:
                raise OSError(
                    errno.EIO,
                    "could not verify the retired beets process group",
                )
            try:
                member_group = int(fields[2])
            except ValueError as exc:
                raise OSError(
                    errno.EIO,
                    "could not verify the retired beets process group",
                ) from exc
            if member_group == pgid and fields[0] not in {b"Z", b"X"}:
                return True
    return False


def _wait_for_beets_process_group_exit(pgid):
    error = None
    deadline = time.monotonic() + 10
    while True:
        try:
            if not _process_group_has_non_zombie_member(pgid):
                return error, True
            if time.monotonic() >= deadline:
                return error or OSError(
                    errno.ETIMEDOUT,
                    "beets process group did not retire; restart required",
                ), False
            time.sleep(0.01)
        except Exception as exc:
            return error or exc, False
        except BaseException as exc:
            if error is None:
                error = exc


def _retire_beets_process_now(proc, *, spawn_attempted, require_group_drain):
    error = None
    killed = False
    group_drained = False
    process_group = None
    reaped = False
    while True:
        try:
            if isinstance(proc, _SYSTEM_POPEN) and getattr(proc, "pid", None) is None:
                if spawn_attempted:
                    return error or OSError(
                        errno.EBUSY,
                        "beets child identity is uncertain; restart required",
                    ), False
                return error, True
            if getattr(proc, "returncode", None) is not None:
                if require_group_drain and not group_drained:
                    process_group = getattr(proc, "pid", None)
                    if (
                        type(process_group) is not int
                        or process_group <= 0
                        or process_group == os.getpgrp()
                    ):
                        return error or OSError(
                            errno.EBUSY,
                            "beets process-group identity is uncertain; restart required",
                        ), False
                    group_error, group_drained = _wait_for_beets_process_group_exit(process_group)
                    if error is None:
                        error = group_error
                    elif group_error is not None:
                        error.add_note("beets process-group verification also failed")
                if not group_drained and require_group_drain:
                    return error or OSError(
                        errno.EBUSY,
                        "beets process-group retirement is uncertain; restart required",
                    ), False
                return error, True
            if reaped:
                proven = not require_group_drain or group_drained
                if not proven and error is None:
                    error = OSError(
                        errno.EBUSY,
                        "beets process-group retirement is uncertain; restart required",
                    )
                return error, proven
            if not killed:
                process_group = _kill_beets_process_group(proc)
                killed = True
                continue
            if process_group is not None and not group_drained:
                group_error, group_drained = _wait_for_beets_process_group_exit(process_group)
                if error is None:
                    error = group_error
                elif group_error is not None:
                    error.add_note("beets process-group verification also failed")
                if not group_drained:
                    return error, False
                continue
            proc.wait()
            reaped = True
        except ProcessLookupError:
            killed = True
        except Exception as exc:
            return error or exc, False
        except BaseException as exc:
            if error is None:
                error = exc


def _retire_beets_process(owner):
    if owner.get("retired"):
        return owner.get("retirement_error")
    request_error = _set_beets_event(owner["retire_request"])
    thread = owner.get("thread")
    if thread is None or thread.ident is None:
        owner["cancel"] = True
        owner["process"] = None
        owner["retired"] = True
        completion_error = _set_beets_event(owner["retire_completion"])
        return owner.get("retirement_error") or completion_error or request_error
    thread_error = _finish_beets_thread(thread, owner["retire_completion"])
    return owner["retirement_error"] or thread_error or request_error


def _close_beets_process_streams(proc):
    error = None
    for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        close = getattr(stream, "close", None)
        if not callable(close) or getattr(stream, "closed", False):
            continue
        try:
            close()
        except BaseException as exc:
            if error is None:
                error = exc
    return error


def _read_cancellable_beets_pipe(stream, stop, consume):
    """Drain one child pipe without depending on every writer reaching EOF."""
    try:
        descriptor = stream.fileno()
    except (AttributeError, OSError, TypeError, ValueError):
        # Small process doubles in focused tests expose an iterator rather than
        # a real pipe. Keep that path simple while production uses pollable fds.
        for chunk in stream:
            if stop.is_set():
                return
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            consume(chunk)
        return

    # poll, not select: with the open-file limit raised, a scan holding an
    # artist folder open can push this pipe past select's 1024 ceiling.
    poller = select.poll()
    poller.register(descriptor, select.POLLIN)
    remaining_stop_drains = 16
    while True:
        stopping = stop.is_set()
        try:
            ready = poller.poll(0 if stopping else 100)
        except OSError:
            return
        if not ready:
            if stopping:
                return
            continue
        try:
            chunk = os.read(descriptor, 64 * 1024)
        except BlockingIOError:
            continue
        except OSError:
            return
        if not chunk:
            return
        consume(chunk)
        if stopping:
            remaining_stop_drains -= 1
            if remaining_stop_drains <= 0:
                return


def _wait_owned_beets_process_without_reaping(process, timeout):
    """Wait for the session leader while retaining its process-group anchor."""
    if not isinstance(process, _SYSTEM_POPEN):
        process.wait(timeout=timeout)
        return

    deadline = None if timeout is None else time.monotonic() + timeout
    options = os.WEXITED | os.WNOHANG | os.WNOWAIT
    while True:
        if os.waitid(os.P_PID, process.pid, options) is not None:
            return
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(0.01)


def _run_owned_beets_capture(args, *, env, timeout, before_spawn=None):
    owner = {"process": None}
    caught = None
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    reader_stop = threading.Event()
    readers = []
    reader_errors = []

    def start_reader(name, stream):
        done = threading.Event()

        def read_pipe():
            try:
                _read_cancellable_beets_pipe(stream, reader_stop, buffers[name].extend)
            except BaseException as exc:
                reader_errors.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=read_pipe, daemon=True)
        thread.start()
        readers.append((thread, done))

    try:
        process = _spawn_owned_beets_process(
            owner,
            args,
            before_spawn=before_spawn,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            start_reader("stdout", process.stdout)
            start_reader("stderr", process.stderr)
            _wait_owned_beets_process_without_reaping(process, timeout)
        except BaseException as exc:
            caught = exc
    except BaseException as exc:
        caught = exc

    retirement_error = None
    stream_error = None
    reader_stop.set()
    if "thread" in owner:
        retirement_error = _retire_beets_process(owner)
    for thread, done in readers:
        reader_error = _finish_beets_thread(thread, done)
        if reader_error is not None and not reader_errors:
            reader_errors.append(reader_error)
    process = owner.get("process")
    if process is not None:
        stream_error = _close_beets_process_streams(process)
    cleanup_error = (
        retirement_error or stream_error or (reader_errors[0] if reader_errors else None)
    )
    if caught is not None:
        if cleanup_error is not None:
            caught.add_note(f"beets process cleanup also failed: {cleanup_error}")
        raise caught.with_traceback(caught.__traceback__)
    if cleanup_error is not None:
        raise cleanup_error.with_traceback(cleanup_error.__traceback__)
    return subprocess.CompletedProcess(
        args,
        process.returncode,
        bytes(buffers["stdout"]).decode("utf-8", errors="replace"),
        bytes(buffers["stderr"]).decode("utf-8", errors="replace"),
    )


def _wait_or_idle_kill(proc, last_output):
    """Block until proc exits. Raise subprocess.TimeoutExpired ONLY if it emits
    no output for cfg.BEETS_TIMEOUT seconds, indicating a genuinely hung import (DB
    lock, an unexpected prompt, a deadlocked plugin).
    """
    idle_limit = cfg.BEETS_TIMEOUT
    if isinstance(proc, _SYSTEM_POPEN):
        # Observe the session leader's exit without reaping it. Keeping that
        # zombie leader in the process table anchors its numeric process-group
        # identity until the guardian has drained the whole group; signalling a
        # PGID after wait() reaps the leader can instead hit an unrelated group
        # if the number is reused in the gap.
        wait_options = os.WEXITED | os.WNOHANG | os.WNOWAIT
        while True:
            result = os.waitid(os.P_PID, proc.pid, wait_options)
            if result is not None:
                return
            if idle_limit and idle_limit > 0 and (time.monotonic() - last_output[0] > idle_limit):
                raise subprocess.TimeoutExpired(proc.args, idle_limit)
            time.sleep(0.01)
    while True:
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            if idle_limit and idle_limit > 0 and (time.monotonic() - last_output[0] > idle_limit):
                raise  # no output for idle_limit s → assume hung
            # still running and recently active (or guard disabled) → wait


def _count_audio_under(paths, *, include_retry=False):
    """Total audio files under the given import paths, ignoring the parked-retry
    subtree. beets imports by moving files into the library, so a before/after
    count tells a real import (the staged tracks left) from an exit-0 run that
    moved nothing."""
    exts = set(cfg.AUDIO_EXTS)
    n = 0
    for p in paths:
        root = Path(p)
        if not root.exists():
            continue
        try:
            for f in root.rglob("*"):
                if (
                    f.is_file()
                    and f.suffix.lower() in exts
                    and (include_retry or not _under_retry_dir(f))
                ):
                    n += 1
        except OSError:
            continue
    return n


# Beets copies a track it moves to another disk into '.<name>.<random>.beets'
# beside where it goes, and leaves that copy behind when the copy fails.
_BEETS_PARTIAL_RE = re.compile(r"\.(.+)\.[a-z0-9_]{8}\.beets", re.DOTALL)


def _changed_subfolders(parent, since_ns):
    try:
        with os.scandir(parent) as entries:
            return [Path(entry.path) for entry in entries
                    if entry.is_dir(follow_symlinks=False)
                    and entry.stat(follow_symlinks=False).st_mtime_ns >= since_ns]
    except OSError:
        return []


def _clean_up_failed_import(roots, folders, since_ns):
    """Remove what an import that began at ``since_ns`` and failed left in
    the library: Beets' partial copies of the tracks staged under ``roots``,
    then the folders it made that hold nothing, in ``folders`` or a library
    folder changed since then."""
    # FAT keeps times to 2 seconds, and a share's clock can run a little behind.
    changed_since = since_ns - 5_000_000_000
    folders = _changed_library_folders(folders, changed_since)
    _remove_beets_partials(roots, folders, changed_since)
    # A new folder's birth time can trail the clock read above by a tick.
    _remove_new_empty_folders(folders, since_ns - 1_000_000_000)


def _changed_library_folders(folders, since_ns):
    """``folders``, then the folders up to three levels below them and below
    the library root that changed since ``since_ns``."""
    folders = [Path(folder) for folder in folders if folder is not None]
    level = [Path(cfg.MUSIC_ROOT), *folders]
    for _depth in range(3):
        level = [child for parent in level
                 for child in _changed_subfolders(parent, since_ns)]
        folders.extend(level)
    return list(dict.fromkeys(folders))


def remove_partial_copies(roots, folders=()):
    """Remove the partial copies of the tracks staged under ``roots`` that a
    stop left where Beets was copying them, in ``folders`` or a library
    folder changed since those tracks were written."""
    written = []
    for root in roots:
        try:
            written.extend(path.stat().st_mtime_ns for path in Path(root).rglob("*")
                           if path.suffix.lower() in cfg.AUDIO_EXTS and path.is_file())
        except OSError:
            continue
    if written:
        since_ns = min(written) - 5_000_000_000
        _remove_beets_partials(
            roots, _changed_library_folders(folders, since_ns), since_ns)


def _forget_failed_import_rows(roots):
    """Drop the rows a failed import added for the tracks staged under
    ``roots``, which would otherwise make the next import of the album a
    second album, filed as 'Album [2]' by a template with %aunique."""
    try:
        database = beets_db.path()
        if database is None or not database.stat().st_size:
            return
    except OSError:
        return
    for root in roots:
        forget_staged_beets_rows((), folder=root)


def _remove_beets_partials(roots, folders, since_ns):
    """Remove the partial copies in ``folders`` that have Beets' temporary
    name for a track, were written since ``since_ns``, and hold the start of
    a track still staged under ``roots``."""
    staged = []
    for root in roots:
        try:
            staged.extend(path for path in Path(root).rglob("*")
                          if path.suffix.lower() in cfg.AUDIO_EXTS and path.is_file())
        except OSError:
            continue
    if not staged:
        return
    for folder in folders:
        try:
            with os.scandir(folder) as entries:
                names = [entry.name for entry in entries]
        except OSError:
            continue
        for name in names:
            match = _BEETS_PARTIAL_RE.fullmatch(name)
            if match is None or Path(match.group(1)).suffix.lower() not in cfg.AUDIO_EXTS:
                continue
            path = folder / name
            try:
                value = os.lstat(path)
                if not stat.S_ISREG(value.st_mode) or value.st_mtime_ns < since_ns:
                    continue
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with open(fd, "rb") as partial:
                    if _staged_identity(os.fstat(fd)) != _staged_identity(value):
                        continue
                    head = partial.read(1 << 16)
                if not any(_holds_start(source, value.st_size, head) for source in staged):
                    continue
            except OSError:
                continue
            if delete_verified(path, _staged_identity(value)):
                log.info(fmt(C.GRAY, f"     Removed the partial copy Beets left at {path}."))


def _remove_new_empty_folders(folders, since_ns):
    """Remove the library folders among ``folders`` made since ``since_ns``
    that hold nothing at all, deepest first, so a retry files the album
    under its usual name rather than beside an empty folder of that name.
    A disk that doesn't record when a folder was made keeps them."""
    from qobuz_librarian.library.migrate import _directory_identity

    root = Path(cfg.MUSIC_ROOT)
    for folder in sorted(folders, key=lambda path: len(path.parts), reverse=True):
        if folder.name.startswith(".") or root not in folder.parents:
            continue
        try:
            parent_fd = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            folder_fd = os.open(folder.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                                | os.O_CLOEXEC, dir_fd=parent_fd)
            try:
                identity = _directory_identity(folder_fd)
                empty = not os.listdir(folder_fd)
            finally:
                os.close(folder_fd)
            named = os.stat(folder.name, dir_fd=parent_fd, follow_symlinks=False)
            if (not empty or identity[4] * 1_000_000_000 + identity[5] < since_ns
                    or (named.st_dev, named.st_ino) != (identity[1], identity[2])):
                continue
            os.rmdir(folder.name, dir_fd=parent_fd)
        except OSError:
            continue
        finally:
            os.close(parent_fd)
        log.info(fmt(C.GRAY, f"     Removed the empty folder {folder} the import made."))


def _holds_start(path, size, head):
    """Whether the file at ``path`` is at least ``size`` bytes and begins
    with ``head``."""
    try:
        with open(path, "rb") as source:
            return (os.fstat(source.fileno()).st_size >= size
                    and source.read(len(head)) == head)
    except OSError:
        return False


def _prune_empty_staging_dirs(paths):
    """Remove the empty folders an import left under its staged roots, never
    a top-level per-run root or anything in the retry folder."""
    staging = Path(os.path.abspath(os.fspath(cfg.STAGING_DIR)))
    for raw in paths:
        root = Path(os.path.abspath(os.fspath(raw)))
        parts = () if root == staging else _merge_relative_parts(staging, root)
        if parts is None or parts[:1] == (cfg.BEETS_RETRY_DIR,):
            continue
        for directory, _subdirs, _files in os.walk(root, topdown=False):
            relative = Path(directory).relative_to(staging).parts
            if len(relative) > 1 and relative[0] != cfg.BEETS_RETRY_DIR:
                _remove_empty_dir(directory)
        for depth in range(len(parts) - 1, 1, -1):
            _remove_empty_dir(staging.joinpath(*parts[:depth]))


def _finish_beets_cleanup(cleanup):
    interrupted = None
    while True:
        try:
            cleanup()
            return interrupted
        except Exception as exc:
            if interrupted is not None:
                interrupted.add_note(f"beets cleanup retry also failed: {exc}")
                return interrupted
            return exc
        except BaseException as exc:
            if interrupted is None:
                interrupted = exc


def _beets_direct(
    override_path,
    cleanup_fn,
    paths,
    *,
    ownership_capture=None,
    intended_audio=None,
    managed_capture=None,
    beets_runtime=None,
    before_managed_spawn=None,
    failure_out=None,
):
    result = None
    caught = None
    try:
        result = _beets_direct_guarded(
            override_path,
            paths,
            ownership_capture=ownership_capture,
            intended_audio=intended_audio,
            managed_capture=managed_capture,
            beets_runtime=beets_runtime,
            before_managed_spawn=before_managed_spawn,
            failure_out=failure_out,
        )
    except BaseException as exc:
        caught = exc

    cleanup_error = _finish_beets_cleanup(cleanup_fn)
    if cleanup_error is not None:
        if caught is not None:
            caught.add_note(f"beets run cleanup also failed: {cleanup_error}")
        else:
            caught = cleanup_error
    if caught is not None:
        raise caught.with_traceback(caught.__traceback__)
    return result


def _staged_tracks_unchanged(intended_audio, managed):
    """Whether every exact staged track is still the file that was captured."""
    if managed:
        return bool(intended_audio) and all(
            _valid_managed_binding(record)
            and staging_mod.capture_file(
                record["path"],
                expected=tuple(record["identity"]),
            )
            is not None
            for record in intended_audio
        )
    return bool(intended_audio) and all(
        staging_mod.capture_file(receipt.path, expected=receipt.identity) is not None
        for receipt in intended_audio
    )


def _beets_import_command(override_path, paths, managed_capture, beets_runtime):
    """The checked runtime and its ``beet import`` command, or None when the
    runtime is no longer the one that was checked."""
    managed = isinstance(managed_capture, dict)
    runtime = managed_capture.get("_beets_runtime") if managed else beets_runtime
    if not _beets_runtime_matches(runtime):
        return None
    cmd = [runtime.python, "-I", str(_managed_beets_entrypoint())]
    if not managed:
        cmd.append("--run-beets")
    if override_path:
        cmd += ["-c", str(override_path)]
    cmd += ["import", *paths]
    return runtime, cmd


def _beets_child_env(override_path, paths, ownership_capture, managed_capture):
    """The environment and Popen options that hand beets its ownership
    descriptors, or None when a managed capture is not fit to pass on."""
    config_dir = os.path.abspath(os.fspath(cfg.BEETS_CONFIG_DIR))
    beet_env = {**cfg.child_env(), "BEETSDIR": config_dir}
    for variable in _OWNERSHIP_ENV_KEYS:
        beet_env.pop(variable, None)
    popen_options = {}
    if isinstance(ownership_capture, dict):
        descriptor = ownership_capture.get("fd")
        nonce = ownership_capture.get("nonce")
        if type(descriptor) is int and descriptor >= 3 and isinstance(nonce, str):
            beet_env[_OWNERSHIP_FD_ENV] = str(descriptor)
            beet_env[_OWNERSHIP_NONCE_ENV] = nonce
            beet_env[_OWNERSHIP_SOURCE_ROOTS_ENV] = json.dumps(
                [os.path.abspath(os.fspath(path)) for path in paths]
            )
            popen_options["pass_fds"] = (descriptor,)
    if isinstance(managed_capture, dict):
        manifest = managed_capture.get("_file")
        nonce = managed_capture.get("nonce")
        override_descriptor = managed_capture.get("_override_fd")
        try:
            descriptor = manifest.fileno()
            override_stat = os.fstat(override_descriptor)
            required_seals = _REQUIRED_SEALS
            override_seals = fcntl.fcntl(override_descriptor, _F_GET_SEALS)
        except (AttributeError, OSError, TypeError):
            descriptor = None
            override_stat = None
            override_seals = 0
        managed_ready = (
            type(descriptor) is int
            and descriptor >= 3
            and type(override_descriptor) is int
            and override_descriptor >= 3
            and isinstance(nonce, str)
            and override_path == Path(f"/proc/self/fd/{override_descriptor}")
            and override_stat is not None
            and stat.S_ISREG(override_stat.st_mode)
            and override_stat.st_uid == os.geteuid()
            and stat.S_IMODE(override_stat.st_mode) == 0o400
            and override_stat.st_size > 0
            and override_seals & required_seals == required_seals
            and _managed_generation_zero_matches(managed_capture)
        )
        if not managed_ready:
            return None
        beet_env[_OWNERSHIP_FD_ENV] = str(descriptor)
        beet_env[_OWNERSHIP_NONCE_ENV] = nonce
        beet_env[_OWNERSHIP_SOURCE_ROOTS_ENV] = json.dumps(
            [os.path.abspath(os.fspath(path)) for path in paths]
        )
        beet_env[_OWNERSHIP_MODE_ENV] = _MANAGED_OWNERSHIP_MODE
        pass_fds = set(popen_options.get("pass_fds", ()))
        pass_fds.add(descriptor)
        pass_fds.add(override_descriptor)
        popen_options["pass_fds"] = tuple(sorted(pass_fds))
    return beet_env, popen_options


class _BeetsOutput:
    """What beets prints as it arrives: kept for the verdict, logged, and read
    for which album the import is on."""

    def __init__(self, staging_root, total_albums):
        self.staging_root = staging_root
        self.total_albums = total_albums
        self.lines = []
        # A list of one: the idle watchdog reads it while the reader writes.
        self.last_output = [time.monotonic()]
        self._in_traceback = False
        self._last_album = None
        self._seen_albums = 0

    def handle_line(self, line):
        self.lines.append(line)
        stripped = line.strip()
        if not stripped:
            return
        # Staging-path echoes are too noisy for the log, but they're the
        # signal that tells us which album beets is on.
        album = _beets_progress_album(stripped, self.staging_root)
        if album is not None:
            if album != self._last_album:
                self._last_album = album
                self._seen_albums += 1
                report_progress("Importing into your library", self._seen_albums,
                                self.total_albums, album)
            return
        # Route through the shared logger so the web UI's SSE stream
        # sees beets output too (raw sys.stdout would only land in
        # docker logs, leaving the job page silent during import).
        self._in_traceback = _traceback_line(line, self._in_traceback)
        _log_beets_output(fmt(C.GRAY, "    " + line.rstrip()), self._in_traceback)

    def read(self, stream, stop):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = [""]

        def consume(chunk):
            self.last_output[0] = time.monotonic()
            pending[0] += decoder.decode(chunk)
            while "\n" in pending[0]:
                line, pending[0] = pending[0].split("\n", 1)
                self.handle_line(line + "\n")

        _read_cancellable_beets_pipe(stream, stop, consume)
        pending[0] += decoder.decode(b"", final=True)
        if pending[0]:
            self.handle_line(pending[0])


def _run_beets_process(cmd, runtime, beet_env, popen_options, output, paths,
                       managed_capture, before_managed_spawn):
    """Start beets, read its output until it exits, and retire it whatever
    happened. Returns ``(process, error, spawn_failed)``; a failure to retire
    it is the error, or a note on the one already caught."""
    reader_start = threading.Event()
    reader_done = threading.Event()
    reader_stop = threading.Event()
    reader_cancelled = [False]

    def _reader():
        try:
            reader_start.wait()
            if not reader_cancelled[0]:
                output.read(proc.stdout, reader_stop)
        finally:
            reader_done.set()

    process_owner = {"process": None}
    proc = None
    reader = None
    wait_error = None
    retirement_error = None
    spawn_failed = False
    _report_import_window(True)
    try:
        try:

            def prepare_managed_spawn():
                if before_managed_spawn is not None:
                    before_managed_spawn()
                _append_managed_launch_boundary_for_runtime(managed_capture)
                if before_managed_spawn is not None:
                    before_managed_spawn()

            def spawn():
                return _spawn_owned_beets_process(
                    process_owner,
                    cmd,
                    before_spawn=(
                        prepare_managed_spawn
                        if isinstance(managed_capture, dict)
                        else (
                            (lambda: _require_beets_runtime(runtime))
                            if runtime is not None
                            else None
                        )
                    ),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=beet_env,
                    # Own session so a terminal Ctrl-C doesn't hit beets
                    # mid-import directly. The controlled path retires it.
                    start_new_session=True,
                    **popen_options,
                )

            proc = (
                _run_managed_sigint_deferred(spawn)
                if isinstance(managed_capture, dict)
                else spawn()
            )
        except BaseException as exc:
            wait_error = exc
            spawn_failed = True

        if wait_error is None:
            # Carry the spawning job's context onto the reader thread so its
            # output reaches the job-specific SSE stream.
            reader = threading.Thread(target=wrap_thread_target(_reader), daemon=True)
            try:
                reader.start()
                reader_start.set()
                _wait_or_idle_kill(proc, output.last_output)
            except BaseException as exc:
                if reader.ident is None:
                    reader_cancelled[0] = True
                reader_start.set()
                wait_error = exc
    finally:
        _report_import_window(False)
        proc = process_owner.get("process")
        reader_stop.set()
        if "thread" in process_owner:
            retirement_error = _retire_beets_process(process_owner)
        if reader is not None and reader.ident is not None:
            reader_error = _finish_beets_thread(reader, reader_done)
            if retirement_error is None:
                retirement_error = reader_error
        if proc is not None:
            stream_error = _close_beets_process_streams(proc)
            if retirement_error is None:
                retirement_error = stream_error
        if isinstance(managed_capture, dict):
            managed_capture["spawned"] = process_owner.get("spawn_attempted") is True
        if wait_error is None and retirement_error is None:
            _prune_empty_staging_dirs(paths)

    if retirement_error is not None:
        if wait_error is not None:
            wait_error.add_note(f"beets process cleanup also failed: {retirement_error}")
        else:
            wait_error = retirement_error
    return proc, wait_error, spawn_failed


def _exact_source_remains(intended_audio, managed):
    """Whether any exact staged track still has something at its name."""
    for receipt in intended_audio:
        source_path = receipt["path"] if managed else receipt.path
        try:
            os.stat(source_path, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def _report_beets_failure(returncode, full_out, override_path, failure_out):
    """Log why a beets run that exited non-zero stopped, and return its kind."""
    if "database is locked" in full_out:
        log.info(fmt(
            C.RED,
            "  ✗  The beets database was busy: another program held it for "
            f"over {beets_db.timeout():g} seconds. Retry once it has finished.",
        ))
    log.info(fmt(C.RED, f"  ✗  beets exited {returncode}."))
    log.info(fmt(C.GRAY, f"     Config: {cfg.BEETS_CONFIG_DIR}/config.yaml"))
    if override_path:
        vlog(f"beets override config: {override_path}")
    lines = full_out.splitlines()
    parts, part = [], False
    for line in lines:
        if line.strip():
            part = _traceback_line(line, part)
        parts.append(part)
    shown = list(zip(lines, parts))[-20:]
    last_error = max(
        (index for index, (_line, part) in enumerate(shown) if part == "error"),
        default=None)
    for index, (line, part) in enumerate(shown):
        if index == last_error:
            error = line.strip().partition(": ")[2] or line.strip()
            error = re.sub(r"^\[Errno \d+\]\s*", "", error)
            log.info(fmt(C.GRAY, f"     Beets stopped on an error: {error}."))
        else:
            _log_beets_output(fmt(C.GRAY, f"    {line}"), part)
    _report_staging_remnants()
    # Beets ends on a traceback, or logs "Error: ..." or "error writing ...".
    stopped = "\n".join(line for line, part in zip(lines, parts)
                        if part == "error" or line.lower().startswith("error"))
    denied = _permission_denied_folder(stopped)
    if denied is not None and failure_out is not None:
        failure_out["permission_denied"] = denied
    return "disk_full" if detect_disk_full(stopped) else "error"


def _beets_direct_guarded(
    override_path,
    paths,
    *,
    ownership_capture=None,
    intended_audio=None,
    managed_capture=None,
    beets_runtime=None,
    before_managed_spawn=None,
    failure_out=None,
):
    """Call ``beet import`` as a direct subprocess (bundled mode), scoped to
    the given paths. Returns ``(ok: bool, kind: str)`` where kind is
    ``"ok"`` / ``"timeout"`` / ``"disk_full"`` / ``"error"``."""
    audio_before = _count_audio_under(paths, include_retry=True)
    if intended_audio is not None:
        intended_audio = tuple(intended_audio)
        if not _staged_tracks_unchanged(intended_audio, managed_capture is not None):
            log.info(
                fmt(
                    C.RED,
                    "  ✗  The exact staged tracks changed before beets started; "
                    "refusing to import them.",
                )
            )
            return False, "error"
    command = _beets_import_command(override_path, paths, managed_capture, beets_runtime)
    if command is None:
        return False, "error"
    runtime, cmd = command

    # Total album count when the caller passed explicit paths; 0 (= indeterminate
    # progress bar) when the whole staging dir is being scanned.
    staging_root = str(cfg.STAGING_DIR).rstrip("/")
    explicit_album_paths = [p for p in paths if p.rstrip("/") != staging_root]
    total_albums = len(explicit_album_paths)
    report_progress("Importing into your library", 0, total_albums, "")
    log.info(fmt(C.CYAN, "  ⟳  Importing into your library…"))
    output = _BeetsOutput(staging_root, total_albums)
    child = _beets_child_env(override_path, paths, ownership_capture, managed_capture)
    if child is None:
        return False, "error"
    beet_env, popen_options = child

    proc, wait_error, spawn_failed = _run_beets_process(
        cmd, runtime, beet_env, popen_options, output, paths,
        managed_capture, before_managed_spawn)
    if spawn_failed and isinstance(wait_error, OSError):
        log.info(
            fmt(
                C.RED,
                f"  ✗  Couldn't start the configured Beets runtime: {wait_error}",
            )
        )
        return False, "error"
    if isinstance(wait_error, subprocess.TimeoutExpired):
        # No output for BEETS_TIMEOUT s → genuinely hung (a slow but
        # progressing import keeps printing, so it never reaches here).
        # Left unbounded this freezes the single web job worker for good.
        _reclaim_ownership_capture(ownership_capture)
        clear_scan_caches()
        log.info(
            fmt(
                C.RED,
                f"  ✗  beets import produced no output for {cfg.BEETS_TIMEOUT}s "
                f"and was killed as hung. Files remain in staging for a "
                f"manual retry. (Raise/disable with BEETS_TIMEOUT.)",
            )
        )
        _report_staging_remnants()
        return False, "timeout"
    if wait_error is not None:
        _reclaim_ownership_capture(ownership_capture)
        clear_scan_caches()
        raise wait_error.with_traceback(wait_error.__traceback__)

    full_out = "".join(output.lines)
    ownership_payload = _read_ownership_payload(ownership_capture)
    ownership_result = (
        ownership_payload
        if ownership_payload is not None and ownership_payload.get("sealed") is True
        else None
    )
    managed_result = (
        _read_managed_ownership_evidence(managed_capture)
        if managed_capture is not None
        else None
    )

    # beets moves audio out of staging into the library, so success is whether
    # the staged tracks left, not a phrase in its output: it prints "Skipping."
    # for one item (a duplicate, an unreadable file) of an album that imports,
    # and an exit-0 run can move nothing.
    audio_after = _count_audio_under(paths, include_retry=True)
    moved_any = audio_before > 0 and audio_after < audio_before
    # An explicit album import that finds zero audio (every track quarantined as
    # untagged before the run) imported nothing. It must not read as success, or
    # the executor marks a never-imported album done instead of parking/re-ripping.
    imported_nothing = proc.returncode == 0 and (
        (audio_before > 0 and not moved_any) or audio_before == 0
    )
    # A successful explicit import consumes every exact source name. A
    # receipt still present at that name, a replacement at the same name,
    # or any audio left anywhere below the explicit roots makes the whole
    # import fail closed.
    receipt_incomplete = (
        proc.returncode == 0
        and intended_audio is not None
        and (audio_after != 0
             or _exact_source_remains(intended_audio, managed_capture is not None))
    )
    managed_incomplete = managed_capture is not None and managed_result is None

    clear_scan_caches()

    if (
        proc.returncode == 0
        and not imported_nothing
        and not receipt_incomplete
        and not managed_incomplete
    ):
        if ownership_result is not None and isinstance(ownership_capture, dict):
            ownership_capture.clear()
            ownership_capture["result"] = ownership_result
        else:
            _reclaim_ownership_capture(ownership_capture, ownership_payload)
        if managed_result is not None and isinstance(managed_capture, dict):
            managed_capture["result"] = managed_result
        log.info(fmt(C.GREEN, "  ✓  Imported."))
        if audio_after:
            log.info(
                fmt(
                    C.GRAY,
                    f"     {errors.plural(audio_after, 'staged track')} "
                    f"{'was' if audio_after == 1 else 'were'} not imported "
                    f"and {'remains' if audio_after == 1 else 'remain'} in staging.",
                )
            )
        return True, "ok"
    if managed_incomplete and proc.returncode == 0:
        log.info(
            fmt(
                C.RED,
                "  ✗  beets did not produce complete managed import evidence; "
                "the import was not accepted.",
            )
        )
        _report_staging_remnants()
        return False, "error"
    if receipt_incomplete:
        _reclaim_ownership_capture(ownership_capture, ownership_payload)
        log.info(
            fmt(
                C.RED,
                "  ✗  beets exited 0 but did not consume every exact staged "
                "track; the import was not accepted.",
            )
        )
        _report_staging_remnants()
        return False, "error"
    if imported_nothing:
        _reclaim_ownership_capture(ownership_capture, ownership_payload)
        log.info(fmt(C.RED, "  ✗  beets exited 0 but moved nothing into the library."))
        log.info(fmt(C.GRAY, "     Files remain in staging. Try manually:"))
        log.info(fmt(C.GRAY, f"     {' '.join(cmd)}"))
        _report_staging_remnants()
        return False, "error"
    _reclaim_ownership_capture(ownership_capture, ownership_payload)
    return False, _report_beets_failure(
        proc.returncode, full_out, override_path, failure_out)


_DENIED = r"(?:Permission denied|Operation not permitted|Read-only file system)"
_DENIED_RES = (
    re.compile(_DENIED + r" while (?:moving|copying|renaming|linking"
               r"|hardlinking|reflinking) /.+? to (?P<path>/.+?)\.?$"),
    re.compile(_DENIED + r" while (?:creating|writing|deleting|removing)"
               r"(?: directory)? (?P<path>/.+?)\.?$"),
    re.compile(r"\[Errno (?:1|13|30)\] " + _DENIED
               + r": (['\"])(?P<path>.+)\1"),
)


def _permission_denied_folder(stopped):
    """The folder beets was not allowed to write in, from its error lines,
    or None."""
    for line in reversed(stopped.splitlines()):
        for pattern in _DENIED_RES:
            match = pattern.search(line.strip())
            if match:
                return str(Path(match.group("path")).parent)
    return None


def _report_staging_remnants():
    """List the top-level album folders still in staging after a beets
    failure. A download's own run folder is left out; the queue settles it."""
    audio_exts = set(cfg.AUDIO_EXTS)

    def tracks_in(folder):
        try:
            return sum(
                1 for f in folder.rglob("*") if f.is_file() and f.suffix.lower() in audio_exts
            )
        except OSError:
            return 0

    try:
        folders = sorted(
            p for p in cfg.STAGING_DIR.iterdir() if p.is_dir() and p.name != cfg.BEETS_RETRY_DIR
        )
    except OSError:
        return
    # A --no-import download a manual import emptied holds no album to list.
    counted = [
        (folder, n_audio) for folder in folders
        if not _is_isolated_run_name(folder.name)
        and ((n_audio := tracks_in(folder))
             or not staging_mod.is_kept_staging_run_name(folder.name))
    ]
    if not counted:
        return
    log.info(fmt(C.GRAY, f"     Staged folders remaining ({len(counted)}):"))
    for folder, n_audio in counted[:20]:
        log.info(fmt(C.GRAY, f"       · {folder.name} ({errors.plural(n_audio, 'track')})"))
    if len(counted) > 20:
        log.info(fmt(C.GRAY, f"       … and {len(counted) - 20} more"))


_CONSOLIDATION_PROTECT_ALL = object()


def _consolidation_absolute_path(value):
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError("invalid consolidation path")
    return Path(os.path.abspath(raw))


def _consolidation_protected_paths(paths):
    if paths is _CONSOLIDATION_PROTECT_ALL:
        return paths
    if isinstance(paths, (str, bytes, os.PathLike)):
        paths = (paths,)
    protected = set()
    try:
        candidates = tuple(paths or ())
    except (TypeError, ValueError):
        return _CONSOLIDATION_PROTECT_ALL
    for path in candidates:
        try:
            protected.add(_consolidation_absolute_path(path))
        except (OSError, TypeError, ValueError):
            return _CONSOLIDATION_PROTECT_ALL
    return protected


def _consolidation_path_is_protected(path, protected_paths):
    protected = _consolidation_protected_paths(protected_paths)
    if protected is _CONSOLIDATION_PROTECT_ALL:
        return True
    try:
        candidate = _consolidation_absolute_path(path)
        for protected_path in protected:
            if (
                candidate == protected_path
                or candidate.is_relative_to(protected_path)
                or protected_path.is_relative_to(candidate)
            ):
                return True
    except (OSError, TypeError, ValueError):
        return True
    return False


def _sql_identifier(value):
    return '"' + str(value).replace('"', '""') + '"'


def _consolidation_columns(connection, table):
    rows = connection.execute(f"PRAGMA table_info({_sql_identifier(table)})").fetchall()
    return tuple(row[1] for row in rows)


def _consolidation_row_key(row):
    """Keep SQLite storage classes distinct while comparing raw records."""
    return tuple((type(value), value) for value in row)


def _catalogue_item_path(value, *, allow_external=False):
    raw = os.fspath(value)
    if isinstance(raw, bytes):
        raw = os.fsdecode(raw)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError("invalid beets item path")
    root = os.fspath(cfg.MUSIC_ROOT)
    if isinstance(root, bytes):
        root = os.fsdecode(root)
    if not isinstance(root, str) or not root or "\x00" in root:
        raise ValueError("invalid beets library path")
    root = os.path.abspath(root)
    if not os.path.isabs(raw):
        raw = os.path.join(root, raw)
    path = os.path.abspath(raw)
    if path == root:
        raise ValueError("invalid beets item path")
    if not path.startswith(os.path.join(root, "")):
        if allow_external:
            return Path(path)
        raise ValueError("beets item is outside the library")
    return Path(path)


def _consolidation_item_dir(value):
    path = _catalogue_item_path(value)
    directory = path.parent
    if directory == path:
        raise ValueError("invalid beets album directory")
    return str(directory)


def _album_disc_folders(album_dir):
    """The album's own folder for each disc, by number. A number two folders
    claim is left out."""
    found = {}
    try:
        names = [entry.name for entry in os.scandir(album_dir)
                 if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return {}
    for name in names:
        number = tags_mod.disc_folder_number(name)
        if number is not None:
            found.setdefault(number, []).append(name)
    return {number: names[0] for number, names in found.items() if len(names) == 1}


def _consolidation_disc_parent(directory):
    path = Path(directory)
    return str(path.parent) if tags_mod.disc_folder_number(path.name) else None


def _consolidation_rows_for_ids(connection, table, columns, identity_column, identities):
    identities = tuple(identities)
    if not identities:
        return []
    placeholders = ",".join("?" for _ in identities)
    selected = ",".join(_sql_identifier(column) for column in columns)
    order = _sql_identifier("id" if "id" in columns else columns[0])
    return connection.execute(
        f"SELECT {selected} FROM {_sql_identifier(table)} "
        f"WHERE {_sql_identifier(identity_column)} IN ({placeholders}) "
        f"ORDER BY {order}",
        identities,
    ).fetchall()


def _consolidation_album_attributes(connection, columns, album_ids):
    entity_index = columns.index("entity_id")
    structural = {columns.index("id"), entity_index}
    grouped = {album_id: set() for album_id in album_ids}
    rows = _consolidation_rows_for_ids(
        connection,
        "album_attributes",
        columns,
        "entity_id",
        album_ids,
    )
    for row in rows:
        album_id = row[entity_index]
        grouped.setdefault(album_id, set()).add(
            tuple(
                (type(value), value) for index, value in enumerate(row) if index not in structural
            )
        )
    return grouped, rows


@dataclass(frozen=True)
class BeetsAlbumSnapshot:
    item_columns: tuple
    item_rows: tuple
    item_attribute_columns: tuple
    item_attribute_rows: tuple
    album_columns: tuple
    album_rows: tuple
    album_attribute_columns: tuple
    album_attribute_rows: tuple

    def consolidation_record(self, database_identity, retired_albums):
        return {"database": database_identity, "albums": list(retired_albums),
                "entries": _beets_snapshot_record(self, lossless=True)}

    @property
    def item_ids(self):
        if not self.item_columns:
            return ()
        index = self.item_columns.index("id")
        return tuple(row[index] for row in self.item_rows)

    @property
    def album_ids(self):
        if not self.album_columns:
            return ()
        index = self.album_columns.index("id")
        return tuple(row[index] for row in self.album_rows)


@dataclass(frozen=True)
class _BeetsValueDigest:
    kind: str
    digest: str


def _beets_value_digest(value):
    kind = "text" if type(value) is str else "blob"
    raw = value.encode("utf-8", errors="surrogatepass") if kind == "text" else value
    return _BeetsValueDigest(kind, hashlib.sha256(raw).hexdigest())


def _beets_snapshot_row_key(row):
    return tuple(
        _beets_value_digest(value) if type(value) in (str, bytes)
        else value if isinstance(value, _BeetsValueDigest)
        else (type(value), value)
        for value in row
    )


def _beets_snapshot_record(snapshot, *, lossless=False):
    def scalar(value):
        if not lossless and type(value) in (str, bytes) and len(value) > 128:
            digest = _beets_value_digest(value)
            return {"kind": digest.kind, "sha256": digest.digest}
        return {"bytes": value.hex()} if type(value) is bytes else value

    return {
        name: {
            "columns": list(getattr(snapshot, f"{name}_columns")),
            "rows": [[scalar(value) for value in row]
                     for row in getattr(snapshot, f"{name}_rows")],
        }
        for name in ("item", "item_attribute", "album", "album_attribute")
    }


def _beets_snapshot_from_record(record):
    names = ("item", "item_attribute", "album", "album_attribute")
    if type(record) is not dict or set(record) != set(names):
        return None
    parts = []
    try:
        for name in names:
            table = record[name]
            if type(table) is not dict or set(table) != {"columns", "rows"}:
                return None
            columns, rows = table["columns"], table["rows"]
            if (type(columns) is not list or type(rows) is not list
                    or not all(type(column) is str and column for column in columns)
                    or len(columns) != len(set(columns))
                    or rows and "id" not in columns):
                return None
            decoded = []
            for row in rows:
                if type(row) is not list or len(row) != len(columns):
                    return None
                values = []
                for value in row:
                    if type(value) is dict and set(value) == {"kind", "sha256"}:
                        digest = value["sha256"]
                        if (value["kind"] not in ("text", "blob")
                                or not is_hex64(digest)):
                            return None
                        value = _BeetsValueDigest(value["kind"], digest)
                    elif type(value) is dict and set(value) == {"bytes"}:
                        raw = bytes.fromhex(value["bytes"])
                        if raw.hex() != value["bytes"]:
                            return None
                        value = raw
                    elif value is not None and type(value) not in (str, int, float):
                        return None
                    values.append(value)
                decoded.append(tuple(values))
            if decoded:
                identities = [row[columns.index("id")] for row in decoded]
                if (any(type(value) is not int or value <= 0 for value in identities)
                        or len(identities) != len(set(identities))):
                    return None
            parts.extend((tuple(columns), tuple(decoded)))
        snapshot = BeetsAlbumSnapshot(*parts)
        if snapshot.item_columns and not {"id", "path", "album_id"}.issubset(
                snapshot.item_columns):
            return None
        if any(getattr(snapshot, f"{name}_columns") for name in names) and not all(
                getattr(snapshot, f"{name}_columns") for name in names):
            return None
        return snapshot
    except (TypeError, ValueError):
        return None


def _captured_beets_item_ids(connection, snapshot, *, kept_ids=frozenset()):
    columns = _replacement_catalogue_columns(connection)
    expected = (snapshot.album_columns, snapshot.item_columns,
                snapshot.album_attribute_columns, snapshot.item_attribute_columns)
    if snapshot.item_columns and tuple(map(tuple, columns)) != expected:
        raise sqlite3.IntegrityError("captured Beets schema changed")
    if not snapshot.item_ids:
        return frozenset()

    def unchanged(name, actual, wanted):
        if tuple(map(_beets_snapshot_row_key, actual)) != tuple(
                map(_beets_snapshot_row_key, wanted)):
            raise sqlite3.IntegrityError(f"captured Beets {name} changed")

    items = _consolidation_rows_for_ids(
        connection, "items", snapshot.item_columns, "id", snapshot.item_ids,
    )
    attributes = _consolidation_rows_for_ids(
        connection, "item_attributes", snapshot.item_attribute_columns,
        "entity_id", snapshot.item_ids,
    )
    present = frozenset(row[snapshot.item_columns.index("id")] for row in items)
    if not kept_ids.issubset(present):
        raise sqlite3.IntegrityError("a kept Beets item is missing")
    if present != kept_ids:
        unchanged("items", items, snapshot.item_rows)
        unchanged("item metadata", attributes, snapshot.item_attribute_rows)
        album_ids = snapshot.album_ids
    else:
        item_id = snapshot.item_columns.index("id")
        owner = snapshot.item_attribute_columns.index("entity_id")
        unchanged("items", items, [r for r in snapshot.item_rows if r[item_id] in kept_ids])
        unchanged("item metadata", attributes,
                  [r for r in snapshot.item_attribute_rows if r[owner] in kept_ids])
        attribute_ids = tuple(row[snapshot.item_attribute_columns.index("id")]
                              for row in snapshot.item_attribute_rows if row[owner] not in kept_ids)
        if _consolidation_rows_for_ids(
                connection, "item_attributes", snapshot.item_attribute_columns,
                "id", attribute_ids):
            raise sqlite3.IntegrityError("captured Beets item metadata was reassigned")
        album_ids = tuple(album_id for album_id in snapshot.album_ids if connection.execute(
            "SELECT 1 FROM items WHERE album_id = ? LIMIT 1", (album_id,),
        ).fetchone())
    wanted_albums = tuple(row for row in snapshot.album_rows
                          if row[snapshot.album_columns.index("id")] in album_ids)
    wanted_attributes = tuple(row for row in snapshot.album_attribute_rows
                              if row[snapshot.album_attribute_columns.index("entity_id")]
                              in album_ids)
    albums = _consolidation_rows_for_ids(
        connection, "albums", snapshot.album_columns, "id", snapshot.album_ids,
    )
    if present == kept_ids and "artpath" in snapshot.album_columns:
        # An album that took in its replacement's tracks took its cover
        # when it had none.
        art = snapshot.album_columns.index("artpath")
        ident = snapshot.album_columns.index("id")
        uncovered = {row[ident] for row in wanted_albums if row[art] is None}
        albums = [(*row[:art], None, *row[art + 1:]) if row[ident] in uncovered else row
                  for row in albums]
    unchanged("albums", albums, wanted_albums)
    unchanged("album metadata", _consolidation_rows_for_ids(
        connection, "album_attributes", snapshot.album_attribute_columns,
        "entity_id", snapshot.album_ids,
    ), wanted_attributes)
    return present


def _replacement_catalogue_columns(connection):
    known_tables = {
        "albums",
        "items",
        "album_attributes",
        "item_attributes",
        "migrations",
    }
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    required = {"albums", "items", "album_attributes", "item_attributes"}
    if not required.issubset(tables) or not tables.issubset(known_tables):
        raise sqlite3.DatabaseError("unrecognised beets database schema")
    for table in tables:
        if connection.execute(
            f"PRAGMA foreign_key_list({_sql_identifier(table)})"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("foreign keys make exact retirement unverifiable")
    if connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' "
        "AND tbl_name IN ('albums', 'items', 'album_attributes', "
        "'item_attributes') LIMIT 1"
    ).fetchone() is not None:
        raise sqlite3.DatabaseError("custom triggers make exact retirement unverifiable")

    album_columns = _consolidation_columns(connection, "albums")
    item_columns = _consolidation_columns(connection, "items")
    album_attribute_columns = _consolidation_columns(connection, "album_attributes")
    item_attribute_columns = _consolidation_columns(connection, "item_attributes")
    if (
        "id" not in album_columns
        or not {"id", "album_id", "path"}.issubset(item_columns)
        or not {"id", "entity_id"}.issubset(album_attribute_columns)
        or not {"id", "entity_id"}.issubset(item_attribute_columns)
    ):
        raise sqlite3.DatabaseError("unrecognised beets database schema")
    return (
        album_columns,
        item_columns,
        album_attribute_columns,
        item_attribute_columns,
    )


def restore_consolidation_index(record, files, files_match):
    """Put the retired rows back together, or leave the catalogue untouched."""
    database = beets_db.path()
    snapshot = _beets_snapshot_from_record(record["entries"])
    if database is None or snapshot is None or not snapshot.item_rows:
        raise ValueError("missing consolidation catalogue")
    retired = set(record["albums"])
    paths = {_catalogue_item_path(row[snapshot.item_columns.index("path")])
             for row in snapshot.item_rows}
    if not paths.issubset(files) or not retired.issubset(snapshot.album_ids):
        raise ValueError("the catalogue does not match the backed-up tracks")

    with beets_db.transaction(database) as connection:
        if beets_db.identity(database) != record["database"]:
            raise ValueError("the beets database changed")
        present = _captured_beets_item_ids(connection, snapshot)
        for path in paths:
            relative = path.relative_to(cfg.MUSIC_ROOT)
            variants = (str(path), os.fsencode(path), str(relative), os.fsencode(relative))
            if any(row[0] not in present for row in connection.execute(
                    "SELECT id FROM items WHERE path IN (?,?,?,?)", variants)):
                raise ValueError("a restored path has another beets entry")
        if not present:
            for album_id in snapshot.album_ids:
                exists = connection.execute("SELECT 1 FROM albums WHERE id = ?",
                                            (album_id,)).fetchone()
                if bool(exists) == (album_id in retired):
                    raise ValueError("a consolidated album changed")
            if files_match is None:
                return
            for table, columns, rows in (
                ("albums", snapshot.album_columns, [
                    row for row in snapshot.album_rows
                    if row[snapshot.album_columns.index("id")] in retired]),
                ("album_attributes", snapshot.album_attribute_columns, [
                    row for row in snapshot.album_attribute_rows
                    if row[snapshot.album_attribute_columns.index("entity_id")] in retired]),
                ("items", snapshot.item_columns, snapshot.item_rows),
                ("item_attributes", snapshot.item_attribute_columns, snapshot.item_attribute_rows),
            ):
                fields = ",".join(_sql_identifier(column) for column in columns)
                placeholders = ",".join("?" for _ in columns)
                connection.executemany(f"INSERT INTO {table} ({fields}) VALUES ({placeholders})", rows)
            _captured_beets_item_ids(connection, snapshot)
        if (beets_db.identity(database) != record["database"]
                or files_match is not None and not files_match()):
            raise ValueError("the restored files or their database changed")


def capture_beets_album_entries(album_dir):
    """Capture the exact Beets rows owned by one album folder."""
    try:
        root = _catalogue_item_path(Path(album_dir) / "placeholder").parent
    except (OSError, TypeError, ValueError):
        return None

    database = beets_db.path()
    if database is None:
        return None
    if not database.exists():
        return BeetsAlbumSnapshot((), (), (), (), (), (), (), ())
    try:
        def inspect(connection):
            (
                album_columns,
                item_columns,
                album_attribute_columns,
                item_attribute_columns,
            ) = _replacement_catalogue_columns(connection)
            item_id_index = item_columns.index("id")
            item_path_index = item_columns.index("path")
            item_album_index = item_columns.index("album_id")
            selected = []
            for row in connection.execute(
                f"SELECT {','.join(_sql_identifier(column) for column in item_columns)} "
                "FROM items ORDER BY id"
            ):
                item_path = _catalogue_item_path(row[item_path_index], allow_external=True)
                if item_path == root or root in item_path.parents:
                    item_id = row[item_id_index]
                    album_id = row[item_album_index]
                    if type(item_id) is not int or item_id <= 0:
                        raise sqlite3.DatabaseError("invalid beets item identity")
                    if album_id is not None and (type(album_id) is not int or album_id <= 0):
                        raise sqlite3.DatabaseError("invalid beets album identity")
                    selected.append(tuple(row))
            if len(selected) > 4096:
                raise sqlite3.DatabaseError("album has too many beets entries")

            item_ids = tuple(row[item_id_index] for row in selected)
            album_ids = tuple(
                sorted(
                    {
                        row[item_album_index]
                        for row in selected
                        if row[item_album_index] is not None
                    }
                )
            )
            item_attribute_rows = _consolidation_rows_for_ids(
                connection,
                "item_attributes",
                item_attribute_columns,
                "entity_id",
                item_ids,
            )
            album_rows = _consolidation_rows_for_ids(
                connection, "albums", album_columns, "id", album_ids
            )
            if len(album_rows) != len(album_ids):
                raise sqlite3.DatabaseError("beets album identity is incomplete")
            album_attribute_rows = _consolidation_rows_for_ids(
                connection,
                "album_attributes",
                album_attribute_columns,
                "entity_id",
                album_ids,
            )
            return BeetsAlbumSnapshot(
                tuple(item_columns),
                tuple(selected),
                tuple(item_attribute_columns),
                tuple(item_attribute_rows),
                tuple(album_columns),
                tuple(album_rows),
                tuple(album_attribute_columns),
                tuple(album_attribute_rows),
            )

        return beets_db.read(database, inspect)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


def _carry_item_fields(connection, retiring, replacements, item_columns):
    """Give each replacement track the date it was added and the fields,
    such as a rating, that only the entry it replaces had. That is the entry
    at the same path, or else the one with the same disc and track number.
    ``retiring`` maps old entry ids to paths and ``replacements`` maps paths
    to the new entry ids."""
    pairs = {old_id: replacements[path] for old_id, path in retiring.items()
             if path in replacements}
    unpaired_old = [old_id for old_id in retiring if old_id not in pairs]
    unpaired_new = [new_id for new_id in replacements.values()
                    if new_id not in pairs.values()]
    if unpaired_old and unpaired_new and {"disc", "track"} <= set(item_columns):
        def positions(item_ids):
            placeholders = ",".join("?" for _ in item_ids)
            found = {}
            for item_id, disc, track in connection.execute(
                    f"SELECT id, disc, track FROM items WHERE id IN ({placeholders})",
                    item_ids):
                found.setdefault((disc, track), []).append(item_id)
            return {key: ids[0] for key, ids in found.items() if len(ids) == 1 and key[1]}
        new_at = positions(unpaired_new)
        for key, old_id in positions(unpaired_old).items():
            if key in new_at:
                pairs[old_id] = new_at[key]
    for old_id, new_id in pairs.items():
        if "added" in item_columns:
            connection.execute(
                "UPDATE items SET added = (SELECT added FROM items WHERE id = ?) WHERE id = ?",
                (old_id, new_id))
        kept = {key for (key,) in connection.execute(
            "SELECT key FROM item_attributes WHERE entity_id = ?", (new_id,))}
        for key, value in connection.execute(
                "SELECT key, value FROM item_attributes WHERE entity_id = ?",
                (old_id,)).fetchall():
            if key not in kept:
                connection.execute(
                    "INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)",
                    (new_id, key, value))


def _adopt_replacement_album(connection, album_id, snapshot, item_ids, album_columns):
    """Move the replacement's tracks into the album entry they replace.

    The entry keeps its id, added date and fields, such as a rating, and
    takes the replacement's cover when it has none. Only an album entry the
    import made for exactly these tracks is folded in. False when there is
    none.
    """
    placeholders = ",".join("?" for _ in item_ids)
    albums = {row[0] for row in connection.execute(
        f"SELECT album_id FROM items WHERE id IN ({placeholders})", item_ids)}
    if len(albums) != 1:
        return False
    (new_id,) = albums
    if new_id is None or new_id in snapshot.album_ids or connection.execute(
            f"SELECT 1 FROM items WHERE album_id = ? AND id NOT IN ({placeholders}) LIMIT 1",
            (new_id, *item_ids)).fetchone() is not None:
        return False
    if "artpath" in album_columns:
        connection.execute(
            "UPDATE albums SET artpath = (SELECT artpath FROM albums WHERE id = ?) "
            "WHERE id = ? AND artpath IS NULL", (new_id, album_id))
    moved = connection.execute(
        f"UPDATE items SET album_id = ? WHERE id IN ({placeholders})", (album_id, *item_ids))
    if moved.rowcount != len(item_ids):
        raise sqlite3.IntegrityError("replacement beets items changed")
    connection.execute("DELETE FROM album_attributes WHERE entity_id = ?", (new_id,))
    if connection.execute("DELETE FROM albums WHERE id = ?", (new_id,)).rowcount != 1:
        raise sqlite3.IntegrityError("replacement beets album changed")
    return True


def _repair_import_key(token):
    if not is_hex64(token):
        raise ValueError("invalid Repair receipt token")
    return "ql_repair_" + token


def _repair_stamp_owners(connection, key, table):
    rows = connection.execute(
        f"SELECT entity_id, value FROM {table} WHERE key = ?", (key,)).fetchall()
    owners = {row[0] for row in rows}
    if len(owners) != len(rows) or any(row[1] != "1" for row in rows):
        raise sqlite3.IntegrityError("the Repair import field changed")
    return owners


def _repair_import_rows(connection, token, snapshot):
    key = _repair_import_key(token)
    items = _repair_stamp_owners(connection, key, "item_attributes")
    albums = _repair_stamp_owners(connection, key, "album_attributes")
    if not items and not albums:
        return {}, set()
    if not albums or not items or albums.intersection(snapshot.album_ids) or items.intersection(snapshot.item_ids):
        raise sqlite3.IntegrityError("the Repair import overlaps another Beets entry")
    album_rows = _consolidation_rows_for_ids(connection, "albums", ("id",), "id", albums)
    members = _consolidation_rows_for_ids(connection, "items", ("id", "path", "album_id"), "album_id", albums)
    if {row[0] for row in album_rows} != albums or {row[2] for row in members} != albums or (
            {row[0] for row in members} != items):
        raise sqlite3.IntegrityError("the Repair import's album membership changed")
    return {row[0]: _catalogue_item_path(row[1], allow_external=True) for row in members}, albums


def prepare_repair_import(backup, staged_dirs):
    """Seal the original entries before beets marks this Repair's new items and albums."""
    from qobuz_librarian.library import backup as backup_mod

    try:
        token = backup.receipt["token"]
        key = _repair_import_key(token)
        snapshot = capture_beets_album_entries(backup.receipt["origin"])
        staged = [os.fspath(Path(d).relative_to(cfg.STAGING_DIR)) for d in staged_dirs]
        if snapshot is None or not staged or any(d == "." or ".." in Path(d).parts for d in staged):
            return None
        database = beets_db.path()
        if database is None or database.exists() and beets_db.read(database, lambda conn: any(
                conn.execute(f"SELECT 1 FROM {table} WHERE key=? LIMIT 1", (key,)).fetchone()
                for table in ("item_attributes", "album_attributes"))):
            return None
        record = json.dumps({"beets": _beets_snapshot_record(snapshot), "staged": staged},
                            sort_keys=True, separators=(",", ":"))
        return token if backup_mod.mark_repair_import(backup, record) else None
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
        return None


def undo_repair_import(receipt, record, *, check_only=False):
    """Remove only the marked Beets import of a restored, unfinished Repair."""
    try:
        snapshot = _beets_snapshot_from_record(record["beets"])
        staged = record["staged"]
        if snapshot is None or not isinstance(staged, list) or not staged:
            return False
        roots = [Path(receipt["origin"])]
        for name in staged:
            relative = Path(name)
            if relative.is_absolute() or not relative.parts or ".." in relative.parts:
                return False
            roots.append(Path(cfg.STAGING_DIR) / relative)
        database = beets_db.path()
        if database is None or not database.exists():
            return database is not None and not snapshot.item_ids
        with beets_db.transaction(database) as connection:
            _replacement_catalogue_columns(connection)
            items, albums = _repair_import_rows(connection, receipt["token"], snapshot)
            if not items:
                # Beets adds the staged entries before it stamps the import.
                # A stop between those transactions leaves no proof to remove them.
                old_ids = set(snapshot.item_ids)
                for item_id, raw in connection.execute("SELECT id, path FROM items"):
                    if item_id not in old_ids:
                        path = _catalogue_item_path(raw, allow_external=True)
                        if any(stage in path.parents for stage in roots[1:]):
                            return False
                return True
            if (_captured_beets_item_ids(connection, snapshot) != set(snapshot.item_ids)
                    or any(not any(root in path.parents for root in roots) for path in items.values())):
                return False
            if check_only:
                return True
            for table, ids in (("item", items), ("album", albums)):
                placeholders = ",".join("?" for _ in ids)
                connection.execute(f"DELETE FROM {table}_attributes WHERE entity_id IN ({placeholders})",
                                   tuple(ids))
                if connection.execute(f"DELETE FROM {table}s WHERE id IN ({placeholders})",
                                      tuple(ids)).rowcount != len(ids):
                    raise sqlite3.IntegrityError("the Repair import changed")
        clear_scan_caches()
        return True
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        log.warning(f"  Couldn't settle the restored Repair's Beets entries: {exc}")
        return False


def retire_replaced_beets_entries(snapshot, replacement_dir, replacement_paths,
                                  *, before_commit=None, kept_paths=(), repair_token=None):
    """Retire captured rows for replacements. Files kept in place keep their entries."""
    if not isinstance(snapshot, BeetsAlbumSnapshot):
        return False
    try:
        replacement_root = _catalogue_item_path(Path(replacement_dir) / "placeholder").parent
        expected_paths = tuple(
            sorted({_catalogue_item_path(path) for path in replacement_paths})
        )
        kept_paths = {_catalogue_item_path(path) for path in kept_paths}
        if (
            not expected_paths
            or not kept_paths.issubset(expected_paths)
            or len(expected_paths) > 4096
            or any(path.parent != replacement_root and replacement_root not in path.parents
                   for path in expected_paths)
        ):
            return False
    except (OSError, TypeError, ValueError):
        return False

    database = beets_db.path()
    if database is None or not database.is_file():
        return False
    try:
        with beets_db.transaction(database) as connection:
            (
                album_columns,
                item_columns,
                album_attribute_columns,
                item_attribute_columns,
            ) = _replacement_catalogue_columns(connection)
            item_id_index = item_columns.index("id")
            item_path_index = item_columns.index("path")
            kept_ids = set()
            kept_albums = set()
            indexed = set()
            if kept_paths:
                for row in snapshot.item_rows:
                    path = _catalogue_item_path(row[item_path_index], allow_external=True)
                    if path in kept_paths:
                        if path in indexed:
                            raise sqlite3.IntegrityError("a kept file has multiple Beets entries")
                        indexed.add(path)
                        kept_ids.add(row[item_id_index])
                        kept_albums.add(row[item_columns.index("album_id")])
            captured_ids = _captured_beets_item_ids(connection, snapshot, kept_ids=kept_ids)
            retiring_ids = tuple(sorted(captured_ids - kept_ids))
            replacement_rows = {path: [] for path in expected_paths if path not in kept_paths}
            for row in connection.execute(
                f"SELECT {','.join(_sql_identifier(column) for column in item_columns)} "
                "FROM items ORDER BY id"
            ):
                item_id = row[item_id_index]
                path = _catalogue_item_path(row[item_path_index], allow_external=True)
                if item_id in captured_ids:
                    continue
                if path in replacement_rows:
                    replacement_rows[path].append(item_id)
                elif path == replacement_root or replacement_root in path.parents:
                    raise sqlite3.IntegrityError("replacement catalogue has an unexpected item")
            if any(len(ids) != 1 for ids in replacement_rows.values()):
                raise sqlite3.IntegrityError("replacement catalogue is incomplete")

            if repair_token is not None:
                stamped, _ = _repair_import_rows(connection, repair_token, snapshot)
                if not stamped and not retiring_ids and captured_ids != set(snapshot.item_ids):
                    return before_commit is None or before_commit()
                if stamped != {ids[0]: path for path, ids in replacement_rows.items()}:
                    raise sqlite3.IntegrityError("the Repair import did not file the expected tracks")
                key = _repair_import_key(repair_token)
                for table in ("item_attributes", "album_attributes"):
                    connection.execute(f"DELETE FROM {table} WHERE key=?", (key,))

            retiring_album_ids = []
            if captured_ids:
                placeholders = ",".join("?" for _ in captured_ids)
                adopt_album_id = None
                for album_id in snapshot.album_ids:
                    remaining = connection.execute(
                        f"SELECT 1 FROM items WHERE album_id = ? "
                        f"AND id NOT IN ({placeholders}) LIMIT 1",
                        (album_id, *captured_ids),
                    ).fetchone()
                    if remaining is None:
                        if album_id not in kept_albums:
                            retiring_album_ids.append(album_id)
                        elif len(snapshot.album_ids) == 1:
                            adopt_album_id = album_id
                if len(retiring_album_ids) == 1:
                    adopt_album_id = retiring_album_ids[0]
                if adopt_album_id and replacement_rows and _adopt_replacement_album(
                        connection, adopt_album_id, snapshot,
                        [ids[0] for ids in replacement_rows.values()],
                        album_columns):
                    retiring_album_ids = []
                elif adopt_album_id is not None and adopt_album_id in kept_albums:
                    raise sqlite3.IntegrityError("the kept Beets album could not take the replacements")
            if retiring_ids:
                placeholders = ",".join("?" for _ in retiring_ids)
                _carry_item_fields(
                    connection,
                    {item_id: _catalogue_item_path(raw, allow_external=True)
                     for item_id, raw in connection.execute(
                         f"SELECT id, path FROM items WHERE id IN ({placeholders})", retiring_ids)},
                    {path: ids[0] for path, ids in replacement_rows.items()},
                    item_columns)

                deleted_attributes = connection.execute(
                    f"DELETE FROM item_attributes WHERE entity_id IN ({placeholders})",
                    retiring_ids,
                )
                expected_attributes = sum(row[item_attribute_columns.index("entity_id")] not in kept_ids
                                          for row in snapshot.item_attribute_rows)
                if deleted_attributes.rowcount != expected_attributes:
                    raise sqlite3.IntegrityError("captured beets item metadata changed")
                deleted_items = connection.execute(
                    f"DELETE FROM items WHERE id IN ({placeholders})", retiring_ids
                )
                if deleted_items.rowcount != len(retiring_ids):
                    raise sqlite3.IntegrityError("captured beets items changed")

            if retiring_album_ids:
                placeholders = ",".join("?" for _ in retiring_album_ids)
                expected_attribute_count = sum(
                    1
                    for row in snapshot.album_attribute_rows
                    if row[snapshot.album_attribute_columns.index("entity_id")]
                    in retiring_album_ids
                )
                deleted_attributes = connection.execute(
                    f"DELETE FROM album_attributes WHERE entity_id IN ({placeholders})",
                    retiring_album_ids,
                )
                if deleted_attributes.rowcount != expected_attribute_count:
                    raise sqlite3.IntegrityError("captured beets album metadata changed")
                deleted_albums = connection.execute(
                    f"DELETE FROM albums WHERE id IN ({placeholders})", retiring_album_ids
                )
                if deleted_albums.rowcount != len(retiring_album_ids):
                    raise sqlite3.IntegrityError("captured beets albums changed")

            if not captured_ids and repair_token is None:
                connection.rollback()
                return before_commit is None or before_commit()

            def validate(current):
                if current.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    return False
                if _consolidation_rows_for_ids(
                    current, "items", item_columns, "id", retiring_ids
                ):
                    return False
                counts = {path: 0 for path in expected_paths}
                for (raw_path,) in current.execute("SELECT path FROM items"):
                    path = _catalogue_item_path(raw_path, allow_external=True)
                    if path in counts:
                        counts[path] += 1
                unindexed = kept_paths - indexed
                return all(count == (0 if path in unindexed else 1)
                           for path, count in counts.items())
            if not validate(connection):
                raise sqlite3.IntegrityError("the replacement catalogue was not exact")
            if before_commit is not None and not before_commit():
                raise OSError("the replacement changed before the database commit")
        clear_scan_caches()
        return True
    except Exception as exc:
        log.info(
            fmt(
                C.YELLOW,
                f"  ⚠  Couldn't remove the old Beets entries ({exc}); "
                "leaving the captured entries unchanged.",
            )
        )
        return False


def retire_managed_replacement_entries(carrier, owner, replacement_dir,
                                       replacement_receipt, *, authority_check):
    """Retire captured rows, or return None for a carrier without that proof."""
    try:
        authority_check()
        with reopen_managed_evidence(carrier, owner) as lease:
            managed = lease.revalidate()
            record = lease._capture.get("replaced_entries")
            if record is None:
                return None
            snapshot = _beets_snapshot_from_record(record)
            root_identity = dict(lease._capture["root_identity"])
            root = Path(managed.library_root)
            album = root / managed.album_path
            paths = tuple(root / mapping.destination_path for mapping in managed.mappings)
            if (snapshot is None or album != Path(replacement_dir)
                    or set(paths) != set(_receipt_audio_paths(replacement_receipt, album) or ())):
                return False

        def unchanged():
            authority_check()
            current = inspect_managed_carrier(carrier, owner)
            return (
                current.outcome is ManagedCarrierInspectionOutcome.SEALED
                and current.manifest_hash == managed.manifest_hash
                and all(_managed_destination_matches(
                    managed.library_root, root_identity,
                    {"path": mapping.destination_path,
                     "identity": dict(zip(_OWNERSHIP_IDENTITY_FIELDS,
                                          mapping.destination_identity))},
                ) for mapping in managed.mappings)
            )

        return unchanged() and retire_replaced_beets_entries(
            snapshot, album, paths, before_commit=unchanged,
        )
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def _receipt_audio_paths(receipt, root):
    """Resolve the audio paths sealed by one backup or replacement receipt."""
    if not isinstance(receipt, dict):
        return None
    try:
        files = receipt["tree"]["files"]
        if not isinstance(files, dict):
            return None
        root = _catalogue_item_path(Path(root) / "placeholder").parent
        paths = []
        for relative_text in files:
            if type(relative_text) is not str:
                return None
            relative = PurePosixPath(relative_text)
            if (
                not relative_text
                or relative.is_absolute()
                or any(part in {"", ".", ".."} for part in relative.parts)
                or relative.suffix.lower() not in cfg.AUDIO_EXTS
            ):
                continue
            path = _catalogue_item_path(
                root.joinpath(*relative.parts)
            )
            if path == root or root not in path.parents:
                return None
            paths.append(path)
        paths = tuple(sorted(set(paths)))
        return paths if paths else None
    except (OSError, TypeError, ValueError, KeyError):
        return None


def _backup_receipt(value):
    if isinstance(value, dict):
        return value.get("receipt")
    return getattr(value, "receipt", None)


def _backup_retirement(connection, old_paths, replacement_paths, whole_album):
    """The old rows ``retire_backup_beets_entries`` retires, their albums,
    the replacement album and the attribute columns, after proving the
    replacement is catalogued exactly. With ``whole_album``, as for an
    upgrade, the replacement can't be an album that is retired."""
    (
        album_columns,
        item_columns,
        album_attribute_columns,
        item_attribute_columns,
    ) = _replacement_catalogue_columns(connection)
    item_id_index = item_columns.index("id")
    item_album_index = item_columns.index("album_id")
    item_path_index = item_columns.index("path")
    music_root = _catalogue_item_path(
        Path(cfg.MUSIC_ROOT) / "placeholder"
    ).parent
    replacement_relatives = {
        path.relative_to(music_root).as_posix()
        for path in replacement_paths
    }
    catalogue_album = _managed_catalogue_album(
        connection, replacement_relatives, music_root, allow_overlap=True,
    )
    if catalogue_album is None:
        raise sqlite3.IntegrityError("exact Beets replacement proof failed")
    replacement_album_id, _replacement_album_paths = catalogue_album
    retiring_ids = []
    retiring_album_ids = set()
    replacement_rows = {path: [] for path in replacement_paths}
    for row in connection.execute(
        f"SELECT {','.join(_sql_identifier(column) for column in item_columns)} "
        "FROM items ORDER BY id"
    ):
        item_id = row[item_id_index]
        path = _catalogue_item_path(row[item_path_index], allow_external=True)
        if path not in old_paths and path not in replacement_rows:
            continue
        if type(item_id) is not int or item_id <= 0:
            raise sqlite3.DatabaseError("invalid beets item identity")
        album_id = row[item_album_index]
        if path in replacement_rows:
            if type(album_id) is not int or album_id <= 0:
                raise sqlite3.DatabaseError("invalid beets album identity")
            replacement_rows[path].append((item_id, album_id))
        if path in old_paths and (
            path not in replacement_rows
            or album_id != replacement_album_id
        ):
            retiring_ids.append(item_id)
            if album_id is not None:
                if type(album_id) is not int or album_id <= 0:
                    raise sqlite3.DatabaseError("invalid beets album identity")
                retiring_album_ids.add(album_id)
    replacement_proven = all(
        sum(
            album_id == replacement_album_id
            for _item_id, album_id in rows
        )
        == 1
        and all(
            album_id == replacement_album_id or path in old_paths
            for _item_id, album_id in rows
        )
        for path, rows in replacement_rows.items()
    )
    if (
        len(retiring_ids) > 4096
        or len(retiring_ids) != len(set(retiring_ids))
        or not replacement_proven
        or whole_album and replacement_album_id in retiring_album_ids
    ):
        raise sqlite3.IntegrityError("exact Beets replacement proof failed")
    return (retiring_ids, retiring_album_ids, replacement_album_id,
            album_attribute_columns, item_attribute_columns)


def backup_listed_in_beets(backup):
    """Whether Beets lists a track at the place ``backup`` was moved from,
    or None when that can't be read."""
    try:
        receipt = _backup_receipt(backup)
        old_paths = _receipt_audio_paths(receipt, receipt["origin"])
    except (TypeError, KeyError):
        return None
    if old_paths is None:
        return None
    old_paths = frozenset(old_paths)
    database = beets_db.path()
    try:
        if database is None or not database.is_file():
            return False
        return beets_db.read(database, lambda connection: any(
            _catalogue_item_path(path, allow_external=True) in old_paths
            for (path,) in connection.execute("SELECT path FROM items")))
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


def retire_backup_beets_entries(backup, replacement_dir, replacement_receipt,
                               *, replacement_audio_paths=None):
    """Retire exact old rows before disposing a moved-aside backup."""
    backup_receipt = _backup_receipt(backup)
    try:
        old_root = backup_receipt["origin"]
        whole_album = backup_receipt.get("kind") == "upgrade"
        old_paths = _receipt_audio_paths(backup_receipt, old_root)
        replacement_paths = _receipt_audio_paths(
            replacement_receipt, replacement_dir
        )
        if old_paths is None or replacement_paths is None:
            return False
        old_paths = frozenset(old_paths)
        replacement_paths = frozenset(replacement_paths)
        if replacement_audio_paths is not None:
            selected = frozenset(Path(path) for path in replacement_audio_paths)
            if not selected or not selected.issubset(replacement_paths):
                return False
            replacement_paths = selected
        old_only_paths = old_paths - replacement_paths
        if (
            len(old_paths) > 4096
            or len(replacement_paths) > 4096
        ):
            return False
        if any(os.path.lexists(path) for path in old_only_paths):
            return False
        if any(
            path.is_symlink() or not path.is_file()
            for path in replacement_paths
        ):
            return False
    except (OSError, TypeError, ValueError, KeyError):
        return False

    database = beets_db.path()
    if database is None or not database.is_file():
        return False
    try:
        if not beets_db.read(
            database,
            lambda current: _backup_retirement(
                current, old_paths, replacement_paths, whole_album)[0],
        ):
            return True
        with beets_db.transaction(database) as connection:
            (
                retiring_ids,
                retiring_album_ids,
                replacement_album_id,
                album_attribute_columns,
                item_attribute_columns,
            ) = _backup_retirement(
                connection, old_paths, replacement_paths, whole_album)
            if not retiring_ids:
                connection.rollback()
                return True

            placeholders = ",".join("?" for _ in retiring_ids)
            expected_item_attributes = _consolidation_rows_for_ids(
                connection,
                "item_attributes",
                item_attribute_columns,
                "entity_id",
                retiring_ids,
            )
            deleted_attributes = connection.execute(
                f"DELETE FROM item_attributes WHERE entity_id IN ({placeholders})",
                retiring_ids,
            )
            if deleted_attributes.rowcount != len(expected_item_attributes):
                raise sqlite3.IntegrityError("Beets item metadata changed")
            deleted_items = connection.execute(
                f"DELETE FROM items WHERE id IN ({placeholders})",
                retiring_ids,
            )
            if deleted_items.rowcount != len(retiring_ids):
                raise sqlite3.IntegrityError("Beets items changed")

            empty_album_ids = []
            for album_id in sorted(retiring_album_ids):
                if connection.execute(
                    "SELECT 1 FROM items WHERE album_id = ? LIMIT 1", (album_id,)
                ).fetchone() is None:
                    empty_album_ids.append(album_id)
            if empty_album_ids:
                placeholders = ",".join("?" for _ in empty_album_ids)
                expected_album_attributes = _consolidation_rows_for_ids(
                    connection,
                    "album_attributes",
                    album_attribute_columns,
                    "entity_id",
                    empty_album_ids,
                )
                deleted_attributes = connection.execute(
                    f"DELETE FROM album_attributes WHERE entity_id IN ({placeholders})",
                    empty_album_ids,
                )
                if deleted_attributes.rowcount != len(expected_album_attributes):
                    raise sqlite3.IntegrityError("Beets album metadata changed")
                deleted_albums = connection.execute(
                    f"DELETE FROM albums WHERE id IN ({placeholders})",
                    empty_album_ids,
                )
                if deleted_albums.rowcount != len(empty_album_ids):
                    raise sqlite3.IntegrityError("Beets albums changed")

            def validate(current):
                if current.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    return False
                counts = {path: [] for path in replacement_paths}
                for item_id, album_id, raw_path in current.execute(
                    "SELECT id, album_id, path FROM items"
                ):
                    path = _catalogue_item_path(raw_path, allow_external=True)
                    if item_id in retiring_ids or path in old_only_paths:
                        return False
                    if path in counts:
                        counts[path].append(album_id)
                return all(
                    album_ids == [replacement_album_id]
                    for album_ids in counts.values()
                )
            if not validate(connection):
                raise sqlite3.IntegrityError("the restored catalogue was not exact")
        clear_scan_caches()
        return True
    except Exception as exc:
        log.info(
            fmt(
                C.YELLOW,
                f"  ⚠  Couldn't remove the backup's Beets entries ({exc}); "
                "leaving the catalogue unchanged.",
            )
        )
        return False


def _fold_duplicate_album_group(
    connection,
    album_ids,
    album_columns,
    item_columns,
    album_attribute_columns,
    item_attribute_columns,
):
    """Fold one exact duplicate group without touching files or tags."""
    if not 1 < len(album_ids) <= 64:
        return False
    album_rows = _consolidation_rows_for_ids(connection, "albums", album_columns, "id", album_ids)
    if len(album_rows) != len(album_ids):
        return False

    album_id_index = album_columns.index("id")
    added_index = album_columns.index("added")
    artpath_index = album_columns.index("artpath")
    rows_by_id = {row[album_id_index]: row for row in album_rows}
    if set(rows_by_id) != set(album_ids):
        return False

    fixed_indexes = tuple(
        index
        for index, column in enumerate(album_columns)
        if column not in {"id", "added", "artpath"}
    )
    fixed = {tuple((type(row[index]), row[index]) for index in fixed_indexes) for row in album_rows}
    if len(fixed) != 1:
        return False

    added = {}
    for album_id, row in rows_by_id.items():
        value = row[added_index]
        if type(value) not in (int, float) or value != value:
            return False
        added[album_id] = value
    keeper_id = min(album_ids, key=lambda album_id: (added[album_id], album_id))
    losing_ids = tuple(album_id for album_id in album_ids if album_id != keeper_id)

    nonnull_art = {
        (type(row[artpath_index]), row[artpath_index])
        for row in album_rows
        if row[artpath_index] is not None
    }
    if len(nonnull_art) > 1:
        return False
    keeper_row = list(rows_by_id[keeper_id])
    adopted_art = keeper_row[artpath_index] is None and nonnull_art
    if adopted_art:
        keeper_row[artpath_index] = next(iter(nonnull_art))[1]

    attributes, album_attribute_rows = _consolidation_album_attributes(
        connection, album_attribute_columns, album_ids
    )
    keeper_attributes = attributes.get(keeper_id, set())
    if any(
        not attributes.get(album_id, set()).issubset(keeper_attributes) for album_id in losing_ids
    ):
        return False

    item_rows = _consolidation_rows_for_ids(
        connection, "items", item_columns, "album_id", album_ids
    )
    item_id_index = item_columns.index("id")
    item_album_index = item_columns.index("album_id")
    if not item_rows or len(item_rows) > 4096:
        return False
    item_ids = tuple(row[item_id_index] for row in item_rows)
    if len(set(item_ids)) != len(item_ids):
        return False
    item_attribute_rows = _consolidation_rows_for_ids(
        connection,
        "item_attributes",
        item_attribute_columns,
        "entity_id",
        item_ids,
    )

    placeholders = ",".join("?" for _ in losing_ids)
    moved_count = sum(1 for row in item_rows if row[item_album_index] in losing_ids)
    updated = connection.execute(
        f"UPDATE items SET album_id = ? WHERE album_id IN ({placeholders})",
        (keeper_id, *losing_ids),
    )
    if updated.rowcount != moved_count:
        raise sqlite3.IntegrityError("duplicate album item set changed")

    losing_attribute_count = sum(
        1
        for row in album_attribute_rows
        if row[album_attribute_columns.index("entity_id")] in losing_ids
    )
    deleted_attributes = connection.execute(
        f"DELETE FROM album_attributes WHERE entity_id IN ({placeholders})",
        losing_ids,
    )
    if deleted_attributes.rowcount != losing_attribute_count:
        raise sqlite3.IntegrityError("duplicate album attributes changed")
    deleted_albums = connection.execute(
        f"DELETE FROM albums WHERE id IN ({placeholders})",
        losing_ids,
    )
    if deleted_albums.rowcount != len(losing_ids):
        raise sqlite3.IntegrityError("duplicate album rows changed")
    if adopted_art:
        updated_art = connection.execute(
            "UPDATE albums SET artpath = ? WHERE id = ?",
            (keeper_row[artpath_index], keeper_id),
        )
        if updated_art.rowcount != 1:
            raise sqlite3.IntegrityError("duplicate keeper art changed")

    current_items = _consolidation_rows_for_ids(connection, "items", item_columns, "id", item_ids)
    expected_items = []
    for row in item_rows:
        expected = list(row)
        expected[item_album_index] = keeper_id
        expected_items.append(tuple(expected))
    if tuple(map(_consolidation_row_key, current_items)) != tuple(
        map(_consolidation_row_key, expected_items)
    ):
        raise sqlite3.IntegrityError("duplicate album item data changed")
    current_item_attributes = _consolidation_rows_for_ids(
        connection,
        "item_attributes",
        item_attribute_columns,
        "entity_id",
        item_ids,
    )
    if tuple(map(_consolidation_row_key, current_item_attributes)) != tuple(
        map(_consolidation_row_key, item_attribute_rows)
    ):
        raise sqlite3.IntegrityError("duplicate item metadata changed")
    current_albums = _consolidation_rows_for_ids(
        connection, "albums", album_columns, "id", album_ids
    )
    if len(current_albums) != 1 or _consolidation_row_key(
        current_albums[0]
    ) != _consolidation_row_key(keeper_row):
        raise sqlite3.IntegrityError("duplicate keeper metadata changed")
    current_album_attributes = _consolidation_rows_for_ids(
        connection,
        "album_attributes",
        album_attribute_columns,
        "entity_id",
        album_ids,
    )
    expected_album_attributes = [
        row
        for row in album_attribute_rows
        if row[album_attribute_columns.index("entity_id")] == keeper_id
    ]
    if tuple(map(_consolidation_row_key, current_album_attributes)) != tuple(
        map(_consolidation_row_key, expected_album_attributes)
    ):
        raise sqlite3.IntegrityError("duplicate album metadata changed")
    return True


def _duplicate_album_groups(connection, folders):
    """The folders holding several beets albums, each with their ids, only
    those in ``folders`` when given, and the column names a fold needs."""
    known_tables = {
        "albums",
        "items",
        "album_attributes",
        "item_attributes",
        "migrations",
    }
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not tables.issubset(known_tables):
        raise sqlite3.DatabaseError("unknown tables make a lossless fold unverifiable")
    for table in tables:
        foreign_keys = connection.execute(
            f"PRAGMA foreign_key_list({_sql_identifier(table)})"
        ).fetchone()
        if foreign_keys is not None:
            raise sqlite3.DatabaseError("foreign keys make a lossless fold unverifiable")

    triggers = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' "
        "AND tbl_name IN ('albums', 'items', 'album_attributes', "
        "'item_attributes') LIMIT 1"
    ).fetchone()
    if triggers is not None:
        raise sqlite3.DatabaseError(
            "custom database triggers make a lossless fold unverifiable"
        )

    album_columns = _consolidation_columns(connection, "albums")
    item_columns = _consolidation_columns(connection, "items")
    album_attribute_columns = _consolidation_columns(connection, "album_attributes")
    item_attribute_columns = _consolidation_columns(connection, "item_attributes")
    if (
        not {"id", "added", "artpath"}.issubset(album_columns)
        or not {"id", "album_id", "path"}.issubset(item_columns)
        or not {"id", "entity_id", "key", "value"}.issubset(album_attribute_columns)
        or not {"id", "entity_id", "key", "value"}.issubset(item_attribute_columns)
    ):
        raise sqlite3.DatabaseError("unrecognised beets database schema")

    album_ids = {
        row[0] for row in connection.execute("SELECT id FROM albums") if type(row[0]) is int
    }
    album_directories = {}
    album_order = []
    unsafe_albums = set()
    seen_albums = set()
    for album_id, path in connection.execute(
        "SELECT album_id, path FROM items WHERE album_id IS NOT NULL ORDER BY id"
    ):
        if type(album_id) is not int or album_id not in album_ids:
            continue
        if album_id not in seen_albums:
            album_order.append(album_id)
            seen_albums.add(album_id)
        try:
            directory = _consolidation_item_dir(path)
        except (OSError, TypeError, ValueError):
            unsafe_albums.add(album_id)
            continue
        album_directories.setdefault(album_id, set()).add(directory)

    disc_directories = {}
    for album_id, directories in album_directories.items():
        if album_id in unsafe_albums:
            continue
        parents = {_consolidation_disc_parent(directory) for directory in directories}
        if None not in parents and len(parents) == 1:
            parent = next(iter(parents))
            disc_directories.setdefault(parent, set()).update(directories)
    confirmed_disc_parents = {
        parent for parent, directories in disc_directories.items() if len(directories) > 1
    }

    by_directory = {}
    for album_id in album_order:
        if album_id in unsafe_albums:
            continue
        directories = album_directories.get(album_id, set())
        if len(directories) == 1:
            directory = next(iter(directories))
            disc_parent = _consolidation_disc_parent(directory)
            scope = disc_parent if disc_parent in confirmed_disc_parents else directory
        else:
            parents = {_consolidation_disc_parent(directory) for directory in directories}
            if (
                None in parents
                or len(parents) != 1
                or next(iter(parents)) not in confirmed_disc_parents
            ):
                continue
            scope = next(iter(parents))
        by_directory.setdefault(scope, []).append(album_id)

    groups = [
        (directory, tuple(ids))
        for directory, ids in by_directory.items()
        if len(ids) > 1 and not any(album_id in unsafe_albums for album_id in ids)
    ]
    if folders is not None:
        groups = [(directory, ids) for directory, ids in groups if directory in folders]
    return groups, (album_columns, item_columns, album_attribute_columns,
                    item_attribute_columns)


def _highest_album_id():
    """The newest beets album id, 0 with no library yet, None when unreadable.
    An import's own album entries are the ones above it."""
    database = beets_db.path()
    try:
        if database is None or not database.is_file():
            return 0
        return beets_db.read(database, lambda connection: connection.execute(
            "SELECT COALESCE(MAX(id), 0) FROM albums").fetchone()[0])
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


def _adopt_added_album_entries(connection, album_ids, columns, last_old_id):
    """Move the tracks an import just added to an album's folder, which beets
    files as an album of their own, into the entry the album had before.

    Only one older entry with the same album and album artist is joined. The
    tracks take the album's values for every field albums and tracks share;
    the album keeps its own and takes the new entry's cover and other fields
    when it has none."""
    album_columns, item_columns = columns[:2]
    rows = _consolidation_rows_for_ids(connection, "albums", album_columns, "id", album_ids)
    index = {column: n for n, column in enumerate(album_columns)}
    older = [row for row in rows if row[index["id"]] <= last_old_id]
    newer = [row for row in rows if row[index["id"]] > last_old_id]
    if len(older) != 1 or len(older) + len(newer) != len(album_ids) or any(
            row[index[key]] != older[0][index[key]]
            for row in newer for key in ("album", "albumartist") if key in index):
        return False
    keeper = older[0]
    keeper_id = keeper[index["id"]]
    newer_ids = tuple(row[index["id"]] for row in newer)
    placeholders = ",".join("?" for _ in newer_ids)
    shared = [column for column in album_columns
              if column in item_columns and column not in {"id", "added", "artpath"}]
    assignments = ", ".join(f"{_sql_identifier(column)} = ?" for column in shared)
    connection.execute(
        f"UPDATE items SET album_id = ?{', ' if shared else ''}{assignments} "
        f"WHERE album_id IN ({placeholders})",
        (keeper_id, *(keeper[index[column]] for column in shared), *newer_ids))
    if keeper[index["artpath"]] is None:
        connection.execute(
            "UPDATE albums SET artpath = (SELECT artpath FROM albums WHERE id = ?) "
            "WHERE id = ?", (newer_ids[-1], keeper_id))
    kept = {key for (key,) in connection.execute(
        "SELECT key FROM album_attributes WHERE entity_id = ?", (keeper_id,))}
    for key, value in connection.execute(
            f"SELECT key, value FROM album_attributes WHERE entity_id IN ({placeholders}) "
            "ORDER BY id", newer_ids).fetchall():
        if key not in kept:
            kept.add(key)
            connection.execute(
                "INSERT INTO album_attributes (entity_id, key, value) VALUES (?, ?, ?)",
                (keeper_id, key, value))
    connection.execute(
        f"DELETE FROM album_attributes WHERE entity_id IN ({placeholders})", newer_ids)
    if connection.execute(
            f"DELETE FROM albums WHERE id IN ({placeholders})", newer_ids
    ).rowcount != len(newer_ids):
        raise sqlite3.IntegrityError("added beets album changed")
    return True


def _consolidate_duplicate_albums(protected_paths=None, folders=None,
                                  last_old_id=None):
    """Fold provably identical album rows in one rollback-safe DB transaction.

    The fold moves tracks to the oldest album row and removes redundant rows
    whose fixed fields and flexible metadata that row already holds
    verbatim; the oldest takes their art when it has none. It changes only
    the database, never files, and never runs the importer or plugins. Any
    uncertainty leaves the duplicates intact. ``folders`` limits the fold to
    those album folders. With ``last_old_id``, the newest album id before an
    import into one of them, the entries it made there join the album entry
    that was there before even when their album fields differ, and their
    tracks take that entry's shared fields.
    """
    try:
        database = Path(os.fspath(cfg.BEETS_DB_PATH))
        if not database.is_file():
            return
    except (OSError, TypeError, ValueError):
        return

    protected = _consolidation_protected_paths(protected_paths)
    if folders is not None:
        folders = {str(_consolidation_absolute_path(folder)) for folder in folders}
    merged = 0
    try:
        candidates, _columns = beets_db.read(
            database, lambda current: _duplicate_album_groups(current, folders))
        if all(_consolidation_path_is_protected(directory, protected)
               for directory, _ids in candidates):
            return
        with beets_db.transaction(database) as connection:
            groups, columns = _duplicate_album_groups(connection, folders)
            for directory, ids in groups:
                if _consolidation_path_is_protected(directory, protected):
                    vlog(f"consolidation: keep ownership-protected folder {directory}")
                    continue
                if _fold_duplicate_album_group(connection, ids, *columns) or (
                        last_old_id is not None and _adopt_added_album_entries(
                            connection, ids, columns, last_old_id)):
                    merged += 1

            if not merged:
                connection.rollback()
                return
            if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise sqlite3.DatabaseError("the beets database failed its check")
    except Exception as exc:
        log.info(
            fmt(
                C.YELLOW,
                f"  ⚠  Couldn't fold duplicate beets entries ({exc}); "
                "leaving them unchanged.",
            )
        )
        return

    if merged:
        if folders is None:
            log.info(
                fmt(
                    C.GRAY,
                    f"  ⤷  Merged duplicate beets entries for {merged} album "
                    f"folder{'s' if merged != 1 else ''}.",
                )
            )
        clear_scan_caches()


@dataclass(frozen=True)
class ForgetBeetsEntriesResult:
    complete: bool
    removed: int = 0


def forget_beets_entries(paths):
    """Drop beets DB entries for files that were deleted outside beets.
    Consolidation removes duplicate sibling tracks straight off disk; without
    this their rows linger in the beets library, so someone who also runs
    `beet` by hand sees ghost tracks until the next `beet update`. `beet
    remove` is used with exact item IDs rather than a direct sqlite delete so
    beets cleans up the album row and any flexible-attribute rows along with
    the item, leaving the database consistent. Resolving those IDs from the
    configured database also handles root-relative rows when Beets' ordinary
    config names another mount alias for the same managed library.
    """
    paths = [str(p) for p in paths if str(p)]
    if not paths:
        return ForgetBeetsEntriesResult(True)

    def _ghost_warning(reason):
        # The files are already gone from disk, so a remove that can't run
        # leaves their rows behind as ghost entries in `beet ls` until a
        # hand-run `beet update` notices the missing files. Keep the warning
        # alongside the structured failure returned to the caller.
        tracks, they, entries = (
            ("track", "it", "a ghost entry") if len(paths) == 1
            else ("tracks", "they", "ghost entries"))
        log.info(
            fmt(
                C.YELLOW,
                f"  ⚠  Couldn't drop the deleted {tracks} from the beets library "
                f"({reason}); {they}'ll linger as {entries} until you run "
                f"`beet update`.",
            )
        )

    try:
        target_paths = frozenset(_catalogue_item_path(path) for path in paths)
    except (OSError, TypeError, ValueError) as exc:
        _ghost_warning(f"the deleted path is outside the managed library: {exc}")
        return ForgetBeetsEntriesResult(False)

    def matches(raw_path):
        try:
            return _catalogue_item_path(raw_path, allow_external=True) in target_paths
        except (OSError, TypeError, ValueError) as exc:
            raise sqlite3.DatabaseError(
                "beets item path is outside the managed library"
            ) from exc

    return _remove_beets_rows(matches, _ghost_warning)


def _staged_album_keys(album_dirs):
    """(album artist, album) of each staged album, as Beets will file it."""
    import mutagen

    keys = set()
    for directory in album_dirs:
        try:
            tracks = sorted(
                path for path in Path(directory).rglob("*")
                if path.suffix.lower() in cfg.AUDIO_EXTS and path.is_file())
        except OSError:
            continue
        for path in tracks[:1]:
            try:
                tags = mutagen.File(os.fspath(path), easy=True).tags or {}
            except Exception:
                continue
            artist = (tags.get("albumartist") or tags.get("artist") or [""])[0]
            album = (tags.get("album") or [""])[0]
            if artist and album:
                keys.add((artist, album))
    return keys


def forget_deleted_copies(album_dirs):
    """Drop the beets entries of an earlier copy of a staged album whose
    files were all deleted outside the app.

    Beets keeps the rows of a folder deleted by hand, so the album imported
    again would be listed twice at the same paths and its import couldn't
    be proved. Only an album with the same album artist and title counts,
    only when every one of its tracks is gone (see
    ``deleted_from_library``), and never one waiting in an upgrade backup
    to be put back.
    """
    from qobuz_librarian.library.backup import albums_left_in_backups

    keys = _staged_album_keys(album_dirs)
    if not keys:
        return

    def inspect(connection):
        found = []
        for key in keys:
            for (album_id,) in connection.execute(
                "SELECT id FROM albums WHERE albumartist = ? AND album = ?", key
            ).fetchall():
                try:
                    paths = [
                        _catalogue_item_path(raw)
                        for (raw,) in connection.execute(
                            "SELECT path FROM items WHERE album_id = ?", (album_id,))
                    ]
                except (OSError, TypeError, ValueError):
                    continue
                if paths:
                    found.append((key, paths))
        return found

    database = beets_db.path()
    if database is None or not database.is_file():
        return
    try:
        found = beets_db.read(database, inspect)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return
    if not found:
        return
    gone = deleted_from_library(
        {path for _key, paths in found for path in paths}, cfg.MUSIC_ROOT)
    try:
        waiting = [Path(origin) for _backup, origin in albums_left_in_backups()]
    except OSError:
        return
    for (artist, album), paths in found:
        if not gone.issuperset(paths) or any(
                folder == path or folder in path.parents
                for path in paths for folder in waiting):
            continue
        if forget_beets_entries(paths).complete:
            log.info(fmt(
                C.GRAY,
                f"  ⤷  Dropped the beets entries of {artist} - {album}: "
                f"{errors.plural(len(paths), 'track')} deleted outside the app.",
            ))


def forget_staged_beets_rows(paths, *, folder=None):
    """Drop the rows a failed import added for files still in staging.

    Beets adds an album's rows before it moves the files, so an import that
    stopped in between leaves rows pointing into staging. With ``folder``,
    every row under it goes, including one for a file Beets had moved out
    before it could update the row. Returns True when none are left.
    """
    root = os.path.abspath(os.fspath(cfg.MUSIC_ROOT))
    targets = frozenset(os.path.abspath(os.fspath(path)) for path in paths)
    prefix = (None if folder is None
              else os.path.join(os.path.abspath(os.fspath(folder)), ""))

    def matches(raw_path):
        if isinstance(raw_path, bytes):
            raw_path = os.fsdecode(raw_path)
        if not isinstance(raw_path, str) or not raw_path:
            return False
        path = os.path.abspath(os.path.join(root, raw_path))
        return path in targets or (prefix is not None and path.startswith(prefix))

    def warn(reason):
        log.info(fmt(
            C.YELLOW,
            f"  ⚠  Couldn't drop the rows beets added for the staged tracks "
            f"({reason}).",
        ))

    return _remove_beets_rows(matches, warn).complete


def forget_imported_beets_entries(snapshot, folder, staged=()):
    """Drop the entries an import added under ``folder``, keeping those
    ``snapshot`` captured there before it, and any it left on the
    ``staged`` folders it was importing from. True when none are left."""
    try:
        roots = [_catalogue_item_path(Path(folder) / "placeholder").parent]
        roots += [_catalogue_item_path(Path(directory) / "placeholder",
                                       allow_external=True).parent
                  for directory in staged]
    except (OSError, TypeError, ValueError):
        return False

    def matches(raw_path):
        try:
            path = _catalogue_item_path(raw_path, allow_external=True)
        except (OSError, TypeError, ValueError):
            return False
        return any(root in path.parents for root in roots)

    def warn(reason):
        log.info(fmt(
            C.YELLOW,
            f"  ⚠  Couldn't drop the new download's beets entries ({reason}).",
        ))

    return _remove_beets_rows(matches, warn, keep=frozenset(snapshot.item_ids)).complete


def beets_entry_ids(paths):
    """The ids of the beets entries for ``paths``, or None when the library
    can't be read."""
    try:
        targets = frozenset(_catalogue_item_path(path) for path in paths)
    except (OSError, TypeError, ValueError):
        return None

    def inspect(connection):
        found = set()
        for item_id, raw_path in connection.execute("SELECT id, path FROM items"):
            try:
                if _catalogue_item_path(raw_path, allow_external=True) in targets:
                    found.add(item_id)
            except (OSError, TypeError, ValueError):
                continue
        return frozenset(found)

    database = beets_db.path()
    if database is None or not database.is_file():
        return None
    try:
        return beets_db.read(database, inspect)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None


def _replaced_beets_entries(connection, item_ids, folder):
    """(old id, newest id, old album id) for each entry
    ``forget_replaced_beets_entries`` drops."""
    by_path = {}
    rows = connection.execute("SELECT id, path, album_id FROM items").fetchall()
    for item_id, raw_path, _album_id in rows:
        try:
            path = _catalogue_item_path(raw_path, allow_external=True)
        except (OSError, TypeError, ValueError):
            continue
        by_path.setdefault(path, []).append(item_id)
    albums = {item_id: album_id for item_id, _path, album_id in rows}
    replaced = []
    for path, ids in by_path.items():
        if len(ids) < 2:
            continue
        newest = max(ids)
        if folder is not None:
            retiring = ids if folder in path.parents else ()
        else:
            retiring = () if newest in item_ids else item_ids
        replaced.extend(
            (old_id, newest, albums.get(old_id))
            for old_id in ids
            if old_id in retiring and old_id != newest
        )
    if folder is None:
        replaced.extend(_renamed_replacements(
            connection, set(item_ids) - {old_id for old_id, _new, _album in replaced},
            albums))
    return replaced


def _renamed_replacements(connection, item_ids, albums):
    """(old id, new id, old album id) for each entry in ``item_ids`` whose file
    is gone and whose replacement Beets filed under another name in its
    folder, as its ``replace`` rules do to a ':' or '?': the one newer entry
    there with the same ISRC."""
    if not item_ids or "isrc" not in {
            row[1] for row in connection.execute("PRAGMA table_info(items)")}:
        return []
    entries = []
    for item_id, raw_path, isrc in connection.execute(
            "SELECT id, path, isrc FROM items"):
        try:
            path = _catalogue_item_path(raw_path, allow_external=True)
        except (OSError, TypeError, ValueError):
            continue
        isrc = str(isrc or "").replace("-", "").upper()
        if isrc:
            entries.append((item_id, path, isrc))
    found = []
    taken = set(item_ids)
    for old_id, old_path, isrc in entries:
        if old_id not in item_ids or os.path.lexists(old_path):
            continue
        newer = [item_id for item_id, path, other in entries
                 if item_id > old_id and item_id not in taken
                 and other == isrc and path.parent == old_path.parent]
        if len(newer) == 1:
            taken.add(newer[0])
            found.append((old_id, newer[0], albums.get(old_id)))
    return found


def forget_replaced_beets_entries(item_ids=(), *, folder=None):
    """Drop the beets entries ``item_ids`` of tracks replaced in place.

    Each goes only when a newer entry has its path, the one the replacement
    was imported as, or, when its file is gone, is the one newer entry in its
    folder with its ISRC, as when Beets' ``replace`` rules renamed the
    replacement. That entry takes the flexible fields only the old entry had,
    such as a rating. An album left with no tracks goes too, as `beet remove`
    would. With ``folder``, every entry under it that a newer one shares a
    path with goes: one file can't be two tracks. Returns how many entries
    were dropped.
    """
    if folder is not None:
        try:
            folder = _catalogue_item_path(Path(folder) / "placeholder").parent
        except (OSError, TypeError, ValueError):
            return 0
    elif not item_ids:
        return 0
    database = beets_db.path()
    if database is None or not database.is_file():
        return 0
    try:
        if not beets_db.read(
            database, lambda current: _replaced_beets_entries(current, item_ids, folder)
        ):
            return 0
        with beets_db.transaction(database) as connection:
            if connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' LIMIT 1"
            ).fetchone() is not None:
                raise sqlite3.DatabaseError("custom database triggers")
            dropped = 0
            for old_id, newest, album_id in _replaced_beets_entries(
                    connection, item_ids, folder):
                kept = {
                    key for (key,) in connection.execute(
                        "SELECT key FROM item_attributes WHERE entity_id = ?",
                        (newest,))
                }
                for key, value in connection.execute(
                    "SELECT key, value FROM item_attributes WHERE entity_id = ?",
                    (old_id,),
                ).fetchall():
                    if key not in kept:
                        connection.execute(
                            "INSERT INTO item_attributes (entity_id, key, value) "
                            "VALUES (?, ?, ?)",
                            (newest, key, value),
                        )
                connection.execute(
                    "DELETE FROM item_attributes WHERE entity_id = ?", (old_id,))
                if connection.execute(
                    "DELETE FROM items WHERE id = ?", (old_id,)
                ).rowcount != 1:
                    raise sqlite3.IntegrityError("replaced entry changed")
                if album_id is not None and connection.execute(
                    "SELECT 1 FROM items WHERE album_id = ? LIMIT 1", (album_id,)
                ).fetchone() is None:
                    connection.execute(
                        "DELETE FROM album_attributes WHERE entity_id = ?",
                        (album_id,))
                    connection.execute("DELETE FROM albums WHERE id = ?", (album_id,))
                dropped += 1
            if not dropped:
                connection.rollback()
                return 0
            if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise sqlite3.DatabaseError("the beets database failed its check")
    except Exception as exc:
        log.info(fmt(
            C.YELLOW,
            f"  ⚠  Couldn't drop the beets entries of the replaced tracks "
            f"({exc}); beets lists those tracks twice.",
        ))
        return 0
    clear_scan_caches()
    return dropped


def _remove_beets_rows(matches, warn, keep=frozenset()):
    """Run `beet remove` on the exact items whose path ``matches`` accepts,
    other than the ids in ``keep``."""
    runtime = _resolve_beets_runtime()
    if runtime is None:
        warn("a supported Beets runtime could not be found")
        return ForgetBeetsEntriesResult(False)
    config_dir = os.path.abspath(os.fspath(cfg.BEETS_CONFIG_DIR))
    beet_env = {**cfg.child_env(), "BEETSDIR": config_dir}
    for variable in _OWNERSHIP_ENV_KEYS:
        beet_env.pop(variable, None)
    base = [
        runtime.python,
        "-I",
        str(_managed_beets_entrypoint()),
        "--run-beets",
        "-l",
        os.path.abspath(os.fspath(cfg.BEETS_DB_PATH)),
    ]

    def _tracked_ids(stage):
        def _inspect(connection):
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(items)")
            }
            if not {"id", "path"}.issubset(columns):
                raise sqlite3.DatabaseError("beets items schema is incomplete")
            tracked = []
            seen_ids = set()
            for item_id, raw_path in connection.execute(
                "SELECT id, path FROM items ORDER BY id"
            ):
                if type(item_id) is not int or item_id <= 0 or item_id in seen_ids:
                    raise sqlite3.DatabaseError("beets item identity is invalid")
                seen_ids.add(item_id)
                if item_id not in keep and matches(raw_path):
                    tracked.append(item_id)
            return tracked

        try:
            return beets_db.read(beets_db.path(), _inspect)
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            warn(f"couldn't {stage} the library: {exc}")
            return None

    tracked = _tracked_ids("read")
    if tracked is None:
        return ForgetBeetsEntriesResult(False)
    if not tracked:
        return ForgetBeetsEntriesResult(True)
    query = []
    for item_id in tracked:
        if query:
            query.append(",")
        query.append(f"id:{item_id}")
    try:
        rm = _run_owned_beets_capture(
            base + ["remove", "-f", *query],
            env=beet_env,
            timeout=120,
            before_spawn=lambda: _require_beets_runtime(runtime),
        )
        # A nonzero exit is usually a transient DB lock. Retry once
        # before falling back to the manual-recovery message.
        if rm.returncode != 0:
            rm = _run_owned_beets_capture(
                base + ["remove", "-f", *query],
                env=beet_env,
                timeout=120,
                before_spawn=lambda: _require_beets_runtime(runtime),
            )
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        warn(f"beet remove couldn't run: {exc}")
        return ForgetBeetsEntriesResult(False)
    if rm.returncode != 0:
        warn(f"beet remove exited {rm.returncode}")
        return ForgetBeetsEntriesResult(False)
    remaining = _tracked_ids("verify")
    if remaining is None:
        return ForgetBeetsEntriesResult(False)
    if remaining:
        warn("beet remove left them catalogued")
        return ForgetBeetsEntriesResult(False)
    return ForgetBeetsEntriesResult(True, len(tracked))


def staging_preflight(args):
    """Handle any leftovers in staging."""
    if not cfg.STAGING_DIR.exists():
        cfg.STAGING_DIR.mkdir(parents=True, exist_ok=True)
        return

    isolated_runs = [
        entry
        for entry in cfg.STAGING_DIR.iterdir()
        if entry.is_dir() and _under_isolated_run(entry)
    ]
    if isolated_runs:
        log.info(
            fmt(
                C.YELLOW,
                f"\n  ⚠  {errors.plural(len(isolated_runs), 'isolated interrupted download run')} "
                f"{'remains' if len(isolated_runs) == 1 else 'remain'} in "
                f"{cfg.STAGING_DIR}; {'it' if len(isolated_runs) == 1 else 'they'} "
                "will not be imported automatically.",
            )
        )
    files = staging_leftovers()
    if not files:
        return

    log.info(
        fmt(C.YELLOW, f"\n  ⚠  Staging dir not empty: {errors.plural(len(files), 'file')} "
                       f"at {cfg.STAGING_DIR}.")
    )
    sample = [str(f.relative_to(cfg.STAGING_DIR)) for f in files[:5]]
    for s in sample:
        log.info(fmt(C.GRAY, f"     {s}"))
    if len(files) > 5:
        log.info(fmt(C.GRAY, f"     ... and {len(files) - 5} more"))

    if args.yes:
        log.info(
            fmt(
                C.RED + C.BOLD,
                "\n  ✗  Refusing --yes with unclassified staging leftovers. "
                "Review or import them explicitly first.",
            )
        )
        raise StagingNotEmpty(staging_leftover_entries(files))

    print()
    log.info(fmt(C.CYAN, "  Options:"))
    log.info(fmt(C.WHITE, "    1) Run beets now to clear staging, then proceed"))
    log.info(fmt(C.WHITE, "    2) Abort"))
    log.info(fmt(C.WHITE, "    3) Proceed anyway (leave leftovers untouched)"))
    r = ask("  Choice [1/2/3]: ", lower=False)
    if r is None:
        r = "2"
    if r == "1":
        # Snapshot each album directory that holds public audio, a multi-disc
        # album's discs as one album with its cover moved where beets files
        # it, as the queue does. Isolated per-rip roots stay outside every
        # hook and the explicit beets command.
        from qobuz_librarian.download import _DISC_DIR_RE

        _pre_dirs = []
        _seen_dirs = set()
        for _file in files:
            if _file.suffix.lower() not in cfg.AUDIO_EXTS:
                continue
            _album_dir = _file.parent
            if (_DISC_DIR_RE.match(_album_dir.name)
                    and _album_dir.parent != cfg.STAGING_DIR):
                _album_dir = _album_dir.parent
            if _album_dir not in _seen_dirs:
                _seen_dirs.add(_album_dir)
                _pre_dirs.append(_album_dir)
        for _directory in _pre_dirs:
            relocate_disc_album_artwork(_directory)
        from qobuz_librarian.integrations.downsample_engine import (
            HAVE_DOWNSAMPLE,
            downsample_dir,
        )

        if (cfg.DOWNSAMPLE_HIRES_ENABLED and HAVE_DOWNSAMPLE
                and not getattr(args, "no_downsample", False)):
            try:
                for _directory in _pre_dirs:
                    downsample_dir(_directory, verbose=True, base_dir=cfg.STAGING_DIR, log=log.info)
            except (KeyboardInterrupt, Exception) as _ce:
                if isinstance(_ce, KeyboardInterrupt):
                    sys.exit(EXIT_GENERAL)
                log.info(fmt(C.YELLOW, f"  ⚠  downsample hook failed during preflight: {_ce}."))
        try:
            from qobuz_librarian.integrations.lyrics import _run_lyric_hook

            for _directory in _pre_dirs:
                _run_lyric_hook(_directory)
        except (KeyboardInterrupt, Exception) as _le:
            if isinstance(_le, KeyboardInterrupt):
                sys.exit(EXIT_GENERAL)
            log.info(fmt(C.YELLOW, f"  ⚠  lyric hook failed during preflight: {_le}."))
        # Tag signatures taken before the import: the hook above only EMBEDS
        # lyrics. Sidecar/both modes finish in the post-import pass, same as
        # a queue flush, and the landed folders are only findable this way.
        from qobuz_librarian.library.catalog import (
            find_album_dir_by_track_signatures,
            track_signatures_for_album_dirs,
        )

        _sigs_by_dir = {d: track_signatures_for_album_dirs([d]) for d in _pre_dirs}
        sealed_sources = []
        if not beets_import_paths(source_files_out=sealed_sources, album_dirs=_pre_dirs):
            die(fmt(C.RED, "  beets import failed; aborting."), EXIT_GENERAL)
        _landed = []
        for _d, _sigs in _sigs_by_dir.items():
            if _d.exists() and _count_audio_under([_d]):
                continue
            try:
                _found = find_album_dir_by_track_signatures(_sigs)
            except Exception:
                _found = None
            if _found is not None and _found not in _landed:
                _landed.append(_found)
        if _landed:
            try:
                from qobuz_librarian.integrations.lyrics import (
                    write_post_import_sidecars,
                )

                write_post_import_sidecars(_landed)
            except Exception as _se:
                log.info(fmt(C.YELLOW, f"  ⚠  lyric sidecar pass failed during preflight: {_se}."))
        from qobuz_librarian.integrations.staging import (
            capture_file,
            quarantine_file,
        )

        quarantined = 0
        uncertain_quarantines = 0
        for receipt in sealed_sources:
            if capture_file(receipt.path, expected=receipt.identity) is None:
                continue
            result = quarantine_file(receipt, ".unimported")
            if result is not None:
                quarantined += 1
                if not result.durable:
                    uncertain_quarantines += 1
        leftover = staging_leftovers()
        if quarantined:
            log.info(
                fmt(
                    C.YELLOW,
                    f"  ⚠  Set aside {errors.plural(quarantined, 'exact unimported file')} under "
                    f"{cfg.BEETS_RETRY_DIR}/.",
                )
            )
        if uncertain_quarantines:
            log.info(
                fmt(
                    C.YELLOW,
                    f"  ⚠  Directory sync could not be confirmed for "
                    f"{errors.plural(uncertain_quarantines, 'recovery file')}; "
                    "each one's private location is still recorded.",
                )
            )
        if leftover:
            log.info(
                fmt(
                    C.YELLOW,
                    f"  ⚠  Kept {errors.plural(len(leftover), 'changed or unproved staging file')} "
                    "in place for manual review.",
                )
            )
    elif r == "3":
        log.info(fmt(C.GRAY, "  Proceeding with leftovers in place."))
    else:
        die(fmt(C.GRAY, "  Aborted."), EXIT_GENERAL)
