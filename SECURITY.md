# Security

## Report a problem

Please report security problems privately, not in a public issue: [report a vulnerability](https://github.com/Brendan-Lim/miscount/security/advisories/new).

Say what someone could do with it, and include the smallest query and data file that show it. Please use made-up data, never real customer or patient records.

Fixes go into the latest version on `main`, which is the only supported version.

## What Miscount protects you from

Miscount runs on your computer. A query or data file from someone else should not be able to:

- read files outside the data folder you choose
- write or change your files
- use the network
- control your terminal through hidden codes
- run forever: a check stops after 10 minutes, or the time you set with `--timeout`

If you find a way around any of these, please report it.

## What it does not protect you from

- **Links in the data folder.** Miscount follows a link to a file somewhere else.
- **Problems inside DuckDB**, which runs the queries. Its makers recommend a container or virtual machine for SQL from people you do not trust. Report problems in DuckDB [to its team](https://github.com/duckdb/duckdb/security).

A wrong total is a bug, not a security problem. Please open a normal issue for it.
