import base64
import hashlib
import http.client
import io
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from server import app, site_archive, visitor_analytics
from server.site_backup import BackupService

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "test-only original admin password"
USERNAME = "recovery-test@example.invalid"


class Site:
    def __init__(self, port, path):
        self.port = port
        self.path = path
        self.token = ""
        self.setup = ""

    def request(self, method, route, payload=None, headers=None, expected=200, auth=True):
        headers = dict(headers or {})
        if self.token and auth:
            headers["Authorization"] = "Bearer " + self.token
        if self.setup and auth:
            headers["X-Setup-Token"] = self.setup
        if isinstance(payload, dict):
            headers["Content-Type"] = "application/json"
            payload = json.dumps(payload).encode()
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            client.request(method, route, body=payload, headers=headers)
            response = client.getresponse()
            data = response.read()
            if response.status != expected:
                raise AssertionError(f"{method} {route} expected {expected}, got {response.status}: {data[:1000]}")
            if "application/json" in response.getheader("Content-Type", ""):
                return json.loads(data)
            return data, dict(response.getheaders())
        finally:
            client.close()

    def login(self):
        self.token = self.request("POST", "/api/admin/login",
                                  {"username": USERNAME, "password": PASSWORD})["token"]

    def wait(self, prefix, job):
        for _ in range(400):
            job = self.request("GET", f"{prefix}/job/{job['id']}")
            if job["status"] in ("completed", "failed", "cancelled"):
                return job
            time.sleep(.05)
        raise AssertionError("job did not finish")


@contextmanager
def running_site(path, source, key=None, setup=None, extra=None):
    path.mkdir()
    shutil.copytree(ROOT / "server", path / "server", ignore=shutil.ignore_patterns("__pycache__"))
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("SITE_", "ADMIN_", "SMTP_"))}
    env.update(SITE_DATA_DIR=str(path / "data"), SITE_UPLOAD_DIR=str(path / "uploads"),
               SITE_SOURCE_DIR=str(source), SITE_BACKUP_LOCAL_HTTP="1", CONTACT_FILES_ENABLED="1",
               PYTHONIOENCODING="utf-8")
    if setup:
        env["SITE_SETUP_TOKEN"] = setup
    else:
        env.update(ADMIN_USERNAME=USERNAME, ADMIN_PASSWORD=PASSWORD)
    if key:
        env["SITE_BACKUP_KEY"] = key
    env.update(extra or {})
    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = port_socket.getsockname()[1]
    env["SITE_PORT"] = str(port)
    with (path / "server.log").open("wb") as log:
        process = subprocess.Popen([sys.executable, "-u", "server/app.py"], cwd=path, env=env, stdout=log, stderr=log)
        site = Site(port, path)
        try:
            for _ in range(200):
                if process.poll() is not None:
                    raise AssertionError((path / "server.log").read_text(encoding="utf-8"))
                try:
                    site.request("GET", "/api/health")
                    break
                except OSError:
                    time.sleep(.05)
            else:
                raise AssertionError("site did not start")
            yield site
        finally:
            process.terminate()
            process.wait(timeout=10)


