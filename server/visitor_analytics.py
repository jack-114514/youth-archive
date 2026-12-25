"""First-party traffic measurement. Raw IP addresses and URLs are never stored."""
import ipaddress
import os
import re
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urlsplit

BEIJING = timezone(timedelta(hours=8))
PAGES = {"/", "/stories", "/memory", "/campus", "/timeline", "/notes", "/about", "/messages"}
BOT = re.compile(r"bot|spider|crawl|preview|headless|curl|wget|python|monitor", re.I)


@lru_cache(maxsize=8)
def _networks(spec):
    return tuple(ipaddress.ip_network(value.strip()) for value in spec.split(",") if value.strip())


def client_ip(peer, headers):
    address = ipaddress.ip_address(peer)
    address = getattr(address, "ipv4_mapped", None) or address
    try:
        trusted = _networks(os.getenv("SITE_TRUSTED_PROXIES", ""))
        cloudflare = _networks(os.getenv("SITE_CLOUDFLARE_PROXIES", ""))
        if any(address in network for network in cloudflare):
            return ipaddress.ip_address(headers.get("CF-Connecting-IP", ""))
        if any(address in network for network in trusted):
            # This header must be overwritten by the nearest configured proxy.
            return ipaddress.ip_address(headers.get("X-Real-IP", ""))
    except ValueError:
        pass
    return address


@lru_cache(maxsize=2)
def _reader(path):
    import maxminddb
    # The C reader can fail to open Unicode paths on Windows.
    return maxminddb.open_database(path, mode=maxminddb.Mode.MMAP)


@lru_cache(maxsize=2048)
def _lookup(address, path, hour):
    try:
        result = _reader(path).get(str(address)) or {}
        country_names = result.get("country", {}).get("names", {})
        city_names = result.get("city", {}).get("names", {})
        country = country_names.get("zh-CN") or country_names.get("en")
        name = city_names.get("zh-CN") or city_names.get("en")
        return country or "未知", name or "未知"
    except (OSError, ValueError, ImportError):
        return "未知", "未知"


