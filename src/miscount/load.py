"""Load a folder of data files into a private, in-memory database."""
from __future__ import annotations

import atexit
import shutil
import tempfile
from pathlib import Path

import duckdb

READERS = {
    ".csv": "read_csv(?, sample_size=-1)",
    ".tsv": "read_csv(?, sample_size=-1)",
    ".parquet": "read_parquet(?)",
}


class Problem(Exception):
    """Something the user can fix. The message is shown as it is."""


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def connect() -> duckdb.DuckDBPyConnection:
    # DuckDB may read its own temp folder even when it is locked, so it must be new and empty.
    private = tempfile.mkdtemp(prefix="miscount-")
    atexit.register(shutil.rmtree, private, ignore_errors=True)
    return duckdb.connect(config={"autoinstall_known_extensions": "false", "temp_directory": private})


def load_folder(con, folder: Path) -> list[str]:
    """One table per file, named after the file. Returns the table names."""
    if not folder.is_dir():
        raise Problem(f"There is no folder called {folder}")
    names: dict[str, Path] = {}
    for f in sorted(folder.iterdir()):
        reader = READERS.get(f.suffix.lower())
        if reader is None or f.name.startswith("."):
            continue
        name = f.stem.lower()
        if name in names:
            raise Problem(f"{names[name].name} and {f.name} would both be the table {name}. Rename one.")
        try:
            con.execute(f"CREATE TABLE {quote(name)} AS SELECT * FROM {reader}", [str(f)])
        except duckdb.Error as e:
            raise Problem(f"Could not read {f.name}: {str(e).splitlines()[0]}") from e
        names[name] = f
    if not names:
        raise Problem(f"No .csv, .tsv or .parquet files in {folder}")
    return list(names)


def lock(con) -> None:
    """From here on, the query cannot read other files, write files or use the network."""
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
