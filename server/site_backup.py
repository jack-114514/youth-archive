"""Single-process maintenance worker and administrative backup API."""
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import shutil
import sqlite3
import threading
import time
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

try:
    import site_archive as archive
    from visitor_analytics import BEIJING
except ModuleNotFoundError:
    from server import site_archive as archive
    from server.visitor_analytics import BEIJING

LOG = logging.getLogger(__name__)
JOB_ID = re.compile(r"[a-f0-9]{32}")
UPLOAD_LIMIT = 8 * archive.CHUNK


class Cancelled(Exception):
    pass


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _write_json(path, value):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temp, path)


def _read_json(path, default):
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


class RequestGate:
    def __init__(self):
        self.condition = threading.Condition()
        self.readers = self.writers = 0
        self.mode = None

    @contextmanager
    def request(self, write):
        counter = "writers" if write else "readers"
        with self.condition:
            if self.mode == "restore" or self.mode == "backup" and write:
                raise RequestError(503, "网站正在维护，请稍后重试")
            setattr(self, counter, getattr(self, counter) + 1)
        try:
            yield
        finally:
            with self.condition:
                setattr(self, counter, getattr(self, counter) - 1)
                self.condition.notify_all()

    @contextmanager
    def maintenance(self, mode):
        with self.condition:
            self.mode = mode
        try:
            with self.condition:
                ready = self.condition.wait_for(
                    lambda: not self.writers and (mode == "backup" or not self.readers), timeout=90,
                )
                if not ready:
                    raise ValueError("现有请求尚未结束，请稍后重试")
            yield
        finally:
            with self.condition:
                self.mode = None
                self.condition.notify_all()


