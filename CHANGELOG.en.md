[中文](CHANGELOG.md) | [English](CHANGELOG.en.md) | [日本語](CHANGELOG.ja.md)
[README](README.en.md) | [Setup and Usage Guide](docs/guide.en.md) | [Architecture](docs/architecture.en.md) | [Changelog](CHANGELOG.en.md)

# Changelog

Changes affecting everyday use, with the newest release first.

## 0.6.0

0.6.0 adds tools for organizing local collections and comparing editions, expands playback for long-running series, and improves release checks, subscriptions, and downloads.

### Added and improved

- Added folder organization to preview and move, copy, merge, or split existing files by title, with matching external subtitles included.
- Added organization history to review changes, resume interrupted operations, and undo eligible moves.
- Added edition comparison for episode coverage, video specs, size, and exclusive content, with an option to generate an organization preview.
- Added a collection review for unmatched files, episode numbers, and missing episodes, with folder-wide episode corrections and undo.
- Added coordinated folder moves for verified downloader jobs, which update the save location and restore the previous task state when finished.
- Added an optional Long-running series tab in Release Radar, with episode ranges, quick jumps, and catch-up playback.
- Added manual Torrent upload to check a local torrent file against a title and submit it to qBittorrent.
- Added download task status and start controls in title details, with selected batch starts in the task preview.
- Improved release actions with direct subscriptions and single-download submission in title details, plus a file and destination preview for batches.
- Improved collection matching to show scan results in batches and recognize nested folders, episode-range folders, and multiple editions.
- Improved ongoing release checks based on actual update times, with follow-up checks for delays, selected groups, and extra episodes at the end of a season.
- Improved collection and film release checks based on release dates and resource type. Background tasks shows the next scheduled check.
- Improved collection sleep so the current episode can finish and a download can wake the library for that operation.
- Improved browsing responsiveness on the home page and in Release Radar while the rest of the catalog is prepared in the background.
- Improved Torrent search to show verified results first, add online results as they arrive, and explain preference mismatches before a one-time selection.

### Fixed

- Fixed episode matching for four-digit and longer numbers and for titles that mix absolute and season episode numbers.
- Fixed media handoff and playback reporting issues during continuous playback.
- Fixed access to credentials and backups in some Windows environments.

## 0.5.2

0.5.2 adds background tasks, media corrections and settings backups, simplifies access to the deployment file, and improves resource selection and browsing.

### Added and improved

- Added a background task view for catalog updates, covers, resource searches and local verification, with supported retries.
- Added manual title matching and episode corrections, with undo to automatic matching. Media files stay in place.
- Added backup and restore for settings, accounts, release tracking and viewing records, with validation and a controlled restart.
- Improved deployment and browsing: releases include the default Compose file; paging, filtering and catch-up playback respond faster, and relationship graphs open at the selected title.

### Fixed

- Fixed inconsistent release-group and variant preferences, and added the Tonight Moon release group.
- Fixed year selection to include December of the previous year through December of the selected year.

## 0.5.1

0.5.1 improves playback from existing collections and adds release tracking, offline updates, and an illustrated manual in three languages.

### Added and improved

- Added release tracking for future series and collection editions, using your selected groups and variants. Series can subscribe automatically; collection releases wait for your confirmation.
- Added password changes for every account in Settings.
- Added offline updates: upload the matching package while keeping settings, catalog data, and viewing history.
- Added an illustrated offline manual covering deployment, subscriptions, playback, and collections in three languages.
- Improved existing collections with ordinary and nested folder detection, DVD/BD and release-group edition selection, and Japanese metadata for Japanese animation.
- Improved release selection and Continue watching: select all groups or individual variants, check the latest 24 episodes of long series, and confirm the newest episode manually or at 90% playback.
- Improved the interface with one tracking entry, path examples and access status, and compact radar entries with full sorting on narrow screens.

### Fixed

- Fixed existing media failing to play, changed library paths not discovering files, and verification finishing too early.
- Fixed stale archive-check progress and historical update failures appearing after redeployment.
- Fixed permission commands, playlists, and paths failing to copy from LAN pages.
- Fixed inconsistent connection addresses, time zones, and source checks in bundled deployments; improved library quiet hours and source switching.

## 0.5.0

0.5.0 speeds up initial title preparation and cover fetching, adds precise release selection and viewing controls, and improves Collector settings, bundled deployment and player actions. Upgrades retain existing catalogs, settings and records.

### Added and improved

