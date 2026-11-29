# Troubleshooting a migration

Problems found while migrating a large account (265 chats, about 833,000 messages, 79,000 media files) from Android to an iPhone on iOS 27.2.1 with WhatsApp 26.46.74. Each section says how to recognise the problem, what causes it and what to do.

## Rules that would have avoided most of this

- **Keep every backup.** Never delete `android/`, `ios/pristine/` or `ios/full/` until WhatsApp on the iPhone has worked for a while. Snapshot the iPhone before any restore you might regret: `wamove backup` with a fresh `--work` folder, or a plain full backup.
- **Read the iPhone's log before fixing a crash.** A crash report only says that WhatsApp stopped; the log usually names the file it could not use (see [WhatsApp crashes at launch](#whatsapp-crashes-at-launch-after-a-restore)).
- **Use `wamove build` for every restore copy.** It edits the database the registered WhatsApp created and prepares the backup for restoring. Do not assemble restore copies by hand.
- **Restore onto an empty WhatsApp when redoing a migration.** A restore never deletes files on the iPhone. To start over, delete WhatsApp, reinstall it, register, then `backup`, `build` and `restore` again.
- **Check a backup before relying on it.** It must contain `ChatStorage.sqlite` with data (see [An iPhone backup is incomplete](#an-iphone-backup-is-incomplete)).
- **Compare with a message WhatsApp wrote itself.** For anything that looks wrong in the app, send one native example of that kind of message from the iPhone, back it up, and compare its rows field by field with an imported one. Every fix below was found that way.
- **Run one wamove command per work folder at a time.** Two builds in the same folder write to the same `ios/patched/` and can collide.

## Photos and videos appear twice, and one copy will not play

**Symptoms.** In chats and in the Media tab, many photos and videos appear twice, sometimes a minute or more apart. One copy is the normal one and the other is the HD one. Some of the duplicate videos will not play.

**Cause.** WhatsApp sends an HD photo or video as two messages: the standard copy, then an HD copy that arrives seconds to minutes later. Android links them in `message_association` (type 12 for photos, 7 for videos) and shows one bubble. Earlier versions of wamove imported both. If the HD copy was never downloaded on Android, its message has no file, so that copy cannot play.

**Fix.** Fixed in wamove: each HD copy is merged into its original message, using the HD file when Android downloaded it. A phone migrated with an older version needs a new migration onto an empty WhatsApp; `build --repair-only` does not remove these duplicates.

**How to check.** On the Android database:

```sql
SELECT association_type, count(*) FROM message_association GROUP BY 1;
```

Types 7 and 12 are HD pairs. Type 11 links a photo to a short video (likely a motion photo); those are still imported as a photo plus a separate video.

## WhatsApp takes far more space than the migration

**Symptoms.** After restoring a second time, WhatsApp uses about twice the space of the backup you restored. In our case it was 52 GB instead of 26 GB.

**Cause.** Earlier versions of wamove gave every media file a random name at build time, so each build named the same photo differently. `wamove restore` adds and overwrites files but never deletes any; this is deliberate, because the restore copy only contains WhatsApp, and deleting would put the rest of the phone at risk. Restoring a second build therefore left all of the first build's media on the phone, unused. WhatsApp's own storage manager does not show these files, because no message refers to them.

**Fix.** Fixed in wamove: media file names are now derived from the chat and the Android message ID, so rebuilding and restoring again overwrites the same files. A phone that already has leftovers needs WhatsApp emptied:

1. Delete WhatsApp on the iPhone, reinstall it, register, and skip the iCloud restore.
2. Run `wamove backup` with a new `--work` folder holding the Android data, then `wamove build` and `wamove restore`.

Messages that only reached the iPhone since the previous migration are lost this way, because they are not in the Android backup.

**How to check.** Compare the media files in a fresh iPhone backup with the paths the database refers to (`ZWAMEDIAITEM.ZMEDIALOCALPATH` and `ZXMPPTHUMBPATH`). Files that no row refers to are leftovers.

## WhatsApp crashes at launch after a restore

**Symptoms.** WhatsApp closes immediately every time it is opened. Its crash reports show `abort() called`, with `WAHandleFailureInFunction` called from `-[NSPersistentStoreCoordinator performBlockAndWait:]`. The iPhone's log says one of WhatsApp's databases is corrupted, for example:

```
CoreData: error: (779) Fatal error. The database at .../ContactsV2.sqlite is corrupted. SQLite error code:779
```

**Cause.** Stale SQLite side files on the iPhone. WhatsApp keeps 13 databases in its shared folder, and SQLite writes recent changes of each one to a side file (`-wal`) before folding them into the main file. An iPhone backup holds the main files, and a restore replaces them, but a restore never deletes files, so the side files of the WhatsApp that ran before stay. SQLite does not check that a side file belongs to its main file and replays it anyway, which corrupts the restored database. The backup's own copy of the database is intact.

It does not happen every time. It needs live changes in a side file that were written on top of a newer main file than the restored one. A freshly registered WhatsApp syncs all contacts right away and writes heavily to `ContactsV2.sqlite`, so backing it up and restoring a few minutes later triggers it reliably. A WhatsApp that has been running for hours barely writes to those databases, which is why earlier restores worked. Once it happens, every later restore crashes the same way, because the stale side file stays.

**Fix.** Fixed in wamove: before every `restore` and `rollback`, and at the end of `build`, wamove adds an empty `-wal` and `-shm` for every WhatsApp database that the backup does not already pair with its own. Restoring them overwrites the stale ones. With an older version, add them to `ios/patched/` by hand with `Backup.seal_databases()` and restore again. No reinstall is needed.

**What does not help.** Changing the chat database: the crash looks like a problem with `ChatStorage.sqlite`, but it is not. Replacing it, rebuilding it, or giving it the fresh install's Core Data store identity all crashed the same way, because the damaged database was a different one. Read the iPhone's log before changing anything.

**How to read the iPhone's log.** Start this, then open WhatsApp once; WhatsApp's own failure messages appear in the file:

```sh
pymobiledevice3 syslog live -pn WhatsApp -o whatsapp-syslog.txt > /dev/null
grep -i "corrupted\|fatal" whatsapp-syslog.txt
```

**How to read the crash reports.** With the iPhone plugged in:

```python
import asyncio
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.crash_reports import CrashReportsManager

async def main():
    reports = CrashReportsManager(await create_using_usbmux())
    names = [n for n in await reports.ls("/", depth=3) if "WhatsApp" in n]
    print(names)
    await reports.pull("crash-reports", names[-1])

asyncio.run(main())
```

Each `.ips` file is a JSON header line followed by JSON. The `asi` field and the frames of the thread marked `triggered` show why it stopped. WhatsApp's own symbols are stripped, so the names next to its frames are only the nearest exported ones.

## Chats are slow for hours after a restore

**Symptoms.** WhatsApp opens and everything is there, but scrolling and opening chats are slow, and searching old messages misses results.

**Cause.** The restore does not include an up-to-date search index (`fts/ChatSearchV5f.sqlite`). WhatsApp indexes the history in the background after the restore. With about 750,000 text messages, one snapshot about 1.75 hours after a restore showed 147,253 of them indexed. WhatsApp also adds an index of its own to the message database on first launch (`WhatsApp_WAMessage_customIndex_1`), once.

**Fix.** Wait. Keep WhatsApp open with the iPhone plugged in, on Wi-Fi, with auto-lock off, for example overnight. iOS mostly lets WhatsApp index while it is open.

**How to check.** In a fresh iPhone backup, compare `SELECT count(*) FROM docs_content` in `fts/ChatSearchV5f.sqlite` with the number of messages that have text in `ChatStorage.sqlite`.

## The restore is refused because of Find My

**Symptoms.** `wamove restore` stops with "turn off Find My on the iPhone first".

**Cause.** iOS refuses restores while Find My is on. It can switch itself back on after reinstalling WhatsApp or going through the iPhone's setup screens.

**Fix.** Turn it off again (Settings → your name → Find My → Find My iPhone) right before every restore, and back on afterwards.

## An iPhone backup is incomplete

**Symptoms.** A script reading the backup fails with "ChatStorage.sqlite is listed in the backup but its data is missing".

**Cause.** The backup was interrupted, for example while the iPhone waited for its passcode. `Status.plist` can still say `finished` when the folder was seeded from an older backup, so it proves nothing.

**Fix.** Take the backup again, with the iPhone unlocked, and enter the passcode when asked. Before using a backup, read `ChatStorage.sqlite` from it and run `PRAGMA integrity_check`.

## Documents show as "Untitled" under Media

**Symptoms.** Imported PDFs and other files appear in the chat's Media tab as "Untitled" items that cannot be opened or previewed there, and Docs does not list them. Documents sent from the iPhone itself look fine.

**Cause.** WhatsApp shows a document's name from the message text (`ZTEXT`), keeps the file name in the media item's `ZAUTHORNAME`, and lists documents under the media section `doc-YYYY-MM`. Earlier versions of wamove left the text empty, put the file name in `ZTITLE` (where a caption belongs) and gave documents the plain `YYYY-MM` section of photos and videos.

**Fix.** Fixed in wamove. This applies to every file sent as a document, not only PDFs.

## The Links tab is empty

**Symptoms.** Links in imported messages are tappable in the chat, but the chat's Links tab says there are none.

**Cause.** The Links tab does not search messages. It reads `ZWAMESSAGEDATAITEM`, which gets a row for every link when a message is sent: the message, its date, the chat as `p` plus its row number, the link in `ZCONTENT1` and as written in `ZMATCHEDTEXT`, and the month as section. Such a message also carries `ZFLAGS` bit `0x8000`. Imported messages had neither.

**Fix.** Fixed in wamove: every link in an imported text message gets that row and the flag.

## Voice notes appear under Media

**Symptoms.** Voice notes and audio files show up in the Media tab as items that cannot be opened there.

**Cause.** WhatsApp gives voice notes and audio no media section; earlier versions of wamove gave them one. WhatsApp also marks a recorded voice note with `ZMEDIAORIGIN` 1.

**Fix.** Fixed in wamove. Contact cards are now also written as WhatsApp writes them: the name only in `ZVCARDNAME`, and the number of contacts in `ZMOVIEDURATION`.

## Videos and GIFs have no thumbnails

**Symptoms.** Imported videos and GIFs show as grey or black boxes until they are opened. Photos have thumbnails.

**Cause.** wamove made video thumbnails with FFmpeg only and skipped them silently when it was not installed.

**Fix.** Install FFmpeg (`brew install ffmpeg`). Without it, wamove now takes the first frame from macOS Quick Look.

## Group senders show as phone numbers

**Symptoms.** In groups, messages from people who are not in the iPhone's contacts show a phone number instead of "~ Name".

**Cause.** WhatsApp shows the name people chose for themselves, which it keeps in `ZWAPROFILEPUSHNAME` and learns from new messages. The Android backup does not contain these names: `lid_display_name` in `msgstore.db` only holds masked numbers such as "+49∙∙∙∙∙∙∙∙34", and Android keeps the real names in `wa.db`, which is not part of WhatsApp's backup.

**Fix.** None from the backup. Once someone writes again, WhatsApp learns their name and shows it on their older messages too.

## A build takes a long time

**Symptoms.** A large build takes 20 minutes or more while the Mac's CPU monitor shows almost nothing in use.

**Cause.** Earlier versions hashed, made thumbnails and copied media one file at a time, on one core.

**Fix.** wamove now does that on all cores; a build of about 833,000 messages and 79,000 media files went from about 20 minutes to under 6. Set `WAMOVE_JOBS` to limit the number of threads. Writing the messages themselves stays on one core, because SQLite takes one writer at a time.

## Replies do not show the message they quote

**Symptoms.** Imported replies appear as plain messages, without the quoted message above them.

**Cause.** WhatsApp keeps a reply's quote in the metadata of the reply's media item: the quoted message's ID, its sender and a copy of the quoted content. Earlier versions of wamove did not write it.

**Fix.** Fixed in wamove for replies quoting text, photos, stickers, videos, GIFs, voice notes, audio, documents, locations and contact cards, written the way WhatsApp writes its own replies to imported messages. Quotes of view-once media, albums and polls are left out.

## Videos or photos I deleted on Android appear but do not play

**Symptoms.** Some media messages show on the iPhone as a video or photo that cannot be opened, for example ones whose files you deleted on Android to free up space.

**Cause.** Deleting a file on Android, in WhatsApp's storage manager or the gallery, keeps the message and shows a placeholder. wamove moves every message, so the placeholder comes across without a file. Media never downloaded on Android looks the same.

**Fix.** None needed: this matches the Android state. Delete those messages on the iPhone if you do not want them.

## WhatsApp is larger on the iPhone than on Android

**Symptoms.** WhatsApp uses a few GB more on the iPhone than the media folder did on Android. In our case 26 GB against 22 GB.

**Cause.** Android stores a forwarded photo or video once, even when several messages or chats contain it; the import writes one copy per message. Our history had 5,695 such files, adding 4.2 GB. Thumbnails and databases add about half a GB. Note also that `du -h` on a Mac shows binary units (21 GiB is about 22.5 GB), while the iPhone shows decimal GB.

**Fix.** None needed: every message shows its media once, as on Android.

## Things that cannot be recovered

- **HD videos never downloaded on Android:** they have no file, so they cannot be moved. In our case that was 91 of 185 HD videos.
- **Media missing on Android:** files listed in the database but absent from the phone's `Media` folder, including files you deleted there, stay missing and show as placeholders. `wamove build` reports how many.
- **Messages that only reached the iPhone** after a migration are lost if you migrate again from Android. Snapshot the iPhone first if you want to keep them for reference.

## Working with logs

`wamove` buffers its output when it is not writing to a terminal. Set `PYTHONUNBUFFERED=1` when sending it to a log file, or the log stays empty until the command ends.
