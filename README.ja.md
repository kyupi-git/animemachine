[中文](README.md) | [English](README.en.md) | [日本語](README.ja.md)

# AnimeMachine

AnimeMachine は、中国語・英語・日本語の UI に対応したアニメライブラリ管理ツールです。作品情報、メディアファイル、購読の進捗を統合し、作品検索、新作の購読、コレクション管理、シリーズの関係確認、再生機能を提供します。Windows、Linux、macOS、Docker で利用できます。

[ユーザーマニュアル](docs/manual/ja/index.md) · [導入ガイド](docs/guide.ja.md#start) · [困ったときは](docs/manual/ja/troubleshooting.md)。起動後は画面上部の **マニュアル** から、画像付きの手順をオフラインでも確認できます。

| 新作レーダーと一括続き再生 | 作品関連図（新旧作品のつながり） |
| :---: | :---: |
| ![新作レーダー：購読を管理し、未視聴の新着エピソードを連続再生](docs/images/demo_radar.gif) | ![作品関連図：前作・続編・番外編のつながりを確認](docs/images/demo_relationship.gif) |

## 主な機能

- **新作の購読**：新作レーダーで放送開始日と話数を確認し、シーズンのリソースを検索します。リリースグループを選んで Ani-RSS に購読を追加できます。
- **コレクション管理**：既存メディアを識別し、同じ作品の版を比較できます。作品ごとにファイルの整理をプレビューし、不足分の取得も計画できます。
- **作品検索**：年代、形式、制作会社、テーマ、所蔵状況で絞り込み、中国語・英語・日本語の作品名で検索できます。
- **シリーズの関係確認**：作品関係図で前作、続編、劇場版、番外編を確認できます。
- **再生と字幕**：VLC、PotPlayer などに再生リストを渡し、アカウントごとの視聴記録から今シーズンの TV 作品をまとめて再生できます。PotPlayer では再生位置の記録と自動再開に対応し、外部字幕も管理できます。
- **サービス接続**：既存の qBittorrent、Ani-RSS、NAS のメディアフォルダーを接続できます。中国語・英語・日本語の表示と、ライト・ダークテーマに対応しています。

![新作レーダー：シーズンの更新、購読管理、まとめて続き再生](docs/images/release-radar.ja.png)

## 今週の新着話をまとめて再生

新作レーダーの **まとめて続きを再生** から、登録中で新着の未視聴話がある TV アニメを選び、作品ごとの再生話数の範囲と順番を変更できます。既定では未完了の話から最新の再生可能な話までを収録します。PotPlayer 拡張を導入すると、保存した再生位置からも再開できます。

![PotPlayer での実際の再生画面。サイドバーに複数の新作が並びます](docs/images/potplayer-weekly.ja.png)

視聴記録は作品詳細とレーダーで共有し、必要に応じて修正できます。手順は[まとめ再生とプレーヤーの使い方](docs/guide.ja.md#daily-use)を参照してください。

## 手持ちのコレクションを整理

**設定 → 一般 → ライブラリ**で既存ファイルをスキャンします。作品の紐付けや話数、版を確認し、移動やコピーが必要なファイルは **ファイルとフォルダーを整理** で保存先をプレビューできます。手順は[日常管理](docs/manual/ja/manage.md)を参照してください。

## シリーズのつながりを確認

作品カードの **作品関連図** から、前作、続編、劇場版、番外編のつながりを確認できます。開くと選択した作品の位置が表示され、図中のタイトルをクリックすると詳細を確認できます。

![関連作品を全画面で表示する作品関連図](docs/images/relationship-graph.ja.png)

関係の種類ごとに表示を切り替えられます。全画面表示や PNG・SVG での保存にも対応しています。操作は[シリーズ作品の関連図](docs/manual/ja/collections.md)を参照してください。

## クイックスタート

お使いの機器に合わせて起動方法を選んでください。詳しい手順は[導入・利用ガイド](docs/guide.ja.md#start)にあります。

| 利用する環境 | 起動方法 |
| --- | --- |
| Windows 10 / 11 | [Releases](https://github.com/kyupi-git/animemachine/releases/latest) から Windows 用 ZIP をダウンロードし、展開して `AnimeMachine.cmd` をダブルクリックします。Python は同梱されています。 |
| Linux | Python 3.11 以降をインストールし、対応する Linux 用パッケージを展開して `./AnimeMachine-Linux.sh` を実行します。 |
| macOS | Python 3.11 以降をインストールし、対応する macOS 用パッケージを展開して `AnimeMachine-macOS.command` を開きます。 |
| NAS / Docker | [フル構成の compose.yaml](https://github.com/kyupi-git/animemachine/releases/latest/download/compose.yaml) を保存し、そのディレクトリで `docker compose up -d` を実行します。構成の選択と手順は[Compose 導入ガイド](deploy/compose/README.ja.md)を参照してください。 |

既定の `compose.yaml` は Releases の添付ファイルと各配布パッケージの直下にあります。このファイル一つでフル構成を導入できます。

起動後は **<http://localhost:8787>** を開きます。別の機器から使う場合は、`localhost` を AnimeMachine が動いているパソコンや NAS のアドレスに置き換えてください。初回のアカウントと自動生成されたパスワードは、起動ウィンドウまたはコンテナのログに表示されます。

初回起動では今期の作品を先に準備し、資料が揃うと配布パッケージに同梱したカバーを表示します。残りの資料と画像はバックグラウンドで補完します。更新時は既存の作品データと画像キャッシュを引き継ぎます。

```mermaid
flowchart TB
    A[起動してログイン] --> B[メディアフォルダーを設定]
    B --> C[作品を探す]
    C --> D[再生 / 購読を追加]
```

## ドキュメント

| 内容 | 参照先 |
| --- | --- |
| 導入、ログイン、初期設定 | [導入・利用ガイド](docs/guide.ja.md#start) |
| 新作を追う、不足分を補う、関係図を見る、再生する | [日常の使い方](docs/guide.ja.md#daily-use) |
| ダウンローダー、Ani-RSS、既存のメディアを接続する | [接続とフォルダー](docs/guide.ja.md#connections) |
| 更新、バックアップ、問題の解決 | [更新とバックアップ](docs/guide.ja.md#maintenance) · [よくある質問](docs/guide.ja.md#help) |
| コンポーネントとフォルダー構成を知る | [アーキテクチャ](docs/architecture.ja.md) |
| 環境変数、ネットワーク設定、開発ツールを調べる | [設定・技術リファレンス](docs/reference.ja.md) |

[更新履歴](CHANGELOG.ja.md) · [開発への参加](CONTRIBUTING.md)

AnimeMachine のライセンスは [AGPL-3.0-only](LICENSE) です。作品データは [Bangumi Archive](https://github.com/bangumi/Archive)、購読機能の連携先は [Ani-RSS](https://github.com/wushuo894/ani-rss) です。各コンポーネントとデータの出典は [THIRD-PARTY.md](THIRD-PARTY.md) に記載しています。
