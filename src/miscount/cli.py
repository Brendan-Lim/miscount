"""miscount report.sql --data folder"""
from __future__ import annotations

import argparse
import codecs
import re
import sys
from importlib.metadata import version
from pathlib import Path

from .check import num
from .load import Problem
from .run import Report, check

HEAD = {"twice": "repeated", "merged": "left out", "blank": "left out", "left_out": "left out",
        "empty": "left out",
        "overlap": "groups overlap", "note": "note"}


def plain(text) -> str:
    """Codes in a query or a file could hide lines, or type into the terminal. Print them as \\x1b instead."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]",
                  lambda c: c[0].encode("unicode_escape", "surrogatepass").decode(), str(text))


def show(report: Report) -> str:
    results = report.results
    if not results:
        return "There are no totals in this query, so there is nothing to check."
    out = []
    for r in results:
        where = f"  (in {r.where})" if r.where else ""
        if r.status == "unknown":
            out += [f"?  {r.total}{where}", f"     I can't tell: {r.reason}.", ""]
            continue
        value = "" if r.value is None else f" = {num(r.value)}"
        out.append(f"{ {'look': '!', 'info': 'i'}.get(r.status, '✓')}  {r.total}{value}{where}")
        if r.status == "ok":
            out.append("     Nothing counted twice or left out by a join.")
        for f in r.findings:
            amount = "" if f.amount is None else num(f.amount)
            out.append(f"     {HEAD[f.kind]:<15}{amount + '  ' if amount else ''}{f.text}")
        if r.repeated_for:
            row, per = r.repeated_for
            if r.total.startswith("COUNT"):
                out.append(f"     If you are counting {row} rows, the right total is {num(r.once)}.")
                out.append(f"     If you are counting {per} rows, {num(r.value)} is right.")
            else:
                out.append(f"     If each {row} row should count once, the right total is {num(r.once)}.")
                out.append(f"     If the value applies to each {per} row, like a price or a fee, {num(r.value)} is right.")
        elif r.once is not None and num(r.once) == num(r.value):
            out.append("     Counting each row once gives almost the same.")
        elif r.once is not None:
            out.append(f"     Counting each row once gives {num(r.once)}.")
        out.append("")
    for note in report.notes:
        out += [f"i  {note}", ""]
    look = sum(r.status == "look" for r in results)
    unsure = sum(r.status == "unknown" for r in results)
    info = sum(r.status == "info" for r in results)
    fine = len(results) - look - unsure - info
    out.append(", ".join(x for x in (f"{look} to look at" if look else "", f"{info} to know about" if info else "",
                                     f"{fine} fine" if fine else "",
                                     f"{unsure} I can't tell" if unsure else "") if x))
    return "\n".join(map(plain, out))


def read(query: Path) -> str:
    """SQL Server tools save .sql files as UTF-16, or as UTF-8 with a mark at the start."""
    raw = query.read_bytes()
    if raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def seconds(text: str) -> float:
    if not float(text) > 0:  # also refuses nan
        raise ValueError
    return float(text)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="miscount", description="Find the rows your SQL total counted twice, or left out.")
    p.add_argument("--version", action="version", version=f"%(prog)s {version('miscount')}")
    p.add_argument("query", type=Path, help="a file with one SELECT query, and any tables made for it first")
    p.add_argument("--data", type=Path, help="folder with one CSV, TSV or Parquet file per table "
                                             "(default: the folder the query is in)")
    p.add_argument("--dialect", default="duckdb", help="the SQL you wrote: spark, hive, postgres, mysql, bigquery, "
                                                       "snowflake... (default: duckdb)")
    p.add_argument("--timeout", type=seconds, default=600, metavar="SECONDS",
                   help="stop if it takes longer than this (default: 600)")
    a = p.parse_args(argv)
    try:
        sql = read(a.query)
        report = check(sql, a.data or a.query.parent, a.dialect, a.timeout)
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    except FileNotFoundError:
        print(f"There is no file called {plain(a.query)}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"Could not read {plain(a.query)}: {e.strerror}", file=sys.stderr)
        return 2
    except (Problem, ValueError) as e:
        print(plain(e), file=sys.stderr)
        if a.dialect == "duckdb" and str(e).startswith(("Could not read the SQL", "The database could not run")):
            print("If this is Spark, Hive or another kind of SQL, add for example: --dialect spark", file=sys.stderr)
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows cannot always print a tick
    print(show(report))
    results = report.results
    if any(r.status == "look" for r in results):
        return 1
    return 2 if any(r.status == "unknown" for r in results) else 0
