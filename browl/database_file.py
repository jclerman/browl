"""A load's SQLite file, as a key to cache what's worked out from it by (DESIGN.md §2.5, Whole-ontology statistics)."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DatabaseFile:
    """A derived database's or usage table's file, equal only to itself.

    Its path has the data directory and the generation. Each build writes a new file, renamed into place, so a load
    built again, e.g. with other build keys, has another stamp.

    Attributes:
        path: Its path.
        stamp: Its inode and modification time.
    """

    path: Path
    stamp: str

    @classmethod
    def at(cls, path: Path) -> "DatabaseFile":
        """Return the file at a path.

        Raises:
            OSError: The file can't be read, e.g. it's missing.
        """
        stat = path.stat()
        return cls(path, f"{stat.st_ino}:{stat.st_mtime_ns}")

    @classmethod
    def of(cls, connection: sqlite3.Connection) -> "DatabaseFile":
        """Return the file at the path a connection opened; `PRAGMA database_list` reads nothing from it.

        Raises:
            OSError: There's none any more, as a newer load's end deletes it.
        """
        return cls.at(Path(connection.execute("PRAGMA database_list").fetchone()[2]))

    @property
    def uri(self) -> str:
        """Return the URI that opens it read-only and immutable, as its builds never write it in place."""
        return f"{self.path.as_uri()}?mode=ro&immutable=1"

    def connect(self) -> sqlite3.Connection:
        """Open it read-only."""
        return sqlite3.connect(self.uri, uri=True)
