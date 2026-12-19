# Project:   scalo
# File:      ddl/platform.py
# Purpose:   Tell ClickHouse Cloud from self-hosted, and refuse a self-hosted server a Replicated database can't run on
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""Probe what a ClickHouse server can hold before creating a Replicated database on it.

Cloud registers ``SharedMergeTree`` and supplies its own coordination. A self-hosted
server holds one only with Keeper, the ``{cluster}``, ``{shard}`` and ``{replica}``
macros, and a ``remote_servers`` cluster the macro names. A cluster of more than one server also needs
its SQL users and roles in a replicated access storage, or each lives on the one server
that ran the statement.
"""

from typing import Any

__all__ = ["ReplicationNotConfiguredError", "is_cloud", "require_replication"]

_KEEPER_TABLE = "zookeeper_connection"
_REQUIRED_MACROS = ("cluster", "shard", "replica")
# Access storages a CREATE ROLE can write to. The first by precedence takes it.
_WRITABLE_ACCESS = frozenset({"local_directory", "memory", "replicated"})


class ReplicationNotConfiguredError(Exception):
    """A self-hosted server lacks what a Replicated database and its roles need. The message names no host."""


def _rows(client: Any, sql: str, parameters: dict[str, str] | None = None) -> list:
    return list(client.query(sql, parameters=parameters).result_rows)


def _count(client: Any, sql: str, parameters: dict[str, str] | None = None) -> int:
    rows = _rows(client, sql, parameters)
    return int(rows[0][0]) if rows and rows[0][0] is not None else 0


def is_cloud(client: Any) -> bool:
    """Return True for ClickHouse Cloud, the one platform that registers ``SharedMergeTree``.

    Args:
        client: A ``clickhouse_connect`` client, or anything with its ``query(...).result_rows``.
    """
    return _count(client, "SELECT count() FROM system.table_engines WHERE name = 'SharedMergeTree'") > 0


def require_replication(client: Any) -> None:
    """Refuse a self-hosted server that can't hold a Replicated database and its roles. Cloud passes.

    Raises:
        ReplicationNotConfiguredError: Keeper is not configured, a macro is missing,
            ``remote_servers`` has no cluster the ``{cluster}`` macro names, or a cluster
            of more than one server writes roles to an access storage of its own.
    """
    if is_cloud(client):
        return
    missing: list[str] = []
    keeper = _count(
        client,
        "SELECT count() FROM system.tables WHERE database = 'system' AND name = {name:String}",
        {"name": _KEEPER_TABLE},
    )
    if keeper == 0:
        missing.append("Keeper (no Keeper or ZooKeeper connection is configured)")
    macros = {str(row[0]): str(row[1]) for row in _rows(client, "SELECT macro, substitution FROM system.macros")}
    missing.extend("the {" + macro + "} macro" for macro in _REQUIRED_MACROS if macro not in macros)
    servers = 0
    if "cluster" in macros:
        # A Replicated database named like the cluster lists each replica again.
        servers = _count(
            client,
            "SELECT uniqExact((shard_num, replica_num)) FROM system.clusters WHERE cluster = {name:String}",
            {"name": macros["cluster"]},
        )
        if servers == 0:
            missing.append("a remote_servers cluster named by the {cluster} macro")
    if missing:
        raise ReplicationNotConfiguredError(
            f"self-hosted ClickHouse is missing {', '.join(missing)}. A Replicated database needs Keeper, "
            "the {cluster}, {shard} and {replica} macros and a remote_servers cluster. "
            "A single node runs Keeper embedded and declares a cluster of one."
        )
    if servers > 1:
        _require_replicated_access(client, servers)


def _require_replicated_access(client: Any, servers: int) -> None:
    kinds = [str(row[0]) for row in _rows(client, "SELECT type FROM system.user_directories ORDER BY precedence")]
    writes_to = next((kind for kind in kinds if kind in _WRITABLE_ACCESS), None)
    if writes_to == "replicated":
        return
    storage = f"{writes_to} access storage" if writes_to else "no writable access storage"
    raise ReplicationNotConfiguredError(
        f"self-hosted ClickHouse cluster has {servers} servers but creates SQL users and roles in {storage}, "
        "which keeps them on the one server that ran the statement. Put them in Keeper with a "
        "user_directories that replaces the default with users_xml and replicated. Adding replicated alone "
        "leaves local_directory first, and that wins."
    )
