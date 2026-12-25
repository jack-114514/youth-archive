"""Portable, authenticated archives for the VPS deployment."""
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import stat
import struct
import subprocess
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

CHUNK = 1024 * 1024
MAX_BYTES = 48 * 1024 ** 3
MAX_FILES = 150_000
MAGIC = b"INTO-SITE-BACKUP\x01"
GROUPS = ("database", "uploads", "private", "source", "runtime")
LIVE_GROUPS = ("database", "uploads", "private")
SOURCE_DIRS = ("app", "components", "public", "server", "vps-app", "deploy", "docs",
               "db", "drizzle", "worker", "examples", "tests", "scripts")
SOURCE_FILES = ("README.md", "VERSION", "package.json", "package-lock.json", "tsconfig.json",
                "next.config.mjs", "vite.config.ts", "postcss.config.mjs", "drizzle.config.ts",
                "next-env.d.ts", "eslint.config.mjs", "requirements.txt", "Dockerfile",
                "compose.yaml", "compose.recovery.yaml", "install.sh", ".dockerignore")
ENV_KEYS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM",
            "SMTP_SECURITY", "PASSWORD_CODE_PEPPER", "TURNSTILE_SECRET_KEY", "DEEPSEEK_API_KEY")
UPLOAD_EXTENSION = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".webm", ".avif",
                    ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac", ".mov"}


def recovery_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError("恢复密钥须为 64 位十六进制随机密钥")
    return bytes.fromhex(value)


def saved_integrations(path):
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as file:
        values = json.load(file)
    if not isinstance(values, dict) or any(
        key not in ENV_KEYS or not isinstance(value, str) or len(value) > 8192
        or any(char in value for char in ("\x00", "\r", "\n"))
        for key, value in values.items()
    ):
        raise ValueError("备份中的外部服务配置无效")
    return values


def integration_setting(key, default=""):
    override = os.environ.get(key)
    if override is not None:
        return override
    path = Path(os.getenv("SITE_DATA_DIR", "/opt/memory-archive/data")) / "site-integrations.json"
    try:
        return saved_integrations(path).get(key, default)
    except (OSError, ValueError):
        return default


def _cipher(key, nonce, tag=None):
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    return Cipher(algorithms.AES(key), modes.GCM(nonce, tag), backend=default_backend())


def seal(source, target, key, progress):
    size = source.stat().st_size
    if size > MAX_BYTES:
        raise ValueError("压缩包超过当前格式的大小上限")
    nonce = secrets.token_bytes(12)
    header = MAGIC + nonce + struct.pack(">Q", size)
    encryptor = _cipher(key, nonce).encryptor()
    encryptor.authenticate_additional_data(header)
    with source.open("rb") as reader, target.open("xb") as writer:
        writer.write(header)
        while True:
            chunk = reader.read(CHUNK)
            if not chunk:
                break
            writer.write(encryptor.update(chunk))
            progress(writer.tell())
        writer.write(encryptor.finalize())
        writer.write(encryptor.tag)


def unseal(source, target, key, progress):
    from cryptography.exceptions import InvalidTag
    header_size = len(MAGIC) + 20
    with source.open("rb") as reader:
        header = reader.read(header_size)
        if len(header) != header_size or not header.startswith(MAGIC):
            raise ValueError("备份格式或版本不受支持")
        size = struct.unpack(">Q", header[-8:])[0]
        if size > MAX_BYTES or source.stat().st_size != header_size + size + 16:
            raise ValueError("备份文件长度无效")
        reader.seek(header_size + size)
        decryptor = _cipher(key, header[len(MAGIC):-8], reader.read(16)).decryptor()
        decryptor.authenticate_additional_data(header)
        reader.seek(header_size)
        with target.open("xb") as writer:
            remaining = size
            while remaining:
                chunk = reader.read(min(CHUNK, remaining))
                if not chunk:
                    raise ValueError("备份文件读取中断")
                remaining -= len(chunk)
                writer.write(decryptor.update(chunk))
                progress(size - remaining)
            try:
                writer.write(decryptor.finalize())
            except InvalidTag:
                raise ValueError("恢复密钥不正确或备份文件已被修改") from None


