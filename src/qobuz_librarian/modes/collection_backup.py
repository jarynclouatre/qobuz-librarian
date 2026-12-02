"""Write the collection backup now, as Settings → Back up now does in the web
app. Reads the library only; nothing talks to Qobuz."""
from qobuz_librarian.library import collection_snapshot
from qobuz_librarian.ui_cli.colors import C, fmt
from qobuz_librarian.ui_cli.errors import EXIT_GENERAL, plural, shown_path
from qobuz_librarian.ui_cli.logging import log


def run_collection_backup_mode():
    try:
        previous = collection_snapshot.load_latest()
    except OSError:
        previous = None
    unread = []
    try:
        document = collection_snapshot.build_snapshot(
            previous=previous, source="manual", unread=unread)
        written, refusal = collection_snapshot.write_snapshot(document)
    except OSError as exc:
        log.error(fmt(C.RED,
            "\n  ✗  The collection backup could not be written: "
            f"{collection_snapshot.write_error(exc)}.\n"))
        return EXIT_GENERAL
    if not written:
        hint = ("     If those albums really are gone, open web Settings → "
                "Collection backup, choose Back up now, then Replace "
                "anyway.\n" if previous is not None else "")
        log.error(fmt(C.YELLOW, f"\n  ⚠  {refusal}\n{hint}"))
        return EXIT_GENERAL
    if previous is not None and collection_snapshot.same_collection(
            document, previous):
        log.info("  Nothing changed since the last backup, so it was kept "
                 "as it is.")
    else:
        counts = document["counts"]
        log.info(f"  Backed up {plural(counts['albums'], 'album')} by "
                 f"{plural(counts['artists'], 'artist')} to "
                 f"{shown_path(collection_snapshot.latest_path())}.")
    if unread:
        names = ", ".join(sorted(unread, key=str.casefold)[:5])
        if len(unread) > 5:
            names += f" (+{len(unread) - 5} more)"
        log.warning(fmt(C.YELLOW,
            f"  ⚠  {plural(len(unread), 'artist folder')} couldn't be read "
            "in full, so the backup keeps what the last one recorded there: "
            f"{names}."))
    return 0
