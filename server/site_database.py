"""SQLite connections with deterministic lifetime on Windows and Linux."""
import sqlite3


class SiteConnection(sqlite3.Connection):
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


def open_site_database(path):
    connection = sqlite3.connect(path, timeout=10, factory=SiteConnection)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection
    except Exception:
        connection.close()
        raise