def copy_stream(reader, writer, tick):
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = reader.read(CHUNK)
        if not chunk:
            break
        writer.write(chunk)
        digest.update(chunk)
        total += len(chunk)
        tick(total)
    return total, digest.hexdigest()


def _regular(path):
    metadata = path.lstat()
    return stat.S_ISREG(metadata.st_mode) and not (
        getattr(metadata, "st_file_attributes", 0) & 0x400
    )


def _tree(root, source=False):
    if not root.exists():
        return
    if root.is_symlink() or (getattr(root.lstat(), "st_file_attributes", 0) & 0x400):
        raise ValueError("备份目录不得为符号链接或重解析点")
    excluded = {"node_modules", "__pycache__", "backups", "backups-v1", "cache", "logs", "tmp"}
    for parent, dirs, files in os.walk(root, followlinks=False):
        base = Path(parent)
        dirs[:] = sorted(name for name in dirs if name.lower() not in excluded
                         and not name.startswith(".") and not (base / name).is_symlink()
                         and not (getattr((base / name).lstat(), "st_file_attributes", 0) & 0x400))
        for name in sorted(files):
            file = base / name
            if name.startswith(".") or not _regular(file):
                continue
            if source and (file.suffix.lower() in {".pem", ".key", ".pfx", ".p12", ".sqlite", ".db",
                                                   ".pyc", ".enc", ".zip", ".bak", ".log", ".mmdb"}
                           or re.search(r"(^|[._-])(secrets?|credentials?|password|env)([._-]|$)", name, re.I)
                           and name not in {"next-env.d.ts", "site.env.example"}):
                continue
            yield file.relative_to(root).as_posix(), file


def _git(root, *args):
    try:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=8, check=True)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def site_version(root):
    if (root / "package.json").is_file():
        return json.loads((root / "package.json").read_text(encoding="utf-8")).get("version", "")
    return ""


def snapshot(connection_factory, roots, groups, stage, tick):
    """Caller holds the site's write gate while copying the live data and files."""
    entries = []
    for group in ("uploads", "private"):
        if group in groups:
            entries.extend((group, relative, file) for relative, file in _tree(roots[group]))
    if len(entries) > MAX_FILES:
        raise ValueError("文件数量超过备份格式限制")
    size = sum(file.stat().st_size for _, _, file in entries)
    if "database" in groups:
        size += roots["database"].stat().st_size + 32 * CHUNK
        wal = roots["database"].with_name("site.db-wal")
        if wal.exists():
            size += wal.stat().st_size
    if size > MAX_BYTES or shutil.disk_usage(stage).free < size * 3 + 32 * CHUNK:
        raise ValueError("备份范围太大或服务器剩余空间不足")
    if "database" in groups:
        destination = stage / "database" / "site.db"
        destination.parent.mkdir()
        with closing(connection_factory()) as original, closing(sqlite3.connect(destination)) as copy:
            original.backup(copy, pages=128, progress=lambda *_: tick("快照数据库"))
            copy.execute("PRAGMA journal_mode=DELETE")
            revoke_sessions(copy)
            copy.commit()
    for group, relative, file in entries:
        tick("快照 " + group)
        target = stage / group / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        # The web and mobile APIs write uploads to fresh names and remove old
        # versions by unlinking. Pin those immutable files before releasing writers.
        try:
            os.link(file, target)
        except OSError:
            with file.open("rb") as reader, target.open("xb") as writer:
                copy_stream(reader, writer, lambda _: tick("快照 " + group))


def revoke_sessions(connection):
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("sessions", "admin_app_sessions", "password_change_codes"):
        if table in tables:
            connection.execute(f"DELETE FROM {table}")


def _members(groups, roots, stage):
    for group in ("database", "uploads", "private"):
        if group in groups:
            for relative, path in _tree(stage / group):
                yield f"{group}/{relative}", path
    if "source" in groups:
        root = roots["source"]
        for filename in SOURCE_FILES:
            file = root / filename
            if file.is_file() and _regular(file):
                yield f"source/{filename}", file
        for folder in SOURCE_DIRS:
            for relative, path in _tree(root / folder, source=True):
                yield f"source/{folder}/{relative}", path
    if "runtime" in groups:
        for relative, path in _tree(roots["runtime"]):
            yield f"runtime/files/{relative}", path