- Added season-first initialization: new installations prepare recent titles and begin fetching covers before completing the remaining metadata in the background. Usable data survives interruptions; existing complete catalogs remain available.
- Added verified seasonal covers to releases, ready for use once title metadata is prepared. Existing images stay in place while remaining covers load in the background.
- Added an editable Watched episode column in the radar, shared with viewing records and Continue watching. Date and format now share the Start date column.
- Added a Windows player-permission command that runs directly in cmd, allowing the current site to launch PotPlayer and VLC through Edge or Chrome. Playback controls use a two-row, three-column layout.
- Improved release selection with separate Ani-RSS and Torrent sections. Subtitle-group dropdowns select platforms, subtitles and quality; subscriptions keep using the chosen version. Title details put playback first and merge duplicate folders and playback sources.
- Improved airing-series Torrent matching with season and consecutive-episode checks, omitting wrong seasons, missing episodes and stale versions while preserving completed-title and film backfilling.
- Improved Torrent Collector settings with separate per-work search and pool controls, shared resource preferences, configurable sources, result limits, time limits and automatic collection.
- Improved covers with Ani-RSS and public metadata-cache reuse, isolated connection waits for slow servers, parallel sources, and priority for the first screen and nearby pages, preserving original image quality.
- Improved bundled first-run settings with separate generated passwords, download-queue tuning and fewer file moves after completion. Existing external services keep their settings.

### Fixed

- Fixed brief radar table jumps during background refresh; existing content stays visible until new data is ready.
- Fixed repeated card flicker while covers load and repeated downloader errors before a downloader has been configured.
- Fixed title details failing while the full catalog is published; improved database access in paths with special characters and read-only recognition of existing collection folders.
- Fixed bundled Ani-RSS and qBittorrent interfaces being inaccessible over the LAN by default, and aligned deployment instructions and component documentation across three languages.
- Fixed known security issues in image-processing and certificate dependencies, and updated development-check dependencies.

## 0.4.1

0.4.1 adds hidden titles and restoration, simplifies the bundled deployment, and improves source selection, resource search, and activity records. Existing subscriptions, media, and viewing records are retained.

### Added and improved

- Added title selection and drag-to-reorder in Continue watching: nothing is selected by default, and only checked titles play in list order; mouse, touch, and keyboard reordering are supported.
- Added account-scoped hidden titles: remove titles from default lists and new Continue watching playlists, find them by title search, and restore them from the radar.
- Added automatic network source selection for the bundled stack, preferring official sources, validating alternatives, and migrating existing public RSS feed URLs.
- Improved deployment and layout: AnimeMachine initializes managed services automatically; each Compose setup works from one file. A default full stack, platform-specific launchers, and separate advanced collector and maintenance tools clarify the entry points.
- Improved history and logs with search, warning/error filters, explicit folder-creation records, and expandable technical details; removed the select-page checkbox.

### Fixed

- Fixed the unclear path from Torrent search to release selection: show release names, move to the candidates, and guide users through a download plan for the current title.
- Fixed cleanup tools potentially traversing media and download directories; cleanup now covers only application caches and build files.
- Fixed download-link and subtitle-write validation, tightened service configuration permissions, prevented connection tests from reusing saved keys at a new address, and stopped repeating initial passwords on restart.

## 0.4.0

0.4.0 adds Continue watching and per-title Torrent search, with faster startup and details, refined folder naming, and clearer maintenance actions. Existing settings, media, and cover caches carry over when you upgrade.

### Added and improved

- Added one-click catch-up: combine this season's subscribed TV titles and TV titles with media into one playlist, starting with each title's last played episode and continuing to its latest playable episode.
- Added viewing records: title details and the radar share account-based records, with starting-episode correction, reset, undo, and a 64-bit PotPlayer extension that automatically saves playback positions after installation and resumes five seconds earlier. Copied and downloaded playlists retain title and episode names. Playback also works without the extension.
- Added per-title Torrent search: with qBittorrent configured, search for Torrents from title details, follow progress, and use the existing release selection, plan preview, and download confirmation flow.
- Improved loading and layout: skip repeated full-catalog index calculations and display title details before loading playback files, filter by season before classifying titles, prefetch pages and seasons, display works independently of search status, avoid rebuilding resource preferences on display-language changes, and show loading feedback; align card tops and bottoms, hide “Not started,” highlight unwatched episodes per account, add row-height radar covers, align controls, refine narrow layouts, and replace the home icon.
- Improved folder maintenance: add a read-only change preview, standardize punctuation in new folder titles, use available Japanese edition titles, and place explicitly linked companion shorts under their main titles.
- Improved documentation: add illustrated connection, subscription, playback, and viewing-record steps in three languages, with actual multi-title playback on the project home page.

