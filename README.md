[中文](README.md) | [English](README.en.md) | [日本語](README.ja.md)

# AnimeMachine

AnimeMachine 是一款支持中、英、日三语界面的动画库管理工具。它整合作品资料、媒体文件与订阅进度，提供作品检索、新番追更、收藏整理、系列关系查询和播放功能，可在 Windows、Linux、macOS 或 Docker 中运行。

[用户手册](docs/manual/zh-Hans/index.md) · [快速部署](docs/guide.md#start) · [常见问题](docs/manual/zh-Hans/troubleshooting.md)。启动后点击页面顶部的 **手册**，可离线查阅图文步骤。

| 新作雷达与一键继续观看 | 作品关系图（关联的新老作品） |
| :---: | :---: |
| ![新作雷达：管理订阅并连续播放待看的新集](docs/images/demo_radar.gif) | ![作品关系图：查看前作、续作与番外](docs/images/demo_relationship.gif) |

## 主要功能

- **新番追更**：通过新作雷达查看开播日期和最新集数，检索季度资源，选择字幕组并添加 Ani-RSS 订阅。
- **收藏管理**：识别已有媒体，比较同一作品的不同版本，预览后按作品整理文件，并按需生成补齐计划。
- **作品检索**：按年代、类型、制作公司、主题和收藏状态筛选，支持中文、英文和日文名称搜索。
- **系列关系**：通过作品关系图查看前作、续作、剧场版和番外。
- **播放与字幕**：选择起始集，向 VLC、PotPlayer 等播放器提供播放列表；按账号记录观看集数，一键继续观看当季 TV；PotPlayer 可记录播放位置并自动续播。支持外置字幕。
- **服务接入**：连接已有的 qBittorrent、Ani-RSS 或 NAS 媒体目录。界面支持中文、英文、日文及明暗主题。

![新作雷达：查看季度更新、管理订阅并继续观看](docs/images/release-radar.png)

## 连续播放本周新集

在新作雷达点击 **一键继续观看**，勾选已订阅且有新集待看的 TV 动画，自行修改各作品的播放集数范围并排序。默认从上次未看完的一集播到最新可用集数；PotPlayer 安装扩展后，还可从上次停止的位置续播。

![PotPlayer 实际播放：侧栏列出多部新作，可连续观看](docs/images/potplayer-weekly.png)

播放记录在作品详情和雷达之间共用，也可以手动修改。操作步骤见[一键继续观看与播放](docs/guide.md#daily-use)。

## 整理已有收藏

在 **设置 → 常规 → 收藏库** 中扫描已有文件。打开 **处理识别与版本**，核对作品、集数和版本；需要调整文件位置时，使用 **整理文件目录** 预览，再确认移动或复制。具体操作见[日常管理](docs/manual/zh-Hans/manage.md#整理文件目录)。

## 查看系列作品关系

点击作品卡片上的 **作品关系图**，查看前作、续作、剧场版和番外之间的联系。打开后会定位到当前作品，点击图中标题可查看详情。

![作品关系图：全屏查看关联作品](docs/images/relationship-graph.png)

关系类型可点击切换显示，也可以全屏查看或导出 PNG、SVG。具体操作见[作品关系图](docs/manual/zh-Hans/collections.md#查看作品关系)。

## 快速开始

根据设备选择启动方式，具体步骤见[部署与使用指南](docs/guide.md#start)。

**视频教程：** [使用教程](https://youtu.be/ZKJUFCOF1VA) · [部署教程](https://youtu.be/7meID_Dzayg)

| 使用场景 | 启动方式 |
| --- | --- |
| Windows 10 / 11 | 从 [Releases](https://github.com/kyupi-git/animemachine/releases/latest) 下载 Windows ZIP，解压后双击 `AnimeMachine.cmd`。发布包包含 Python 运行环境。 |
| Linux | 安装 Python 3.11 或更新版本，下载对应的 Linux 发布包，解压后运行 `./AnimeMachine-Linux.sh`。 |
| macOS | 安装 Python 3.11 或更新版本，下载对应的 macOS 发布包，解压后打开 `AnimeMachine-macOS.command`。 |
| NAS / Docker | 下载[完整组合的 compose.yaml](https://github.com/kyupi-git/animemachine/releases/latest/download/compose.yaml)，在文件所在目录执行 `docker compose up -d`。部署方案与步骤见[Docker Compose 指南](deploy/compose/README.md)。 |

默认 `compose.yaml` 同时附在 Releases 和发布包根目录。下载这一个文件即可开始部署，无需下载源码或从多个模板中选择。

启动后打开 **<http://localhost:8787>**。从其他设备访问时，将 `localhost` 替换为运行 AnimeMachine 的电脑或 NAS 地址。初始账户和随机密码显示在启动窗口或容器日志中。

首次启动优先准备当季作品，资料就绪后直接显示发行包预置的当季封面，其余资料和图片在后台补全。升级沿用已有作品库和图片缓存。

```mermaid
flowchart TB
    A[启动并登录] --> B[设置媒体目录]
    B --> C[找到一部作品]
    C --> D[播放收藏 / 添加订阅]
```

## 使用文档

| 内容 | 文档 |
| --- | --- |
| 安装、登录与首次设置 | [部署与使用指南](docs/guide.md#start) |
| 追新番、补收藏、看关系图和播放 | [日常使用](docs/guide.md#daily-use) |
| 接入下载器、Ani-RSS 或已有媒体库 | [连接与目录](docs/guide.md#connections) |
| 更新、备份或处理使用中的问题 | [更新与备份](docs/guide.md#maintenance) · [常见问题](docs/guide.md#help) |
| 了解组件和目录如何配合 | [架构说明](docs/architecture.md) |
| 查环境变量、网络参数和开发入口 | [配置与技术参考](docs/reference.md) |

[更新日志](CHANGELOG.md) · [参与开发](CONTRIBUTING.md)

AnimeMachine 使用 [AGPL-3.0-only](LICENSE) 许可证。作品资料来自 [Bangumi Archive](https://github.com/bangumi/Archive)，追番连接使用 [Ani-RSS](https://github.com/wushuo894/ani-rss)。组件和资料来源见 [THIRD-PARTY.md](THIRD-PARTY.md)。