def location(address):
    path = os.getenv("SITE_GEOIP_DB", "")
    return _lookup(address, path, int(time.time()) // 3600) if path and address.is_global else ("未知", "未知")


def initialize(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS traffic_visitors (
            id TEXT PRIMARY KEY, last_seen INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS traffic_activity ON traffic_visitors(last_seen);
        CREATE TABLE IF NOT EXISTS traffic_views (
            id INTEGER PRIMARY KEY, visitor TEXT NOT NULL, seen INTEGER NOT NULL,
            day TEXT NOT NULL, country TEXT NOT NULL, city TEXT NOT NULL,
            device TEXT NOT NULL, os TEXT NOT NULL, browser TEXT NOT NULL,
            page TEXT NOT NULL, source TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS traffic_time ON traffic_views(seen);
        CREATE INDEX IF NOT EXISTS traffic_days ON traffic_views(day,visitor);
        CREATE INDEX IF NOT EXISTS traffic_dedup ON traffic_views(visitor,page,seen);
    """)


def _dimensions(ua):
    tablet = "iPad" in ua or ("Android" in ua and "Mobile" not in ua)
    device = "平板" if tablet else "手机" if re.search("Mobile|iPhone|Android", ua) else "电脑"
    os_name = next((name for token, name in (
        ("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iOS"),
        ("iPad", "iPadOS"), ("Mac OS", "macOS"), ("Linux", "Linux"),
    ) if token in ua), "未知")
    browser = next((name for token, name in (
        ("MicroMessenger", "微信"), ("Edg", "Edge"), ("OPR", "Opera"),
        ("Firefox", "Firefox"), ("FxiOS", "Firefox"), ("Chrome", "Chrome"),
        ("CriOS", "Chrome"), ("Safari", "Safari"),
    ) if token in ua), "未知")
    return device, os_name, browser


def _source(value, headers):
    try:
        parsed = urlsplit(str(value)[:1024])
        domain = parsed.hostname or ""
        origin_host = urlsplit("//" + headers.get("Host", "")).hostname
        referer_host = urlsplit(headers.get("Referer", "")).hostname
        if domain and domain in (origin_host, referer_host):
            return "站内"
        if parsed.scheme in ("http", "https") and re.fullmatch(r"[a-z0-9.-]{1,253}", domain):
            return domain
    except ValueError:
        pass
    return "直接访问"


def record(connection, data, headers, peer, now=None):
    now = int(time.time()) if now is None else now
    visitor = data.get("visitor", "")
    page = data.get("page")
    ua = headers.get("User-Agent", "")[:512]
    if (not isinstance(visitor, str) or not re.fullmatch(r"[a-f0-9]{32}", visitor)
            or not isinstance(page, str) or page not in PAGES or not ua or BOT.search(ua)
            or headers.get("Sec-Fetch-Site") == "cross-site"):
        return False
    day = datetime.fromtimestamp(now, BEIJING).date().isoformat()
    connection.execute("BEGIN IMMEDIATE")
    if data.get("heartbeat") is True:
        connection.execute(
            "UPDATE traffic_visitors SET last_seen=? WHERE id=? AND last_seen<=?",
            (now, visitor, now - 30),
        )
        return False
    added = connection.execute(
        "INSERT OR IGNORE INTO traffic_visitors(id,last_seen) VALUES(?,?)", (visitor, now),
    ).rowcount
    if added:
        connection.execute("INSERT INTO site_stats(key,value) VALUES('traffic_visitors',1) "
                           "ON CONFLICT(key) DO UPDATE SET value=value+1")
    else:
        connection.execute("UPDATE traffic_visitors SET last_seen=? WHERE id=?", (now, visitor))
    if connection.execute("SELECT 1 FROM traffic_views WHERE visitor=? AND page=? AND seen>? AND day=?",
                          (visitor, page, now - 30, day)).fetchone():
        return False
    country, city = location(client_ip(peer, headers))
    connection.execute(
        "INSERT INTO traffic_views(visitor,seen,day,country,city,device,os,browser,page,source) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (visitor, now, day, country, city, *_dimensions(ua), page, _source(data.get("source"), headers)),
    )
    connection.execute("UPDATE site_stats SET value=value+1 WHERE key='page_views'")
    return True


def prune(connection, now=None):
    now = int(time.time()) if now is None else now
    cutoff = datetime.fromtimestamp(now, BEIJING).date() - timedelta(days=89)
    connection.execute("DELETE FROM traffic_views WHERE day<?", (cutoff.isoformat(),))
    connection.execute("DELETE FROM traffic_visitors WHERE last_seen<?",
                       (int(datetime.combine(cutoff, datetime.min.time(), BEIJING).timestamp()),))


def summary(connection, days, now=None):
    now = int(time.time()) if now is None else now
    today = datetime.fromtimestamp(now, BEIJING).date()
    dates = [(today - timedelta(days=offset)).isoformat() for offset in range(max(days, 2) - 1, -1, -1)]
    daily = {row["day"]: dict(row) for row in connection.execute(
        "SELECT day, count(*) AS views, count(DISTINCT visitor) AS visitors "
        "FROM traffic_views WHERE day>=? GROUP BY day", (dates[0],)
    )}
    trend = [daily.get(day, {"day": day, "views": 0, "visitors": 0}) for day in dates]
    distributions = {}
    for name, sql in {
        "countries": "country", "cities": "country||'－'||city", "devices": "device",
    }.items():
        distributions[name] = [dict(row) for row in connection.execute(
            f"SELECT {sql} AS name, count(DISTINCT visitor) AS total FROM traffic_views "
            "WHERE day>=? GROUP BY name ORDER BY total DESC,name LIMIT 12", (dates[0],)
        )]
    lifetime = connection.execute("SELECT value FROM site_stats WHERE key='traffic_visitors'").fetchone()
    online = connection.execute("SELECT COUNT(*) FROM traffic_visitors WHERE last_seen>=?", (now - 300,)).fetchone()[0]
    recent = [dict(row) for row in connection.execute(
        "SELECT seen,country,city,device,os,browser,page,source FROM traffic_views "
        "WHERE day>=? ORDER BY seen DESC,id DESC LIMIT 30", (dates[0],)
    )]
    return {"today": trend[-1], "yesterday": trend[-2], "lifetime": lifetime[0] if lifetime else 0,
            "online": online, "trend": trend, "recent": recent, "geo_configured": bool(os.getenv("SITE_GEOIP_DB")),
            **distributions}
