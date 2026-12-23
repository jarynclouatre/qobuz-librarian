"""Restart recovery settles only work backed by live, exact evidence."""

import os
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from qobuz_librarian import config as cfg
from qobuz_librarian import run_lock, safefile
from qobuz_librarian.completion import (
    AlbumInventory,
    CompletionEvidence,
    CompletionExpectation,
    CompletionInput,
    CompletionOrigin,
    CompletionOriginKind,
    DownloadCounts,
    LandingReceipt,
    ManagedMapping,
    QualityTarget,
    RecoveryOwner,
    SourceLineage,
    StagedReceipt,
    TrackQuality,
)
from qobuz_librarian.integrations import beets
from qobuz_librarian.queue import journal, startup_recovery
from qobuz_librarian.queue.builder import _build_queue_item


def test_post_import_relocation_recovery_precedes_queue_recovery(
    tmp_path,
    monkeypatch,
    caplog,
):
    affected_paths = (
        tmp_path / "music" / "Artist One" / "Album One",
        tmp_path / "music" / "Artist Two" / "Album Two",
    )
    monkeypatch.setattr(cfg, "LOCK_FILE", tmp_path / "run.lock")
    authority = run_lock.acquire()
    try:
        def needs_attention(
            *,
            authority: run_lock.RunLockLease,
            handoff_matches,
        ):
            assert authority.intact() is True
            assert callable(handoff_matches)
            return SimpleNamespace(
                status=startup_recovery.RelocationRecoveryStatus.ATTENTION_REQUIRED,
                reason="exact relocation evidence changed",
                paths=affected_paths,
            )

        monkeypatch.setattr(
            startup_recovery,
            "reconcile_post_import_relocations",
            needs_attention,
        )
        monkeypatch.setattr(
            startup_recovery,
            "_load_namespace",
            lambda _authority: pytest.fail(
                "queue recovery ran before relocation attention was settled"
            ),
        )
        blocked = startup_recovery.recover_startup_state(authority=authority)
    finally:
        authority.close()

    assert blocked.status is startup_recovery.StartupRecoveryStatus.ATTENTION_REQUIRED
    assert blocked.reason == "post-import-relocation-unsettled"
    assert blocked.post_import_relocation.reason == "exact relocation evidence changed"
    assert blocked.post_import_relocation.paths == affected_paths
    recovery_log = next(
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(
            startup_recovery.POST_IMPORT_RELOCATION_LOG_ENTRY
        )
    )
    assert "exact relocation evidence changed" in recovery_log
    assert all(str(path) in recovery_log for path in affected_paths)