def build_zip(destination, stage, roots, groups, metadata, tick):
    entries = list(_members(groups, roots, stage))
    names = {name.casefold() for name, _ in entries}
    if len(names) != len(entries) or any(not _name_valid(name) for name, _ in entries):
        raise ValueError("网站文件含重复名称或新服务器无法安全使用的文件路径")
    size = sum(path.stat().st_size for _, path in entries)
    if len(entries) > MAX_FILES or size > MAX_BYTES or shutil.disk_usage(stage).free < size * 2 + 32 * CHUNK:
        raise ValueError("剩余磁盘空间不足或文件超出备份格式限制")
    root = roots["source"]
    git = {"commit": _git(root, "rev-parse", "HEAD"), "branch": _git(root, "branch", "--show-current"),
           "dirty": bool(_git(root, "status", "--porcelain"))}
    manifest = {
        "format": 1, "application": "into-youth-archive", "groups": list(groups), "files": {},
        "version": site_version(root), "git": git, "environment": {
            "os": platform.platform(), "architecture": platform.machine(), "cpu_count": os.cpu_count(),
            "cpu_model": platform.processor(), "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version, "disk_total": shutil.disk_usage(stage).total,
        }, **metadata,
    }
    with zipfile.ZipFile(destination, "x", zipfile.ZIP_DEFLATED, compresslevel=2) as archive:
        for count, (name, path) in enumerate(entries, 1):
            with path.open("rb") as source, archive.open(name, "w", force_zip64=True) as output:
                length, checksum = copy_stream(source, output, lambda _: tick("压缩 " + name, count - 1))
            manifest["files"][name] = {"bytes": length, "sha256": checksum}
        if "runtime" in groups:
            name = "runtime/environment.json"
            settings = {**saved_integrations(roots["integrations"]),
                        **{key: os.environ[key] for key in ENV_KEYS if key in os.environ}}
            raw = json.dumps(settings).encode()
            archive.writestr(name, raw)
            manifest["files"][name] = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        manifest["snapshot_finished_at"] = datetime.now(timezone(timedelta(hours=8))).isoformat()
        manifest["file_count"] = len(manifest["files"])
        manifest["content_bytes"] = sum(spec["bytes"] for spec in manifest["files"].values())
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        summary = {key: value for key, value in manifest.items() if key != "files"}
        archive.writestr("01_基础信息/备份信息.txt", json.dumps(summary, ensure_ascii=False, indent=2))
        archive.writestr("03_部署与恢复/文件完整性校验清单.txt", "\n".join(
            f"{spec['sha256']}  {name}" for name, spec in manifest["files"].items()
        ))
        archive.writestr("README.txt",
                         "使用后台「备份与恢复」或首次初始化向导上传原始加密备份。\n"
                         "database、uploads、private 为可自动恢复的数据。source 和 runtime 供迁移参考。\n")
    return len(manifest["files"])


def _name_valid(name):
    parts = name.split("/")
    return (not PurePosixPath(name).is_absolute() and "\\" not in name
            and all(re.fullmatch(r"[^\x00-\x1f<>:\"|?*]{1,255}", part)
                    and part not in {".", ".."} and not part.endswith((" ", "."))
                    and not re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part, re.I)
                    for part in parts))


def valid_upload_name(name):
    return (_name_valid(name) and all(not part.startswith(".") for part in name.split("/"))
            and Path(name).suffix.lower() in UPLOAD_EXTENSION)


