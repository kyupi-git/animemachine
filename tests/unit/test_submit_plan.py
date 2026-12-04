import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


from animemachine.torrents import submit as MODULE


class SubmitPlanValidationTests(unittest.TestCase):
    def test_large_download_queue_checks_conflicts_on_later_pages(self):
        with tempfile.TemporaryDirectory() as raw, tempfile.NamedTemporaryFile(suffix=".torrent") as torrent:
            files = [{"index": 0, "oldPath": "a.mkv", "newPath": "a.mkv", "length": 1, "selected": True,
                      "action": "add_missing", "finalPath": str(Path(raw) / "a.mkv")}]
            plan = self.plan(torrent.name, "create", files)
            plan["approved"] = True
            plan["libraryRoot"] = raw
            plan["jobs"].append({**plan["jobs"][0], "infoHash": "b"*40, "savePath": MODULE.QBT_ROOT + "/Another"})
            rows = [{"hash": f"{i:040x}", "save_path": "/Unrelated"} for i in range(4096)]
            rows[-1]["save_path"] = plan["jobs"][1]["savePath"]
            pages = []
            client = mock.Mock()
            client.request.side_effect = lambda route, **_: "2.16.2" if route == "app/webapiVersion" else "v5.3.1"
            def read_page(route, fields):
                if route == "app/getDirectoryContent":
                    return []
                start, limit = int(fields["offset"]), int(fields["limit"])
                pages.append((start, limit))
                if limit > 64:
                    raise MODULE.TaskPageTooLarge
                return rows[start:start+limit]
            client.get_json.side_effect = read_page
            with self.assertRaisesRegex(MODULE.SubmissionError, "qbittorrent_task_conflict"):
                MODULE.apply_plan(plan, client)
            self.assertEqual([(0, 512), (0, 256), (0, 128), (0, 64), (63, 64)], pages[:5])
            self.assertEqual((4095, 64), pages[-1])
            client.post.assert_not_called()

    def test_unreachable_downloader_has_actionable_error(self):
        client = MODULE.Client("http://localhost:8080", "example", False)
        with mock.patch.object(MODULE.transport, "request", side_effect=MODULE.httpx.ConnectError("Connection refused")):
            with self.assertRaisesRegex(MODULE.SubmissionError, "^qbittorrent_unreachable$"):
                client.request("app/version", method="GET")

    def test_downloader_task_deleted_between_pages_is_detected(self):
        rows = [{"hash": f"{i:040x}"} for i in range(8)]
        def read_page(fields):
            start, limit = int(fields["offset"]), int(fields["limit"])
            if start:
                return rows[1:][start:start+limit]
            return rows[start:start+limit]
        with self.assertRaisesRegex(RuntimeError, "qbittorrent_invalid_task_list"):
            list(MODULE.iter_tasks(read_page, page_size=3))

    def test_remote_duplicate_file_indexes_are_rejected_before_any_write(self):
        files = [{"index": 0, "name": "a.mkv", "size": 10, "priority": 1}]
        job = {"infoHash": "a"*40, "files": [{"index": 0, "oldPath": "a.mkv", "newPath": "b.mkv", "length": 10, "selected": True}]}
        client = mock.Mock()
        client.get_json.return_value = files + files
        for verify in (lambda: MODULE.verify_files(client, job, phase="before"),
                       lambda: MODULE.verify_recovery_files(client, job, operation="create"),
                       lambda: MODULE.restore_extension(client, job["infoHash"], files)):
            with self.assertRaisesRegex(RuntimeError, "duplicate file indexes"):
                verify()
        client.post.assert_not_called()

    def test_runtime_endpoint_overlay_is_applied_in_submission_worker(self):
        with tempfile.TemporaryDirectory() as raw:
            config_path = Path(raw) / "config.json"
            config_path.write_text(json.dumps(copy.deepcopy(MODULE.CONFIG)), encoding="utf-8")
            environment = os.environ.copy()
            environment.update({
                "ANM_CONFIG_PATH": str(config_path),
                "ANM_MANAGED_QBITTORRENT_URL": "http://qbittorrent:8080",
                "ANM_QBT_LIBRARY_DIR": "/Library",
            })
            command = [
                sys.executable,
                "-c",
                "import json; from animemachine.torrents import submit; "
                "print(json.dumps([submit.CONFIG['components']['downloadClient']['endpoint'], submit.QBT_ROOT]))",
            ]
            result = subprocess.run(command, env=environment, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout), ["http://qbittorrent:8080", "/Library"])

    def plan(self, torrent_path: str, operation: str, files: list[dict]):
        group = "VCB-Studio"
        return {
            "schemaVersion": "1.1",
            "category": MODULE.CATEGORY,
            "qbtEndpoint": MODULE.CONFIG["components"]["downloadClient"]["endpoint"],
            "qbtLibraryRoot": MODULE.QBT_ROOT,
            "jobs": [{
                "operation": operation,
                "infoHash": "a" * 40,
                "savePath": MODULE.QBT_ROOT + "/『2000_01』『Test』",
                "contentLayout": "NoSubfolder",
                "resourceGroup": group,
                "tags": sorted(MODULE.BASE_TAGS | {group}),
                "torrentPath": torrent_path,
                "files": files,
            }],
        }

    def test_extension_requires_delta_and_preserves_prior_selection(self):
        with tempfile.NamedTemporaryFile(suffix=".torrent") as torrent:
            files = [
                {"index": 0, "oldPath": "old.mkv", "newPath": "season/old.mkv", "length": 1, "selectedBefore": True, "selected": True},
                {"index": 1, "oldPath": "new.mkv", "newPath": "season/new.mkv", "length": 1, "selectedBefore": False, "selected": True},
            ]
            self.assertEqual(MODULE.validate(self.plan(torrent.name, "extend", files)), [])
            files[0]["selected"] = False
            self.assertTrue(any("cannot deselect" in error for error in MODULE.validate(self.plan(torrent.name, "extend", files))))

    def test_create_remains_backward_compatible(self):
        with tempfile.NamedTemporaryFile(suffix=".torrent") as torrent:
            files = [{"index": 0, "oldPath": "a.mkv", "newPath": "a.mkv", "length": 1, "selected": True}]
            plan = self.plan(torrent.name, "create", files)
            plan["schemaVersion"] = "1.0"
            self.assertEqual(MODULE.validate(plan), [])

    def test_no_subfolder_accepts_content_path_equal_to_save_path(self):
        job = {"savePath": MODULE.QBT_ROOT + "/『2000_01』『Test』", "files": [{}, {}]}
        current = {"root_path": "/transient/root", "content_path": job["savePath"]}
        self.assertTrue(MODULE.no_root_layout(current, job))
        current["content_path"] = job["savePath"] + "/unexpected"
        self.assertFalse(MODULE.no_root_layout(current, job))

    def test_live_preflight_requires_missing_target_to_remain_missing(self):
        with tempfile.TemporaryDirectory() as raw, tempfile.NamedTemporaryFile(suffix=".torrent") as torrent:
            target = Path(raw) / "episode.mkv"
            files = [{"index": 0, "oldPath": "episode.mkv", "newPath": "episode.mkv", "length": 1,
                      "selectedBefore": False, "selected": True, "action": "add_missing", "finalPath": str(target)}]
            plan = self.plan(torrent.name, "create", files)
            self.assertEqual([], MODULE.validate_live_library(plan))
            target.write_bytes(b"x")
            self.assertTrue(any("regenerate" in error for error in MODULE.validate_live_library(plan)))

    def test_live_preflight_pins_replacement_source_shape(self):
        with tempfile.TemporaryDirectory() as raw, tempfile.NamedTemporaryFile(suffix=".torrent") as torrent:
            target = Path(raw) / "episode.mkv"
            target.write_bytes(b"old")
            stat = target.stat()
            files = [{"index": 0, "oldPath": "episode.mkv", "newPath": ".anm-staging/p/episode.mkv", "length": 4,
                      "selectedBefore": False, "selected": True, "action": "stage_replace", "finalPath": str(target),
                      "localBytes": stat.st_size, "localMtimeNs": stat.st_mtime_ns}]
            plan = self.plan(torrent.name, "create", files)
            self.assertEqual([], MODULE.validate_live_library(plan))
            target.write_bytes(b"changed")
            self.assertTrue(any("regenerate" in error for error in MODULE.validate_live_library(plan)))

    def test_extend_execution_enables_only_new_indices(self):
        group = "VCB-Studio"
        job = {
            "operation": "extend", "infoHash": "a" * 40,
            "savePath": MODULE.QBT_ROOT + "/『2000_01』『Test』", "tags": sorted(MODULE.BASE_TAGS | {group}),
            "files": [
                {"index": 0, "oldPath": "old.mkv", "newPath": "season/old.mkv", "length": 1, "selectedBefore": True, "selected": True},
                {"index": 1, "oldPath": "new.mkv", "newPath": "season/new.mkv", "length": 2, "selectedBefore": False, "selected": True},
            ],
        }

        class FakeClient:
            def __init__(self):
                self.files = [
                    {"index": 0, "name": "season/old.mkv", "size": 1, "priority": 1},
                    {"index": 1, "name": "new.mkv", "size": 2, "priority": 0},
                ]
                self.job = {"hash": "a" * 40, "save_path": job["savePath"], "root_path": "", "category": MODULE.CATEGORY,
                            "tags": ",".join(job["tags"]), "auto_tmm": False, "state": "stoppedDL", "downloaded": 1,
                            "total_size": 3, "name": "Test", "content_path": job["savePath"], "download_path": ""}

            def get_json(self, route, fields=None):
                if route == "torrents/info":
                    return [self.job]
                if route == "torrents/files":
                    return [dict(item) for item in self.files]
                raise AssertionError(route)

            def post(self, route, fields=None):
                if route == "torrents/renameFile":
                    item = next(item for item in self.files if item["name"] == fields["oldPath"])
                    item["name"] = fields["newPath"]
                elif route == "torrents/filePrio":
                    for index in fields["id"].split("|"):
                        self.files[int(index)]["priority"] = int(fields["priority"])
                else:
                    raise AssertionError(route)
                return "Ok."

        client = FakeClient()
        result = MODULE.extend_one(client, job)
        self.assertIn("_extensionBefore", result)
        self.assertEqual([item["name"] for item in client.files], ["season/old.mkv", "season/new.mkv"])
        self.assertEqual([item["priority"] for item in client.files], [1, 1])

    def test_extend_reconciles_partial_commit_after_crash(self):
        group = "VCB-Studio"
        job = {
            "operation": "extend", "infoHash": "a" * 40,
            "savePath": MODULE.QBT_ROOT + "/『2000_01』『Test』", "tags": sorted(MODULE.BASE_TAGS | {group}),
            "files": [
                {"index": 0, "oldPath": "old.mkv", "newPath": "season/old.mkv", "length": 1, "selectedBefore": True, "selected": True},
                {"index": 1, "oldPath": "new.mkv", "newPath": "season/new.mkv", "length": 2, "selectedBefore": False, "selected": True},
            ],
        }

        class FakeClient:
            def __init__(self):
                self.files = [
                    {"index": 0, "name": "season/old.mkv", "size": 1, "priority": 1},
                    {"index": 1, "name": "season/new.mkv", "size": 2, "priority": 0},
                ]
                self.renames = 0
                self.job = {"hash": "a" * 40, "save_path": job["savePath"], "root_path": "", "category": MODULE.CATEGORY,
                            "tags": ",".join(job["tags"]), "auto_tmm": False, "state": "stoppedDL", "downloaded": 1,
                            "total_size": 3, "name": "Test", "content_path": job["savePath"], "download_path": ""}

            def get_json(self, route, fields=None):
                if route == "torrents/info": return [self.job]
                if route == "torrents/files": return [dict(item) for item in self.files]
                raise AssertionError(route)

            def post(self, route, fields=None):
                if route == "torrents/renameFile":
                    self.renames += 1
                    item = next(item for item in self.files if item["name"] == fields["oldPath"])
                    item["name"] = fields["newPath"]
                elif route == "torrents/filePrio":
                    for index in fields["id"].split("|"):
                        self.files[int(index)]["priority"] = int(fields["priority"])
                else: raise AssertionError(route)
                return "Ok."

        client = FakeClient()
        MODULE.extend_one(client, job)
        self.assertEqual(client.renames, 0)
        self.assertEqual([item["priority"] for item in client.files], [1, 1])

    def test_create_reconciles_qbt_accept_before_local_commit(self):
        group = "VCB-Studio"
        job = {
            "operation": "create", "_preExisting": True, "infoHash": "a" * 40,
            "savePath": MODULE.QBT_ROOT + "/『2000_01』『Test』", "tags": sorted(MODULE.BASE_TAGS | {group}),
            "files": [
                {"index": 0, "oldPath": "a.mkv", "newPath": "season/a.mkv", "length": 1, "selected": True},
                {"index": 1, "oldPath": "bonus.mkv", "newPath": "bonus.mkv", "length": 2, "selected": False},
            ],
        }

        class FakeClient:
            def __init__(self):
                self.files = [
                    {"index": 0, "name": "season/a.mkv", "size": 1, "priority": 1},
                    {"index": 1, "name": "bonus.mkv", "size": 2, "priority": 1},
                ]
                self.job = {"hash": "a" * 40, "save_path": job["savePath"], "root_path": "", "category": MODULE.CATEGORY,
                            "tags": ",".join(job["tags"]), "auto_tmm": False, "state": "stoppedDL", "downloaded": 0,
                            "total_size": 3, "name": "Test", "content_path": job["savePath"], "download_path": ""}

            def get_json(self, route, fields=None):
                if route == "torrents/info": return [self.job]
                if route == "torrents/files": return [dict(item) for item in self.files]
                raise AssertionError(route)

            def post(self, route, fields=None):
                if route != "torrents/filePrio": raise AssertionError(route)
                for index in fields["id"].split("|"):
                    self.files[int(index)]["priority"] = int(fields["priority"])
                return "Ok."

        client = FakeClient()
        MODULE.reconcile_created_job(client, job)
        self.assertEqual([item["priority"] for item in client.files], [1, 0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