def _carrier_left_by_a_crash(tmp_path, monkeypatch, *, kind="gap-fill",
                             stop_after_intent=False):
    from qobuz_librarian.library import backup as backup_module
    from qobuz_librarian.queue import builder, durable_album

    music = tmp_path / "music"
    album_dir = music / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    owned = album_dir / "01.flac"
    owned.write_bytes(b"owned original")
    monkeypatch.setattr(cfg, "MUSIC_ROOT", music)
    monkeypatch.setattr(cfg, "UPGRADE_BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(cfg, "QUEUE_JOURNAL_DIR", tmp_path / "journals")
    monkeypatch.setattr(cfg, "LOCK_FILE", tmp_path / "run.lock")
    monkeypatch.setattr(cfg, "STAGING_DIR", tmp_path / "staging")

    tracks = [
        {"id": str(number), "media_number": 1, "track_number": number}
        for number in range(1, 6)
    ]
    queued = builder._build_queue_item(
        album={
            "id": "1",
            "title": "Album",
            "maximum_bit_depth": 24,
            "maximum_sampling_rate": 96,
            "tracks": {"items": tracks},
        },
        album_dir=album_dir,
        label="Album",
        missing=tracks if kind == "upgrade" else tracks[1:],
        present=[] if kind == "upgrade" else tracks[:1],
        upgrade_only=False,
        auto_upgrade=kind == "upgrade",
    )
    current = journal.save_queue_journal(
        journal.create_queue_journal([queued], mode="album")
    )
    item_id = current.items[0].item_id
    owner = RecoveryOwner(current.operation_id, item_id)
    owner_record = {
        "operation_id": owner.operation_id,
        "item_id": owner.item_id,
    }
    slots = tuple(f"qobuz:{number}" for number in range(1, 6))
    plan = durable_album.DurableNewAlbumPlan(
        CompletionExpectation(
            album_id="1",
            catalogue_slots=slots,
            requested_slots=slots,
            quality_targets=tuple(QualityTarget(slot, 24, 96000) for slot in slots),
        ),
        4,
        kind,
    )
    current = journal.transition_journal_item(
        current,
        item_id,
        journal.QueuePhase.ACTIVE,
        completion_input=durable_album.initial_completion_input(
            plan,
            owner,
            CompletionOrigin(CompletionOriginKind.CLI, "download-queue"),
        ),
    )

    def commit_intent(record):
        nonlocal current
        current = journal.append_library_backup_intent(
            current,
            item_id,
            record,
        )
        assert owned.exists()
        assert current.items[0].recovery_references[0].kind == (
            "library-backup-intent"
        )
        if stop_after_intent:
            raise KeyboardInterrupt

    if stop_after_intent:
        with pytest.raises(KeyboardInterrupt):
            backup_module.backup_gap_fill_files(
                [owned], album_dir, owner=owner_record,
                on_intent=commit_intent)
        return owned, None, current
    if kind == "upgrade":
        backup = backup_module.backup_album_dir(
            album_dir, owner=owner_record, on_intent=commit_intent)
    else:
        backup = backup_module.backup_gap_fill_files(
            [owned],
            album_dir,
            owner=owner_record,
            on_intent=commit_intent,
        )
    assert backup is not None and backup.complete and not owned.exists()
    intent = current.items[0].recovery_references[0]
    carrier = backup_module.library_backup_record(backup, expected_owner=owner_record)
    assert carrier is not None
    current = journal.promote_library_backup_carrier(
        current,
        item_id,
        intent,
        carrier,
    )
    return owned, backup, current


def test_restart_pins_a_gap_fill_carrier_before_queue_work_can_resume(
    tmp_path,
    monkeypatch,
):
    _owned, backup, current = _carrier_left_by_a_crash(
        tmp_path, monkeypatch)

    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(authority=authority)
    finally:
        authority.close()

    assert result.status is startup_recovery.StartupRecoveryStatus.ATTENTION_REQUIRED
    loaded = journal.load_queue_journal(current.operation_id).journal
    assert loaded is not None
    blocked = loaded.items[0]
    assert blocked.phase is journal.QueuePhase.BLOCKED
    assert blocked.block_reason == "library-backup-carrier-awaiting-recovery"
    assert tuple(ref.kind for ref in blocked.recovery_references) == (
        "library-backup",
    )
    assert (backup.path / ".ql_upgrade_unverified").is_file()


@pytest.mark.parametrize("kind", ["gap-fill", "upgrade"])
def test_a_restart_mid_download_puts_the_owned_tracks_back_on_its_own(
    tmp_path,
    monkeypatch,
    kind,
):
    # A restart mid gap fill or upgrade leaves the owned tracks in the item's
    # backup. Start-up copies them back from a backup on another disk and
    # returns the album to its queue, to be resumed as it was approved.
    from qobuz_librarian.library import backup as backup_module
    from qobuz_librarian.queue import executor

    monkeypatch.setattr(backup_module, "_same_filesystem", lambda *_: False)
    owned, backup, current = _carrier_left_by_a_crash(
        tmp_path, monkeypatch, kind=kind)

    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert owned.read_bytes() == b"owned original"
    assert not backup.path.exists()
    assert [entry.outcome for entry in result.settled] == ["requeue"]
    assert result.status is startup_recovery.StartupRecoveryStatus.RESUME_REQUIRED
    saved = journal.load_queue_journal(current.operation_id).journal
    assert [item.phase for item in saved.items] == [journal.QueuePhase.PENDING]
    executor._validate_queue_item_premise(
        journal._deserialize_queue_item(saved.items[0].planned))


def test_a_restart_that_stopped_before_deleting_a_copied_back_backup_settles(
    tmp_path,
    monkeypatch,
):
    # A stop after the copy back but before its backup was deleted left
    # every later start paused on a backup that was already put back.
    from qobuz_librarian.library import backup as backup_module

    monkeypatch.setattr(backup_module, "_same_filesystem", lambda *_: False)
    owned, backup, current = _carrier_left_by_a_crash(
        tmp_path, monkeypatch, kind="upgrade")
    delete = backup_module._delete_backup_folder

    def stop(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(backup_module, "_delete_backup_folder", stop)
    authority = run_lock.acquire()
    try:
        with pytest.raises(KeyboardInterrupt):
            startup_recovery.recover_startup_state(
                authority=authority, settle=True)
    finally:
        authority.close()
    assert owned.read_bytes() == b"owned original"
    assert backup.path.is_dir()

    monkeypatch.setattr(backup_module, "_delete_backup_folder", delete)
    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert owned.read_bytes() == b"owned original"
    assert not backup.path.exists()
    assert result.status is startup_recovery.StartupRecoveryStatus.RESUME_REQUIRED
    saved = journal.load_queue_journal(current.operation_id).journal
    assert [item.phase for item in saved.items] == [journal.QueuePhase.PENDING]


def test_a_stop_right_after_a_gap_fill_planned_its_backup_settles(
    tmp_path,
    monkeypatch,
):
    owned, _backup, current = _carrier_left_by_a_crash(
        tmp_path, monkeypatch, stop_after_intent=True)

    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert owned.read_bytes() == b"owned original"
    assert os.listdir(tmp_path / "backups") == []
    assert result.status is startup_recovery.StartupRecoveryStatus.RESUME_REQUIRED
    saved = journal.load_queue_journal(current.operation_id).journal
    assert [item.phase for item in saved.items] == [journal.QueuePhase.PENDING]


def test_a_restart_before_the_music_share_is_mounted_keeps_the_backup(
    tmp_path,
    monkeypatch,
):
    # An unmounted share leaves an empty mount point. Anything put back there
    # would end up hidden under the share once it mounts.
    owned, backup, current = _carrier_left_by_a_crash(
        tmp_path, monkeypatch)
    music = tmp_path / "music"
    share = tmp_path / "share"
    music.rename(share)
    music.mkdir()

    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert result.status is startup_recovery.StartupRecoveryStatus.ATTENTION_REQUIRED
    assert os.listdir(music) == []
    assert (backup.path / "01.flac").read_bytes() == b"owned original"

    music.rmdir()
    share.rename(music)
    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert owned.read_bytes() == b"owned original"
    assert not backup.path.exists()
    saved = journal.load_queue_journal(current.operation_id).journal
    assert [item.phase for item in saved.items] == [journal.QueuePhase.PENDING]


@pytest.mark.parametrize(
    ("crash_point", "ambiguous", "persisted_disposal", "expected_state"),
    (
        ("before-move", False, True, "none"),
        ("before-delete", False, True, "disposed"),
        ("after-unlink", False, True, "disposed"),
        ("after-unlink", True, True, "attention"),
        ("before-delete", False, False, "visible"),
    ),
)
def test_restart_reconciles_exact_backup_disposal_quarantine(
    tmp_path,
    monkeypatch,
    crash_point,
    ambiguous,
    persisted_disposal,
    expected_state,
):
    import qobuz_librarian.library.backup as backup_module

    music = tmp_path / "music"
    album = music / "Artist" / "Album"
    album.mkdir(parents=True)
    original = album / "01.flac"
    original.write_bytes(b"original")
    backups = tmp_path / "backups"
    monkeypatch.setattr(backup_module.cfg, "MUSIC_ROOT", music)
    monkeypatch.setattr(backup_module.cfg, "UPGRADE_BACKUP_DIR", backups)
    owner = {"operation_id": "a" * 64, "item_id": "b" * 64}
    if crash_point == "before-delete" and persisted_disposal:
        backup = backup_module.backup_album_dir(
            album, owner=owner, on_intent=lambda _record: None,
        )
        album.mkdir(exist_ok=True)
    else:
        backup = backup_module.backup_gap_fill_files(
            [original],
            album,
            owner=owner,
            on_intent=lambda _record: None,
        )
    assert backup is not None and backup.complete
    carrier = backup_module.library_backup_record(
        backup, expected_owner=owner)
    disposal = backup_module.library_backup_disposal_record(
        backup, expected_owner=owner)
    assert carrier is not None and disposal is not None
    assert backup_module.pin_unverified_upgrade_backup(
        backup,
        "kept after settlement",
        expected_owner=owner,
    )

    replacement = album / "01.flac"
    replacement.write_bytes(b"replacement")
    replacement_receipt = backup_module.capture_album_source_receipt(album)
    assert replacement_receipt is not None
    settlement = journal.RecoveryReference(
        "library-backup",
        "library-backup-settlement",
        {
            "version": 2,
            "owner": owner,
            "carrier": carrier,
            "replacement_path": str(album),
            "replacement_receipt": replacement_receipt,
            "disposal": disposal,
        },
    )
    assert journal._strict_library_backup_settlement(
        settlement,
        expected_operation_id=owner["operation_id"],
        expected_item_id=owner["item_id"],
    )

    child = os.fork()
    if child == 0:
        if crash_point == "before-move":
            backup_module._rename_noreplace_at = (
                lambda *_args, **_kwargs: os._exit(91)
            )
        elif crash_point == "before-delete":
            backup_module.delete_tree_verified = (
                lambda *_args, **_kwargs: os._exit(91)
            )
        else:
            original_delete = safefile.delete_verified

            def crash_after_unlink(*args, **kwargs):
                original_delete(*args, **kwargs)
                os._exit(91)

            safefile.delete_verified = crash_after_unlink
        backup_module.dispose_backup(
            backup,
            replacement_path=album,
            expected_replacement_receipt=replacement_receipt,
            replacement_validator=lambda *_paths: True,
            expected_owner=owner,
            expected_disposal_record=(
                disposal if persisted_disposal else None
            ),
        )
        os._exit(92)

    _pid, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 91
    quarantine = backups / (
        disposal["quarantine_name"] if persisted_disposal
        else ".ql-dispose-backup-" + backup.path.name)
    if crash_point == "before-move":
        assert backup.path.is_dir()
        assert not quarantine.exists()
    else:
        assert not backup.path.exists()
        assert quarantine.is_dir()

    if expected_state == "visible":
        backup_module._only_copy_cache = None
        assert any((path, origin) == (quarantine, album) and not result.removable
                   for path, origin, result in backup_module.list_retained_backups())
        # The album holds other bytes now, so this is the original's only copy.
        assert not backup_module.discard_redundant_backup(quarantine)
        assert not backup_module.discard_replaced_backup(quarantine)
        assert (quarantine / "01.flac").read_bytes() == b"original"
        return

    if ambiguous:
        (quarantine / "unexpected").write_bytes(b"not owned")
    reconciled = backup_module.reconcile_library_backup_disposal(
        carrier, disposal, expected_owner=owner)

    assert reconciled.state == expected_state
    assert replacement.read_bytes() == b"replacement"
    if expected_state == "none":
        assert (backup.path / "01.flac").read_bytes() == b"original"
    elif expected_state == "attention":
        left = sorted(path.name for path in quarantine.iterdir())
        assert [name for name in left if not name.startswith(".")] == [
            "unexpected"]
        assert ".ql_backup_origin" in left
        assert not backup.path.exists()
    else:
        assert not quarantine.exists()
        assert not backup.path.exists()


def test_a_settlement_sealed_before_the_hidden_audio_check_keeps_it(
    tmp_path,
    monkeypatch,
):
    # An earlier version sealed the settlement without looking for audio the
    # album reader skips, and the next start removed the backup holding it.
    import qobuz_librarian.library.backup as backup_module
    from qobuz_librarian.queue import library_backup_recovery

    music = tmp_path / "music"
    album = music / "Artist" / "Album"
    album.mkdir(parents=True)
    (album / "01.flac").write_bytes(b"original")
    (album / ".Demo.flac").write_bytes(b"demo")
    monkeypatch.setattr(backup_module.cfg, "MUSIC_ROOT", music)
    monkeypatch.setattr(backup_module.cfg, "UPGRADE_BACKUP_DIR", tmp_path / "backups")
    owner = RecoveryOwner("a" * 64, "b" * 64)
    backup = backup_module.backup_album_dir(
        album, owner=owner.to_record(), on_intent=lambda _record: None)
    album.mkdir()
    (album / "01.flac").write_bytes(b"replacement")
    settlement = journal.RecoveryReference(
        "library-backup",
        "library-backup-settlement",
        {
            "version": 2,
            "owner": owner.to_record(),
            "carrier": backup_module.library_backup_record(
                backup, expected_owner=owner.to_record()),
            "replacement_path": str(album),
            "replacement_receipt": (
                backup_module.capture_album_source_receipt(album)),
            "disposal": backup_module.library_backup_disposal_record(
                backup, expected_owner=owner.to_record()),
        },
    )
    held = SimpleNamespace(items=[SimpleNamespace(
        item_id=owner.item_id, recovery_references=(settlement,))])
    monkeypatch.setattr(library_backup_recovery, "_replacement_validator",
                        lambda _kind, _album: lambda *_paths: True)
    monkeypatch.setattr(library_backup_recovery, "retire_replaced_entries",
                        lambda *_args, **_kwargs: True)
    monkeypatch.setattr(library_backup_recovery.queue_state,
                        "finish_library_backup_settlement",
                        lambda current, *_args: current)

    library_backup_recovery.finish_library_backup_settlement(
        held, owner.item_id, owner, {}, authority_check=lambda: None)

    assert (backup.path / ".Demo.flac").read_bytes() == b"demo"


def test_startup_recovery_is_fail_closed_and_settles_exact_work(
    tmp_path,
    monkeypatch,
):
    journals_dir = tmp_path / "queue-journals"
    monkeypatch.setattr(cfg, "QUEUE_JOURNAL_DIR", journals_dir)
    monkeypatch.setattr(cfg, "LOCK_FILE", tmp_path / "run.lock")
    monkeypatch.setattr(cfg, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setattr(cfg, "BEETS_DB_PATH", tmp_path / "beets" / "library.db")
    monkeypatch.setattr(cfg, "MUSIC_ROOT", Path("/music"))

    identifiers = iter(f"{number:064x}" for number in range(1, 20))
    monkeypatch.setattr(journal, "_new_id", lambda: next(identifiers))

    def queue_item(title):
        return _build_queue_item(
            album={"id": "1", "title": title},
            album_dir=Path(f"/music/{title.lower()}"),
            label=title,
            missing=[],
            present=[],
            upgrade_only=False,
            auto_upgrade=False,
        )

    saved = journal.save_queue_journal(
        journal.create_queue_journal(
            [
                queue_item("Retirement"),
                queue_item("Complete"),
                queue_item("Sealed"),
                queue_item("Unsealed"),
                queue_item("Download incomplete"),
            ],
            mode="album",
        )
    )
    (
        retirement_id,
        complete_id,
        sealed_id,
        unsealed_id,
        download_incomplete_id,
    ) = (item.item_id for item in saved.items)

    def completion_input(item_id, *, ready):
        slot = "qobuz:track-1"
        return CompletionInput(
            owner=RecoveryOwner(saved.operation_id, item_id),
            origin=CompletionOrigin(CompletionOriginKind.CLI, "test-recovery"),
            expectation=CompletionExpectation(
                album_id="1",
                catalogue_slots=(slot,),
                requested_slots=(slot,),
                quality_targets=(QualityTarget(slot, 16, 44_100),),
            ),
            effective_tier=2,
            lineages=(
                SourceLineage(
                    slot=slot,
                    origin=StagedReceipt(
                        path=f"/staging/{item_id}.flac",
                        identity=(1, int(item_id, 16), 3, 4, 5, 6),
                    ),
                ),
            )
            if ready
            else (),
            counts=DownloadCounts() if ready else None,
        )

    def completion_evidence(item_id):
        frozen = completion_input(item_id, ready=True)
        lineage = frozen.lineages[0]
        source = lineage.current
        destination = (2, int(item_id, 16), 100, 1_000, 3_000)
        album_identity = (2, int(item_id, 16) + 100, 0, 900, 2_900)
        destination_path = f"Artist/Album/{item_id[-2:]}.flac"
        landing = LandingReceipt(
            lineage.slot,
            destination_path,
            destination,
            "d" * 64,
        )
        return CompletionEvidence(
            owner=frozen.owner,
            expectation=frozen.expectation,
            library_root="/music",
            library_root_identity=(2, 10, 0, 1_000, 2_000),
            album_path="Artist/Album",
            album_identity=album_identity,
            managed_manifest_hash="c" * 64,
            imports=(
                ManagedMapping(
                    lineage.slot,
                    source.path,
                    source.identity,
                    destination_path,
                    destination,
                ),
            ),
            landings=(landing,),
            inventory=AlbumInventory(
                path="Artist/Album",
                identity=album_identity,
                audio=(landing,),
            ),
            quality=(
                TrackQuality(
                    slot=lineage.slot,
                    path=destination_path,
                    identity=destination,
                    sha256=landing.sha256,
                    served_bits=16,
                    served_rate=44_100,
                ),
            ),
            counts=DownloadCounts(),
        )

    def managed_reference(item_id):
        return journal.RecoveryReference(
            name="managed-import",
            kind="managed-beets",
            data={
                "version": 1,
                "path": f"/private/{item_id}.jsonl",
                "device": 1,
                "inode": int(item_id, 16),
                "parent_device": 3,
                "parent_inode": 4,
                "nonce": "d" * 64,
                "owner": {
                    "operation_id": saved.operation_id,
                    "item_id": item_id,
                },
            },
        )

    ready_inputs = {
        item_id: completion_input(item_id, ready=True)
        for item_id in (
            retirement_id,
            complete_id,
            sealed_id,
            unsealed_id,
        )
    }
    evidence = {
        item_id: completion_evidence(item_id) for item_id in (retirement_id, complete_id, sealed_id)
    }

    def make_resolving(current, item_id):
        current = journal.transition_journal_item(
            current,
            item_id,
            journal.QueuePhase.ACTIVE,
            completion_input=ready_inputs[item_id],
        )
        return journal.transition_journal_item(
            current,
            item_id,
            journal.QueuePhase.RESOLVING,
            recovery_references=(managed_reference(item_id),),
        )

    saved = make_resolving(saved, retirement_id)
    saved = journal.transition_journal_item(
        saved,
        retirement_id,
        journal.QueuePhase.COMPLETE,
        completion_evidence=evidence[retirement_id].to_record(),
    )
    saved = journal.commit_recovered_completed_item_removal(
        saved,
        item_id=retirement_id,
        live_evidence=evidence[retirement_id],
        post_import_action=None,
    )

    saved = make_resolving(saved, complete_id)
    saved = journal.transition_journal_item(
        saved,
        complete_id,
        journal.QueuePhase.COMPLETE,
        completion_evidence=evidence[complete_id].to_record(),
    )
    saved = make_resolving(saved, sealed_id)
    saved = make_resolving(saved, unsealed_id)
    saved = journal.transition_journal_item(
        saved,
        download_incomplete_id,
        journal.QueuePhase.ACTIVE,
        completion_input=completion_input(download_incomplete_id, ready=False),
    )

    events = []
    database_generations = {}

    class ManagedLease:
        def __init__(self, owner):
            self.owner = owner
            self.database_generation = database_generations.get(
                owner.item_id, 0
            )

        def revalidate(self):
            if self.database_generation != database_generations.get(
                self.owner.item_id, 0
            ):
                raise beets.ManagedEvidenceUnavailable(
                    "database anchor was replaced"
                )
            return SimpleNamespace(manifest_hash="c" * 64)

    class LiveLease:
        def __init__(self, item_id):
            self.item_id = item_id

        def revalidate(self):
            events.append(("live-proof", self.item_id))
            return evidence[self.item_id]

    @contextmanager
    def reopen(reference, owner):
        assert reference["owner"] == {
            "operation_id": owner.operation_id,
            "item_id": owner.item_id,
        }
        events.append(("managed-open", owner.item_id))
        try:
            yield ManagedLease(owner)
        finally:
            events.append(("managed-close", owner.item_id))

    @contextmanager
    def capture(*, managed_lease, owner, expectation, download):
        frozen = ready_inputs[owner.item_id]
        assert managed_lease.owner == owner
        assert expectation == frozen.expectation
        assert download == frozen.download_coverage()
        events.append(("live-open", owner.item_id))
        try:
            yield LiveLease(owner.item_id)
        finally:
            events.append(("live-close", owner.item_id))

    def inspect(reference, owner):
        assert reference["owner"]["item_id"] == owner.item_id
        events.append(("inspect", owner.item_id))
        if owner.item_id == sealed_id:
            return beets.ManagedCarrierInspectionResult(
                beets.ManagedCarrierInspectionOutcome.SEALED,
                "c" * 64,
            )
        return beets.ManagedCarrierInspectionResult(
            beets.ManagedCarrierInspectionOutcome.UNSEALED_ACTIVITY,
        )

    def retire(_reference, owner, _manifest_hash, _quarantine_name):
        events.append(("retire", owner.item_id))
        return beets.ManagedCarrierRetirementResult(
            beets.ManagedCarrierRetirementOutcome.RETIRED,
        )

    expected_plans = {item.item_id: item.planned for item in saved.items}
    acknowledged = []

    def acknowledge_completion(
        origin,
        owner,
        *,
        album_id,
        completion_hash,
        planned,
        post_dir,
    ):
        frozen = ready_inputs[owner.item_id]
        assert origin == frozen.origin
        assert owner == frozen.owner
        assert album_id == frozen.expectation.album_id
        assert len(completion_hash) == 64
        assert planned == expected_plans[owner.item_id]
        assert post_dir == "/music/Artist/Album"
        acknowledged.append(owner.item_id)
        return True

    monkeypatch.setattr(startup_recovery, "reopen_managed_evidence", reopen)
    monkeypatch.setattr(startup_recovery, "capture_new_album_completion", capture)
    monkeypatch.setattr(startup_recovery, "inspect_managed_carrier", inspect)
    monkeypatch.setattr(beets, "retire_managed_carrier", retire)
    finish_backup = startup_recovery.finish_library_backup_settlement

    def replace_database_during_backup_settlement(
            current, item_id, *args, **kwargs):
        result = finish_backup(current, item_id, *args, **kwargs)
        database_generations[item_id] = (
            database_generations.get(item_id, 0) + 1
        )
        events.append(("backup-settled", item_id))
        return result

    monkeypatch.setattr(
        startup_recovery,
        "finish_library_backup_settlement",
        replace_database_during_backup_settlement,
    )

    authority = run_lock.acquire()
    assert authority is not None
    try:
        journal_path = journals_dir / f"{saved.operation_id}.json"
        residue = journals_dir / f".{saved.operation_id}.json.swp"
        residue.write_bytes(journal_path.read_bytes())
        before = journal_path.read_bytes(), residue.read_bytes()

        blocked = startup_recovery.recover_startup_state(authority=authority)

        assert blocked.status is startup_recovery.StartupRecoveryStatus.ATTENTION_REQUIRED
        assert blocked.reason == "queue-namespace-blocked"
        assert events == []
        assert (journal_path.read_bytes(), residue.read_bytes()) == before

        residue.unlink()
        complete_before = next(
            item
            for item in journal.load_queue_journal(saved.operation_id).journal.items
            if item.item_id == complete_id
        )
        deferred = startup_recovery.recover_startup_state(authority=authority)
        complete_after = next(
            item
            for item in journal.load_queue_journal(saved.operation_id).journal.items
            if item.item_id == complete_id
        )
        assert deferred.status is startup_recovery.StartupRecoveryStatus.RESUME_REQUIRED
        assert complete_after == complete_before
        assert next(item for item in deferred.items if item.item_id == complete_id).action is (
            startup_recovery.StartupRecoveryAction.FINALISE_COMPLETION
        )

        recovered = startup_recovery.recover_startup_state(
            authority=authority,
            acknowledge_completion=acknowledge_completion,
        )
    finally:
        authority.close()

    assert recovered.status is startup_recovery.StartupRecoveryStatus.ATTENTION_REQUIRED
    assert recovered.reason == "queue-item-blocked"
    assert events[0] == ("retire", retirement_id)
    assert ("live-proof", complete_id) in events
    assert ("live-proof", sealed_id) in events
    assert events.index(("backup-settled", sealed_id)) \
        < events.index(("managed-open", sealed_id))
    assert events.index(("live-close", complete_id)) < events.index(("retire", complete_id))
    assert events.index(("live-close", sealed_id)) < events.index(("retire", sealed_id))
    assert acknowledged == [complete_id, sealed_id]

    loaded = journal.load_queue_journal(saved.operation_id)
    assert loaded.status is journal.QueueLoadStatus.READY
    final = loaded.journal
    assert final is not None
    assert final.retirements == ()
    remaining = {item.item_id: item for item in final.items}
    assert set(remaining) == {
        unsealed_id,
        download_incomplete_id,
    }
    unsealed = remaining[unsealed_id]
    assert unsealed.phase is journal.QueuePhase.BLOCKED
    assert unsealed.block_reason == "managed-carrier-unsealed-activity"
    assert unsealed.recovery_references == (managed_reference(unsealed_id),)
    assert unsealed.completion_input == ready_inputs[unsealed_id].to_record()

    reported = {item.item_id: item for item in recovered.items}
    assert (
        reported[download_incomplete_id].action
        is startup_recovery.StartupRecoveryAction.RESUME_DOWNLOAD
    )
    assert remaining[download_incomplete_id].phase is journal.QueuePhase.ACTIVE




def _blocked_download_journal(tmp_path, monkeypatch, *, label, parked=True,
                              mode="web-job:abc12345"):
    from argparse import Namespace

    from qobuz_librarian.integrations.staging import (
        create_staging_run,
        retain_staging_run,
    )
    from qobuz_librarian.queue.durable_album import (
        initial_completion_input,
        plan_durable_new_album,
    )

    monkeypatch.setattr(cfg, "LOCK_FILE", tmp_path / "run.lock")
    monkeypatch.setattr(cfg, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setattr(cfg, "QUEUE_JOURNAL_DIR", tmp_path / "journals")

    track = {"id": "101", "media_number": 1, "track_number": 1}
    item = _build_queue_item(
        album={
            "id": "42",
            "title": label,
            "maximum_bit_depth": 24,
            "maximum_sampling_rate": 96,
            "tracks": {"items": [track]},
        },
        album_dir=None,
        label=label,
        missing=[track],
        present=[],
        upgrade_only=False,
        auto_upgrade=False,
        quality=4,
    )
    plan = plan_durable_new_album(item, Namespace(no_import=False))
    assert plan is not None
    queued = [item]
    origin = CompletionOrigin(CompletionOriginKind.WEB_JOB, "abc12345")
    if not mode.startswith("web-job:"):
        queued.append(_build_queue_item(
            album={"id": "43", "title": "Next", "tracks": {"items": [track]}},
            album_dir=None, label="Next", missing=[track], present=[],
            upgrade_only=False, auto_upgrade=False, quality=4,
        ))
        origin = CompletionOrigin(CompletionOriginKind.CLI, "download-queue")
    saved = journal.save_queue_journal(
        journal.create_queue_journal(queued, mode=mode)
    )
    item_id = saved.items[0].item_id
    owner = RecoveryOwner(saved.operation_id, item_id)
    owner_record = {"operation_id": saved.operation_id, "item_id": item_id}
    initial = initial_completion_input(plan, owner, origin)
    current = journal.transition_journal_item(
        saved,
        item_id,
        journal.QueuePhase.ACTIVE,
        completion_input=initial,
    )

    run_records = []
    run = create_staging_run(owner=owner_record, on_created=run_records.append)
    current = journal.append_staging_run_reference(current, item_id, run_records[0])
    album_dir = run.path / "Artist" / label
    album_dir.mkdir(parents=True)
    (album_dir / "01 - Song.flac").write_bytes(b"partial audio")
    if not parked:
        journal.transition_journal_item(
            current,
            item_id,
            journal.QueuePhase.BLOCKED,
            block_reason="download-staging-run-present",
        )
        return saved.operation_id, item_id, run
    intents = []
    retained = retain_staging_run(
        run,
        label="download-incomplete",
        on_intent=intents.append,
    )
    assert retained is not None
    current = journal.append_staging_group_intent(current, item_id, intents[0])
    journal.transition_journal_item(
        current,
        item_id,
        journal.QueuePhase.BLOCKED,
        block_reason="download-incomplete",
    )
    return saved.operation_id, item_id, retained


def test_user_retry_discards_parked_staging_and_frees_the_item(tmp_path, monkeypatch):
    # A download that stopped before any library mutation parks its partial
    # rip and blocks. The user's Retry throws the parked staging away and
    # returns the item to a resumable state instead of demanding a restart.
    operation_id, item_id, retained = _blocked_download_journal(
        tmp_path, monkeypatch, label="Blocked Album"
    )

    authority = run_lock.acquire()
    try:
        settled = startup_recovery.settle_blocked_item(
            authority=authority,
            operation_id=operation_id,
            item_id=item_id,
            action=startup_recovery.BlockedItemSettlementAction.RETRY,
        )
    finally:
        authority.close()

    assert settled.status is startup_recovery.BlockedItemSettlementStatus.RETRYABLE
    assert not retained.path.exists()
    reloaded = journal.load_queue_journal(operation_id).journal
    saved_item = reloaded.items[0]
    assert saved_item.phase is journal.QueuePhase.ACTIVE
    assert saved_item.recovery_references == ()
    assert saved_item.block_reason is None


@pytest.mark.parametrize("mode", ("web-job:abc12345", "walk_queue"))
def test_start_up_discards_a_download_cut_off_before_import(
    tmp_path, monkeypatch, mode,
):
    # A crash mid-rip leaves the run root itself behind (never parked).
    # Start-up throws it away on its own: a web job's saved entry goes so the
    # job can be queued again, and a terminal queue keeps the album and the
    # rest of the queue for its resume prompt.
    operation_id, item_id, run = _blocked_download_journal(
        tmp_path, monkeypatch, label="Crashed Album", parked=False, mode=mode
    )

    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert not run.path.exists()
    assert not any((tmp_path / "staging" / cfg.BEETS_RETRY_DIR).glob("*/*"))
    assert [(entry.item_id, entry.mode, entry.album_id, entry.outcome)
            for entry in result.settled] == [(item_id, mode, "42", "requeue")]
    loaded = journal.load_queue_journal(operation_id)
    if mode.startswith("web-job:"):
        assert result.status is startup_recovery.StartupRecoveryStatus.CLEAR
        assert loaded.status is journal.QueueLoadStatus.ABSENT
    else:
        assert result.status is startup_recovery.StartupRecoveryStatus.RESUME_REQUIRED
        assert [item.phase for item in loaded.journal.items] == [
            journal.QueuePhase.PENDING, journal.QueuePhase.PENDING]


def test_user_discard_clears_the_blocked_download_operation(tmp_path, monkeypatch):
    operation_id, item_id, retained = _blocked_download_journal(
        tmp_path, monkeypatch, label="Discarded Album"
    )

    authority = run_lock.acquire()
    try:
        settled = startup_recovery.settle_blocked_item(
            authority=authority,
            operation_id=operation_id,
            item_id=item_id,
            action=startup_recovery.BlockedItemSettlementAction.DISCARD,
        )
    finally:
        authority.close()

    assert settled.status is startup_recovery.BlockedItemSettlementStatus.DISCARDED
    assert not retained.path.exists()
    assert journal.load_queue_journal(operation_id).status is journal.QueueLoadStatus.ABSENT


def test_a_stop_between_emptying_and_removing_a_staging_group_settles(
    tmp_path, monkeypatch,
):
    # Killed after a set-aside download's files were removed but before its
    # manifest and folder were, which blocked every later start.
    operation_id, item_id, retained = _blocked_download_journal(
        tmp_path, monkeypatch, label="Emptied Album"
    )
    shutil.rmtree(retained.trees[0].path)

    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert result.status is startup_recovery.StartupRecoveryStatus.CLEAR
    assert not retained.path.exists()
    assert journal.load_queue_journal(operation_id).status is journal.QueueLoadStatus.ABSENT


def test_a_blocked_item_can_park_its_staging_group(tmp_path, monkeypatch):
    # Settling a blocked download parks its run before discarding it, and that
    # park is a staging-group checkpoint. Refusing the checkpoint from BLOCKED
    # left the settle path transitioning to ACTIVE to earn it, which the
    # resolved-state rule refuses once an import has landed - so a download that
    # imported and then stranded a file could never be settled from the UI.
    from qobuz_librarian.integrations.staging import retain_staging_run

    operation_id, item_id, run = _blocked_download_journal(
        tmp_path, monkeypatch, label="Stranded Album", parked=False
    )
    current = journal.load_queue_journal(operation_id).journal
    assert current.items[0].phase is journal.QueuePhase.BLOCKED

    intents = []
    retained = retain_staging_run(run, label="discarded", on_intent=intents.append)
    assert retained is not None

    current = journal.append_staging_group_intent(current, item_id, intents[0])
    saved_item = journal.load_queue_journal(operation_id).journal.items[0]
    assert saved_item.phase is journal.QueuePhase.BLOCKED
    assert any(
        reference.kind == "staging-group" for reference in saved_item.recovery_references
    )


def test_boot_retains_a_journal_less_staging_run_instead_of_wedging(
    tmp_path,
    monkeypatch,
):
    # A crashed or failed terminal-mode download leaves a .qobuz-run-* with no
    # journal item behind it. Stopping on it with attention required would pause
    # every download with nothing in the app able to settle it, so the leftover
    # is parked for review and the boot comes up clean. A complete --no-import
    # download stays where the manual beet import looks for it.
    from qobuz_librarian import download
    from qobuz_librarian.integrations.staging import create_staging_run

    monkeypatch.setattr(cfg, "LOCK_FILE", tmp_path / "run.lock")
    monkeypatch.setattr(cfg, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setattr(cfg, "QUEUE_JOURNAL_DIR", tmp_path / "journals")
    run_dir = tmp_path / "staging" / f".qobuz-run-{'0' * 24}"
    run_dir.mkdir(parents=True)
    (run_dir / "cover.jpg").write_bytes(b"art")
    imported = tmp_path / "staging" / f".qobuz-run-{'1' * 24}"
    imported.mkdir()
    unimported = create_staging_run()
    (unimported.path / "Album").mkdir()
    (unimported.path / "Album" / "01 Track.flac").write_bytes(b"audio")
    kept = download.keep_unimported_download({"_staging_run": unimported.to_record()})

    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(authority=authority)
    finally:
        authority.close()

    assert result.status is startup_recovery.StartupRecoveryStatus.CLEAR
    assert not run_dir.exists()
    assert sorted((tmp_path / "staging").glob(".qobuz-run-*")) == [kept]
    assert (kept / "Album" / "01 Track.flac").read_bytes() == b"audio"
    retained = sorted(
        (tmp_path / "staging" / cfg.BEETS_RETRY_DIR).glob(
            "*-abandoned-*/000-*/cover.jpg"
        )
    )
    assert len(retained) == 1
    assert retained[0].read_bytes() == b"art"
    # The folder an import emptied just before the stop is not kept as an
    # empty download for review.
    from qobuz_librarian.integrations import staging
    assert staging.remove_empty_retry_groups() == 1
    assert not imported.exists()
    assert [
        group.name.split("-")[1]
        for group in (tmp_path / "staging" / cfg.BEETS_RETRY_DIR).iterdir()
    ] == ["abandoned"]
    assert retained[0].read_bytes() == b"art"


def test_start_up_removes_a_cut_off_download_no_saved_queue_claims(
    tmp_path,
    monkeypatch,
):
    # A download the older path was running when the app was killed has no
    # saved queue entry. Start-up removes it, dropping the rows Beets added
    # for its files first, and leaves a --no-import download alone. A kill
    # while Beets was moving a track left that track's row pointing into the
    # removed folder.
    from qobuz_librarian import download
    from qobuz_librarian.integrations.staging import create_staging_run

    monkeypatch.setattr(cfg, "LOCK_FILE", tmp_path / "run.lock")
    monkeypatch.setattr(cfg, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setattr(cfg, "QUEUE_JOURNAL_DIR", tmp_path / "journals")
    cut_off = create_staging_run()
    (cut_off.path / "Album").mkdir()
    (cut_off.path / "Album" / "01 Track.flac").write_bytes(b"partial")
    unimported = create_staging_run()
    (unimported.path / "Album").mkdir()
    (unimported.path / "Album" / "01 Track.flac").write_bytes(b"audio")
    kept = download.keep_unimported_download({"_staging_run": unimported.to_record()})
    monkeypatch.setattr(cfg, "MUSIC_ROOT", tmp_path / "music")
    rows = {
        str(cut_off.path / "Album" / "01 Track.flac"),
        str(cut_off.path / "Album" / "02 Moved.flac"),
        str(tmp_path / "music" / "Artist" / "Album" / "03 Filed.flac"),
    }

    def remove_rows(matches, _warn):
        assert (cut_off.path / "Album" / "01 Track.flac").exists()
        rows.difference_update({path for path in rows if matches(path)})
        return beets.ForgetBeetsEntriesResult(True)

    monkeypatch.setattr(beets, "_remove_beets_rows", remove_rows)
    authority = run_lock.acquire()
    try:
        result = startup_recovery.recover_startup_state(
            authority=authority, settle=True)
    finally:
        authority.close()

    assert result.status is startup_recovery.StartupRecoveryStatus.CLEAR
    assert rows == {str(tmp_path / "music" / "Artist" / "Album" / "03 Filed.flac")}
    assert not cut_off.path.exists()
    assert sorted((tmp_path / "staging").glob(".qobuz-run-*")) == [kept]
    assert (kept / "Album" / "01 Track.flac").read_bytes() == b"audio"
    retry = tmp_path / "staging" / cfg.BEETS_RETRY_DIR
    assert not retry.exists() or not any(retry.iterdir())


def test_a_track_moved_before_beets_saved_its_path_stays_listed(tmp_path, monkeypatch):
    music, staging = tmp_path / "music", tmp_path / "staging"
    (music / "Artist" / "Album").mkdir(parents=True)
    staging.mkdir()
    monkeypatch.setattr(cfg, "MUSIC_ROOT", music)
    monkeypatch.setattr(cfg, "BEETS_DB_PATH", tmp_path / "beets.db")
    saved, moved, waiting = (f"Artist/Album/0{n}.flac" for n in (1, 2, 3))
    for name in (saved, moved):
        (music / name).write_bytes(b"audio")
    (staging / "3.flac").write_bytes(b"audio")
    with sqlite3.connect(cfg.BEETS_DB_PATH) as db:
        db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB)")
        db.executemany("INSERT INTO items (path) VALUES (?)", [
            (os.fsencode(path),)
            for path in (saved, staging / "2.flac", staging / "3.flac")])
    snapshot = {
        "root": str(music),
        "intent": [{"slot": str(n), "path": str(staging / f"{n}.flac")}
                   for n in (1, 2, 3)],
        "moves": [{"slot": str(n), "path": path}
                  for n, path in enumerate((saved, moved, waiting), 1)],
    }

    assert beets.refile_moved_beets_rows(beets.moved_import_tracks(snapshot)) == 2

    with sqlite3.connect(cfg.BEETS_DB_PATH) as db:
        paths = [os.fsdecode(path) for (path,) in db.execute(
            "SELECT path FROM items ORDER BY id")]
    assert paths == [saved, moved, str(staging / "3.flac")]


def test_a_stop_while_beets_copied_a_track_leaves_no_partial_copy(tmp_path, monkeypatch):
    music, staging = tmp_path / "music", tmp_path / "staging"
    album = music / "Artist" / "Album"
    album.mkdir(parents=True)
    staging.mkdir()
    monkeypatch.setattr(cfg, "MUSIC_ROOT", music)
    (album / "01.flac").write_bytes(b"one")
    (staging / "2.flac").write_bytes(b"two" * 1000)
    partial = album / ".02.flac.k3j9x0ab.beets"
    partial.write_bytes(b"two" * 10)
    other = album / ".03.flac.p0q8z2cd.beets"
    other.write_bytes(b"something else")
    snapshot = {
        "root": str(music),
        "intent": [{"slot": str(n), "path": str(staging / f"{n}.flac")}
                   for n in (1, 2)],
        "moves": [{"slot": str(n), "path": f"Artist/Album/0{n}.flac"}
                  for n in (1, 2)],
    }

    beets.remove_stopped_import_partials(snapshot)

    assert sorted(path.name for path in album.iterdir()) == [
        ".03.flac.p0q8z2cd.beets", "01.flac"]
