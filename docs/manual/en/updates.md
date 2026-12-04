# 9. Updates and backups

App updates retain settings, catalog data, and viewing records. Bangumi Archive is the title-data package and updates separately from the app.

## Online updates

1. Open **Settings → Updates**.
2. Check for a release and read its notes.
3. Use the available update action, wait for the restart, then refresh.
4. Check the running version. Docker users can also redeploy with an updated image.

## Upload an offline update

The same page accepts an offline update package. To upgrade Docker from 0.5.x to 0.6.0, use the image upgrade steps below.

1. Obtain a matching `.anm-update.zip` on a device that can download it.
2. Select and upload it in **Settings → Updates**.
3. Wait for validation, installation, and restart, then check the version.

![Offline updates: select the package for this deployment](../../images/manual/offline-update.en.png)

| Deployment | Update package |
| --- | --- |
| Windows release | `AnimeMachine-version-windows.anm-update.zip` |
| Linux or macOS release | `AnimeMachine-version-system-architecture.anm-update.zip` |
| Docker app update | `AnimeMachine-version-docker.anm-update.zip`, for releases with the same runtime |

The ordinary `release-windows.zip` is a complete installation; the Docker `tar.gz` is an offline image. These differ from upload packages. A mismatched or invalid upload leaves the current working version in place.

## Upgrade an offline Docker installation

Download the offline image from [Releases](https://github.com/kyupi-git/animemachine/releases/latest). Choose `amd64` for Intel/AMD or `arm64` for ARM.

Upgrading from 0.5.x to 0.6.0 requires the new Docker image. Use these steps when the NAS cannot access the registry.

1. Upload `AnimeMachine-0.6.0-docker-linux-amd64.tar.gz` to the NAS. This image is for Intel/AMD; ARM devices need their matching architecture.
2. Import it in a terminal:

```sh
docker load -i AnimeMachine-0.6.0-docker-linux-amd64.tar.gz
```

3. Set `ANM_IMAGE=animemachine:0.6.0` in the project's `.env`. For the default full stack, also set `TORRENT_COLLECTOR_IMAGE=animemachine:0.6.0`.
4. Run `docker compose up -d --pull never` there, refresh, and check the version.

If your custom Compose file hard-codes image names, change the corresponding services' `image` values. Keep mounts, environment settings, and data folders.

## Replace a desktop release manually

Stop the old app and extract the new package into a new folder. Copy `config.json`, `.env.local` if present, and the entire `data` folder from the old installation, then start the new one. Keep separately stored media accessible at its existing path.

## Download and restore a backup

Open **Settings → Users → Backup and restore**, click **Download backup**, and save the ZIP. It includes settings, accounts, release tracking and viewing records. Media files and catalog data are excluded.

To restore, click **Restore backup**, select the ZIP, check its version and record counts, then choose **Restore and restart**. After restart, sign in with an account from the backup and check connections and media folders. Settings supplied by deployment environment variables continue to take precedence.

The backup contains account and connection information; keep it on your own device. To move the full catalog or preserve manual media corrections, also back up the complete data folders below.

## Back up the persistent files

Stop AnimeMachine before backing up settings and `data`. Back up media using your usual storage backup method.

| Deployment | Keep |
| --- | --- |
| Desktop | `config.json`, `.env.local` if present, and `data` |
| Docker | `compose.yaml`, `.env` if present, `config`, `data`, and custom mount settings |

Restore the same mappings and account data. Files such as `initial-admin.txt` and service password files contain account information; keep them with your protected backup.