class BackupService:
    def __init__(self, app):
        self.app = app
        source = Path(os.getenv("SITE_SOURCE_DIR", Path(__file__).resolve().parents[1])).resolve()
        self.root = Path(os.getenv("SITE_BACKUP_DIR", app.DATA_DIR / "backups-v1")).resolve()
        self.roots = {
            "source": source, "runtime": Path(os.getenv("SITE_BACKUP_RUNTIME_DIR", app.DATA_DIR / "runtime-export")).resolve(),
            "database": app.DB_PATH.resolve(), "uploads": app.UPLOAD_DIR.resolve(),
            "private": (app.DATA_DIR / "private-files").resolve(),
            "integrations": (app.DATA_DIR / "site-integrations.json").resolve(),
        }
        for name in ("uploads", "private", "runtime"):
            live = self.roots[name]
            if self.root == live or live in self.root.parents or self.root in live.parents:
                raise RuntimeError("备份目录必须位于私有目录，且与资源及部署配置目录分开")
        public = [source / "public", source / "vps-dist", source / "static"]
        if os.getenv("SITE_PUBLIC_DIR"):
            public.append(Path(os.environ["SITE_PUBLIC_DIR"]).resolve())
        if any(self.root == path or path in self.root.parents for path in public):
            raise RuntimeError("备份目录不得位于网站公开目录")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            self.root.chmod(0o700)
        self.lock = threading.RLock()
        self.gate = RequestGate()
        self.active = None
        self.cancel = threading.Event()
        self.grants = {}
        self.reauth_lock = threading.Lock()
        self.reauth_after = 0
        self.journal = self.root / "restore-journal.json"
        self.schedule_file = self.root / "schedule.json"

    def startup(self):
        self.process_lock = (self.root / "worker.lock").open("a+b")
        self.process_lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.process_lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.process_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.process_lock.close()
            raise RuntimeError("已有服务正在使用该备份目录") from None
        self.repair_restore()
        for path in self.root.glob("*.json"):
            if not JOB_ID.fullmatch(path.stem):
                continue
            job = _read_json(path, {})
            if job.get("status") in ("running", "queued"):
                job.update(status="failed", step="服务中断，任务已清理", finished=time.time())
                self.save(job)
                (self.root / job["name"]).unlink(missing_ok=True)
            if job.get("status") == "uploading":
                staged = self.root / (path.stem + ".upload")
                final = self.root / job["name"]
                if final.is_file() and final.stat().st_size == job["size"]:
                    job.update(status="completed", finished=time.time(), step="上传完成，等待校验", bytes=job["size"])
                else:
                    job["bytes"] = staged.stat().st_size if staged.is_file() else 0
                self.save(job)
            shutil.rmtree(self.root / (path.stem + ".work"), ignore_errors=True)

    def start_scheduler(self):
        threading.Thread(target=self._schedule_loop, name="site-backup-schedule", daemon=True).start()

    def _schedule_loop(self):
        while True:
            try:
                with self.gate.request(True), closing(self.app.db()) as connection, connection:
                    self.app.visitor_analytics.prune(connection)
                with self.lock:
                    now = time.time()
                    for job in self.jobs():
                        if job["kind"] == "export" and job["finished"] and now - job["finished"] > 3600:
                            try:
                                self.delete(job)
                            except OSError:
                                # Windows may keep the file open during an active browser download.
                                continue
                self.run_schedule()
            except RequestError:
                pass
            except Exception:
                LOG.exception("Maintenance scheduler failed")
            time.sleep(60)

    def save(self, job):
        with self.lock:
            _write_json(self.root / (job["id"] + ".json"), job)

    def job(self, job_id):
        if not JOB_ID.fullmatch(str(job_id)):
            raise RequestError(404, "未找到备份任务")
        with self.lock:
            job = _read_json(self.root / (job_id + ".json"), None)
        if job is None:
            raise RequestError(404, "未找到备份任务")
        return job

    def jobs(self):
        with self.lock:
            return sorted(
                (self.job(path.stem) for path in self.root.glob("*.json") if JOB_ID.fullmatch(path.stem)),
                key=lambda job: job["created"], reverse=True,
            )

    def audit(self, action, job_id=""):
        with self.lock, (self.root / "audit.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps({"time": time.time(), "action": action, "id": job_id}) + "\n")

    def _schedule(self):
        with self.lock:
            return _read_json(self.schedule_file, {"frequency": "off", "time": "03:00", "keep": 5})

    def run_schedule(self, now=None):
        now = now or datetime.now(BEIJING)
        with self.lock:
            schedule = self._schedule()
            frequency = schedule["frequency"]
            if frequency == "off" or now.strftime("%H:%M") < schedule["time"]:
                return
            year, week, _ = now.isocalendar()
            period = {"daily": now.strftime("%Y-%m-%d"), "weekly": f"{year}-W{week:02}",
                      "monthly": now.strftime("%Y-%m")}[frequency]
            if schedule.get("period") == period or self.active:
                return
            with closing(self.app.db()) as connection:
                if not connection.execute("SELECT 1 FROM admins WHERE id=1").fetchone():
                    return
            key = archive.recovery_key(os.getenv("SITE_BACKUP_KEY", ""))
            self.enqueue("backup", key, archive.GROUPS, scheduled=True)
            _write_json(self.schedule_file, {**schedule, "period": period})

    def enqueue(self, kind, key, groups=(), source=None, setup=False, scheduled=False, rollback_key=None, export=None):
        with self.lock:
            if self.active:
                raise RequestError(409, "已有备份或恢复任务正在运行")
            job_id = secrets.token_hex(16)
            name = datetime.now(BEIJING).strftime("IntovaLabs_Backup_%Y-%m-%d_%H-%M-%S_")
            job = {"id": job_id, "kind": kind, "groups": list(groups), "name": name + job_id[:8] + ".into",
                   "status": "queued", "created": time.time(), "finished": None, "step": "等待执行",
                   "bytes": 0, "files": 0, "events": [], "scheduled": scheduled, "setup": setup,
                   "version": archive.site_version(self.roots["source"]), "encrypted": True}
            if export is not None:
                extension = Path(export).suffix.lower() if export else ".zip"
                job.update(name=name + job_id[:8] + "_public" + extension, encrypted=False, export_path=export)
            self.save(job)
            self.active = (job_id, source)
            self.cancel.clear()
            self.audit(kind, job_id)
            threading.Thread(target=self._run, args=(job, key, source, rollback_key), daemon=True,
                             name="site-" + kind).start()
            return self.job(job_id)

    def _run(self, job, key, source, rollback_key):
        job_id = job["id"]
        work = self.root / (job_id + ".work")
        last_save = 0.0

        def progress(step, files=None, size=None, cancellable=True):
            nonlocal last_save
            if cancellable and self.cancel.is_set():
                raise Cancelled()
            changed = step.split(" ")[0] != job["step"].split(" ")[0]
            job.update(step=step, status="running")
            if files is not None:
                job["files"] = files
            if size is not None:
                job["bytes"] = size
            if changed:
                job["events"] = (job["events"] + [{"time": time.time(), "step": step}])[-40:]
            if changed or time.monotonic() - last_save >= 0.5:
                with self.lock:
                    self.save(job)
                last_save = time.monotonic()

        try:
            work.mkdir(mode=0o700)
            if job["kind"] == "backup":
                self._backup(job, key, work, progress)
            else:
                self._read_archive(job, key, source, work, progress, rollback_key)
            job.update(status="completed", step="已完成",
                       integrity="pending" if job["kind"] == "backup" else "verified")
        except Cancelled:
            job.update(status="cancelled", step="已取消")
        except (ValueError, OSError, ImportError, sqlite3.Error, zipfile.BadZipFile, KeyError, TypeError) as exc:
            LOG.warning("Backup job %s failed: %s", job_id, type(exc).__name__, exc_info=True)
            message = str(exc) if type(exc) is ValueError else "备份操作失败，请检查服务日志、磁盘和依赖"
            job.update(status="failed", step=message[:300])
        except Exception:
            LOG.exception("Unexpected backup failure for %s", job_id)
            job.update(status="failed", step="备份任务发生内部错误")
        finally:
            try:
                shutil.rmtree(work, ignore_errors=True)
                if job["status"] != "completed":
                    (self.root / job["name"]).unlink(missing_ok=True)
                with self.lock:
                    job["finished"] = time.time()
                    self.save(job)
                    self.audit(job["status"], job_id)
                    if job["scheduled"] and job["status"] == "completed":
                        automatic = [item for item in self.jobs() if item["scheduled"] and item["status"] == "completed"]
                        for old in automatic[self._schedule()["keep"]:]:
                            self.delete(old)
            except OSError:
                LOG.exception("Could not finalize backup job %s", job_id)
            finally:
                with self.lock:
                    self.active = None
            if job["kind"] in ("backup", "restore"):
                self._notify(job)

    def _notify(self, job):
        recipient = os.getenv("SITE_BACKUP_NOTIFY_TO", "")
        if not recipient:
            return
        try:
            self.app.send_site_mail(recipient, "INTO 网站备份与恢复",
                                    f"{job['kind']} · {job['status']}\n{job['name']}\n{job['step']}")
        except Exception:
            LOG.warning("Backup notification failed for %s", job["id"])
            self.audit("notification_failed", job["id"])

    def _backup(self, job, key, work, progress, guarded=True):
        stage = work / "snapshot"
        stage.mkdir()
        if guarded:
            progress("等候网站写入完成")
            with self.gate.maintenance("backup"):
                archive.snapshot(self.app.db, self.roots, job["groups"], stage, progress)
        else:
            archive.snapshot(self.app.db, self.roots, job["groups"], stage, progress)
        plain = work / "archive.zip"
        metadata = {"created_at": datetime.fromtimestamp(job["created"], BEIJING).isoformat(),
                    "kind": "full" if set(job["groups"]) == set(archive.GROUPS) else "custom",
                    "origin": {"site_host": os.getenv("SITE_HOST", "127.0.0.1"),
                               "site_port": os.getenv("SITE_PORT", "8765"),
                               "public_url": os.getenv("SITE_PUBLIC_URL", ""),
                               "public_ip": os.getenv("SITE_PUBLIC_IP", ""),
                               "deployment_path": str(self.roots["source"]),
                               "memory_bytes": self.app.read_server_memory()["total_bytes"]}}
        if "database" in job["groups"]:
            with closing(sqlite3.connect(stage / "database" / "site.db")) as connection:
                admin = connection.execute("SELECT username,created_at,last_login_at FROM admins WHERE id=1").fetchone()
                metadata["administrator"] = (
                    {"username": admin[0], "email": admin[0] if "@" in admin[0] else None,
                     "role": "superadmin", "status": "active", "created_at": admin[1], "last_login_at": admin[2]}
                    if admin else None
                )
                settings = dict(connection.execute(
                    "SELECT key,value FROM settings WHERE key IN ('site_title','github_url')"
                ))
                metadata["site"] = settings
        job["files"] = archive.build_zip(plain, stage, self.roots, job["groups"], metadata, progress)
        encrypted = work / "archive.into"
        archive.seal(plain, encrypted, key, lambda size: progress("加密备份", size=size))
        job["bytes"] = encrypted.stat().st_size
        os.replace(encrypted, self.root / job["name"])

    def _read_archive(self, job, key, source, work, progress, rollback_key):
        previous = self.job(source)
        encrypted = self.root / previous["name"]
        if not encrypted.is_file():
            raise ValueError("备份文件不存在")
        if shutil.disk_usage(work).free < encrypted.stat().st_size + 32 * archive.CHUNK:
            raise ValueError("剩余空间不足，无法展开备份")
        plain = work / "archive.zip"
        archive.unseal(encrypted, plain, key, lambda size: progress("验证加密备份", size=size))
        selected = job["groups"] if job["kind"] in ("restore", "export") else []
        if selected:
            with zipfile.ZipFile(plain) as zipped:
                unpacked = sum(item.file_size for item in zipped.infolist()
                               if item.filename.split("/")[0] in selected
                               or ("integrations" in selected and item.filename == "runtime/environment.json"))
            if shutil.disk_usage(work).free < unpacked + 32 * archive.CHUNK:
                raise ValueError("剩余空间不足，无法暂存待恢复数据")
        manifest = archive.inspect_zip(plain, work, selected, progress)
        job["manifest"] = manifest
        job["files"] = manifest["file_count"]
        if job["kind"] == "export":
            self._export_public(job, work, progress)
            return
        selected = tuple(selected)
        if not selected:
            with self.lock:
                previous["integrity"] = "verified"
                previous["groups"] = manifest["groups"]
                previous["version"] = manifest["version"]
                self.save(previous)
            return
        if job["setup"] and not set(archive.LIVE_GROUPS).issubset(selected):
            raise ValueError("新站恢复必须包含数据库和两类上传资源")
        if manifest.get("version") != archive.site_version(self.roots["source"]):
            raise ValueError("网站版本不同，请先部署与备份版本匹配的源码，再正常升级")
        if "database" in selected:
            self._check_database(work / "database" / "site.db")
        if "integrations" in selected:
            config_path = work / "runtime" / "environment.json"
            if not config_path.is_file() or config_path.stat().st_size > 128 * 1024:
                raise ValueError("缺少可移植配置或配置文件过大")
            archive.saved_integrations(config_path)
        if job["setup"]:
            self._ensure_uninitialized()
        rollback_work = work / "rollback"
        try:
            with self.gate.maintenance("restore"):
                self._check_asset_references(work, selected)
                if job["setup"]:
                    self._ensure_uninitialized()
                else:
                    progress("创建恢复前安全备份")
                    rollback_work.mkdir()
                    safety_id = secrets.token_hex(16)
                    safety_groups = (*archive.LIVE_GROUPS, "runtime") if "integrations" in selected else archive.LIVE_GROUPS
                    safety = {**job, "id": safety_id, "kind": "backup", "groups": list(safety_groups),
                              "setup": False, "scheduled": False,
                              "name": job["name"].replace(".into", "_rollback.into")}
                    self._backup(safety, rollback_key, rollback_work, progress, guarded=False)
                    safety.update(status="completed", step="恢复前安全备份", integrity="pending", finished=time.time())
                    with self.lock:
                        self.save(safety)
                    job["rollback_backup"] = safety_id
                progress("切换网站数据", cancellable=False)
                self._install(work, selected, job_id=job["id"])
        finally:
            shutil.rmtree(rollback_work, ignore_errors=True)
        job["report"] = {"restored": list(selected), "skipped": sorted(set(manifest["groups"]) - set(selected)),
                         "manual": ["新服务器域名、端口、证书与反向代理需按部署说明配置。",
                                    "已配置的新服务器环境变量优先于恢复的外部服务凭据。"]}

    def _export_public(self, job, work, progress):
        uploads = work / "uploads"
        target = work / "export"
        name = job["export_path"]
        if name:
            source = uploads / name
            if not source.is_file():
                raise ValueError("在备份中找不到该公开资源")
            with source.open("rb") as reader, target.open("xb") as writer:
                archive.copy_stream(reader, writer, lambda size: progress("导出公开文件", 1, size))
            job["files"] = 1
        else:
            with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED, compresslevel=2) as zipped:
                count = 0
                for count, (relative, source) in enumerate(archive._tree(uploads), 1):
                    with source.open("rb") as reader, zipped.open(relative, "w", force_zip64=True) as writer:
                        archive.copy_stream(reader, writer, lambda _: progress("打包公开资源 " + relative, count))
            job["files"] = count
        job["bytes"] = target.stat().st_size
        os.replace(target, self.root / job["name"])

    def _ensure_uninitialized(self):
        with closing(self.app.db()) as connection:
            if connection.execute("SELECT 1 FROM admins WHERE id=1").fetchone():
                raise ValueError("网站已经初始化")

    def _check_database(self, path):
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("数据库完整性检查失败")
            required = {"admins", "settings", "media", "comments", "files"}
            tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not required.issubset(tables) or not connection.execute(
                "SELECT 1 FROM admins WHERE id=1 AND length(password_hash)=32"
            ).fetchone():
                raise ValueError("数据库缺少网站业务表或管理员账户")
            archive.revoke_sessions(connection)
            connection.commit()

    def _check_asset_references(self, work, selected):
        if not set(selected).intersection(archive.LIVE_GROUPS):
            return
        database = work / "database" / "site.db" if "database" in selected else self.roots["database"]
        private = work / "private" if "private" in selected else self.roots["private"]
        uploads = work / "uploads" if "uploads" in selected else self.roots["uploads"]
        with closing(sqlite3.connect(database)) as connection:
            for name, size in connection.execute("SELECT storage,size FROM files"):
                if (not isinstance(name, str) or "/" in name or not archive._name_valid(name)
                        or not (private / name).is_file() or (private / name).stat().st_size != size):
                    raise ValueError("所选数据库与私有附件不匹配，请恢复同一份备份中的两个分类")
            for media in connection.execute("SELECT url,thumbnail_url,video_url FROM media"):
                for value in media:
                    if not isinstance(value, str) or not value.startswith("/uploads/"):
                        continue
                    name = unquote(urlsplit(value).path[len("/uploads/"):])
                    if not archive._name_valid(name) or not (uploads / name).is_file():
                        raise ValueError("所选数据库与公开媒体不匹配，请恢复同一份备份中的两个分类")

    def _install(self, work, selected, job_id):
        operations = [{"group": group, "had_target": self.roots[group].exists()} for group in selected]
        # Write the journal before creating the first same-volume staging file.
        _write_json(self.journal, {"id": job_id, "operations": operations, "committed": False})
        try:
            for group in selected:
                target = self.roots[group]
                if group == "uploads" and os.path.ismount(target):
                    raise ValueError("上传目录是独立挂载点，请在新站使用恢复部署布局")
                staged = target.with_name(target.name + ".incoming-" + job_id)
                if group == "database":
                    with closing(self.app.db()) as connection:
                        if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                            raise ValueError("数据库仍有外部写入连接")
                        connection.execute("PRAGMA journal_mode=DELETE")
                    shutil.copyfile(work / group / "site.db", staged)
                    if os.name != "nt":
                        staged.chmod(0o600)
                elif group == "integrations":
                    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(descriptor, "wb") as output, (work / "runtime" / "environment.json").open("rb") as source:
                        shutil.copyfileobj(source, output, archive.CHUNK)
                elif (work / group).exists():
                    shutil.copytree(work / group, staged)
                else:
                    staged.mkdir()
                if group == "private" and os.name != "nt":
                    staged.chmod(0o700)
            for operation in operations:
                target = self.roots[operation["group"]]
                if operation["had_target"]:
                    target.rename(target.with_name(target.name + ".before-" + job_id))
                target.with_name(target.name + ".incoming-" + job_id).rename(target)
            self.app.initialize(keep_admin=True)
            with closing(self.app.db()) as connection, connection:
                if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("恢复后的数据库未通过健康检查")
                archive.revoke_sessions(connection)
                connection.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('admin_managed_by_database','1')")
            _write_json(self.journal, {"id": job_id, "operations": operations, "committed": True})
        except Exception:
            self.repair_restore()
            raise
        self.repair_restore()

    @staticmethod
    def _remove(path):
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    def repair_restore(self):
        journal = _read_json(self.journal, None)
        if not journal:
            return
        job_id = journal["id"]
        if not JOB_ID.fullmatch(job_id):
            raise RuntimeError("无效的恢复事务日志")
        for operation in reversed(journal["operations"]):
            group = operation["group"]
            target = self.roots[group]
            old = target.with_name(target.name + ".before-" + job_id)
            staged = target.with_name(target.name + ".incoming-" + job_id)
            if journal["committed"]:
                self._remove(old)
            elif old.exists() or not operation["had_target"] and not staged.exists():
                if group == "database":
                    for suffix in ("-wal", "-shm"):
                        target.with_name(target.name + suffix).unlink(missing_ok=True)
                self._remove(target)
                if old.exists():
                    old.rename(target)
            self._remove(staged)
        self.journal.unlink()

    def delete(self, job):
        if self.active and job["id"] in self.active:
            raise RequestError(409, "该备份正在使用")
        if job["status"] == "uploading":
            (self.root / (job["id"] + ".upload")).unlink(missing_ok=True)
        (self.root / job["name"]).unlink(missing_ok=True)
        (self.root / (job["id"] + ".json")).unlink(missing_ok=True)
        self.audit("delete", job["id"])

    def status(self, job_prefix):
        jobs = self.jobs()
        if job_prefix == "setup":
            jobs = [job for job in jobs if job["setup"]]
        return {"jobs": jobs, "free": shutil.disk_usage(self.root).free,
                "used": sum(job["bytes"]
                            for job in jobs if job["status"] == "completed"
                            and job["kind"] in ("backup", "upload", "export")),
                "schedule": self._schedule(), "configured_key": bool(os.getenv("SITE_BACKUP_KEY")),
                "target": {"os": platform.system(), "architecture": platform.machine(),
                           "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                           "version": archive.site_version(self.roots["source"]),
                           "site_url": os.getenv("SITE_PUBLIC_URL", ""),
                           "site_port": os.getenv("SITE_PORT", "8765")}}

    def _step_up(self, password):
        if not isinstance(password, str) or not password or len(password) > 512:
            raise RequestError(401, "请输入当前管理员密码")
        with self.reauth_lock:
            if time.monotonic() < self.reauth_after:
                raise RequestError(429, "请稍等后再验证")
            with closing(self.app.db()) as connection:
                row = connection.execute("SELECT salt,password_hash FROM admins WHERE id=1").fetchone()
            if row and any(hmac.compare_digest(
                self.app.password_hash(password, row["salt"], iterations), row["password_hash"]
            ) for iterations in (self.app.PASSWORD_ITERATIONS, self.app.LEGACY_PASSWORD_ITERATIONS)):
                return
            self.reauth_after = time.monotonic() + 3
            raise RequestError(403, "管理员密码不正确")

    def _key(self, data):
        return archive.recovery_key(data.get("key") or os.getenv("SITE_BACKUP_KEY", ""))

    def _upload_begin(self, data, setup):
        size = data.get("size")
        if type(size) is not int or not 0 < size <= archive.MAX_BYTES + archive.CHUNK:
            raise ValueError("上传文件大小无效")
        if shutil.disk_usage(self.root).free < size + 32 * archive.CHUNK:
            raise ValueError("剩余空间不足，无法接收备份")
        job_id = secrets.token_hex(16)
        job = {"id": job_id, "kind": "upload", "status": "uploading", "created": time.time(),
               "finished": None, "step": "等待上传", "bytes": 0, "files": 0, "size": size,
               "setup": setup, "scheduled": False, "encrypted": True,
               "name": f"Uploaded_{job_id}.into", "groups": [], "events": []}
        with self.lock:
            if any(item["status"] == "uploading" for item in self.jobs()):
                raise RequestError(409, "已有上传任务，请继续或删除该任务")
            self.save(job)
            self.audit("upload", job_id)
        return job

    def _upload_chunk(self, handler, job_id, setup):
        offset = handler.headers.get("X-Upload-Offset", "")
        length = handler.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,13}", offset) or not re.fullmatch(r"[0-9]{1,8}", length):
            raise ValueError("上传分块参数无效")
        offset, length = int(offset), int(length)
        if not 0 < length <= UPLOAD_LIMIT:
            raise RequestError(413, "上传分块超过限制")
        handler.connection.settimeout(45)
        content = handler.rfile.read(length)
        if len(content) != length:
            raise ValueError("未收到完整上传分块")
        with self.lock:
            job = self.job(job_id)
            if job["setup"] != setup or job["status"] != "uploading":
                raise RequestError(409, "该上传任务已结束")
            path = self.root / (job_id + ".upload")
            current = path.stat().st_size if path.exists() else 0
            if current != offset or offset + length > job["size"]:
                raise RequestError(409, "上传位置已变更，请刷新上传进度")
            with path.open("ab") as output:
                output.write(content)
            job["bytes"] = path.stat().st_size
            if job["bytes"] == job["size"]:
                with path.open("rb") as uploaded:
                    if uploaded.read(len(archive.MAGIC)) != archive.MAGIC:
                        self.delete(job)
                        raise ValueError("上传文件不是受支持的 INTO 加密备份")
                path.rename(self.root / job["name"])
                job.update(status="completed", finished=time.time(), step="上传完成，等待校验")
            self.save(job)
        return job

    def _grant(self, handler, job_id):
        job = self.job(job_id)
        if not (self.root / job["name"]).is_file():
            raise RequestError(404, "备份文件尚未生成")
        ticket = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(handler.headers["Authorization"][7:].encode()).hexdigest()
        with self.lock:
            now = time.time()
            self.grants = {key: value for key, value in self.grants.items() if value[2] > now}
            self.grants[ticket] = (job_id, token_hash, now + 3600)
        relative = f"/api/admin/backups/download/{job_id}"
        handler.send_response(204)
        cookie = f"into-backup={ticket}; Path={relative}; Max-Age=3600; HttpOnly; SameSite=Strict"
        if os.getenv("SITE_BACKUP_LOCAL_HTTP") != "1":
            cookie += "; Secure"
        handler.send_header("Set-Cookie", cookie)
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()

    def _download(self, handler, job_id):
        from http.cookies import CookieError, SimpleCookie
        try:
            cookie = SimpleCookie(handler.headers.get("Cookie", ""))
        except CookieError:
            raise RequestError(403, "下载授权无效") from None
        grant = self.grants.get(cookie["into-backup"].value) if "into-backup" in cookie else None
        if not grant or grant[0] != job_id or grant[2] < time.time():
            raise RequestError(403, "下载授权已失效，请重新验证")
        with self.gate.request(False), closing(self.app.db()) as connection:
            if not connection.execute("SELECT 1 FROM sessions WHERE token_hash=? AND expires_at>?",
                                      (grant[1], int(time.time()))).fetchone():
                raise RequestError(403, "管理员会话已失效")
        with self.lock:
            job = self.job(job_id)
            path = self.root / job["name"]
            if not path.is_file():
                raise RequestError(404, "备份文件不存在")
            file = path.open("rb")
        with file:
            size = os.fstat(file.fileno()).st_size
            start, end, status = 0, size - 1, 200
            header = handler.headers.get("Range")
            if header:
                match = re.fullmatch(r"bytes=([0-9]{0,16})-([0-9]{0,16})", header)
                if match and (match[1] or match[2]):
                    if match[1]:
                        start = int(match[1])
                        end = min(end, int(match[2])) if match[2] else end
                    else:
                        start = max(0, size - int(match[2]))
                        if int(match[2]) == 0:
                            start = size
                if not match or not (match[1] or match[2]) or start > end or start >= size:
                    handler.send_response(416)
                    handler.send_header("Content-Range", f"bytes */{size}")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return
                status = 206
            self.audit("download", job_id)
            handler.send_response(status)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Content-Disposition", f'attachment; filename="{job["name"]}"')
            handler.send_header("Cache-Control", "private, no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Content-Length", str(end - start + 1))
            if status == 206:
                handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            handler.end_headers()
            if handler.command == "HEAD":
                return
            file.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = file.read(min(archive.CHUNK, remaining))
                if not chunk:
                    return
                handler.wfile.write(chunk)
                remaining -= len(chunk)

    def dispatch(self, handler, path):
        setup = path == "/api/setup" or path.startswith("/api/setup/")
        prefix = "/api/setup" if setup else "/api/admin/backups"
        action = path[len(prefix):].lstrip("/")
        method = handler.command
        try:
            if not setup and action.startswith("download/") and method in ("GET", "HEAD"):
                return self._download(handler, action.split("/", 1)[1])
            if setup:
                if self.gate.mode == "restore":
                    initialized = False
                else:
                    with self.gate.request(False), closing(self.app.db()) as connection:
                        initialized = bool(connection.execute("SELECT 1 FROM admins WHERE id=1").fetchone())
                token = os.getenv("SITE_SETUP_TOKEN", "")
                if not action and method == "GET":
                    return handler.send_json(200, {"initialized": initialized, "available": len(token) >= 32})
                supplied = handler.headers.get("X-Setup-Token", "").encode()
                if len(token) < 32 or not hmac.compare_digest(token.encode(), supplied):
                    raise RequestError(403, "服务器初始化令牌不正确")
                if initialized:
                    # A setup job can report its result briefly after the one-time entrance closes.
                    if method == "GET" and action.startswith("job/"):
                        job = self.job(action.split("/", 1)[1])
                        if job["setup"] and time.time() - job["created"] < 3600:
                            return handler.send_json(200, job)
                    raise RequestError(409, "网站已经初始化")
            else:
                with self.gate.request(False):
                    if not handler.require_admin():
                        raise RequestError(401, "请重新登录")
            if method == "GET" and action in ("", "jobs"):
                return handler.send_json(200, self.status("setup" if setup else "admin"))
            if method == "GET" and action.startswith("job/"):
                job = self.job(action.split("/", 1)[1])
                if setup and not job["setup"]:
                    raise RequestError(404, "未找到初始化任务")
                return handler.send_json(200, job)
            if method == "PUT" and action.startswith("upload/"):
                return handler.send_json(200, self._upload_chunk(handler, action.split("/", 1)[1], setup))
            if method != "POST":
                raise RequestError(404, "未找到备份接口")
            data = handler.read_json()
            if not isinstance(data, dict):
                raise ValueError("参数格式无效")
            if not setup:
                with self.gate.request(False):
                    self._step_up(data.get("password"))
            if action == "initialize" and setup:
                return handler.send_json(201, self._fresh_setup(data))
            if action == "upload":
                return handler.send_json(201, self._upload_begin(data, setup))
            if action == "backup" and not setup:
                groups = self._groups(data.get("groups", list(archive.GROUPS)), archive.GROUPS)
                return handler.send_json(202, self.enqueue("backup", self._key(data), groups))
            if action == "schedule" and not setup:
                frequency, at, keep = data.get("frequency"), data.get("time"), data.get("keep")
                if (frequency not in ("off", "daily", "weekly", "monthly")
                        or not isinstance(at, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at)
                        or type(keep) is not int or not 1 <= keep <= 90):
                    raise ValueError("定时备份时间或保留数量无效")
                if frequency != "off":
                    archive.recovery_key(os.getenv("SITE_BACKUP_KEY", ""))
                with self.lock:
                    existing = self._schedule()
                    new = {"frequency": frequency, "time": at, "keep": keep}
                    if existing["frequency"] == frequency and existing.get("period"):
                        new["period"] = existing["period"]
                    _write_json(self.schedule_file, new)
                    self.audit("schedule")
                return handler.send_json(200, new)
            if action == "delete":
                ids = data.get("ids")
                if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(not isinstance(i, str) for i in ids):
                    raise ValueError("请选择有效备份")
                with self.lock:
                    candidates = [self.job(job_id) for job_id in dict.fromkeys(ids)]
                    for job in candidates:
                        if setup and not job["setup"]:
                            raise RequestError(404, "未找到初始化任务")
                        if self.active and job["id"] in self.active:
                            raise RequestError(409, "所选备份正在使用")
                    for job in candidates:
                        self.delete(job)
                return handler.send_json(200, {"ok": True})
            if action in ("verify", "restore", "export", "cancel", "grant"):
                job = self.job(data.get("id"))
                if setup and not job["setup"]:
                    raise RequestError(404, "未找到初始化任务")
                if action == "cancel":
                    with self.lock:
                        if not self.active or job["id"] != self.active[0]:
                            raise RequestError(409, "任务已经结束")
                        if self.gate.mode == "restore":
                            raise RequestError(409, "正在执行数据切换，请等候完成")
                        self.cancel.set()
                        self.audit("cancel", job["id"])
                    return handler.send_json(202, {"ok": True})
                if action == "grant" and not setup:
                    return self._grant(handler, job["id"])
                if action == "export" and not setup:
                    relative = data.get("file", "")
                    if (not isinstance(relative, str) or len(relative) > 2048
                            or relative and not archive.valid_upload_name(relative)):
                        raise ValueError("公开资源文件路径无效")
                    return handler.send_json(202, self.enqueue("export", self._key(data), ("uploads",),
                                                               job["id"], export=relative))
                if action in ("verify", "restore"):
                    groups = () if action == "verify" else self._groups(
                        data.get("groups", list(archive.LIVE_GROUPS)), (*archive.LIVE_GROUPS, "integrations"))
                    rollback = None if setup or action == "verify" else archive.recovery_key(
                        os.getenv("SITE_BACKUP_KEY") or data.get("rollbackKey") or data.get("key", ""))
                    return handler.send_json(202, self.enqueue(action, self._key(data), groups, job["id"],
                                                               setup=setup, rollback_key=rollback))
            raise RequestError(404, "未找到备份接口")
        except RequestError as exc:
            return handler.send_json(exc.status, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except ValueError as exc:
            return handler.send_json(400, {"error": str(exc)})
        except (OSError, sqlite3.Error):
            LOG.exception("Backup API failure")
            return handler.send_json(503, {"error": "备份服务暂时不可用"})

    @staticmethod
    def _groups(groups, allowed):
        if not isinstance(groups, list) or not groups or any(group not in allowed for group in groups):
            raise ValueError("请选择有效的备份或恢复分类")
        return tuple(group for group in allowed if group in groups)

    def _fresh_setup(self, data):
        username = data.get("username", "")
        password = data.get("newPassword", "")
        title = data.get("siteTitle", "")
        if not isinstance(username, str) or not re.fullmatch(r"[^@\s]{1,128}@[^@\s]{1,128}", username):
            raise ValueError("请输入有效的管理员邮箱")
        if (not isinstance(password, str) or not 12 <= len(password) <= 512
                or not isinstance(title, str) or len(title) > 120):
            raise ValueError("密码须为 12 至 512 个字符，网站名称最多 120 个字符")
        with self.lock, self.gate.request(True), closing(self.app.db()) as connection, connection:
            if self.active:
                raise RequestError(409, "已有初始化任务正在运行")
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM admins WHERE id=1").fetchone():
                raise RequestError(409, "网站已经初始化")
            salt = secrets.token_bytes(24)
            connection.execute("INSERT INTO admins(id,username,salt,password_hash,created_at) VALUES(1,?,?,?,?)",
                               (username.strip().lower(), salt, self.app.password_hash(password, salt), self.app.now_iso()))
            connection.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('admin_managed_by_database','1')")
            if title.strip():
                connection.execute("UPDATE settings SET value=? WHERE key='site_title'", (title.strip(),))
        self.audit("initialize")
        return {"ok": True}