### Fixed

- Fixed subscription folder creation being labeled as a move in history.
- Fixed scanning one Torrent folder incorrectly marking resources in other folders as missing.
- Fixed missed releases caused by Mikan search changes and Chinese brackets, added trusted alternate sources, and prevented background metadata repair and repeated relation calculations from delaying resource mapping.
- Fixed titles remaining in the downloading state after a qBittorrent task was removed, preventing another release from being selected; known media and submitted download records are retained across rescans and restarts.
- Fixed initial catalog publication failing on an open database or mixing old and new data.
- Fixed stale search and playback results reopening closed views or launching an earlier request. Prevent duplicate playback requests, reject malformed request bodies, disable stale subtitle selections during searches, and allow settings to save while quiet hours are off.
- Fixed whole-episode playback labels failing on Python 3.11.

## 0.3.4

0.3.4 improves update ordering, adds local library quiet hours and Ani-RSS subscription controls, and retains existing settings, media, and cover caches when upgrading.

### Added and improved

- Improved New Episode Follow-up and Release radar: titles are grouped by media type, aired titles show recent activity first, and upcoming titles follow their expected premiere dates. Subscription time also contributes to activity ordering.
- Improved local library controls: daily quiet hours can cross midnight. Library access pauses while cached status stays visible; Ani-RSS and external libraries at other paths continue running.
- Improved Ani-RSS subscription management: pause, resume, unsubscribe, or delete a subscription with its files from the subscription status menu. Keeping files and deleting them have separate confirmation messages.
- Improved resource selection: manually use Ani-RSS or local Torrent resources excluded by your preferences. Exclusion reasons and download confirmation remain visible, and the override applies only to that selection. Subscription and download actions use distinct labels, and home filters take less space.
- Improved console output: startup information, task results, and errors remain visible; progress is consolidated and repeated warnings are rate-limited. Detailed timings can be enabled when needed.

### Fixed

- Fixed repeated write probes during storage status polling. Storage checks now use read-only permission queries. Unchanged settings and image progress are no longer rewritten.
- Fixed resource cache identity compatibility by merging duplicate resources under stable title identifiers. Interrupted season searches can resume without repeatedly showing a historical failure.
- Fixed subtitle releases incorrectly appearing unavailable. Common language tags are recognized, cached eligibility is recalculated from release titles, and language mismatches are distinguished from disabled subgroups.

## 0.3.3

0.3.3 expands film release information in Release radar, fixes Archive version checks, application update checks, and season resource searches, and improves diagnostic loading. Existing settings, media, and cover caches carry over when you upgrade.

### Added and improved

- Improved Release radar: newer premieres appear first, with the latest episode update breaking same-day ties. Searches also check films that premiered within the past year; when no BD date is available, the earliest resource publication determines the season. BD and resource dates are labeled separately.
- Improved diagnostic loading: local runtime status appears first, with each result displayed independently and a message when a request times out.

### Fixed

- Fixed unnecessary Archive downloads and Catalog rebuilds by checking versions before downloading and skipping stale mirror manifests.
- Fixed update checks getting stuck when all sources are in cooldown; manual checks can retry immediately.
- Fixed identifier conflicts caused by duplicate resources and shared URLs; searches continue after an individual title fails and report the correct failure count.

## 0.3.2

0.3.2 improves Ani-RSS matching and synchronization, Release radar, and subscription feedback. Existing settings, media, and cover caches carry over when you upgrade.

### Added and improved

- Improved Release radar: show a whole season on one page, with title counts in the season tabs, Ani-RSS state synchronization, search progress, and retries for unfinished titles.
- Improved layout and feedback: unified action icons and more compact cards, details, and settings; subscriptions respond immediately, and scheduled update checks are enabled by default.
- Improved local library management: create placeholder folders for subscribed titles in one click, reuse existing folders, and resume after interruption; verification shows progress and assesses completeness against current files.

### Fixed

- Fixed missing resources for some sequels by reusing known release pages and checking title identifiers. Subscription refreshes now fetch media only for the affected title.
- Fixed overwritten cover candidates, enlarged thumbnails, and missing detail covers. Ani-RSS originals are reused without recompression, old thumbnail caches upgrade automatically, and Archive updates preserve existing images.

