"""Load a folder of data files into a private, in-memory database."""
from __future__ import annotations

import atexit
import codecs
import gzip
import re
import shutil
import tempfile
import zlib
from pathlib import Path

import duckdb

READERS = {
    ".csv": "read_csv(?, sample_size=-1, encoding='utf-8', hive_partitioning=false)",
    ".tsv": "read_csv(?, sample_size=-1, encoding='utf-8', hive_partitioning=false)",
    ".parquet": "read_parquet(?, hive_partitioning=false)",
}


class Problem(Exception):
    """Something the user can fix. The message is shown as it is."""


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def connect() -> duckdb.DuckDBPyConnection:
    # DuckDB may read its own temp folder even when it is locked, so it must be new and empty.
    private = tempfile.mkdtemp(prefix="miscount-")
    atexit.register(shutil.rmtree, private, ignore_errors=True)
    con = duckdb.connect(config={
        "temp_directory": private,
        "autoinstall_known_extensions": "false",
        "autoload_known_extensions": "false",
        "allow_community_extensions": "false",
        "allow_persistent_secrets": "false",  # passwords the user saved for other DuckDB work
    })
    con.execute("SET enable_progress_bar = false")  # it would be mixed into the report
    con.execute("SET TimeZone = 'UTC'")  # or the answer would depend on the computer it runs on
    # A huge join is written to disk. DuckDB would use up to 90% of the free space.
    con.execute(f"SET max_temp_directory_size = '{shutil.disk_usage(private).free // 2} bytes'")
    return con


def exactly(f: Path) -> str:
    """DuckDB reads t[1].csv as a pattern that means t1.csv."""
    return re.sub(r"([*?\[])", r"[\1]", str(f))


def encoding(f: Path) -> str:
    """Excel on Windows often saves CSV files as Latin-1 or UTF-16."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    opener = gzip.open if f.suffix.lower() == ".gz" else open
    with opener(f, "rb") as data:
        if data.read(2) in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
            return "utf-16"
        data.seek(0)
        try:
            while part := data.read(1 << 20):
                decoder.decode(part)
        except UnicodeDecodeError:
            return "latin-1"
    return "utf-8"


def load_folder(con, folder: Path) -> list[str]:
    """One table per file, named after the file. Returns the table names."""
    if not folder.is_dir():
        raise Problem(f"There is no folder called {folder}")
    names: dict[str, Path] = {}
    for f in sorted(folder.iterdir()):
        suffix = f.suffix.lower()
        inner = Path(f.stem) if suffix == ".gz" else f
        if suffix == ".gz" and inner.suffix.lower() == ".parquet":
            continue
        reader = READERS.get(inner.suffix.lower())
        if reader is None or f.name.startswith("."):
            continue
        name = inner.stem.lower()
        if name in names:
            raise Problem(f"{names[name].name} and {f.name} would both be the table {name}. Rename one.")
        if f.stat().st_size == 0:
            raise Problem(f"{f.name} is empty.")
        try:
            if inner.suffix.lower() != ".parquet":
                reader = reader.replace("utf-8", encoding(f))
            con.execute(f"CREATE TABLE {quote(name)} AS SELECT * FROM {reader}", [exactly(f)])
        except (duckdb.Error, OSError, EOFError, zlib.error) as e:
            raise Problem(f"Could not read {f.name}: {str(e).splitlines()[0]}") from e
        names[name] = f
    if not names:
        raise Problem(f"No .csv, .tsv or .parquet files in {folder}")
    return list(names)


def lock(con) -> None:
    """From here on, the query cannot read other files, write files or use the network."""
    # Decimals added in another order differ in the last digits, and ties are broken another way.
    con.execute("SET threads = 1")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
