[中文](README.md) | [English](README.en.md) | [日本語](README.ja.md)

# AnimeMachine

AnimeMachine is an anime library manager with Chinese, English, and Japanese interfaces. It combines title metadata, media files, and subscription progress, with support for search, seasonal subscriptions, collection management, series relationships, and playback. It runs on Windows, Linux, macOS, and Docker.

[User manual](docs/manual/en/index.md) · [Quick setup](docs/guide.en.md#start) · [Troubleshooting](docs/manual/en/troubleshooting.md). After starting the app, choose **Manual** at the top of the page to read the illustrated steps offline.

| Release radar and catch-up playback | Relationship graph (past and current titles) |
| :---: | :---: |
| ![Release radar: manage subscriptions and play pending episodes](docs/images/demo_radar.gif) | ![Relationship graph: explore prequels, sequels and side stories](docs/images/demo_relationship.gif) |

## Features

- **Seasonal subscriptions**: view premiere dates and episode progress in Release radar, search seasonal resources, and select a release group for an Ani-RSS subscription.
- **Collection management**: identify existing media, compare editions of the same title, preview file organization, and plan downloads to fill gaps.
- **Title search**: filter by year, format, studio, theme, or collection status, and search by Chinese, English, or Japanese names.
- **Series relationships**: view prequels, sequels, movies, and side stories in the relationship graph.
- **Playback and subtitles**: send playlists to VLC, PotPlayer, or another player, keep episode records per account, and continue this season’s TV titles together. PotPlayer can save playback positions and resume automatically. External subtitles are supported.
- **Service connections**: connect existing qBittorrent, Ani-RSS, or NAS media folders. The interface supports Chinese, English, Japanese, and light or dark themes.

![Release radar: seasonal updates, subscriptions, and continue watching](docs/images/release-radar.en.png)

## Watch this week's episodes in one playlist

Click **Continue watching** in Release radar to select subscribed TV titles with new episodes to watch, adjust each title’s episode range, and reorder them. By default, each title starts with its next unfinished episode and continues to the latest playable episode. With the PotPlayer extension installed, playback also resumes from the saved position.

![Actual playback in PotPlayer, with several seasonal titles in the playlist sidebar](docs/images/potplayer-weekly.en.png)

Title details and the radar share your viewing records, which you can correct at any time. See [Continue watching and playback](docs/guide.en.md#daily-use) for the steps.

## Organize an existing collection

Open **Settings → General → Library** to scan existing files. Use **Review matches and editions** to check title matches, episode numbers, and editions. **Organize folders** previews where each file will go before you move or copy it. See [Daily management](docs/manual/en/manage.md#organize-local-folders) for the steps.

## Explore a series

Click **Relationship graph** on a title card to see how its prequels, sequels, movies and side stories connect. The graph opens at the selected title; click any title in the graph to view its details.

![Full-screen graph of related titles](docs/images/relationship-graph.en.png)

Toggle relationship types, switch to full screen, or export a PNG or SVG. See [Series relationships](docs/manual/en/collections.md) for the steps.

## Quick start

Select a launch method for your device. Detailed steps are in the [setup and usage guide](docs/guide.en.md#start).

| Platform | Launch method |
| --- | --- |
| Windows 10 / 11 | Download the Windows ZIP from [Releases](https://github.com/kyupi-git/animemachine/releases/latest), extract it, and double-click `AnimeMachine.cmd`. Python is included. |
| Linux | Install Python 3.11 or later, download and extract the matching Linux release, then run `./AnimeMachine-Linux.sh`. |
| macOS | Install Python 3.11 or later, download and extract the matching macOS release, then open `AnimeMachine-macOS.command`. |
| NAS / Docker | Download the [full-stack compose.yaml](https://github.com/kyupi-git/animemachine/releases/latest/download/compose.yaml) and run `docker compose up -d` in its directory. For the steps and alternative setups, see the [Compose setup guide](deploy/compose/README.en.md). |

The default `compose.yaml` is attached to Releases and included at the root of each release package. Download this single file to deploy the full stack.

After launch, open **<http://localhost:8787>**. From another device, replace `localhost` with the address of the computer or NAS running AnimeMachine. Your initial account and randomly generated password appear in the launch window or container logs.

Startup prepares seasonal titles first, then displays the seasonal covers included in the release. Remaining metadata and images load in the background. Upgrades keep your existing catalog and image cache.

```mermaid
flowchart TB
    A[Launch and sign in] --> B[Set media folders]
    B --> C[Find a title]
    C --> D[Play media / Add a subscription]
```

## Documentation

| Topic | Document |
| --- | --- |
| Installation, sign-in, and initial setup | [Setup and usage guide](docs/guide.en.md#start) |
| Follow new anime, fill gaps, explore relationships, or play media | [Everyday use](docs/guide.en.md#daily-use) |
| Connect a downloader, Ani-RSS, or an existing media library | [Connections and folders](docs/guide.en.md#connections) |
| Update, back up, or solve a problem | [Updates and backups](docs/guide.en.md#maintenance) · [Common questions](docs/guide.en.md#help) |
| Understand the components and folder layout | [Architecture](docs/architecture.en.md) |
| Look up environment variables, network options, or development tools | [Configuration and technical reference](docs/reference.en.md) |

[Changelog](CHANGELOG.en.md) · [Contributing](CONTRIBUTING.md)

AnimeMachine is licensed under [AGPL-3.0-only](LICENSE). Title metadata comes from [Bangumi Archive](https://github.com/bangumi/Archive); subscriptions connect through [Ani-RSS](https://github.com/wushuo894/ani-rss). See [THIRD-PARTY.md](THIRD-PARTY.md) for component and data credits.