## 0.3.1

0.3.1 improves Release radar, subscription progress, and title cards, with updated Archive checks and reorganized multilingual documentation. Existing settings and collections carry over when you upgrade.

### Added and improved

- Improved Release radar: added premiere dates, season-wide resource searches, and column sorting across the whole season; latest episode counts prioritize Ani-RSS records.
- Improved title cards and subscriptions: combined status rows and added episode update times and counts; new subscriptions refresh progress and move to the front in “New Episode Follow-up” and “Random”, within the current filters.
- Improved Archive updates: check every Thursday at 02:12 UTC+8, with one retry 24 hours later if no new archive is found or the check fails, then resume the weekly schedule.
- Improved setup and usage guidance: reorganized all three documentation languages, added folder diagrams, and completed release attachments; initial Catalog builds show download, parsing, and database progress.

### Fixed

- Fixed card flickering during background refresh and dialog interactions, and display issues with mobile relationship graphs and popovers.
- Fixed season episode numbers, resource dates and sizes, and subtitle playback for external read-only media.

## 0.3.0

0.3.0 adds Release radar and improves episode progress, work details, and memory use. Existing Catalogs, media directories, and 0.2.x configuration remain compatible; required fields migrate automatically without rebuilding the Catalog or moving media.

### Added and improved

- Added Release radar with paginated previous/current/next seasons and automatic rollover seven days before each quarter; it shows localized titles, media type, latest/total episodes, subscription state, and update time, with unread highlights and direct subscription.
- Improved release discovery: films can appear in the season of their theatrical, streaming, or BD/Blu-ray release; serials use confirmed episode advances, including updates found by resource scans for unsubscribed works.
- Improved episode progress: details and radar share work-local numbering, convert cumulative series numbers when supported by clear evidence, and prioritize the known total for the current work.
- Improved work details: library inventory and playback sources are separate, duplicate media entries are reduced, subtitle search has one entry point, and Ani-RSS subscriptions remain manageable before media arrives or while paused.
- Improved defaults: all three availability options are selected initially and after reset, including compatibility with the legacy `available` default; M3U playback stays enabled without a redundant master switch.
- Reduced memory during initial Catalog builds and periodic scans through compact Archive data, lazy title indexes, bounded parsing caches, streamed Torrent rows, and reliable connection cleanup on errors.

### Fixed

- Fixed false episode announcements after redownloading, episode-counter rollback and recovery, or download-clock rollback; stale follow-up evidence is disabled during disconnection and restored after reconnection.
- Fixed progress leaking between works sharing a physical directory, and stale episode, download-time, or media evidence after subscription deletion or remapping.
- Fixed required user-creation fields blocking unrelated settings, failed saves changing runtime configuration early, and additional media libraries being lost on save.
- Fixed stale responses overriding newer detail or playback-source selections, and recent radar read history being evicted incorrectly when its limit is reached.
- Fixed expanded title search bypassing radar filters or region permissions and malformed release dates being accepted; strengthened publication checks to exclude configuration backups.

## 0.2.1

0.2.1 focuses on delivery stability for Ani-RSS coordination, multilingual titles, and image recovery. It remains compatible with 0.2.0 configuration and Catalog data, so no Catalog rebuild or media-directory migration is required.

### Added and improved

- Improved multilingual titles: cards, filters, details, and relationship graphs follow the UI language; missing English titles display the original title without storing it as English.
- Improved Ani-RSS synchronization: subscriptions, playable media, resources, and covers fail independently; incomplete synchronization becomes eligible for a compensating retry within at most five minutes; API outages hide stale remote sources while the local library, Torrent flow, and independently mounted read-only media continue.
- Improved Ani-RSS network recovery: synchronization follows the effective proxy-route generation; proxy or `NO_PROXY` changes retire old snapshots until immediate revalidation succeeds.
- Improved Ani-RSS image coordination: remote covers are content-validated; endpoint failures quickly use AnimeMachine sources, and recovery clears stale `no_cover` state.
- Improved Ani-RSS resource discovery: recent works lead a rolling 24-month scan; failures retry soon, and unfinished passes make the next scan skip instead of run concurrently.
- Clarified Ani-RSS resource-routing modes: Manual stops background resource discovery and planning only; connected subscriptions and API-playable media still refresh on the sync interval and resume normally after recovery.
- Improved zero-configuration first deployment: local launchers and all four Compose layouts listen on `0.0.0.0:8787` by default; remotely reachable deployments enable authentication and persist/reprint automatically generated bootstrap administrator credentials; `.env` is optional overrides only; `04-full-stack/compose.yaml` embeds Collector and can be copied alone into an empty directory; managed qBittorrent/Ani-RSS secrets are generated once and reused, empty media mounts are prepared before dropping service privileges, and the full stack shares `/Media` for Ani-RSS final downloads/qBittorrent visibility/AnimeMachine playback while keeping incomplete data under `/downloads/incomplete`.

