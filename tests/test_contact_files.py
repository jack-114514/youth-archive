import gc
import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from server import app


class ContactFilesTest(unittest.TestCase):
    def test_private_file_lifecycle(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "ADMIN_USERNAME": "test@example.invalid", "ADMIN_PASSWORD": os.urandom(24).hex()
        }), patch.object(app, "initialize_admin_app_api"), patch.multiple(app, CONTACT_FILES=True, DATA_DIR=Path(folder), DB_PATH=Path(folder)/"test.db",
                          UPLOAD_DIR=Path(folder)/"public"):
            app.initialize()
            with app.db() as db:
                db.execute("INSERT INTO sessions VALUES (?,?)",
                           (hashlib.sha256(b"test").hexdigest(), int(time.time())+600))
            db.close()
            with app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()

                def request(method, path, status, headers=None, body=None):
                    client = http.client.HTTPConnection(*server.server_address, timeout=30)
                    client.request(method, path, body, headers or {})
                    response = client.getresponse()
                    self.assertEqual(response.status, status)
                    data = response.read()
                    client.close()
                    return data

                try:
                    upload = "/api/contact-files"
                    files = "/api/admin/files"
                    auth = {"Authorization": "Bearer test"}
                    name = "毕业资料.zip"
                    meta = {"X-File-Name": quote(name), "X-File-Note": quote("纪念")}
                    with patch.object(app, "CONTACT_FILES", False):
                        request("POST", upload, 403, meta, b"x")
                    request("POST", upload, 413, dict(meta, **{"Content-Length": str(app.FILE_LIMIT+1)}))
                    request("POST", upload, 400, meta, b"")
                    request("POST", upload, 400, {"X-File-Name": "../bad"}, b"x")
                    block = os.urandom(1024**2)
                    count = 300 if os.getenv("TEST_FULL_UPLOAD") else 1
                    request("POST", upload, 201, dict(meta, **{"Content-Length": str(len(block)*count)}), [block]*count)
                    request("GET", files, 401)
                    row, = json.loads(request("GET", files, 200, auth))["files"]
                    self.assertEqual((row["title"], row["body"]), (name, "纪念"))
                    path = files + "/" + str(row["id"])
                    request("GET", path, 401)
                    request("DELETE", path, 401)
                    for _ in range(2):
                        self.assertEqual(hashlib.sha256(request("GET", path, 200, auth)).digest(),
                                         hashlib.sha256(block*count).digest())
                    request("DELETE", path, 200, auth)
                    request("GET", path, 404, auth)
                    self.assertEqual(json.loads(request("GET", files, 200, auth))["files"], [])
                    self.assertFalse(list((Path(folder)/"private-files").iterdir()))
                finally:
                    server.shutdown()
                    gc.collect()
