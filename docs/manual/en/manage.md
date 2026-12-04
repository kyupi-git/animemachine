# 8. Daily use

## Find, filter, and hide titles

Switch between cards and a table, and filter by year, type, resource source, or collection status. **Reset all** restores the default filters. A title search can still find titles excluded by defaults or hidden by you.

Set a title to **Hidden** in the radar or details to remove it from default browsing. Its subscription, downloads, and viewing records remain intact.

To restore it, open **Release radar → Hidden titles**, find it, and choose **Show again**.

![Hidden titles: search and restore](../../images/manual/hidden-works.en.png)

## Pause, cancel, or delete a subscription

Use the subscription status menu in the radar or title details:

| Action | Later episodes | Existing files |
| --- | --- | --- |
| Pause subscription | Paused; can resume | Kept |
| Cancel subscription, keep files | Subscription stops | Kept |
| Delete subscription and files | Subscription removed | Deleted as described in the confirmation |
| Hide title | Subscription continues | Kept |

For deletion, check the title and file scope in the confirmation before proceeding.

## Create subscription folders

When the local library is connected and writable, **Folders** in the radar creates placeholder folders for subscribed titles. Existing folders are reused; check the result in History.

## Set library quiet hours

1. Open **Settings → Connections → Local library**.
2. Enable daily quiet hours and set their start and end times.
3. Check the server clock shown on the page, then save.

![Quiet hours: check the runtime device clock](../../images/library-settings.en.png)

Times follow the device running AnimeMachine and can cross midnight. Local scans, organization and new playback pause; the current episode can finish, with a waiting status shown in Settings. Ani-RSS and media sources at other paths continue independently.

This setting controls AnimeMachine's access. Other applications may still use the disk; physical disk sleep also depends on the NAS and those services.

## Read History and Logs

**Settings → History** lists completed organization, folder, and download operations. **Settings → Logs** shows runtime messages. Filter to warnings and errors, then search by title or keyword.

![History: find an operation and its result](../../images/manual/history.en.png)

## Correct media matches

**Settings → General → Review matches and editions** gathers unidentified files, episode numbers, completeness checks and multiple editions. Choose a category and select **Review** to open the relevant controls.

If files appear under the wrong title or have incorrect episode numbers, open **Settings → General → Review matches and editions → Correct media matches**:

1. Search by folder or filename. Choose **All files** to change an existing match.
2. Find and select the correct title, select the files, and check or edit their episode numbers.
3. Click **Save matches**, then check the playlist in title details.

Only identification records change; files remain in place. To undo a correction, select the corrected files and click **Use automatic matching**.

For a folder-wide numbering offset, choose **Adjust episode numbers** beside the folder and enter the original and new starting numbers. Changing 1 to 101 maps episodes 1–100 to 101–200. Preview before saving; unnumbered files keep their records. **Episode correction history** lets you reopen and undo a batch.

## Compare collection editions

Open **Settings → General → Review matches and editions → Compare collection editions** to compare known and unique episodes, formats, sizes and folders for each title.

More complete coverage takes priority, followed by your collection preferences. Complementary editions and unidentified episodes are flagged for review. Use **Organize folders** to arrange any changes after reviewing them; comparison leaves your media in place.

Check the editions to organize and choose **Create organization list** to preview their destinations. Other editions and unselected attachments remain in place; matching sidecar subtitles accompany the selected videos.

## Organize local folders

1. Open **Settings → General → Organize folders** and select the suggestions you want to apply.
2. Or choose **Choose folders or files**, browse the source and destination, select the matching title, and add it to the list. Selecting a title suggests a folder name.
3. Click **Preview selected changes** and check the files and destinations. Choose the copy option first if you want to keep the originals.
4. Apply the preview. Files with the same name but different contents appear as conflicts; adjust the destination and preview again.

Matching sidecar subtitles accompany individual videos. **Organization history** can resume an interrupted operation or restore files that have not changed since organization.

Completed, single-title qBittorrent jobs can be coordinated when their save path and full file list can be verified. The preview identifies these jobs. Eligible Ani-RSS subscriptions also receive the title's updated save path. Jobs pause during organization and return to their previous state after verification. Jobs that cannot be verified keep their paths; use a copy instead.

## Check background tasks

Click **Background tasks** at the top of the page to check cover preparation, catalog updates, resource searches and local verification. Failed tasks show a message; supported tasks offer **Retry** without restarting the app.

Expand **Scheduled resource checks** to see the next check and whether it is waiting for an episode, a release date, a selected group or a connection retry.