def inspect_zip(path, output, selected, tick):
    """Verify authenticated input and extract only selected data, never application code."""
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        keys = {member.filename.casefold() for member in members}
        if (len(keys) != len(members) or len(keys) > MAX_FILES + 8
                or sum(member.file_size for member in members) > MAX_BYTES):
            raise ValueError("压缩包包含重复条目或超过解包上限")
        for member in members:
            mode = stat.S_IFMT(member.external_attr >> 16)
            if not _name_valid(member.filename) or member.is_dir() or mode not in (0, stat.S_IFREG):
                raise ValueError("压缩包包含非法文件路径或文件类型")
        info = archive.getinfo("manifest.json")
        if info.file_size > 32 * CHUNK:
            raise ValueError("备份清单过大")
        manifest = json.loads(archive.read(info))
        if manifest.get("format") != 1 or manifest.get("application") != "into-youth-archive":
            raise ValueError("备份版本与当前程序不兼容")
        files = manifest["files"]
        groups = manifest["groups"]
        if not isinstance(groups, list) or any(group not in GROUPS for group in groups):
            raise ValueError("备份分类无效")
        coverage = set(selected) - {"integrations"}
        if "integrations" in selected:
            coverage.add("runtime")
        if not coverage.issubset(groups):
            raise ValueError("备份缺少选定的恢复内容")
        names = set(archive.namelist())
        allowed_notes = {"manifest.json", "01_基础信息/备份信息.txt", "README.txt",
                         "03_部署与恢复/文件完整性校验清单.txt"}
        if names - allowed_notes != set(files):
            raise ValueError("备份清单与实际文件不一致")
        if "database" in groups and "database/site.db" not in files:
            raise ValueError("缺少网站数据库")
        for count, (name, specification) in enumerate(files.items(), 1):
            group, relative = name.split("/", 1)
            if group not in groups or (group == "database" and relative != "site.db"):
                raise ValueError("备份文件不属于允许的分类")
            member = archive.getinfo(name)
            if member.file_size != specification["bytes"]:
                raise ValueError("备份文件长度校验失败")
            if group in selected and group == "uploads" and not valid_upload_name(relative):
                raise ValueError("备份包含无法安全公开提供的上传文件")
            digest = hashlib.sha256()
            with archive.open(member) as reader:
                writer = None
                try:
                    if group in selected or ("integrations" in selected and name == "runtime/environment.json"):
                        target = output / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        writer = target.open("xb")
                    while True:
                        chunk = reader.read(CHUNK)
                        if not chunk:
                            break
                        digest.update(chunk)
                        if writer:
                            writer.write(chunk)
                        tick("验证 " + name, count - 1)
                finally:
                    if writer:
                        writer.close()
            if digest.hexdigest() != specification["sha256"]:
                raise ValueError("备份文件 SHA-256 校验失败")
    return {**{key: value for key, value in manifest.items() if key != "files"}, "file_count": len(files),
            "public_files": [name[len("uploads/"):] for name in files if name.startswith("uploads/")][:30]}


def main():
    import argparse
    import getpass
    import tempfile

    parser = argparse.ArgumentParser(description="在本机校验 INTO 加密备份，或导出经过校验的 ZIP / 单个分类。")
    parser.add_argument("backup", type=Path)
    parser.add_argument("--zip", type=Path, help="导出内部 ZIP，其中含敏感数据，请将其保存在私有目录")
    parser.add_argument("--category", choices=GROUPS, help="将一个分类作为普通文件导出")
    parser.add_argument("--output", type=Path, help="分类导出的新目录")
    options = parser.parse_args()
    if bool(options.category) != bool(options.output) or options.zip and options.category:
        parser.error("使用 --zip，或同时使用 --category 与 --output")
    destination = options.zip or options.output
    if destination and destination.exists():
        parser.error("目标已经存在")
    parent = destination.resolve().parent if destination else None
    key = recovery_key(getpass.getpass("备份恢复密钥："))
    with tempfile.TemporaryDirectory(prefix="into-verify-", dir=parent) as temp:
        folder = Path(temp)
        plain = folder / "verified.zip"
        if shutil.disk_usage(folder).free < options.backup.stat().st_size:
            parser.error("磁盘空间不足")
        unseal(options.backup, plain, key, lambda _: None)
        # Safe verification only. Category export is a manual local operation.
        manifest = inspect_zip(plain, folder, (), lambda *_: None)
        if options.zip:
            with plain.open("rb") as source, options.zip.open("xb") as output:
                if os.name != "nt":
                    os.fchmod(output.fileno(), 0o600)
                shutil.copyfileobj(source, output, CHUNK)
        if options.category:
            if options.category not in manifest["groups"]:
                parser.error("备份不含选定分类")
            extract = folder / "extract"
            extract.mkdir(mode=0o700)
            inspect_zip(plain, extract, [options.category], lambda *_: None)
            target = extract / options.category
            target.mkdir(mode=0o700, exist_ok=True)
            # The staging directory is created on the destination volume.
            target.rename(options.output)
        print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
