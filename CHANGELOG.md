# Changelog

All notable changes to Qobuz Librarian are recorded here, newest first. The project follows [semantic versioning](https://semver.org/).

## [1.6.4] - 2026-12-22

The collection backup runs from the command line, and the next start tidies up after a download cut off during its import.

- `--collection-backup` writes the collection backup, as **Back up now** does in Settings, so a scheduled job can run it. Like any CLI run, it needs the web app stopped or in terminal mode. It exits with status 1 when the backup is not written and 3 when the web app or another run holds the library.
- After a queued download is cut off during its import, the next start lists the tracks that reached your music folder in beets and removes the unfinished copy of the one beets was filing.
- The Docker image takes tomlkit 0.15.3 and packaging 26.4.

## [1.6.3] - 2026-11-27

Repair keeps its backup until a refill is confirmed, Migration keeps disc-named albums together, and Compose checks that the music folder exists.

- **Repair** keeps the backup of a replaced track until the refill decodes and its length matches the same Qobuz recording.
- **Migration** keeps an album whose title starts like a disc folder, such as `Disc 2 Sessions`, in one album folder with its own cover. On disks that allow it, each copy gets its name only once its bytes are verified, and a preview after an interrupted migration lists any hidden files it left.
- Import, lyrics and Repair handle FLAC files with an upper-case extension such as `.FLAC`.
- If a single-track download's file is already gone, **Undo** clears its single mark and beets entry and says the track was already gone.
- On Android, the Back gesture that closes the keyboard leaves the page and its search in place.
- **Lyrics** waits until the time LRCLIB gives when it asks for a pause, as a date or in seconds.
- A download stopped during its import says that beets may not list the tracks it had already moved.
- Compose stops before starting when `QL_MUSIC_DIR` points at a missing folder. For a read-only share, the `/music` bind takes `read_only: true`.
- The Docker image takes FastAPI 0.165.0.

## [1.6.2] - 2026-11-25

In the Search grid, tap an album cover to select it. Tracks and other versions open over the results. Press Back or tap outside to return to the album.

- **Library** keeps your checked albums when you refresh. If you add part of a checked album to your music folder, it moves to **Gap Fill** with the remaining tracks still selected.
- **Undo** for a single-track download survives a restart. Removing the track updates the count in Library and marks the download **Removed** in History.
- **Upgrade** keeps the original album when Qobuz delivers the same recordings at the quality you already have. A whole-album **Repair** also keeps healthy tracks at equal quality, including their filenames, lyrics and beets entries.
- **Downsample** updates the sample rate and bit depth in beets when you convert a FLAC or restore its hi-res original. FLACs with a leading ID3 tag or an application metadata block stay at their original rate.
- When the tracks have no recording IDs, **Consolidate** checks the disc and track numbers as well as the title before removing a duplicate. Its backups include the album's beets entries and custom fields.
- Restoring a **collection backup** matches missing tracks to the saved edition. If only part of an album downloads, Retry picks up the tracks still missing.
- **Migration** files a shared cover or booklet once for a multi-disc album and keeps each disc's lyrics with its tracks. If a different cover is already at the destination, Move leaves the source track in place and lists the conflict in the results.

## [1.6.1] - 2026-11-23

Tool pages that show their own runs, one-press downloads from Search, upgrades from MP3 and AAC to FLAC, and plain words for what a stopped scan or download left.

- **Search** downloads a plain result on one press and shows **Queued** in place of its arrow. Tracklists mark the tracks owned, an album owned as another version says **Other version owned**, an empty album or track search offers an artist search, and a pasted Qobuz artist link opens that artist.
- **Lyrics**, **Upgrade**, **Downsample** and **Repair** show their scans and runs on their own pages and say there how each ended. The Upgrade and Downsample reviews open on their own pages, dated from the scan that made them, and Repair history lists one row per album.
- **Upgrade** offers an album held as MP3, AAC, Ogg Vorbis or Opus when Qobuz has the same edition in FLAC. It leaves out a folder where ISRCs are on one side only, and keeps the backup of an album that holds audio it did not compare, such as a track with a hidden file name.
- A **Library** scan fills one progress bar and ends with a line saying what it found. A stopped scan says what it keeps, a first scan that was cut short offers **Resume scan**, and a Library download shows its Queue row on the Library page.
- Albums are told from namesake folders by their songs, and another recording under the same track titles by its track lengths. A versioned album is found in a folder named for its version, an album kept one disc per folder counts as one album, and the explicit edition wins a tie with the clean one.
- Job pages have fewer frames, progress bars name the album, and History rows share one shape. A failure names the locked folder, the disk that ran out of space or the missing music folder and points at the Activity log, and a rejected token links to Settings with the steps to get a new one.
- **Settings** opens on the Qobuz account while no token works, closed sections show their state, and Diagnostics folds the checks that passed. A Last.fm key works while its account has Last.fm Pro, which Last.fm requires from 1 December 2026, and Settings and Discover name Pro when Last.fm rejects a key.
- After a stop or restart in the middle of a download, leftover staging groups, import folders and empty backup markers are cleared at the next start, and the restart says when it puts waiting work back.
- Text, placeholders and outlines meet contrast targets, forced colours show ticks and switches, and keyboard focus stays in place through dismissals. The offline page is one sentence above **Retry**.
- In the terminal, a refusal from Qobuz returns to the menu and says why, `q` means no at yes/no questions, and a typo at Download quality asks again. The docs add a post-job hook that asks Plex, Jellyfin or Navidrome to rescan, and the Docker image takes soupsieve 4.1.3 and pydantic 2.14.4.

## [1.6.0] - 2026-11-21

A Queue page that shows what needs attention, what is running and what just finished, History as one list, shorter text on every page, and runs that check a folder before they download into it.

- **Queue** lists finished jobs that need attention, running work, what is up next and the latest finished work, with a link to all of History. Its icon carries a count while work is in flight, in the warning colour when a finished job needs attention. Download rows and job pages show the album's cover, and a finished album's page names the folder it was filed in.
- History is one list, newest first, 25 to a page. A run that landed part of its work shows **Partly done**, or **Imported** for a single album; its status for Retry, the hook and the API stays `failed`. Counts carry thousands separators, **Retry** from a job page answers on that page, and Repair history counts replaced tracks.
- Pages carry fewer controls and less text. A review's toolbar is one row with its less used actions in a menu, its activity log folds, the Library download bar appears once an album is ticked, and a running job's button says **Stop**. Messages stop at what happened and what to do, and each thing has one name across pages, summaries and the terminal.
- A new album download, a Repair and a Migrate move check the folders they write to before they start and name the one the app can't write to. Beets errors, Diagnostics Restore and Undo name it too, and Lyrics leaves a read-only `.lrc` as it is. When file names on a FAT disk are not valid UTF-8, the scan names the mount and says to mount it with `utf8`.
- A link to the app from another site opens in a signed-in browser, and a browser in use stays signed in: the 30 days start again with use. A refused sign-in redirects, so a refresh never resends the password, and every password check waits behind the sign-in throttle. A `WEB_AUTH_PASSWORD` that is too short stops start-up with one line saying what to fix.
- Discover explains a missing or unmounted music folder, counts a jointly credited band as owned when the library has one of its names alone, keeps its saved list when a build fails partway, and shows one Genres card per record.
- Library scans find album folders named with a title's bracketed subtitle, read a version Qobuz gives as digits, such as "2018" and skip hidden and system folders inside an album. A saved review says when the music folder is unavailable. Migrate takes the year from the first date tag that names one, and says when the destination disk is full; running it again carries on from the files already in place.
- Saving a Qobuz token over a streamrip `config.toml` that doesn't parse moves the file aside as `config.toml.corrupt` first, and the terminal names the line the parser stopped at. Settings asks for a full path as the Backup folder, and Diagnostics shows the streamrip and Beets versions and, outside Docker, names the user running the app.
- In the terminal, the Upgrade walk goes by artist name and passes over an album Qobuz has withdrawn, `--yes` tries an album's sibling folders in turn, `q` cancels the migration's folder prompts, and a Lyrics pass prints only the tracks it adds to, couldn't find or skipped.
- The Docker image runs Python 3.14.10 with Starlette 1.10.0 and pydantic 2.14.3.

## [1.5.2] - 2026-10-28

Library and New releases reviews that stay in step, a notice up front where the music disk can't take downloads, and terminal consolidation that offers only real duplicates.

- An album dismissed in Missing Albums or New releases leaves both reviews unless it is ticked in the other, and a Library refresh takes the albums it finds on disk out of New releases too. A New releases check asks again about a waiting album whose artist folder has changed: one it still offers keeps its tick and can be downloaded, and the rest leave the review.
- A Library refresh names the ticked albums whose folder has gone, and a refresh stopped by hand says the open review is unchanged. After a download at another Download quality, Upgrade's results wait for a refresh.
- The collection backup keeps the last record of an artist folder the app can't read, and **Back up now** names the folder.
- Library, Search and Discover say before anything is picked when the music disk can't take downloads, as on an NFS share, and Repair says so on a disk that doesn't record when folders were created. These messages ask for a local Linux disk.
- With **Migrate multi-artist folders** on, an album filed under all its credited artists, such as `Resin Dogs, Abstract Rude`, moves under its main artist.
- In the terminal, `--consolidate` offers only a folder whose tracks are all in the album just downloaded, and leaves out the app's separate editions, other volumes, and live or remix releases. Artist mode keeps a covered sibling folder in place, and names it, when its cover or other files differ from the kept album's. Consolidation messages show host folders.
- Unfinished copies of Downsample's kept originals left by a hard stop are cleared at the next start.
- The album cache drops artist catalogs unused for 60 days and trims quickly on big libraries, and passing health checks stay out of the container log. `.env.example` and the troubleshooting guide say how to keep a `$` in the web password.

## [1.5.1] - 2026-10-26

Library reviews that stay where you left them, job pages that say what a run did, and a switch for the reissues Qobuz files under other.

- Releases Qobuz files under other list under **Other releases**, a fourth switch on the Library review, off like the others, and `--include-other` adds them for one run. The next Library refresh says how many albums moved under a switch. An album's own recording is picked over a live, acoustic or demo edition with the same title and year.
- A Library review keeps its ticks, tab and filter through Back, **Download selected** and refresh, and lists each artist's albums by year. Gap Fill rows list the tracks they download, a one-track grab from Search leaves the rest of its album under Gap Fill, and quick ticks wait their turn to save. The summary leaves out the rename advice, and its upgrade count follows Upgrade's own results.
- Artist pages open without waiting on lists they never use, an artist whose name matches the search comes first, and an artist opened from Discover goes back to Discover. An artist brought back from Dismissed returns to rebuilt Discover lists.
- Job pages and History name the albums a run handled and say what a stop left and where it went. Downloads show "track 5 of 9", New releases checks say Checking, a stopped Upgrade or Downsample run shows on its page, **Back up now** says when nothing changed, and History marks track grabs, which **Clear history** clears too.
- Repair verifies a whole-album re-download of a track with no usable recording ID, and offers a retry after a stop without a new scan. An Upgrade album put back after a hard stop stays ticked, Upgrade leaves out albums shrunk with Downsample, and an Upgrade dismissal keeps the version, such as "Acoustic". A migration run again holds back a second copy of an album.
- Downsample, Lyrics, Gap Fill and Upgrade leave read-only tracks and folders alone and say so. A backup folder the app can't write is refused when saved, and a backup that runs out of room names the backup folder. Diagnostics lists kept backups with their sizes, Downsample names albums by their tags, and its undo points to Settings → Diagnostics.
- On a phone, a review group opens with a tap on its arrow, text fields neither zoom nor capitalise, the review's less used buttons sit in a menu, and buttons in a work card stack full width. Search grid tiles line up, every control has the app's focus ring, and in terminal mode greyed buttons say why.
- A path template with an unmatched brace saves with a warning, clock times end in "UTC" when the machine keeps UTC, and a setup page refused behind a proxy names `FORWARDED_ALLOW_IPS`. The configuration guide says the web UI needs its own host name or port and that Nginx Proxy Manager's Block Common Exploits refuses some searches.
- In the terminal, the walks offer sibling folders only with `--consolidate` and never group the app's separate editions, a typo or a number outside the list asks again, and Ctrl-C in a menu tool returns to the menu. Messages name host folders and print whole commands, and a full-album download reports its progress about every 10 seconds.
- The Docker image runs Python 3.14.9 with certifi 2026.10.23, Pillow 13.0.0 and aiohttp 3.14.5, which carry security fixes.

## [1.5.0] - 2026-10-22

Fuller search results, lighter scans of big libraries, New releases for every artist, lyrics suited to a whole library, and Repair, Migrate and restarts that finish cleanly.

- Search lists Qobuz's top 100 matches 25 at a time with **Show more**, puts every album you own on the first page, and marks explicit releases. A Qobuz link pasted without `https://` opens its album. Search in the terminal has the same order, marks and paging.
- Library scans finish on very large libraries and use far less memory and disk, and a tick, **Select all** or **Dismiss** in a review of tens of thousands of albums saves only the rows it changes. A near artist name is matched only when its catalogue holds one of the folder's albums, folders such as `.38 Special` are found, and the summary names folders Qobuz has no artist for.
- New releases checks read each artist's newest releases first and the whole catalogue only when something new appears. Artists with more than 1,000 albums are covered, and a pre-order is listed once its release date has passed. Missing Albums and New releases also offer an artist's own releases that Qobuz files under other or download-only.
- Every lyrics provider's match must fit the track's title, artist and length, and synced lyrics from a recording of another length must end with the track. The default providers are Lrclib and Musixmatch; NetEase, when listed in `LYRICS_PROVIDERS` or Settings, is asked only about the tracks the others could not settle. Long runs show progress and time left, and a run that leaves a few tracks unchecked tries them next time.
- Discover keeps its last list on screen while it rebuilds, leaves the searched artist out of similar-artist results, and hides Not interested artists in Genres too. A Last.fm key that Last.fm rejects is not saved.
- Repair restores only the tracks whose replacement did not arrive, keeps beets to one entry per track after a stop, and after a hard stop puts originals back wherever nothing landed. After a hard stop, Downsample's Restore works and an Upgrade cut off while filing retires the old album's beets entries.
- Migrate keeps edition brackets such as `(2011 Remaster)` in folder names, keeps a second copy of an album apart and an album's disc folders together, carries each cover to its own album, and lists what a move left in each source folder. A migration cut short by a restart says what was done and how to continue. Consolidation merges every duplicate folder of an album and says what it moved and left.
- A music folder mounted read-only (`:ro`) scans with downloads off. On a disk that cannot run Upgrade, Lyrics or Downsample, such as an SMB share, their pages say so before you pick anything. A download cut short by a restart is cleared from staging once its retry imports the album, and downloads queued before a disk filled up wait to be retried once space is freed.
- Password and secret files saved with a byte-order mark or Windows line endings work, `.DS_Store`, `Thumbs.db` and `@eaDir` files beside the saved download queue are ignored, a trusted proxy is recognised when it forwards client ports, and the container health check works with `WEB_HOST=::`.
- History and the jobs API say when a download imported nothing, a parked review keeps its log across restarts, Diagnostics names a damaged Queue/History database, and multi-disc albums show the cover from their first disc folder.

## [1.4.0] - 2026-10-18

Interrupted work settles itself, every run reports what it did, and network shares and unusual disks are checked before anything is written.

- A download cut off by a crash or restart is cleared at the next start and queued again, fetching only what is still missing; after a third cut-off in a row it waits for **Retry**. An interrupted Library, New releases or Restore from backup run puts its albums back in the review, ticked, and a stopped Upgrade or Repair returns its unfinished albums the same way. Job pages, History and the terminal say how many albums finished, which were kept, and what is left.
- The app checks what each storage folder's disk can do. Features that need a safe rename, file birth times or long names say so before starting on a disk that lacks them, and Diagnostics lists each folder. Storage folders must be real folders, not symlinks. NAS recycle bins and snapshot folders are skipped, and when the music disk fills the run stops after the current album with the rest ticked for retry.
- Albums below the quality target are imported with a note, and 176.4 and 352.8 kHz masters are judged by the rate their tier delivers. A lapsed subscription or a refused app id stops the run once with a plain message. Imports finish when a beets plugin changes file permissions or dates, and Gap Fill and single-track downloads join the album's beets entry and its own disc folder.
- Lyrics read `.lrc` files in UTF-16 and older encodings and leave a file they cannot read as it is. A download's lyrics touch only its own tracks, matches need the right title and artist, and read-only tracks are left alone and counted in the summary.
- Kept backups clear when an album's tracks were renamed, and a backup whose album folder is gone offers a confirmed delete. Ctrl-C during Downsample lets the tracks in progress finish and keeps Restore, Restore puts lyrics added since back onto the originals, and Repair keeps the tracks it fixed when others fail.
- Library refreshes save while downloads land, folders named `Artist - Album`, with a format tag or with ` - year` are recognised, and names starting with dots count as artists and albums. Discover shows each artist once and leaves out Various Artists, and a brought-back new release returns at the next check.
- Migrate's preview leaves the library as it is; the plan file is written on approval, before anything is copied. Files it cannot read stay in place and the run ends needing attention. A move deletes an original only after reading its copy in full, and Consolidate carries the lyrics of a merged duplicate.
- Pages stay quick on large libraries: the length check after a Gap Fill reads only the new tracks, and Home, Settings and Diagnostics open in a fraction of a second.
- A reverse proxy is trusted only when `FORWARDED_ALLOW_IPS` names it; with a proxy on the same machine outside Docker, set it to `127.0.0.1` (see the configuration guide). Sign-in cookies are named after the port, so two instances on one host keep separate sign-ins, and everyone signs in once after updating. Usernames match in any case.
- In the terminal, `--quiet` with a search, `--artist`, `--gap-fill` or `--library-walk` needs `--yes`. Search saves its queue before downloading, Ctrl-C keeps what is left for the next start, and menu Settings apply for the rest of the session.

## [1.3.4] - 2026-10-16

Search and Library recognise what you own from its recordings, Upgrade offers only the version you have, lyrics follow a few simple rules, and interrupted work picks up cleanly after a restart.

- Search marks an edition In library when your files hold its recordings (the same ISRCs) and leads each album with its original release, not an instrumental or karaoke one. An album search puts the album titled exactly what you typed first. An artist's page lists Albums, Live, Compilations, EPs & singles and Appears on, oldest first, 50 at a time, and Search results returns to the album or track list you opened the artist from. Tracklists mark the tracks you lack and the ones Qobuz does not stream, rows update fully when a download lands or files are deleted by hand, and every search and filter box has an x to clear it. The Search page shows search only; running jobs are on the Queue.
- Library scans match each artist folder to the Qobuz artist whose catalogue holds its albums, and each album folder to the edition its title, edition words and year describe, so a sequel, live album or versioned release is listed as its own. Download on a partly owned edition adds only the songs its folder lacks, and an album named like one you own gets its own folder.
- Missing Albums lists what Qobuz files as the artist's albums, one edition of each, and leaves out an album whose every recording sits in one of your folders. Switches add live releases, compilations, EPs and singles, and in Gap Fill bonus versions; the terminal has matching options. A Library refresh drops rows whose folder you deleted. After updating, refresh the Library before acting on a saved review; that refresh checks every artist again.
- Upgrade offers a better-quality copy of the edition you have, never a different mix, master or edition, and names it on the row. It compares each track with the quality Qobuz offers for that track, and while Downsample is on, with what Downsample keeps. Upgrade and Repair keep the album's own `cover.jpg`, an upgraded album keeps its beets entry, ratings and added dates, and Discard on Upgrade or Downsample results now hides them until the next refresh.
- Lyrics are simple: a track without lyrics gets synced ones, or plain ones unless Synced lyrics only is on; plain lyrics are replaced when synced ones are found; synced lyrics are never replaced; nothing removes lyrics. An LRCLIB match must fit the track's length, title and artist, headings and site text are left out, busy providers are waited out, and NetEase is paced under its limit. Re-check everything only skips the 30-day wait for tracks checked recently.
- Downloads go into the main artist's folder by default (Migrate multi-artist folders is on) and follow the Album art setting, which defaults to a cover file and tags. Tracks Qobuz lists but does not stream are counted before the download and skipped with no Retry. A track Qobuz sends broken at hi-res is fetched at CD quality, never lossy, and the job says which track; a new album keeps the tracks that arrived. Gap Fill, single-track and Repair tracks join the album's beets entry and folder, and an album you deleted by hand downloads again cleanly.
- After a restart, unfinished work picks up where it left off: albums go back in their review, an interrupted Upgrade is completed or rolled back, and an album waiting in a backup is put back in place. Backups and restores also work on files owned by another account, and start-up leaves the owner of kept files as it is. If start-up recovery runs into a problem, the app still starts and holds downloads until it is sorted out. POST_JOB_HOOK also reports `awaiting_review` and `interrupted`, and terminal runs reach History and the hook too.
- Diagnostics Remove takes away a gap-fill or repair backup once the album holds the same audio, copying any lyrics only the backup has onto the album first. Restore leaves a backup alone when the album already holds its tracks under new names, and every Diagnostics button's result shows in a notice.
- The image's code is read-only to the app's user, and POST_JOB_HOOK, streamrip, beets and the audio tools never see the web password, Qobuz token or Last.fm key. Each download gets its own copy of the streamrip config, so yours is left as it is. Failed sign-ins are logged and throttled ones get 429.
- Discover opens the artist Last.fm meant when a name is shared, builds first suggestions in minutes, opens a suggestion in Search, and hides an artist you are not interested in until you bring it back. Settings saves only values that differ from `.env` and confirms each save where you made it, and History offers Retry on cancelled downloads too.
- In the terminal, search marks albums In library and names each release's version, Gap Fill offers a remembered album again once its tracks change and labels sibling folders by their own files, keeping any that holds a track the filled folder lacks. A saved queue names its albums before resuming, Ctrl-C in Artist mode keeps the albums you approved, and `s` ends a walk with status 0.

## [1.3.3] - 2026-10-09

Search recognises owned deluxe and remastered editions, Downsample includes compilations, and Settings keeps edits when a save needs correcting.

- Search and the terminal recognise owned deluxe, expanded, anniversary and remastered editions from their recordings, including copies whose folders carry no edition name. Different mixes, and remasters whose files carry another release's copyright, stay available as separate downloads.
- Downsample includes Various Artists compilations in its own refresh and in the local results gathered by a Library refresh.
- Downsample shows the last failed run with a link to its details. Valid saved results stay available; new complete results clear the earlier failure notice.
- Behaviour and collection-backup settings retain edits after rejected saves and reopen the affected section. Older forms still cannot overwrite newer saved choices.
- History shows what album batches and maintenance work accomplished, including partially completed and cancelled runs.
- After a restart, downloads and scans wait until saved downloads and reviews can be read, then retry on their own and resume unfinished downloads in their saved order.
- Library migration stops when the destination runs out of space and keeps the originals.

## [1.3.2] - 2026-10-08

Partial albums keep existing tracks, and Library reviews keep their choices and reading position.

- Library gap-fill downloads only missing tracks, in the web app and terminal. Tracks already on disk stay untouched.
- Upgrades and explicit re-downloads carry personal lyrics, custom tags and additional artwork onto the replacement. Saved originals remain available when replacement checks cannot finish.
- Library migration keeps timed lyric files beside their songs under the new filenames.
- Lyrics respects synced-only when completing a missing copy and preserves text written outside the app. Preview leaves lyric-file permissions unchanged.
- Library reviews check the displayed choices before starting work and retain loaded pages and reading position across updates. Retired reviews stay closed when older saves finish.
- Search restores the query, selected tab and results together with Back and Forward. Download retries distinguish whole albums, individual tracks and separate editions.
- Discover keeps expanded album lists open during refresh and lets an unavailable list retry.
- Sign-ins use the current saved password, including when it changes during login. An unreadable saved login remains protected from first-run setup.

## [1.3.1] - 2026-10-06

Search keeps mixes and remasters apart, and a selected edition keeps its
name through downloads and retries.

- Search marks an album or track Owned only when it matches the edition on disk. A new mix or remaster stays available alongside an older copy, in the web app and terminal.
- Downloading a selected edition keeps its name in the album tags, including single tracks and downloads resumed from the Queue. Another mix or remaster can be kept as a separate copy.
- Retrying a partial Search download keeps the selected edition and its folder. Bringing that album back from Dismissed uses the same check.
- Restore from a backup looks for the edition recorded in the backup. Library scans still group editions of the same album.
- Re-downloading a selected edition replaces only that edition's tracks and checks the completed download before deleting its saved originals.
- Repair checks both the recording and the edition before offering a single-track replacement. Files it cannot match are reported for review.
- Downsample and Library migration fingerprinting restrict their media readers to local audio, with video decoders and network streams disabled.
- Docker moves to Python 3.14.8 with updated Debian security packages. Source installations require urllib3 2.8.0 or newer.

## [1.3.0] - 2026-09-25

Every page says what the app recorded, a phone shows more of each screen,
and the web app is laid out in modules a contributor can find their way
around.

- Search keeps the Album tab to albums whose title matches, says how many results matched only the artist name and links the Artist tab for them, heads each result list with the query, and clears the list when the tab changes. Results, reviews and History are rows with one line between them, and on a phone the first result sits high enough for four to fit on the screen.
- A failed download names the cause the app recorded: a folder that changed, a backup or catalogue write that failed, a full disk, a track that arrived incomplete, or a rate limit. A rejected token, a missing user ID and an account restriction each get their own sentence. A review's picks and its name stay through Cancel and a restart, New releases and Restore included, a refresh that empties a review closes it, and a scan worker carries on when a review cannot be saved back.
- History records terminal downloads with the same status and attention as web downloads, titles an approved New releases run as a download, keeps a failed migration's recovery through Clear history, and marks a Repair scan that could not read every artist. Write controls grey out while writes are paused, a queued job's Remove becomes Cancel once it starts, the Library offers Resume scan after an interruption, and each message that names a page links to it.
- Settings keeps a timer set in .env through a save, gives each field one sentence of help, lays its sections out as one list with one gold button, and shows the Diagnostics marks legibly. The rarely changed fields sit in an Advanced drawer at the end of Behaviour, and Mode is the last section. The beets singleton path setting is removed, since the import never used it. The first Downsample asks before it deletes hi-res originals.
- The look: one gold action per screen with no gradients or glows, text that passes contrast in both themes, 44 px targets on a phone, one tab style, one count pill, one icon weight, review tools on two rows on a phone, and Discard red only where a review cannot be brought back.
- The terminal fits its prompts and help to the window, asks again when a yes or no answer is neither, cancels at an unanswered prompt, ends each mode with one closing line, treats Ctrl-C in Migrate and Artist as an interrupt, warns before Upgrade and Repair replace files, names the holder of the run lock, and runs the Upgrade walk without a web scan.
- The web routes live in modules by area, with the shared code in modules named for what they do; swallowed failures are logged, copied helpers share one module, and the job list API returns one row shape. The configuration, CLI and API pages match the app, and the compose and .env comments say what each switch does.
- Docker moves to uvicorn 0.54.0.

## [1.2.0] - 2026-09-24

Imports follow your Beets setup, a large library scans for a fraction of
what it cost, and a download that stops early puts back whatever it set
aside.

- An import goes wherever your Beets path template files it, Gap Fill and Upgrade add tracks to the album's existing folder, the artwork setting works whatever plugins you choose, and compilations use your compilation path. A Beets database another program is using is waited for.
- Search marks an album Owned when its track list accounts for the whole album, reading every page of a long one such as a box set. A result's artist and album open that exact artist and album, and Search warns before replacing an album you partly own.
- A track the album download missed is fetched on its own, and a download that stops early puts back the tracks it set aside, with Retry and Give up on its page. Queued downloads stay queued across a restart, and stopping the container lets a running import finish first.
- A 1,000-artist library rescans inside a 1 GB container. A scan carries on past a folder it cannot read and checks it once it can, an interrupted scan offers to resume, and the first refresh after updating checks every artist again.
- Missing Albums offers the album itself over a bonus or remix release sharing its title, names the edition on each row, and can download an artist's second self-titled album. A Gap Fill that has to fetch the whole album downloads it, and a kept edition gets a folder of its own.
- Upgrade and Repair carry booklets, logs, cue sheets and your own tags and pictures to the new tracks, and remove the originals only once the replacement is proven. Lyrics leave lyrics you added yourself alone and skip instrumentals, and Downsampling keeps cue sheets, repeated tags and each picture's role.
- Restore offers albums that share a title with one you own, and a half-lost album as a Gap Fill. Migrate gives each album one folder whatever its tracks' years, reads discs from Disc folders, and keeps a band name such as Simon & Garfunkel whole.
- The web UI refuses forms sent from another site, and on first setup or with WEB_AUTH=none answers only to an address, a local name or a name in WEB_ALLOWED_HOSTS; behind a proxy not listed in FORWARDED_ALLOW_IPS, add its name there. A stranger's wrong passwords cannot lock you out.
- The terminal checks for Beets before it downloads, asks again when an answer is not one it knows, and records nothing for a prompt nobody answered. A dry run leaves backups and decisions as they are, and the upgrade walk works from what the Library saved.
- Docker moves to python:3.14-slim with beets 2.14.1, htmx 2.0.11 and starlette 1.7.0, and the app raises its own open-file limit at start. Bare CLI installations need beets 2.14.1.

## [1.1.1] - 2026-09-16

Scans no longer lose
their place when the app is stopped under it, History says what actually
happened, and Search and Queue keep themselves straight while jobs run.

- Library and Repair scans save their progress before the first artist and after every one, so a scan interrupted by a container stop continues from the last artist instead of starting over. History calls such a scan Interrupted, prints why under it, and dates it to the app's last write rather than to the next start. A scan you stop yourself still reads Cancelled.
- An edition name beside the Tracks and Versions chips no longer wraps one letter per line on a phone; the chips move under the text when there is no room for both.
- The Tracks chip asks again after a failed fetch instead of opening an empty panel until a reload. A download finishing while the search table is open keeps the columns in place, the Hide owned count follows a row that turns Owned, and unticking Select all clears a version picked by hand and folded away.
- The Queue shows work started from another tab without a reload, a card whose live connection drops says Reconnecting, and a download reads Finishing rather than offering Cancel once its import has started. Repair gets its scan controls back when a scan fails while the page is open.
- Upgrade and Downsample say their first-run state once, Lyrics and Downsample tell a waiting scan from a running one, Upgrade says when every upgrade it found is dismissed, and two Settings notes say what they mean. The current page is marked for screen readers, and an owned row keeps its Tracks and Versions chips readable.
- Docker now bundles beets 2.14.0 and htmx 2.0.10, with uvicorn 0.53.0 and the rest of the dependency set refreshed. beets migrates its database the first time it imports and keeps backups beside it; bare CLI installations need beets 2.14.0.

## [1.1.0] - 2026-09-06

1.1.0 is an interface pass. A stuck download no longer holds up the rest of
the app, Search can show a tracklist before you download, and History and
Settings fit on a phone.

- An interrupted download no longer refuses Retry on every other album: a second album is accepted and waits for the interrupted one to settle. The pause notice names the album and carries one button to that download, Search and the review footer say why an action is greyed instead of leaving it to a mouse hover, and Queue stops offering a search that only leads to a greyed download button.
- Retry answers on the page it was clicked instead of opening the job card. A running job has a way back to Queue, and it says what it is doing once rather than in the chip, the line under it and the Background work row at the same time.
- Search opens a release's tracklist under its row, numbered with track times, with its own list for each version and the tracks you already own marked. Artist rows sharing a name say roughly how many albums each has on Qobuz, so four rows called Bonobo can be told apart.
- One name for one thing: "In library" reads Owned, the versions chip reads "3 Versions" without the plus sign, a partly owned row reads "0 of 11 tracks", reviews count albums rather than candidates, and the same separator sits between artist and album everywhere. Reviews saved under the old wording still open.
- History is one line per job - icon, name, chip and date - under a single count, with the sentences kept on the job page. Repair scans whose kept files are already gone stop pinning themselves to the top under a red Recovery needed chip, and the job page's count of kept originals agrees with its own heading.
- Settings is nine collapsed sections instead of six screens of scrolling, and every link into a section still opens that section. Restore from a backup has a proper Choose backup file button in place of the browser's raw control.
- Discard moves out of the floating action bar into the toolbar row beside Dismissed, so a destructive button no longer sits a thumb-slip under Download. It still asks before discarding.

## [1.0.0] - 2026-08-31

1.0.0 marks Qobuz Librarian stable. The work since 0.14.0 is small fixes
and a documentation pass; nothing changes how the app works.

- Discover's saved suggestions and Search's saved results no longer offer artists already in your library while Qobuz is unreachable.
- The History header counts a single attention item correctly, the Move confirmation names how many folders it moves, and the repair history note reads as one sentence.

## [0.14.0] - 2026-08-22

0.14.0 adds portable collection recovery, a new way to discover music, and a
terminal Settings screen. It also improves reliability across downloads,
saved reviews, authentication, offline use, and library maintenance.

- Collection Backup writes a portable JSON inventory after library scans, keeps five dated copies, and protects the last good copy when a scan is unexpectedly empty or much smaller. Settings can write or download a backup on demand, and the bundled Compose setup gives backups their own host folder.
- Restore from a backup builds one review of albums missing from the current library. It prefers saved Qobuz links and track identifiers, requires confirmation before downloading, and rechecks the target library before files can change.
- Discover adds similar-artist suggestions, library genres, artist search, and saved Qobuz albums once a Last.fm API key is configured. Results resolve back to Qobuz and respect the app's release and ownership rules.
- The terminal gains a Settings screen, grouped command-line help, standard Ctrl-C exit status, and activity records shared with Queue and History. New Releases is now web-only, where its review and automatic refresh are available.
- Reliability work across downloads, scans, Restore, Repair, Upgrade, and Downsample improves interruption recovery, validates saved state before acting, bounds background work, and keeps Queue, History, and reviews consistent across restarts.
- Search, review navigation, offline recovery, mobile activity rows, touch targets, and accessibility have been polished. Tool pages now explain when work is paused instead of offering actions that cannot run.
- Qobuz account details are masked in app-owned logs and saved job records, including cleanup of existing records at startup. Docker-host log history is outside that cleanup; rotate the token if those logs were shared.
- Settings handling and sign-in limits are safer under concurrent requests, while obsolete internal tuning options have been removed. Docker now bundles beets 2.13.1; bare CLI installations need that same version.

## [0.13.3] - 2026-08-15

This patch keeps remembered state and live interface state in step with what
the app is actually doing.

- Search now returns exactly where you left it, including after Back or reload, without rebuilding the same result set through another Qobuz search and ownership scan.
- Selections and Hide owned stay with their Search. Real downloads read Queued, unapproved albums found by the current Library scan read In current scan, and open results update as the Queue changes. Queue updates no longer revive saved choices past the 30-minute limit.
- Job pages belong to the tool that created them. Repair, Library, New Releases, Upgrade, Downsample, Lyrics, and Migration now agree across active navigation, back links, cancellation, and terminal return behavior.
- Queue activity and unresolved History attention have separate counts and destinations. The History count opens the exact unresolved records and explains which warnings clear on opening and which require recovery or catalogue cleanup.
- Hidden tabs stop polling the Queue, overlapping polls are suppressed, scroll restoration no longer retries for fifteen seconds, and page titles use one separator throughout the interface.
- Primary actions, active navigation, and status text have stronger contrast in Winter. Mobile jump links clear the sticky header, the More sheet keeps the covered page still and restores its position, and the desktop History attention badge has an obvious keyboard focus ring.

## [0.13.2] - 2026-08-14

This release tightens the handoff between saved reviews, Qobuz access, and the
files those reviews describe.

- Saved Library, New Releases, Upgrade, and Repair results stay open when Qobuz is disconnected. Anything that needs Qobuz checks the current token before it starts, while Downsample and Lyrics remain independent of the Qobuz login.
- Downloads and replacements recheck the selected files and account before queueing, then once more before the first file change. If either changed, the app leaves the files and review choices alone and asks for a refresh or retry.
- A failed Library refresh keeps the previous complete baseline. Interrupted scan saves, partial results, stale quality views, and resumable Repair work survive restarts without being presented as complete.
- Partly completed Library, Upgrade, and Repair batches keep finished albums finished and return untouched picks to the living review. The CLI follows the same rules, and moving between pages keeps each tab's last page and scroll position.
- Partial-to-full album downloads can settle the exact old Beets rows and backup safely. Single-track Undo works after a verified cross-mount import, partially owned Search results keep their source quality, and Docker stop signals reach the nonroot app cleanly.

## [0.13.1] - 2026-08-09

- Docker image publishing works again after the release smoke test tripped over temporary file permissions.

## [0.13.0] - 2026-08-09

Most of 0.13.0 came from chasing down what happens when a download or maintenance run stops halfway.

- Downloads keep their progress and recovery options after a retry or restart. History and post-job notifications agree on how the run ended.
- Search keeps different editions and track versions separate, and Library choices survive refreshes and restarts.
- Repair, Migration, Downsample, and Lyrics keep partial work around when it is needed for recovery rather than treating it as finished.
- First-run settings now save, log retention follows its setting, and Queue and History controls fit on desktop and phone. Authentication and offline messages are clearer too.
- Startup catches music, staging, and backup folders that overlap. Docker passes through the web streaming settings, and release checks now build the runtime image as well as the test image.

## [0.12.1] - 2026-08-03

Fixes from driving 0.12.0 rather than reading it, led by a multi-disc download that imported perfectly and stopped the queue anyway.

- A multi-disc album no longer fails after a clean import. Its cover sits in the album root, which beets never searches, so the cover was left behind in staging - and a leftover reads as a download that never finished, which paused every download after it. The cover now goes where beets files it.
- A download that finished but left something behind now settles on the first Retry instead of the second, and says what it did rather than blaming a restart that never happened.
- A download blocked from the terminal no longer strands the whole app. It offered no way to settle it, told you to correct a path or permission problem that didn't exist, and survived the restart it recommended, while the web pointed at a Retry button that only exists for downloads started in the web app - so nothing could download or scan until a folder was deleted by hand on the server. The terminal now offers to clear it, and every message points at the surface that can.
- The dashboard says when downloads and scans are paused, and what to do about it. Only a second running copy of the app ever announced itself; the other seven reasons left the screen looking perfectly normal until you pressed something and were bounced.
- A button that's paused no longer blames terminal mode when terminal mode isn't the reason. It names the real one.
- A finished download stops being marked as failed because a different download's recovery is outstanding. It was reading one app-wide flag instead of its own, so one blocked item relabelled everything in History at once and only a restart put it back.
- A finished job keeps its log. It was held in memory only, so any restart replaced the record of what a download actually did with "No log output was retained for this job".
- A run that stopped and paused the queue no longer signs off with a green tick and "0 failed". A parked album downloads its tracks without one of them failing, so the summary judged the whole run on track counts and contradicted its own "0/1 albums OK" in the same breath; it now says how many albums were left unfinished.
- A download stopped for recovery points at the Retry button it actually has, instead of sending you to a Diagnostics page with no control for it.
- Multi-disc albums are recorded against the album folder, not the first disc folder. That mis-scoping flattened repaired refills into the album root, named the disc folder as the album in a single track's Undo record, and pushed a phantom artist into the Downsample review.
- A queued album the exact-recovery lane can't plan for - a small gap fill, an expanded-edition switch - now downloads instead of failing before a single track starts, and failing the same way at every launch after that.
- The album walk survives an album parking for recovery: it keeps the saved queue as it stands and says so, instead of ending in a traceback at the moment the app correctly paused.
- Ctrl-C during an artist scan stops the walk, which is what it already said it would do.
- Retrying a single-track download no longer inherits the first job's Undo record, which left two jobs offering to undo the same file.
- A repair whose refills all failed to download reports that, instead of reporting it as a file that couldn't be placed.
- A saved file the app couldn't read now says so on the dashboard and in Settings, with where the unreadable copy was kept. Until now only the container log mentioned it, so quality and downsample settings could quietly revert to defaults.
- Keyboard shortcuts run from one place. Ctrl+/ and Alt+/ are no longer swallowed into the search box, and the info notices on Dismissed pages are tinted instead of grey.
- Bulk downloads and dismissals notice a page that went stale and reload, instead of reporting work the server actually refused.
- A stray file sharing an artist folder's name no longer stops a scan, and a queued receipt says "1 album" rather than "1 albums".
- Library migration can't act on a directory number it already released if reserving one fails partway.
- On a phone, a stopped download's Retry button is no longer sliced off by the edge of its card - the row's chips, time and buttons wrap instead of being held on one line.
- History stops calling everything on the page "jobs" directly above a section named Jobs holding a different number.
- A Retry that won't settle can be diagnosed: the log now records what the attempt decided instead of nothing at all.
- A job that can't be written to History names the job in the log rather than blaming one particular field of it.
- Dependencies and CI actions updated.

## [0.12.0] - 2026-08-02

A truth-and-polish pass from a full audit of 0.11.3: summaries that report what actually happened, screens that keep your place, and a CLI that can be scripted.

- A corrupt state file is no longer silently replaced with an empty one. Every store (dismissed albums, upgrade caps, saved scans, settings, lyrics bookkeeping) now sets the unreadable copy aside as `….corrupt` and says what may have been reset, so one bad write can't erase weeks of curation with no trace. And the app stopped manufacturing that corruption in the first place: every store now writes through one crash-safe path - synced to disk before it replaces the old copy, with proper locking where the web app and CLI write the same file.
- Dismissing an album can no longer bury a different album that shares its name: the identity key kept "Alone" and "Alone (Again)" - or Rancid's two self-titled records - under one fingerprint, so dismissing one hid both. Distinct titles now stay distinct while remasters, deluxe editions and hi-res variants still fold onto their album; an existing dismissed list re-keys itself automatically.
- A lyrics run during a provider outage no longer records "no lyrics found" - a verdict that suppressed those tracks for 30 days. Tracks whose every query died on a connection failure stay retryable, and the summary now counts the run's own work ("7 checked · 12 skipped (already checked)") instead of claiming the whole library was scanned.
- The Library review keeps your place: refresh or Back reopens the artist you were inside and returns to the same scroll position. The sticky header and footer no longer slice album rows on every scroll - their offsets are measured from the real elements instead of guessed.
- The Dismissed pages paginate, filter, and gained "Bring all back", which returns everything to a live review in one tap; undoing a big dismissal no longer means confirming each artist separately against one enormous page.
- Dismissing speaks one language everywhere: Dismiss / Bring back, a Dismissed page, and a minus icon instead of a crossed-out eye (Downsample keeps its own "Keep hi-res" wording and a bookmark icon, because that action keeps).
- The offline screen matches the app - its own look, fonts, and your chosen theme - and Retry returns to the page you were on instead of Search.
- A bulk download's receipt names the album, links the queue, and surfaces the Background-work strip immediately, matching the single-download receipt.
- The upgrade walk no longer presents albums that left your library since the scan, calls them high-confidence, and finishes with a green tick; they're set aside and counted, and the summary owns up when nothing was upgraded.
- Repair jobs whose kept-originals folder is gone from disk stop pointing at an empty Diagnostics page; the job says what happened and offers Acknowledge so the alarm has an exit.
- The CLI grew flags for the three menu-only modes (`--library-walk`, `--album-gaps`, `--repair`), honours `--yes` on an unattended downsample walk instead of declining every artist and reporting success, exits nonzero when a walk fails or is cut short (matching its documented exit codes), and lays its menus and messages out for the terminal actually in front of you - a phone screen included.
- The CLI also rejects mode combinations it would silently half-run (`--library-walk --migrate` used to start a migration and drop the walk), and the artist-mode modifiers (`--include-singles`, `--include-comps`, `--no-catalog`) work with `--library-walk`, which honours them.
- The web UI and CLI report the same version from one source; the web UI could previously report a neighbouring project's version from a stray pyproject.toml.
- Release safety: every push and pull request now proves the Docker image still builds (previously nothing did until a release was already public) and runs the destructive-operation checks - the suite that proves downsample, repair and the gap-fill backup can't eat files, which nothing ran automatically before. Dependabot no longer proposes single-line edits to the generated image lock, which only regenerates as a whole.

## [0.11.3] - 2026-07-22

A migration fix for filesystems that don't track file access time.

- Library migration works again on ZFS datasets with `atime=off`, and on any filesystem that doesn't report an access time. The check that proves a source or destination folder is genuinely itself was demanding the access-time field even though it never reads it, so it refused to migrate with "safety could not be proved". The same proof backs the backup step behind Upgrade, Downsample, and Repair, so those are covered on these filesystems too. Downloads were never affected.

## [0.11.2] - 2026-07-15

A first-run fix and a documentation accuracy pass.

- A music folder that Docker created as root no longer traps a first download behind a restart: the quick start creates the folder up front, and the writability check probes live. Fixing ownership on the host takes effect immediately and always agrees with what Settings → Diagnostics shows.
- Docs now match current behaviour: a verified repair retires its recovery backup (only an unprovable one is kept), and the folder-ownership guidance lives in the permissions section.

## [0.11.1] - 2026-07-15

Fixes from driving every flow end to end against a live library: downloads, cancels, crashes, restarts, repairs.

- Cancelling a download now discards the partial work and moves on; it used to leave a blocked queue item that paused every download until the container restarted.
- A download that came back incomplete, or died in a crash, can be retried straight from its job page; before, the retry refused and only a restart or manual file surgery cleared it.
- Parallel downloads no longer risk a clean album being quarantined because its tracks finished out of order, and a gap-fill that only re-downloaded cover art imports instead of reporting a false failure.
- Backups survive restarts and permission fixes: the container no longer touches every file's ownership on boot, and saved backup records tolerate ownership or permission changes instead of refusing with "this backup changed".
- Failed upgrades put the original album back again on Docker setups: the automatic restore compared its copy against the wrong file list and always gave up, leaving the album displaced into the backups folder.
- A leftover download folder from a crashed terminal-mode session no longer freezes the whole app at startup; it's set aside for review and the app comes up normally.
- Repair now diagnoses and fixes files the app user doesn't own (wrong PUID, NAS permissions) instead of silently skipping them, a verified repair is reported as repaired, and the originals' backup is cleaned up once every replacement is verified in place.
- Settings → Diagnostics says why a backup was kept and gains a Remove button that deletes one only after checking, byte for byte, that everything it holds is already back in the library.
- "Check new releases" moved next to the Library page's refresh icon, so it stays reachable while a review is parked.
- Signing in uses new cookie names; you'll be asked to sign in once after upgrading.
- Smaller fixes: an empty bookkeeping folder no longer keeps the staging-leftovers warning permanently lit.

## [0.11.0] - 2026-07-14

A long reliability pass over everything that moves or deletes files.

- Interrupted downloads, imports, migrations, backups, and Undo now recover by re-checking what's actually on disk; anything that can't be verified is left in place instead of guessed at.
- Undo on a single track removes exactly the file the job recorded, plus any folders it created that are now empty: replaced files, reused folders, and symlinks survive.
- When the data folder can't enforce the single-writer lock, library writes stay paused instead of running unprotected.
- beets 2.12.0 is now required and verified before imports run; it's bundled in the Docker image, so this only affects bare CLI installs, which must provide that exact version. Cleanup stays inside the staging folders the import opened.
- Albums credited to several artists can be re-filed under the primary artist again: the move now survives crashes and never overwrites an existing folder.
- Smaller fixes from just after 0.10.3: review dismissal and mobile disclosure rendering, scans pick up changed candidate settings, cleaner web/terminal handoff coordination, and container user ids are normalised before the privilege drop.

## [0.10.3] - 2026-07-10

Reliability fixes across the app: mostly review-lifecycle fixes, plus clearer waiting states.

- Downloading everything in the Library review no longer resurrects the same albums as "missing" on the next visit: a fully worked-through review retires, and anything that failed to download comes back ticked and ready to retry instead of vanishing until the next scan.
- Failed downloads from a partial approve also fold back into the open review, ticked, rather than surviving only as an error line in a finished job.
- The Library review survives restarts and discarded jobs: it rebuilds from the last scan's saved state, so the page can't end up saying the baseline is ready while showing nothing. A worked-through or discarded review now gets a proper finished page with the tabs still visible, a link to dismissed albums, and a "Bring all back" action.
- New-release batches can no longer leak their albums into the Library review's fold-back paths: their results live and die with their own job.
- The first downsample's keep-or-delete-originals answer now takes effect for the run that asked it. It previously could sit deferred behind the running job, and a "keep" choice risked being applied too late.
- The downsample cap now follows the album itself (by release identity, not folder path), so moving or renaming a downsampled album no longer re-opens it as an upgrade candidate, which would have re-downloaded hi-res you deliberately shed.
- Retrying a parked download review after fixing your Qobuz token in Settings now works without restarting the container; the retry no longer holds onto the dead token it was parked with.
- Undo on a single-track download no longer hangs while a long job (a lyrics scan, a migration) is using the library; it tells you what's busy and to try again after.
- A download waiting behind a library-wide lyrics scan or a migration now says what it's waiting for instead of sitting on "Running" with no explanation.
- The terminal's `--check-new-releases` now applies the same guards as the web check: the catalogue-limit re-baseline, the singles-suppression setting, and the baseline merge behave identically in both.
- Small fixes: the History tab heading, scan progress copy, and the dismissed-count on tab-scoped reviews read correctly; `AUTO_LIBRARY_SCAN` documentation now describes both things it controls.

## [0.10.2] - 2026-07-05

Reliability and interface polish over 0.10.1.

- Reorganising a downloaded album into its primary-artist folder now verifies every file at the destination before deleting the original: a library split across two drives can't be left with the album half-moved.
- Search shows placeholder rows while it fetches results, instead of a lone spinner on an empty panel.
- The library and tool reviews are a cleaner hairline list: one row per artist instead of a boxed panel each, nicer down a long list and on a phone.

## [0.10.1] - 2026-07-04

Fixes from running 0.10.0 against a full-size library, including album-matching and downsample hardening.

- Approving a review confirms first, with the download count in the prompt.
- Review checkboxes respond instantly on large libraries.
- The first scan reports each phase instead of looking hung.
- Empty folders no longer count as owned albums (library review and Search), so a genuinely-missing album can't silently vanish from the review.
- Downsampling no longer clips loud masters: hot files are eased just below full scale first; quieter albums are untouched.
- First downsample asks once whether to keep a backup of your hi-res originals or delete them to save space; the choice saves to Settings.
- Parked reviews are out of the Queue: you open each from its own tab (Library, Downsample, Upgrade, Repair) or from History; the Queue badge counts only running and waiting work.
- Confirmations are drawn in-app; logins survive restarts and image updates.
- Big reviews: dismiss a row without expanding it, load more as you scroll, instant ticks.
- Phone fixes: tab-bar icons, scroll clearance, queue badge, tappable cards, no reconnect-notice flash.
- Wording and layout cleanups across Upgrade, Downsample, Queue, History, Settings, and Repair.

## [0.10.0] - 2026-07-02

This one is mostly about the interface. The old UI worked but never felt like part of the app, so 0.10.0 replaces it end to end: a proper night theme, a light theme derived from the same palette instead of a stock one, a real layout on phones (bottom tab bar, no hamburger), and a new mark. Search moved to the front page since it's what you open the app to do.

Under it, scanning got simpler. There used to be separate scans for missing albums, gap fill, upgrades, and downsample candidates; "Scan library" now builds all four from one pass over your library, resumes if interrupted, and tells you when it couldn't check every artist rather than pretending it finished clean. The Library page owns the whole flow now, scan through review.

Downloads also verify themselves before import: the staged FLACs are checked against what your quality tier should have produced, with one automatic retry from the highest source when Qobuz under-delivers. A retry that comes back with fewer tracks than the first attempt is thrown away instead of trusted. Anything still short gets flagged in History.

The per-artist Artist page is gone; artist browsing lives in Search and whole-library work lives on each tool's page. If you had a parked per-artist review from an older version it will show as failed with a note to re-run the scan.

There's also a batch of quality-of-life work that came out of daily use: the Library page shows what's actually on disk (track counts and space by quality tier, and what a downsample pass would reclaim), downsampling can keep the hi-res originals for a week so it can be undone from Settings, stranded backups get a Restore button instead of a terminal command, new-release checks run on a real timer even when nobody opens the app, and the notification hook can push to ntfy or Discord out of the box and also tells you if your Qobuz token stops working.

Smaller fixes: review checkboxes no longer lose rapid clicks when the same review is open in two tabs, Settings only persists the fields you actually change (so `.env` edits keep applying), the job log matches the app theme, and icons/theme-color follow the active theme properly. beets is at 2.12, htmx at 2.0.4, and the image now runs on Python 3.14.

Upgrading: pull the new image and restart; existing logins, tokens, and library state carry over. Tested against a 0.9.4 data volume directly.

## [0.9.4] - 2026-06-25

**Search and review**

- Search results are grouped by album and show what is already in your library. A matched album shows "In library" with no download button; other editions (remaster, deluxe, a live take) are grouped under expandable "other versions" you can still download. Quality upgrades stay on the Upgrade page, keeping search focused on finding music. Albums filed under a collaboration folder are now matched correctly.
- Closing a scan review now returns to the queue with the scan parked and reopenable; discarding is a separate, confirmed action. Select-all, clear-all, and "dismiss unselected" are available from the review screen, with dismissed albums recoverable from the Dismissed albums page.
- Dismissing a review's last album completes it instead of leaving the job stuck on an empty list with an old "0 new releases" banner.
- "New releases" means new to the saved Qobuz catalogue baseline and within the release-age window, so a back-filled old album no longer shows as new (window `NEW_RELEASE_MAX_AGE_DAYS`, default 365 days).

**Library and tools**

- The Library page now treats the full scan as a one-time baseline. After the baseline exists, new-release checks become the main action, while a full re-scan remains available when needed.
- The queue and history spell out destructive actions: bulk actions show how many they affect ("Cancel all N jobs", "Clear all N finished jobs") and each per-job control says what it does (remove from queue, stop, or discard the scan).
- Cancelling a queued job takes effect at once: it leaves the queue the moment you cancel it, instead of sitting as "Queued" until the job ahead of it finishes.
- The Library and maintenance tool pages use consistent naming and warnings; Downsample and Lyrics run without a Qobuz token; an unconnected account gets a setup prompt rather than a warning; and Settings holds back the operational toggles until a token is saved.

**Polish and fixes**

- The search box is one joined bar at every width, the dashboard leads with search and recent activity, a single-track release reads "1 track" rather than "1 tracks", and a failed download says what actually went wrong rather than a catch-all.
- The navigation menu closes when you tap outside it, not only when you tap the button again, and the dismissed-albums list moved out of the menu (it stays one tap away on the Library page and after any review).
- Approving a review with nothing selected used to flip the job to done over an empty set; it now keeps the job in review and says nothing was selected.
- Saved Qobuz credentials are flushed to disk durably, the dismissed-album store is safe against two processes writing it at once, and the lyrics pass no longer prints raw status codes and counter dicts to the log.
- Mobile polish: dismissed-album artist names no longer truncate to "R…", history lines wrap instead of clipping, and small-screen headers stack cleanly.

**Setup and docs**

- compose.yaml forwards the documented `.env` knobs it previously dropped, and a new `WEB_BIND` sets the host interface the UI binds to. The README, configuration docs, and example env are brought in line with the current UI.

## [0.9.3] - 2026-06-23

**Data-safety polish**

- In-place migration to a destination short on space is blocked before files move, matching the CLI safeguard. The Migrate screen includes an explicit low-space override. Copy mode still warns rather than blocks, because the source library is left intact.
- The migration space preview now counts the cover art, booklets, and `.cue`/`.log` sidecars that get carried alongside the audio, so the estimate matches what the copy actually writes; previously a library with large booklets could see an estimate that was too low, and an in-place move could read "0 bytes" while still copying art.
- When a parked album finally imports on a retry, any non-audio companions it left behind (booklets, scans, cover art) are now preserved outside the staging folder before cleanup, the same protection the upgrade path already had.

**Correctness**

- An artist's discography no longer stops paginating early if Qobuz returns a page with a few malformed entries mixed in, which could silently hide some of that artist's albums during a scan.
- Fuzzy-match thresholds set via the environment are clamped to their valid 0–1 range, so a typo like `CONSOLIDATE_THRESH=-1` can't quietly turn duplicate cleanup into "match everything."
- The gap-fill "will downsample to…" note now respects your download-quality tier: at CD-lossless it no longer promises a downsample that won't happen.
- Saved Qobuz credentials are now flushed to disk durably, matching the web-login credential write, so a crash right after saving can't roll back a token the UI reported as saved.
- The hidden/single-album store is now safe against two processes writing it at once (a web dismissal during a CLI hand-off), via a cross-process lock and unique temp files.

**Setup, docs, and release polish**

- `compose.yaml` now forwards the documented `.env` knobs that it previously dropped: `WEB_AUTH_PASSWORD_FILE`, the free-space floor, the repair cache/pacing settings, beets path/plugin overrides, and the live-album filter. Setting them in `.env` now actually takes effect.
- New `WEB_BIND` controls the host interface the UI is published on; set `WEB_BIND=127.0.0.1` to keep it off the LAN. `WEB_HOST` remains the in-container bind for non-Docker runs.
- New releases are described everywhere as listed for review rather than "pre-ticked": the review screen leaves them un-ticked so they cannot all be queued by accident.
- Configuration docs now state the real new-release and catalogue-cache defaults, clarify that Settings covers the common behaviour knobs while advanced ones stay in `.env`/Compose, and fix the migration-results filename, lock-handoff, and CLI-container wording. The Docker image's licence metadata now reflects the third-party (GPL) tools it bundles, and the release smoke test verifies the compiled stylesheet is actually served.

## [0.9.2] - 2026-06-23

**New-release check needs a baseline first**

- New-release checks now require the baseline produced by a full library scan. Until that baseline exists, "Check for new releases" is disabled with an explanatory note, direct requests are refused, and the automatic daily check waits behind an interrupted baseline scan.

## [0.9.1] - 2026-06-23

**Reviews no longer duplicate**

- Re-running a scan (repair, library gap-fill, upgrade, or downsample) replaces its earlier pending review instead of stacking duplicate review cards on the dashboard.

**New-release checks use the saved baseline**

- The new-release check flags albums in an artist's catalogue that are not in the baseline, including older albums newly added to Qobuz. Candidates default to un-ticked so a review cannot queue a large set of downloads in one tap.

**Repair scan: cleaner live activity**

- A whole-library repair scan now shows its progress as a single status line under the progress bar: `Scanning "<artist>" · N albums · M flagged`, refreshing a couple of times a second, instead of appending a "still scanning…" line to the activity log every few seconds. The activity log now lists only flagged albums (the actual findings), and a finished scan no longer keeps hundreds of heartbeat lines.

**Repair runs on one page**

- A repair scan now stays on the Repair page from start to finish: scanning, reviewing the flagged albums, and the repair itself all happen there and update live, instead of handing you off to a separate job page partway through. A parked review is no longer reachable only behind a "Start scan" button that would have discarded it.

**Clearer job status**

- A queued job now shows what it is waiting behind instead of only "Queued"; multi-album jobs keep progress on the full run rather than resetting per album; and the Upgrade, Downsample, and Lyrics pages show when they last ran.

**Safety fixes**

- Undo on a single-track download can no longer remove a same-numbered track from a different disc of a multi-disc album. A flood of failed logins can no longer lock the admin out (a request that already carries a valid session skips the limit), and an unreadable credentials file now fails closed instead of re-opening first-run setup. A library migration to a destination short on free space no longer starts an unattended run that would relocate files until it ran out.
- Upgrading an album now carries its booklets, scans, `.cue`/`.log`, and hand-placed cover art into the rebuilt folder instead of discarding them, matching the single-album path. Consolidation moves overlapping tracks to a recoverable backup rather than deleting them, repair no longer removes an album folder it failed to recognise, and a near-full disk stops the download queue cleanly for a retry rather than failing each album in turn.

## [0.9.0] - 2026-06-21

The repair scan was rebuilt for broader detection, faster scans, and clearer live progress. This release also includes reliability and safety fixes. The only changed default is removal of the unusable 320 kbps tier.

**Repair catches truncated files that still play**

- The whole-library repair scan now checks every track's length against its exact Qobuz recording, not only visibly short files. A track cut short at a frame boundary, with its FLAC header rewritten to the shorter length, decodes cleanly and passes the size check, so the old sweep marked it intact and moved on, and a genuinely damaged album could scan green. Every ISRC-tagged track is now duration-verified (the command-line sweep too).

**Faster, and re-scans skip the network**

- The sweep now checks several artists at once instead of one at a time, making the first scan of a large library several times quicker. Per-track Qobuz lookups are cached: a re-scan, or any album that shares a track's ISRC, skips the network round trip. Files are still decode-tested fresh on every scan, so new corruption is still detected. Set `REPAIR_CACHE_ENABLED=false` to skip the lookup cache, or `REPAIR_CACHE_TTL_DAYS` to change how often a cached lookup re-verifies against Qobuz.

**Clearer repair progress**

- A clean library can produce long periods with no findings. The scan now shows the current album, a periodic "still scanning…" heartbeat with a running album count, and an elapsed clock, with the activity log open by default.

**Fresh downloads are double-checked**

- After an album finishes downloading, its track lengths are re-checked against Qobuz. The downloader already discards tracks that won't decode, but a clean truncation (decodes fine, header rewritten short) could slip past that; now it's caught right after the download with a note to repair it, instead of waiting to be found by a later scan.

**Backups verify contents, not just size**

- Cross-filesystem backup, restore, and gap-fill now verify the copy by hashing its contents before the original is deleted, instead of trusting a matching file count and total byte size. A same-size corruption (a transfer glitch, or a partial write re-padded back to length) used to pass the size check, and the source was then removed, leaving the damaged copy as the only one. The copy is now compared byte-for-byte and any mismatch aborts the operation with the original left untouched.

**Download quality**

- The 320 kbps MP3 tier is removed. The pipeline is FLAC-only and the post-download cleanup discards any non-FLAC file, so choosing that tier downloaded each track and then deleted it: the setting silently fetched nothing. It's gone from Settings and the docs, and an existing `STREAMRIP_QUALITY=1` is now coerced to CD lossless (the smallest lossless tier) with a clear message rather than passed straight through.

**Container runs as the user you asked for**

- A non-numeric `PUID`/`PGID` (a typo) used to log a warning and then silently run the container as root, defeating the non-root isolation. It now refuses to start; running as root requires the explicit, valid pair `PUID=0 PGID=0`.

**Review selection matches the server**

- Select-all and the per-artist select now tick boxes only after the server confirms each save. A failed save used to leave boxes ticked while the server held none, so approval acted on a selection you never really made; a failure now flags the affected boxes and leaves the rest alone so you can retry.

## [0.8.0] - 2026-06-20

Quality-of-life and reliability improvements across search, scanning, and the web UI.

**Search & scanning**

- Search returns more results, so big artists surface properly.
- Whole-library scans now show the full set instead of capping the list, and prolific artists are no longer cut short.
- Artists sort by name ignoring a leading "The"/"A"/"An" (so "The Beatles" files under B).

**Web UI**

- The Search page lays out correctly on narrow phone screens.
- Improved web UI responsiveness under load and fixed list/pagination edge cases.

**Under the hood**

- A range of correctness and reliability fixes across downloads and library maintenance, plus tighter build checks.

## [0.7.0] - 2026-06-18

Strengthens the library repair scan so it can no longer report a corrupt file as intact, plus two smaller correctness fixes. No changed defaults.

**Repair scan**

- The whole-library repair scan now decode-tests every FLAC instead of trusting its size and STREAMINFO header. A file with frame-CRC damage or a zeroed-out middle keeps its original size and reported duration, so the old size-and-header check passed it as "verified intact" and the scan reported no damage. Every file is now run through `flac -t` locally (no network): a clean file still costs no Qobuz call, a file that won't decode is surfaced and refilled, and when the `flac` tool is missing a file is counted "unverified" rather than silently "ok". The scan summary now reports what was actually decode-verified.

**Offline page**

- The offline page's Retry button works again. It loaded a small script that was never shipped in the image, so the button did nothing; it is now a plain link that still works while the service worker is serving the page.

**Dismissed-album list**

- A corrupt hidden-albums file is now moved aside to a `.corrupt` copy with a warning instead of being silently overwritten by the next dismissal. Previously one unreadable read returned an empty list and the next hide or restore wrote a fresh file over it, destroying a dismissed-album list curated over weeks with no trace.

## [0.6.1] - 2026-06-13

Bugfix release: seventeen edge-case fixes, no new features or changed defaults.

**Backup safety**

- The age sweep now proves each track in an upgrade backup is actually back at its origin path (same relative filename, at least as many bytes) before reaping the backup. File-count matching was fooled when a gap-fill or other operation added a different file to the origin while one of the backup's own tracks was still missing there. Previously that could silently destroy the only surviving copy of the unreturned track.
- An upgrade backup kept because the re-rip couldn't be verified as complete (e.g. a truncated-but-decodable track shrank the playtime) now gets an explicit keep-marker. A same-count, larger hi-res re-rip could look redundant by bytes alone and be reaped on the next sweep; the marker stops that.
- The beets import override now always forces `move: yes`. A user beets config with `copy: yes` was silently leaving every newly-downloaded album in staging, which the pipeline's success check read as "import failed" and parked.
- Retrying parked albums now checks whether the audio actually left disk before removing the parking entry. A beets run that exits 0 while skipping a library duplicate (under `duplicate_action: skip`) used to trigger cleanup on the strength of the exit code alone, deleting the only copy.

**Single-track download and undo**

- Downloading the last missing track of an album now clears the "downloaded single" mark an earlier partial download may have left. Without this the album's artist stayed hidden from bulk scans and the new-release check even after you completed the album.
- The upgrade walk now keys the "skip downloaded singles" check on the Qobuz artist name, not the folder name. A folder called "Beatles" where Qobuz says "The Beatles" was leaking the downloaded single back into upgrade candidates.
- The single-track undo now takes the cross-process run lock before deleting any files or touching the beets database.
- The undo track-match now uses the `tracknumber` field (the one `read_album_dir` actually writes). Also, two tracks with no ISRC and no track number on record can no longer accidentally match each other and delete the wrong file.

**Consolidation and repair**

- Consolidation stops immediately under `--dry-run`: it deletes overlapping tracks, so letting it run was a dry-run violation.
- Repair stops under `--dry-run` before moving any files aside, for the same reason: repair moves the truncated originals out of the way before re-ripping, so an interrupt could have stranded them.
- A sibling FLAC whose quality cannot be read (broken STREAMINFO or no title tag) now shows as "quality unreadable" and requires the same explicit DELETE confirmation as a clearly better-quality track. Previously it was silently counted as safe to delete.

**Web and CLI polish**

- The settings page keeps the token you just typed in the (masked) field when Qobuz rejects it, so you can fix a paste slip without re-entering the whole thing.
- Pasting an album URL into Tracks mode now says the link is an album URL and to switch to Albums, instead of a silent empty result.
- An interrupted repair scan now tells you to start the repair scan again (which resumes from the checkpoint), not the library scan.

## [0.6.0] - 2026-06-09

- **Single-track downloads.** Search has a Tracks mode with a *Get track* button that pulls one track into the right `Artist/Album (Year)/` folder, never a full-album rip. It's recorded as a deliberate single, so scans and the new-release check don't treat that artist as one you're collecting; finish the album later and it files as a normal complete album. **Undo** removes the track and any empty folder it created, and the Upgrade walk leaves single-track downloads alone unless you set `UPGRADE_SINGLES_ENABLED`.
- Two quick retries of the same album can no longer double-queue it; retry now re-checks for a job already touching that album under the submit lock.
- The downsample step caps the ffmpeg encode at ten minutes, so a track on a hung NFS or FUSE mount fails with a clear message and leaves the original untouched instead of pinning a worker forever.
- Behind a reverse proxy the entrypoint passes `--proxy-headers` and honours `FORWARDED_ALLOW_IPS`, so the login rate-limiter sees each client's real address instead of the proxy's and stops locking everyone out at once.

## [0.5.0] - 2026-06-05

First packaged release during local development. Major additions included:

- **Migrate** mode turns an existing or partially tagged collection into the `Artist/Album (Year)/` layout the rest of the tool expects. It reads each file's tags first and can fall back to AcoustID fingerprinting; copy mode leaves the originals in place, and anything it cannot place confidently is left alone and listed in a manifest.
- ISRC-anchored **repair** now snapshots a truncated file's tags before it goes and restores them onto the refilled track, and backs up the source by ISRC before replacing it: a crash mid-refill can no longer strand a track.
- The awaiting-review list pages by artist and keeps its selection on the server, so approving thousands of candidates no longer rides on form state.
- Lyric state and the retry manifest are locked across processes; rejected staging files are quarantined instead of silently left in place.

## [0.4.1] - 2026-05-27

- A corrupt fetch-log line can no longer 500 the dashboard.
- `Retry-After: 0` from Qobuz is honoured instead of being treated as no header.
- An unrecognised `STREAMRIP_QUALITY` warns loudly rather than defaulting to the most permissive cap.

## [0.4.0] - 2026-05-21

- **Check for new releases**, across the whole library or one artist, compares each artist's current Qobuz catalogue against the saved baseline and surfaces albums newly added to that baseline, flagged for review. It reads the catalogue listing alone, so it's about one API call per artist.
- On-disk caches (album fetches, parsed FLAC tags keyed on path+mtime+size, and artist catalogues with a TTL) turn a re-scan of an unchanged library into seconds instead of minutes.
- Jobs survive a container restart: an awaiting-review list comes back, and an interrupted job returns marked as such with a retry hint instead of vanishing.

## [0.3.1] - 2026-04-30

- Multi-disc folders detect disc numbers for non-FLAC tracks.
- Two upgrade-backup restore edges (equal-byte and empty-backup-dir) no longer block automatic recovery.

## [0.3.0] - 2026-04-28

- **Upgrade** mode re-rips albums Qobuz can now serve at a higher quality, backing up the originals first.
- **Downsample** mode shrinks hi-res FLACs above 44.1/48 kHz, each verified to decode cleanly before it replaces the original.
- **Repair** finds truncated or short FLACs and refills exact tracks by ISRC when matching is safe, leaving good files untouched.
- **Lyrics** mode backfills lyrics across tracks already on disk.

## [0.2.1] - 2026-04-03

- The dashboard's stale-token banner flips the moment the API rejects the token, instead of only checking at startup.
- Cancelling a queued download stops cleanly instead of leaving a half-finished album to be swept into a later import.

## [0.2.0] - 2026-03-26

- A web UI (FastAPI) for searching, downloading and watching jobs stream their log live, alongside the existing CLI.
- A crash-safe persistent download queue that resumes after a restart, with a shared-data run lock so the web app and CLI in one stack cannot write at the same time.
- Whole-library and per-artist gap scans that list every missing album.
- Ships as a multi-stage Docker image with a compose stack.

## [0.1.0] - 2026-01-29

- First working version: download a single Qobuz album or a whole artist, scan a local library to know what's already there, and import cleanly with beets so only the genuinely missing tracks are fetched.