### Fixed

- Fixed malformed or truncated Ani-RSS responses being treated as empty results; invalid subscription, playlist, or resource payloads now retain the latest valid snapshot.
- Fixed late resource writes after Ani-RSS endpoint, API-key, or proxy-route changes; source-generation changes invalidate old caches and make discovery due again.
- Fixed localhost/LAN Ani-RSS cover cooldowns being cleared by unrelated proxy changes; direct local cooldowns now ignore proxy churn while remote endpoints still revalidate after an actual route change.
- Fixed clock rollback or abnormal future timestamps delaying image negative-cache recovery, resource rechecks, and external read-only media scans.
- Fixed Ani-RSS on-demand connection failures interrupting local candidate planning; AnimeMachine candidates remain usable when the optional service fails.
- Fixed local launchers still using loopback/port 8877 instead of the canonical 8787 endpoint, the legacy `serve/demo` entry point retaining loopback binding/the old 8765 default, and Compose layouts failing to start directly when `.env`, directory overrides, or pre-filled managed-service secrets were absent; managed Compose now also waits for credential bootstrap completion to remove the first-start race with empty configuration directories, and the zero-configuration Docker Ani-RSS state-sync default now matches the application/documented 30-minute default; the Windows launcher also probes an already-running instance through the effective bind address, including IPv6.
- Fixed subtitle search reading an obsolete Catalog field and raising SQL errors, and removed inactive MyAnimeList fallback claims from configuration and About.

## 0.2.0

0.2.0 completed the runtime integration of Ani-RSS and upgraded networking, background tasks, and application maintenance. Torrent, local media, and the existing image sources remain independent fallback paths; upgrades from older releases do not require rebuilding the Catalog or moving media directories.

### Added and improved

- Added unified Ani-RSS synchronization for subscriptions, playable media, episode counts, covers, and resource state, while retaining the latest valid snapshot when an individual part fails.
- Added Ani-RSS remote playback relay, allowing complete M3U generation without mounting its media directory, with byte ranges, seeking, and short-interruption resume.
- Added online application updates: portable builds support verification, health checks, and rollback, while Docker supports application-layer updates without mounting the Docker socket.
- Added system health and network diagnostics covering network, storage, images, playback, qBittorrent, and Ani-RSS, with health learning separated by network route.
- Added resource-region filters for China, Japan, Korea, the United States, Europe, and other regions.
- Improved image loading and resource warm-up with browse-priority batches and adaptive background cost based on foreground activity, system load, and network state.
- Improved source and library-state handling across Torrent, Ani-RSS, local, and external read-only media for filtering, display, playback, and health decisions.
- Improved credential management: Web-saved service credentials use permission-restricted storage and transactional configuration writes, while deployment secrets retain highest priority.
- Improved metadata for non-Japanese animation by preserving the actual original language and refining multilingual aliases, source-work relationships, and studio aggregation.

### Fixed

- Fixed incomplete Ani-RSS responses, individual media-refresh failures, or clock rollback causing subscription state and playable episode counts to stall or be cleared incorrectly.
- Fixed Ani-RSS disconnects, credential changes, or unavailable optional media directories leaving stale resources planned, playback waiting on upstream, or background threads failing.
- Fixed region permissions, source filters, and library state producing inconsistent results across cards, details, and different database call paths.
- Fixed configuration or credentials being partially written after validation failures, and connection tests prematurely saving or clearing newly entered credentials.
- Fixed cross-year winter seasons, future dates, multilingual titles, and abnormal year/month state being parsed incorrectly during filtering or recovery.
- Fixed playback queue cleanup deleting distinct episodes by file size, and resource identification issues caused by duplicate info-hashes, path case, or stale Torrent copies.
- Fixed Compose listen addresses, online-update health probes, and proxy configuration causing unreachable containers or incorrect update rollback.
- Fixed large-download source switching, reuse of damaged temporary files, offline image counting, and Linux/macOS update-package type validation.
