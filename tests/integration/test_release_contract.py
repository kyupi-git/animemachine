import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = pathlib.Path(__file__).resolve().parents[2]


class ReleaseContractTests(unittest.TestCase):
    def test_portable_readmes_use_localized_stills_without_shipping_promotion_gifs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source, release = root / "images", root / "release"
            source.mkdir()
            release.mkdir()
            original = "![radar](docs/images/demo_radar.gif) | ![graph](docs/images/demo_relationship.gif)\n"
            for suffix in ("", ".en", ".ja"):
                (release / f"README{suffix}.md").write_text(original, encoding="utf-8")
                for stem in ("release-radar", "relationship-graph"):
                    (source / f"{stem}{suffix}.png").write_bytes(b"localized preview")
            for name in ("demo_radar.gif", "demo_relationship.gif"):
                (source / name).write_bytes(b"promotion animation")
            subprocess.run([sys.executable, str(ROOT / "scripts/copy_document_images.py"),
                            str(source), str(release / "docs/images"), "--readme-dir", str(release)], check=True)
            for suffix in ("", ".en", ".ja"):
                text = (release / f"README{suffix}.md").read_text(encoding="utf-8")
                self.assertNotIn(".gif", text)
                for stem in ("release-radar", "relationship-graph"):
                    target = f"docs/images/{stem}{suffix}.png"
                    self.assertIn(target, text)
                    self.assertTrue((release / target).is_file())
            self.assertFalse(list((release / "docs/images").glob("*.gif")))
            self.assertEqual(2, len(list(source.glob("*.gif"))), "source demonstrations are preserved")
            compose = release / "deploy/compose"
            for suffix in ("", ".en", ".ja"):
                self.assertTrue((compose / f"README{suffix}.md").is_file())
            self.assertEqual(4, len(list((compose / "templates").glob("*/compose.yaml"))))
            self.assertFalse(list(compose.rglob(".env")))

    def test_document_images_exclude_os_metadata_and_archives_reject_it(self):
        with tempfile.TemporaryDirectory() as directory:
            source = pathlib.Path(directory) / "source"
            destination = pathlib.Path(directory) / "copied"
            source.mkdir()
            (source / "nested").mkdir()
            (source / "cover.png").write_bytes(b"image")
            (source / "nested" / "mapping.svg").write_text("<svg/>", encoding="utf-8")
            for name in ("Thumbs.db", ".DS_Store", "desktop.ini"):
                (source / name).write_bytes(b"local metadata")
                (source / "nested" / name).write_bytes(b"local metadata")
            subprocess.run([sys.executable, str(ROOT / "scripts" / "copy_document_images.py"),
                            str(source), str(destination)], check=True)
            self.assertEqual({"cover.png", "nested/mapping.svg"}, {
                path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()})
            for name in ("Thumbs.db", ".DS_Store", "desktop.ini"):
                with self.subTest(name=name):
                    release = pathlib.Path(directory) / "release.zip"
                    with zipfile.ZipFile(release, "w") as archive:
                        archive.writestr("AnimeMachine-test/docs/images/" + name, b"local metadata")
                    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_public_tree.py"), str(release)],
                                            capture_output=True, text=True)
                    self.assertNotEqual(0, result.returncode)

    def test_artifacts_reject_local_installation_origins_in_package_metadata(self):
        scanner = ROOT / "scripts" / "check_public_tree.py"
        with tempfile.TemporaryDirectory() as directory:
            release = pathlib.Path(directory) / "release.zip"
            for name in ("app/animemachine-0.3.1.dist-info/direct_url.json",
                         "app/dependency-1.0.dist-info/direct_url.json"):
                with self.subTest(name=name):
                    with zipfile.ZipFile(release, "w") as archive:
                        archive.writestr("AnimeMachine-test/" + name,
                                         json.dumps({"url": "file:///D:" + "/Codex/private-build"}))
                    result = subprocess.run([sys.executable, str(scanner), str(release)], capture_output=True, text=True)
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn("local installation origin", result.stdout)
            with zipfile.ZipFile(release, "w") as archive:
                archive.writestr("AnimeMachine-test/app/dependency-1.0.dist-info/direct_url.json",
                                 json.dumps({"url": "https://files.pythonhosted.org/packages/dependency.whl"}))
            subprocess.run([sys.executable, str(scanner), str(release)], check=True, capture_output=True)

    def test_private_development_launchers_stay_local_and_are_rejected_in_artifacts(self):
        scanner = ROOT / "scripts" / "check_public_tree.py"
        with tempfile.TemporaryDirectory() as directory:
            source = pathlib.Path(directory) / "source"
            source.mkdir()
            for name in ("Start-Codex.cmd", "Start-Codex-Test.cmd", "Resume-Codex-Test.cmd"):
                (source / name).write_text("echo local-only", encoding="utf-8")
            (source / "AnimeMachine.cmd").write_text("echo product", encoding="utf-8")
            subprocess.run([sys.executable, str(scanner), str(source)], check=True, capture_output=True)
            for name in ("Start-Codex.cmd", "Resume-Codex-Test.cmd", "scripts/start-codex-test.cmd"):
                with self.subTest(name=name):
                    release = pathlib.Path(directory) / "release.zip"
                    with zipfile.ZipFile(release, "w") as archive:
                        archive.writestr("AnimeMachine-test/" + name, "echo local-only")
                    result = subprocess.run([sys.executable, str(scanner), str(release)], capture_output=True, text=True)
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn("private launcher", result.stdout)

    def test_config_backups_stay_local_and_are_rejected_in_release_archives(self):
        scanner = ROOT / "scripts" / "check_public_tree.py"
        with tempfile.TemporaryDirectory() as directory:
            source = pathlib.Path(directory) / "source"
            source.mkdir()
            (source / "config.json.old").write_text('{"synthetic":true}', encoding="utf-8")
            subprocess.run([sys.executable, str(scanner), str(source)], check=True, capture_output=True)
            for name in ("config.json.old", "config.json.bak", "app/animemachine/config.json.old"):
                with self.subTest(name=name):
                    release = pathlib.Path(directory) / "release.zip"
                    with zipfile.ZipFile(release, "w") as archive:
                        archive.writestr("AnimeMachine-test/" + name, '{"synthetic":true}')
                    result = subprocess.run([sys.executable, str(scanner), str(release)], capture_output=True, text=True)
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn("private filename", result.stdout)

    def test_publication_scan_ignores_local_source_state_but_rejects_it_in_release(self):
        scanner = ROOT / "scripts" / "check_public_tree.py"
        with tempfile.TemporaryDirectory() as directory:
            source = pathlib.Path(directory) / "source"
            (source / ".local").mkdir(parents=True)
            (source / ".local" / ".env.local").write_text("LOCAL_ONLY=placeholder", encoding="utf-8")
            (source / "README.md").write_text("public", encoding="utf-8")
            subprocess.run([sys.executable, str(scanner), str(source)], check=True, capture_output=True, text=True)
            release = pathlib.Path(directory) / "release.zip"
            with zipfile.ZipFile(release, "w") as archive:
                archive.writestr("AnimeMachine-test/.local/.env.local", "LOCAL_ONLY=placeholder")
            result = subprocess.run([sys.executable, str(scanner), str(release)], check=False, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("runtime state directory", result.stdout)

    def test_publication_scan_ignores_dependency_parser_fixtures_but_scans_own_app(self):
        scanner = ROOT / "scripts" / "check_public_tree.py"
        with tempfile.TemporaryDirectory() as directory:
            release = pathlib.Path(directory) / "release"
            dependency = release / "app" / "dependency" / "parser.py"
            dependency.parent.mkdir(parents=True)
            dependency.write_text("pass" + "word='fixture-value-with-more-than-20-characters'", encoding="utf-8")
            subprocess.run([sys.executable, str(scanner), str(release)], check=True, capture_output=True, text=True)
            owned = release / "app" / "animemachine" / "settings.py"
            owned.parent.mkdir(parents=True)
            owned.write_text("pass" + "word='private-value-with-more-than-20-characters'", encoding="utf-8")
            result = subprocess.run([sys.executable, str(scanner), str(release)], check=False, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("possible secret: app/animemachine/settings.py", result.stdout)

    def test_image_contains_only_product_runtime(self):
        dockerfile = (ROOT / "packaging" / "docker" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('org.opencontainers.image.title="AnimeMachine"', dockerfile)
        self.assertIn('org.opencontainers.image.source="https://github.com/kyupi-git/animemachine"', dockerfile)
        self.assertIn('ENTRYPOINT ["python", "/opt/animemachine/docker-entrypoint.py"]', dockerfile)
        self.assertIn("ANM_DOCKER_UPDATE_RUNTIME=2", dockerfile)
        self.assertIn("COPY packaging/docker/entrypoint.py", dockerfile)
        self.assertNotIn("USER anm", dockerfile)
        entrypoint = (ROOT / "packaging" / "docker" / "entrypoint.py").read_text(encoding="utf-8")
        self.assertIn("_drop_privileges(arguments)", entrypoint)
        self.assertIn('os.setuid(uid)', entrypoint)
        self.assertNotIn("COPY scripts/", dockerfile)
        self.assertNotIn("COPY deploy/", dockerfile)
        self.assertIn("COPY pyproject.toml VERSION", dockerfile)
        dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        self.assertIn("!VERSION", dockerignore)
        self.assertIn("!packaging/docker/entrypoint.py", dockerignore)

    def test_publication_metadata_uses_the_canonical_repository(self):
        canonical_repo = "https://github.com/kyupi-git/animemachine"
        canonical_image = "ghcr.io/kyupi-git/animemachine"
        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'Homepage = "{canonical_repo}"', project)
        self.assertIn(f'Repository = "{canonical_repo}"', project)
        publication_files = [
            ROOT / "scripts" / "windows" / "Build-Docker-Image.ps1",
            ROOT / "scripts" / "unix" / "build-docker-image.sh",
            ROOT / "deploy" / "compose" / "advanced" / "collector" / "compose.yaml",
        ]
        for directory in (ROOT / "deploy" / "compose" / "templates").iterdir():
            if directory.is_dir() and re.match(r"^\d{2}-", directory.name):
                publication_files.extend((directory / "compose.yaml", directory / ".env.example"))
        for path in publication_files:
            text = path.read_text(encoding="utf-8")
            self.assertIn(canonical_image, text, path)
            self.assertNotIn("ghcr.io/animemachine/animemachine", text, path)

    def test_release_workflow_publishes_release_assets_and_multiarch_image(self):
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("packages: write", workflow)
        self.assertIn("contents: write", workflow)
        self.assertIn("linux/amd64,linux/arm64", workflow)
        self.assertRegex(workflow, r"docker/build-push-action@[0-9a-f]{40} # v[67](?:\.|\s|$)")
        self.assertIn("gh release create", workflow)
        self.assertIn("animemachine-*-py3-none-any.whl", workflow)
        self.assertIn("release-app", workflow)
        self.assertIn("type=semver,pattern={{version}}", workflow)
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertTrue((ROOT / ".github" / "release-notes" / f"v{version}.md").is_file())

    def test_four_compose_modes_are_config_complete(self):
        directories = sorted(path for path in (ROOT / "deploy" / "compose" / "templates").iterdir() if path.is_dir() and re.match(r"^\d{2}-", path.name))
        self.assertEqual(4, len(directories))
        collector = (ROOT / "deploy" / "compose" / "advanced" / "collector" / "compose.yaml").read_text(encoding="utf-8")
        for directory in directories:
            compose = (directory / "compose.yaml").read_text(encoding="utf-8")
            template = (directory / ".env.example").read_text(encoding="utf-8")
            self.assertIn("animemachine:", compose)
            self.assertIn('ANM_WEB_PORT: "8787"', compose)
            self.assertIn('ANM_BIND_ADDRESS: "0.0.0.0"', compose)
            self.assertIn('${ANM_BIND_ADDRESS:-0.0.0.0}:${ANM_WEB_PORT:-8787}:8787', compose)
            self.assertNotIn("env_file:", compose)
            self.assertIn('ANM_ADMIN_PASSWORD: "${ANM_ADMIN_PASSWORD:-}"', compose)
            self.assertIn('ANM_SYNC_INTERVAL_MINUTES: "${ANM_SYNC_INTERVAL_MINUTES:-30}"', compose)
            self.assertIn("ANM_SYNC_INTERVAL_MINUTES=30", template)
            self.assertNotIn('user: "${PUID:-1000}:${PGID:-1000}"', compose)
            self.assertIn('PUID: "${PUID:-1000}"', compose)
            self.assertIn('PGID: "${PGID:-1000}"', compose)
            material = compose + (collector if directory.name.startswith("03-") else "")
            placeholders = re.findall(r"\$\{([A-Z][A-Z0-9_]*)([^}]*)\}", material)
            required = {name for name, modifier in placeholders if not modifier.startswith(":-")}
            declared = set(re.findall(r"^(?:#\s*)?([A-Z][A-Z0-9_]*)=", template, re.MULTILINE))
            self.assertEqual(set(), required - declared, directory.name)

    def test_compose_defaults_do_not_require_env_or_preseeded_service_secrets(self):
        root = ROOT / "deploy" / "compose" / "templates"
        for name in ("01-animemachine-standalone", "02-animemachine-external-qbt",
                     "03-animemachine-managed-qbt", "04-full-stack"):
            compose = (root / name / "compose.yaml").read_text(encoding="utf-8")
            self.assertNotIn(":?set ", compose)
            self.assertNotIn("env_file:", compose)
            self.assertIn("${ANM_TORRENT_POOL_DIR:-./torrents}", compose)
            self.assertIn("${ANM_LIBRARY_DIR:-./library}", compose)
        managed = (root / "03-animemachine-managed-qbt" / "compose.yaml").read_text(encoding="utf-8")
        full = (root / "04-full-stack" / "compose.yaml").read_text(encoding="utf-8")
        collector = (root.parent / "advanced" / "collector" / "compose.yaml").read_text(encoding="utf-8")
        self.assertNotIn('user: "${PUID:-1000}:${PGID:-1000}"', collector)
        self.assertIn('PUID: "${PUID:-1000}"', collector)
        self.assertIn("/QbtConfig/.animemachine/api-key", managed)
        managed_bootstrap = managed.split("\n  animemachine:\n", 1)[1].split("\n  torrent-collector:", 1)[0]
        self.assertIn("${ANM_LIBRARY_DIR:-./library}:/Library", managed_bootstrap)
        self.assertIn("${ANM_CONFIG_DIR:-./config}/incomplete:/downloads/incomplete", managed_bootstrap)
        self.assertIn("/QbtConfig/.animemachine/api-key", full)
        self.assertIn("/AniRssConfig/.animemachine/api-key", full)
        self.assertNotIn("service_completed_successfully", full)
        self.assertIn("condition: service_healthy", full)
        external = (root / "02-animemachine-external-qbt" / ".env.example").read_text(encoding="utf-8")
        self.assertIn("ANM_QBT_API_KEY=\n", external)
        self.assertIn("ANM_QBT_LIBRARY_DIR=\n", external)
        self.assertIn("ANM_INCOMPLETE_DIR=\n", external)
        self.assertNotIn("replace_me", external)
        self.assertNotIn("/path/visible/to/qbittorrent", external)

    def test_managed_images_are_pinned_and_tuning_is_separate(self):
        root = ROOT / "deploy" / "compose" / "templates"
        third = (root / "03-animemachine-managed-qbt" / "compose.yaml").read_text(encoding="utf-8")
        fourth = (root / "04-full-stack" / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("lscr.io/linuxserver/qbittorrent:5.3.1", third)
        self.assertIn("lscr.io/linuxserver/qbittorrent:5.3.1", fourth)
        self.assertIn("wushuo894/ani-rss:v3.3.3", fourth)
        self.assertNotIn(":latest", third + fourth)
        advanced = (root.parent / "advanced" / "collector" / ".env.example").read_text(encoding="utf-8")
        self.assertIn("TORRENT_COLLECTOR_HISTORY_ENABLED", advanced)
        for name in ("03-animemachine-managed-qbt", "04-full-stack"):
            ordinary = (root / name / ".env.example").read_text(encoding="utf-8")
            self.assertNotIn("TORRENT_COLLECTOR_HISTORY_PAGES_PER_JOB_PER_CYCLE=", ordinary)

    def test_managed_modes_and_external_only_mode_are_distinct(self):
        root = ROOT / "deploy" / "compose" / "templates"
        first = (root / "01-animemachine-standalone" / "compose.yaml").read_text(encoding="utf-8")
        third = (root / "03-animemachine-managed-qbt" / "compose.yaml").read_text(encoding="utf-8")
        fourth = (root / "04-full-stack" / "compose.yaml").read_text(encoding="utf-8")
        self.assertNotIn("\n  qbittorrent:", first)
        self.assertIn("\n  qbittorrent:", third)
        self.assertNotIn("\n  ani-rss:", third)
        self.assertIn("\n  ani-rss:", fourth)
        self.assertNotIn("qbt-bootstrap:", third)
        self.assertIn('ANM_MANAGED_QBT: "true"', third)
        self.assertNotIn("ani-rss-bootstrap:", fourth)
        self.assertIn('ANM_MANAGED_ANI_RSS: "true"', fourth)
        self.assertNotIn("torrent-collector.yaml", first)
        self.assertNotIn("include:", third)
        self.assertIn("\n  torrent-collector:", third)
        self.assertNotIn("include:", fourth)
        self.assertNotIn("../torrent-collector.yaml", fourth)
        self.assertIn("\n  torrent-collector:", fourth)

    def test_full_stack_is_single_file_zero_config_and_bootstrap_prepares_media_mounts(self):
        root = ROOT / "deploy" / "compose" / "templates"
        full = (root / "04-full-stack" / "compose.yaml").read_text(encoding="utf-8")
        self.assertNotIn("include:", full)
        self.assertIn("\n  torrent-collector:", full)
        bootstrap = full.split("\n  animemachine:\n", 1)[1].split("\n  torrent-collector:", 1)[0]
        self.assertIn("ANM_QBT_LIBRARY_DIR: /Library", bootstrap)
        self.assertIn("ANM_ANI_RSS_MEDIA_DIR: /Media", bootstrap)
        self.assertIn("ANM_INCOMPLETE_DIR: /downloads/incomplete", bootstrap)
        self.assertIn("${ANM_LIBRARY_DIR:-./library}:/Library", bootstrap)
        self.assertIn("${ANM_ANI_RSS_MEDIA_DIR:-./external/ani-rss}:/Media", bootstrap)
        self.assertIn("${ANM_CONFIG_DIR:-./config}/incomplete:/downloads/incomplete", bootstrap)
        self.assertIn("volumes:\n  torrent-collector-state:", full)

    def test_full_stack_zero_config_ani_rss_download_and_playback_share_media_mount(self):
        full = (ROOT / "deploy" / "compose" / "templates" / "04-full-stack" / "compose.yaml").read_text(encoding="utf-8")
        qbt = full.split("  qbittorrent:", 1)[1].split("\n  ani-rss:", 1)[0]
        ani = full.split("  ani-rss:", 1)[1].split("\n  animemachine:", 1)[0]
        anm = full.split("\n  animemachine:\n", 1)[1].split("\n  torrent-collector:", 1)[0]
        shared = "${ANM_ANI_RSS_MEDIA_DIR:-./external/ani-rss}:/Media"
        self.assertIn(shared, qbt)
        self.assertIn(shared, ani)
        self.assertIn(shared + ":ro", anm)
        self.assertIn("ANM_ANI_RSS_MEDIA_DIR: /Media", anm)
        self.assertIn("ANM_INCOMPLETE_DIR: /downloads/incomplete", anm)
        self.assertIn("/downloads/incomplete", qbt)
        self.assertIn('ANM_ANI_RSS_URL: \"${ANM_ANI_RSS_URL:-http://ani-rss:7789}\"', anm)
        self.assertIn("ANM_ANI_RSS_API_KEY_FILE: /AniRssConfig/.animemachine/api-key", anm)
        self.assertNotIn("depends_on:", anm)
        self.assertIn("animemachine:\n        condition: service_healthy", qbt)
        self.assertIn("animemachine:\n        condition: service_healthy", ani)
        self.assertIn("${ANM_ANI_RSS_MEDIA_DIR:-./external/ani-rss}:/ManagedMedia", anm)

    def test_anirss_is_optional_outside_the_full_stack(self):
        root = ROOT / "deploy" / "compose" / "templates"
        for name in ("01-animemachine-standalone", "02-animemachine-external-qbt", "03-animemachine-managed-qbt"):
            compose = (root / name / "compose.yaml").read_text(encoding="utf-8")
            template = (root / name / ".env.example").read_text(encoding="utf-8")
            self.assertNotIn("ANM_ANI_RSS_MEDIA_DIR:?", compose)
            self.assertNotRegex(template, r"^ANM_ANI_RSS_URL=", name)
            self.assertNotRegex(template, r"^ANM_ANI_RSS_API_KEY=", name)

    def test_torrent_collector_supplies_the_shared_pool_in_managed_modes(self):
        collector = (ROOT / "deploy" / "compose" / "advanced" / "collector" / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("torrent-collector:", collector)
        self.assertIn('command: ["torrent-collector"]', collector)
        self.assertNotIn("python - <<", collector)
        self.assertNotIn("python -c", collector)
        self.assertIn("${ANM_TORRENT_POOL_DIR:-./torrents}:/torrents", collector)
        self.assertIn("TORRENT_COLLECTOR_PROXY_ENABLED:-false", collector)
        self.assertNotIn("192.168.", collector)

    def test_ci_parses_every_compose_configuration(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/check_compose.py", workflow)
        checker = (ROOT / "scripts/check_compose.py").read_text(encoding="utf-8")
        self.assertIn("TemporaryDirectory", checker)
        self.assertIn("--format", checker)

    def test_supply_chain_workflows_are_pinned_and_least_privileged(self):
        workflows = "\n".join(
            path.read_text(encoding="utf-8") for path in (ROOT / ".github" / "workflows").glob("*.yml")
        )
        unpinned = re.findall(r"uses:\s+[^\s@]+@(?![0-9a-f]{40})([^\s#]+)", workflows)
        self.assertEqual([], unpinned)
        security = (ROOT / ".github" / "workflows" / "security.yml").read_text(encoding="utf-8")
        self.assertIn("dependency-review-action@", security)
        self.assertIn("javascript-typescript", security)
        self.assertIn("python -m pip_audit", security)
        self.assertTrue((ROOT / ".github" / "dependabot.yml").is_file())

    def test_local_launch_and_build_entrypoints_exist_on_all_platforms(self):
        for relative in (
            "scripts/windows/AnimeMachine.cmd",
            "scripts/windows/AnimeMachine.ps1",
            "scripts/windows/Build-Release.cmd",
            "scripts/windows/Build-Release.ps1",
            "scripts/windows/Build-Docker-Image.cmd",
            "scripts/windows/Clean-AnimeMachine.cmd",
            "scripts/unix/AnimeMachine.sh",
            "scripts/unix/AnimeMachine-Linux.sh",
            "scripts/unix/AnimeMachine-macOS.command",
            "scripts/unix/build-release.sh",
            "scripts/unix/build-docker-image.sh",
            "scripts/unix/Clean-AnimeMachine.sh",
        ):
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_release_builders_expose_only_the_matching_platform_launchers(self):
        windows = (ROOT / "scripts" / "windows" / "Build-Release.ps1").read_text(encoding="utf-8")
        unix = (ROOT / "scripts" / "unix" / "build-release.sh").read_text(encoding="utf-8")
        self.assertIn("AnimeMachine.cmd", windows)
        self.assertNotIn("AnimeMachine-Linux.sh", windows)
        self.assertNotIn("AnimeMachine.cmd", unix)
        self.assertIn("launcher=AnimeMachine-Linux.sh", unix)
        self.assertIn("launcher=AnimeMachine-macOS.command", unix)
        for script in (windows, unix):
            self.assertIn("tools/maintenance", script)
            self.assertIn("clean_runtime.py", script)
        self.assertIn("Get-ChildItem", windows)
        self.assertIn("find \"$root/docs\"", unix)
        self.assertIn("BUILD-INFO.json", windows)
        self.assertIn("BUILD-INFO.json", unix)
        self.assertIn("pip wheel", windows)
        self.assertIn("CHANGELOG.md", windows)
        self.assertIn("CHANGELOG.md", unix)
        self.assertNotIn("GitHub", (ROOT / "scripts" / "windows" / "Build-Release.cmd").read_text(encoding="utf-8"))

    def test_windows_release_workflow_uses_packaged_entrypoint(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('AnimeMachine-$version/AnimeMachine.ps1', workflow)
        self.assertIn("Build-Release.ps1", workflow)
        self.assertIn("build-release.sh", workflow)
        self.assertNotIn("Start-AnimeMachine-Web.ps1", workflow)
        self.assertIn("scripts/check_compose.py", workflow)

    def test_docker_builders_pin_both_compose_and_environment_bundle(self):
        windows = (ROOT / "scripts" / "windows" / "Build-Docker-Image.ps1").read_text(encoding="utf-8")
        unix = (ROOT / "scripts" / "unix" / "build-docker-image.sh").read_text(encoding="utf-8")
        for script in (windows, unix):
            self.assertIn("compose.yaml", script)
            self.assertIn(".env.example", script)
            self.assertNotIn("Initialize-AnimeMachine.ps1", script)
            self.assertNotIn("torrent-collector.yaml", script)
            self.assertIn("copy_document_images.py", script)

    def test_local_environment_template_has_shell_safe_assignment_examples(self):
        template = (ROOT / "deploy" / "local" / ".env.local.example").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"^#[ \t]*[A-Z][A-Z0-9_]*=[^\r\n]*[ \t]+#[ \t]+", template, re.MULTILINE))

    def test_local_template_covers_external_connections(self):
        template = (ROOT / "deploy" / "local" / ".env.local.example").read_text(encoding="utf-8")
        for value in (
            "ANM_STATE_DIR", "ANM_TORRENT_POOL_DIR", "ANM_LIBRARY_DIR",
            "ANM_MANAGED_QBITTORRENT_URL", "ANM_QBT_API_KEY",
            "ANM_ANI_RSS_URL", "ANM_ANI_RSS_API_KEY",
        ):
            self.assertIn(value, template)


    def test_legacy_initializers_do_not_replace_automatically_managed_credentials(self):
        unix = (ROOT / "scripts/unix/initialize-animemachine.sh").read_text(encoding="utf-8")
        windows = (ROOT / "scripts/windows/Initialize-AnimeMachine.ps1").read_text(encoding="utf-8")
        for script in (unix, windows):
            self.assertIn("Initialization is automatic", script)
            self.assertIn("docker compose up -d", script)
            self.assertNotIn("ANM_ADMIN_PASSWORD=", script)
        launcher = (ROOT / "scripts" / "windows" / "AnimeMachine.ps1").read_text(encoding="utf-8")
        self.assertIn("Protect-AnmCredentialFile $environmentFile", launcher)
        self.assertIn("Get-AnmProbeHost $BindAddress", launcher)
        self.assertIn('$probeUri = "http://${probeHost}:$Port/api/health/live"', launcher)
        self.assertIn("Invoke-RestMethod -Uri $probeUri", launcher)
        self.assertNotIn('Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health/live"', launcher)
        self.assertIn("/inheritance:r", launcher + windows)

    def test_runtime_dependencies_are_release_pinned(self):
        import tomllib
        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        dependencies = tomllib.loads(project)['project']['dependencies']
        self.assertEqual({'certifi','httpx[http2]','pillow','truststore'},
                         {value.split('==')[0].lower() for value in dependencies})
        for value in dependencies:
            self.assertRegex(value, r'^[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?==\d+(?:\.\d+)+$')

    def test_version_and_release_runtime_have_canonical_sources(self):
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('dynamic = ["version"]', project)
        self.assertIn('version = {file = ["VERSION"]}', project)
        self.assertNotRegex(project, r'(?m)^version\s*=\s*"\d+\.\d+\.\d+"')
        self.assertEqual("3.14", (ROOT / "RELEASE_PYTHON_VERSION").read_text(encoding="utf-8").strip())

    def test_three_language_documents_share_operational_contracts(self):
        guides = [(ROOT / name).read_text(encoding="utf-8") for name in
                  ("docs/guide.md", "docs/guide.en.md", "docs/guide.ja.md")]
        for text in guides:
            self.assertIn("8787", text)
            self.assertNotIn("127.0.0.1:8877", text)
            self.assertIn("2.20.3", text)
            self.assertIn("Torrent Collector", text)
            self.assertIn("ANM_CA_BUNDLE", text)
        for family in (("README.md", "README.en.md", "README.ja.md"),
                       ("docs/architecture.md", "docs/architecture.en.md", "docs/architecture.ja.md")):
            documents = [(ROOT / name).read_text(encoding="utf-8") for name in family]
            heading_counts = [sum(1 for line in text.splitlines() if line.startswith("#")) for text in documents]
            self.assertEqual([heading_counts[0]] * 3, heading_counts)

    def test_private_and_runtime_state_are_excluded(self):
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for value in ("/config.json", "/AGENTS.md", "/.local/", "/deploy/private/",
                      "/Start-Codex*.cmd", "/Resume-Codex*.cmd"):
            self.assertIn(value, ignored)


if __name__ == "__main__":
    unittest.main()