class BackupTests(unittest.TestCase):
    def test_disaster_recovery_between_independent_processes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "portable-source"
            source.mkdir()
            (source / "package.json").write_text('{"version":"2.4.4"}', encoding="utf-8")
            (source / "README.md").write_text("portable source", encoding="utf-8")
            key, setup = secrets.token_hex(32), secrets.token_urlsafe(32)
            admin = "/api/admin/backups"
            init = "/api/setup"
            attachment = os.urandom(9 * 1024 * 1024)
            image = b"isolated public asset"
            with running_site(root / "original", source, key=key,
                              extra={"SMTP_HOST": "smtp.fixture.invalid"}) as original:
                original.request("GET", admin, expected=401)
                original.login()
                original.request("POST", "/api/contact-files", attachment, {
                    "Content-Type": "application/octet-stream",
                    "X-File-Name": "archive-test.bin", "X-File-Title": "Restoration test",
                }, expected=201, auth=False)
                attachment_id = original.request("GET", "/api/admin/files")["files"][0]["id"]
                uploaded = original.request("POST", "/api/upload", {
                    "data": "data:image/png;base64," + base64.b64encode(image).decode(),
                }, expected=201)["url"]
                original.request("POST", "/api/admin/media", {"url": uploaded, "title": "Restored photo"}, expected=201)
                original.request("POST", "/api/comments", {
                    "nickname": "测试", "avatar": "○", "text": "公开留言",
                }, expected=201)
                with closing(sqlite3.connect(original.path / "data" / "site.db")) as connection, connection:
                    connection.execute("INSERT INTO submissions(nickname,title,body,created_at) VALUES('U','draft','B','2026')")
                with closing(sqlite3.connect(original.path / "data" / "site.db")) as connection:
                    counts = {table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                              for table in ("media", "comments", "submissions", "files", "settings", "admins")}
                original.request("POST", admin + "/backup", {}, expected=401)
                custom = original.request("POST", admin + "/backup", {
                    "password": PASSWORD, "groups": ["database"],
                }, expected=202)
                result = original.wait(admin, custom)
                self.assertEqual(result["status"], "completed", (result, (original.path / "server.log").read_text(encoding="utf-8")))
                started = original.request("POST", admin + "/backup", {"password": PASSWORD}, expected=202)
                complete = original.wait(admin, started)
                self.assertEqual(complete["status"], "completed", complete)
                self.assertEqual(set(complete["groups"]), set(site_archive.GROUPS))
                self.assertGreater(complete["bytes"], len(attachment))
                route = admin + "/download/" + complete["id"]
                original.request("GET", route, expected=403, auth=False)
                _, headers = original.request("POST", admin + "/grant", {
                    "password": PASSWORD, "id": complete["id"],
                }, expected=204)
                cookie = headers["Set-Cookie"].split(";")[0]
                first, headers = original.request("GET", route, headers={
                    "Cookie": cookie, "Range": "bytes=0-1023",
                }, expected=206)
                self.assertEqual(headers["Content-Range"], f"bytes 0-1023/{complete['bytes']}")
                tail, _ = original.request("GET", route, headers={
                    "Cookie": cookie, "Range": "bytes=1024-",
                }, expected=206)
                saved = first + tail
                for field in ("", uploaded.rsplit("/", 1)[-1]):
                    export = original.request("POST", admin + "/export", {
                        "id": complete["id"], "password": PASSWORD, "file": field,
                    }, expected=202)
                    export = original.wait(admin, export)
                    self.assertEqual(export["status"], "completed", export)
                    self.assertFalse(export["encrypted"])
                    _, headers = original.request("POST", admin + "/grant", {
                        "password": PASSWORD, "id": export["id"],
                    }, expected=204)
                    raw, _ = original.request("GET", admin + "/download/" + export["id"],
                                              headers={"Cookie": headers["Set-Cookie"].split(";")[0]})
                    if field:
                        self.assertEqual(raw, image)
                    else:
                        with zipfile.ZipFile(io.BytesIO(raw)) as zipped:
                            self.assertEqual(zipped.namelist(), [uploaded.rsplit("/", 1)[-1]])
                            self.assertEqual(zipped.read(zipped.namelist()[0]), image)
                old_session = original.token
            shutil.rmtree(root / "original")
            with running_site(root / "replacement", source, setup=setup) as replacement:
                self.assertEqual(replacement.request("GET", init), {"initialized": False, "available": True})
                replacement.request("GET", init + "/jobs", expected=403)
                replacement.setup = setup
                upload = replacement.request("POST", init + "/upload", {"size": len(saved)}, expected=201)
                for offset in range(0, len(saved), 4 * 1024 ** 2):
                    result = replacement.request("PUT", init + "/upload/" + upload["id"],
                                                 saved[offset:offset + 4 * 1024 ** 2],
                                                 {"X-Upload-Offset": str(offset)})
                self.assertEqual(result["status"], "completed")
                for provided_key, status in [(secrets.token_hex(32), "failed"), (key, "completed")]:
                    verify = replacement.request("POST", init + "/verify", {
                        "id": upload["id"], "key": provided_key,
                    }, expected=202)
                    result = replacement.wait(init, verify)
                    self.assertEqual(result["status"], status, result)
                restore = replacement.request("POST", init + "/restore", {
                    "id": upload["id"], "key": key, "groups": [*site_archive.LIVE_GROUPS, "integrations"],
                }, expected=202)
                result = replacement.wait(init, restore)
                self.assertEqual(result["status"], "completed", (result, (replacement.path / "server.log").read_text(encoding="utf-8")))
                self.assertEqual(set(result["report"]["restored"]), {*site_archive.LIVE_GROUPS, "integrations"})
                replacement.request("POST", init + "/initialize", {}, expected=409)
                replacement.token = old_session
                replacement.request("GET", "/api/admin/status", expected=401)
                replacement.login()
                self.assertEqual(replacement.request("GET", "/api/content")["media"][0]["title"], "Restored photo")
                self.assertEqual(replacement.request("GET", "/api/comments")["comments"][0]["text"], "公开留言")
                with closing(sqlite3.connect(replacement.path / "data" / "site.db")) as connection:
                    for table, expected in counts.items():
                        if table == "settings":
                            expected += 1  # Database-managed administrator marker.
                        self.assertEqual(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0], expected, table)
                restored_attachment, _ = replacement.request("GET", f"/api/admin/files/{attachment_id}")
                self.assertEqual(hashlib.sha256(restored_attachment).digest(), hashlib.sha256(attachment).digest())
                self.assertEqual(hashlib.sha256((replacement.path / uploaded.lstrip("/")).read_bytes()).digest(),
                                 hashlib.sha256(image).digest())
                restored_env = site_archive.saved_integrations(replacement.path / "data" / "site-integrations.json")
                self.assertEqual(restored_env, {"SMTP_HOST": "smtp.fixture.invalid"})

    def test_restore_rolls_back_website_files_if_migration_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            uploads = root / "uploads"
            state = {"DATA_DIR": data, "DB_PATH": data / "site.db", "UPLOAD_DIR": uploads}
            credentials = {"ADMIN_USERNAME": USERNAME, "ADMIN_PASSWORD": PASSWORD, "SITE_SETUP_TOKEN": "",
                           "SITE_BACKUP_DIR": str(root / "backups"), "SITE_SOURCE_DIR": str(root)}
            with patch.multiple(app, **state), patch.object(app, "initialize_admin_app_api"), patch.dict(os.environ, credentials):
                app.initialize()
                service = BackupService(app)
                (uploads / "photo.png").write_bytes(b"previous upload")
                staging = root / "staging"
                (staging / "database").mkdir(parents=True)
                (staging / "uploads").mkdir()
                (staging / "uploads" / "photo.png").write_bytes(b"new upload")
                with closing(app.db()) as old_db, closing(sqlite3.connect(staging / "database" / "site.db")) as new_db:
                    old_db.backup(new_db)
                    new_db.execute("UPDATE settings SET value='replacement' WHERE key='site_title'")
                    new_db.commit()
                with patch.object(app, "initialize", side_effect=ValueError("simulated migration failure")):
                    with self.assertRaisesRegex(ValueError, "simulated migration failure"):
                        service._install(staging, ("database", "uploads"), "a" * 32)
                self.assertEqual((uploads / "photo.png").read_bytes(), b"previous upload")
                with closing(app.db()) as database:
                    self.assertNotEqual(database.execute("SELECT value FROM settings WHERE key='site_title'").fetchone()[0],
                                        "replacement")
                self.assertFalse(service.journal.exists())

    def test_schedule_creates_and_retains_one_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            state = {"DATA_DIR": data, "DB_PATH": data / "site.db", "UPLOAD_DIR": root / "uploads"}
            credentials = {"ADMIN_USERNAME": USERNAME, "ADMIN_PASSWORD": PASSWORD, "SITE_SETUP_TOKEN": "",
                           "SITE_BACKUP_KEY": secrets.token_hex(32), "SITE_BACKUP_DIR": str(root / "backups"),
                           "SITE_SOURCE_DIR": str(root)}
            with patch.multiple(app, **state), patch.object(app, "initialize_admin_app_api"), patch.dict(os.environ, credentials):
                app.initialize()
                service = BackupService(app)
                service.schedule_file.write_text('{"frequency":"daily","time":"03:00","keep":1}', encoding="utf-8")
                for day in (25, 26):
                    now = datetime(2026, 12, day, 3, 1, tzinfo=visitor_analytics.BEIJING)
                    service.run_schedule(now)
                    for _ in range(300):
                        with service.lock:
                            if not service.active:
                                break
                        time.sleep(.02)
                    self.assertFalse(service.active)
                    self.assertEqual(len(service.jobs()), 1)
                    self.assertEqual(service.jobs()[0]["status"], "completed", service.jobs())
                    service.run_schedule(now)
                    self.assertFalse(service.active)

    def test_rejects_tampered_backup_and_invalid_archive_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            original, encrypted, opened = (root / name for name in ("original.zip", "safe.into", "opened.zip"))
            with zipfile.ZipFile(original, "w") as zipped:
                zipped.writestr("../outside", "unsafe")
            key = secrets.token_bytes(32)
            site_archive.seal(original, encrypted, key, lambda _: None)
            damaged = bytearray(encrypted.read_bytes())
            damaged[-20] ^= 1
            encrypted.write_bytes(damaged)
            with self.assertRaisesRegex(ValueError, "恢复密钥不正确或备份文件已被修改"):
                site_archive.unseal(encrypted, opened, key, lambda _: None)
            with self.assertRaisesRegex(ValueError, "非法文件路径"):
                site_archive.inspect_zip(original, root, (), lambda *_: None)

    def test_cancel_cleans_temporary_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.multiple(app, DATA_DIR=root / "data", DB_PATH=root / "data" / "site.db",
                                UPLOAD_DIR=root / "uploads"), patch.dict(os.environ, {
                                    "SITE_BACKUP_DIR": str(root / "backups"), "SITE_SOURCE_DIR": str(root),
                                }):
                service = BackupService(app)
                started = threading.Event()

                def slow_backup(job, key, work, progress):
                    (work / "temporary").write_bytes(b"staged test data")
                    started.set()
                    service.cancel.wait(5)
                    progress("cancelled test")

                with patch.object(service, "_backup", side_effect=slow_backup):
                    job = service.enqueue("backup", secrets.token_bytes(32), ("database",))
                    self.assertTrue(started.wait(5))
                    service.cancel.set()
                    for _ in range(200):
                        with service.lock:
                            if service.active is None:
                                break
                        time.sleep(0.01)
                self.assertEqual(service.job(job["id"])["status"], "cancelled")
                self.assertFalse((service.root / (job["id"] + ".work")).exists())

    def test_new_install_closes_wizard(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            setup = secrets.token_urlsafe(32)
            with running_site(root / "fresh", root, setup=setup) as site:
                site.request("POST", "/api/setup/initialize", {}, expected=403)
                site.setup = setup
                site.request("POST", "/api/setup/initialize", {
                    "username": USERNAME, "newPassword": PASSWORD, "siteTitle": "全新站点",
                }, expected=201)
                site.login()
                self.assertTrue(site.request("GET", "/api/setup")["initialized"])
                self.assertEqual(site.request("GET", "/api/content")["settings"]["site_title"], "全新站点")

    def test_existing_site_takes_safety_backup_before_replacing_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            (source / "package.json").write_text('{"version":"2.4.4"}', encoding="utf-8")
            prefix = "/api/admin/backups"
            key = secrets.token_hex(32)
            with running_site(root / "site", source, key=key) as site:
                site.login()
                site.request("POST", "/api/comments", {"nickname": "Test", "avatar": "○", "text": "before"},
                             expected=201)
                first = site.request("POST", prefix + "/backup", {
                    "password": PASSWORD, "groups": list(site_archive.LIVE_GROUPS),
                }, expected=202)
                self.assertEqual(site.wait(prefix, first)["status"], "completed")
                site.request("POST", "/api/comments", {"nickname": "Test", "avatar": "○", "text": "after"},
                             expected=201)
                original_session = site.token
                restore = site.request("POST", prefix + "/restore", {"password": PASSWORD, "id": first["id"]},
                                       expected=202)
                for _ in range(300):
                    try:
                        comments = site.request("GET", "/api/comments")["comments"]
                        if len(comments) == 1:
                            break
                    except AssertionError as exc:
                        if "got 503" not in str(exc):
                            raise
                    time.sleep(.05)
                else:
                    self.fail("The existing site did not complete restoration")
                site.token = original_session
                site.request("GET", "/api/admin/status", expected=401)
                site.login()
                completed = site.wait(prefix, restore)
                self.assertEqual(completed["status"], "completed", completed)
                safety = site.request("GET", prefix + "/job/" + completed["rollback_backup"])
                self.assertEqual(safety["status"], "completed")
                self.assertTrue(safety["encrypted"])
                self.assertEqual(comments[0]["text"], "before")


class AnalyticsTests(unittest.TestCase):
    def test_proxy_trust_and_deduplication(self):
        from ipaddress import ip_address
        client = ip_address(bytes((198, 51, 100, 8)))
        edge = ip_address(bytes((192, 0, 2, 3)))
        other = ip_address(bytes((203, 0, 113, 4)))
        with patch.dict(os.environ, {"SITE_TRUSTED_PROXIES": "127.0.0.1/32",
                                     "SITE_CLOUDFLARE_PROXIES": f"{edge}/32"}):
            forwarded = {"X-Real-IP": str(client), "CF-Connecting-IP": str(other)}
            self.assertEqual(visitor_analytics.client_ip("127.0.0.1", forwarded), client)
            self.assertEqual(visitor_analytics.client_ip(str(edge), forwarded), other)
            self.assertEqual(visitor_analytics.client_ip(str(other), forwarded), other)
        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            db.executescript("CREATE TABLE site_stats(key TEXT PRIMARY KEY,value INTEGER);"
                             "INSERT INTO site_stats VALUES('page_views',20);")
            visitor_analytics.initialize(db)
            at = int(datetime(2026, 12, 25, 12, tzinfo=visitor_analytics.BEIJING).timestamp())
            headers = {"User-Agent": "Mozilla Chrome Linux", "Host": "site.example"}
            payload = {"visitor": "a" * 32, "page": "/", "source": "https://other.test/secret?name=person"}
            with patch.object(visitor_analytics, "location", return_value=("中国", "成都")):
                for index, change in enumerate(({}, {}, {"page": "/stories"}, {"visitor": "b" * 32})):
                    with db:
                        visitor_analytics.record(db, {**payload, **change}, headers, str(client), at + index)
                with db:
                    visitor_analytics.record(db, payload, {"User-Agent": "crawler"}, str(client), at + 4)
            summary = visitor_analytics.summary(db, 90, at + 5)
            self.assertEqual((summary["today"]["visitors"], summary["today"]["views"]), (2, 3))
            self.assertEqual((summary["lifetime"], summary["online"], len(summary["trend"])), (2, 2, 90))
            self.assertEqual(summary["cities"], [{"name": "中国－成都", "total": 2}])
            self.assertTrue(all(item["source"] == "other.test" for item in summary["recent"]))
            visitor_analytics.prune(db, at + 100 * 86400)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM traffic_views").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
