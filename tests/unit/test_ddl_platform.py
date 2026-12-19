# Project:   scalo
# File:      tests/unit/test_ddl_platform.py
# Purpose:   is_cloud, require_replication and cluster_name against a fake ClickHouse client
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED
"""The ClickHouse platform probe and the Replicated-database preflight."""

import pytest

from scalo.ddl import ReplicationNotConfiguredError, cluster_name, is_cloud, require_replication


class _Result:
    def __init__(self, rows):
        self.result_rows = rows


class _Server:
    """Answers the probe's queries from a description of one server, and records what it was asked."""

    def __init__(self, *, cloud=False, keeper=True, macros=None, replicas=1, directories=("users_xml", "replicated")):
        self.cloud = cloud
        self.keeper = keeper
        self.macros = {"cluster": "main", "shard": "01", "replica": "r1"} if macros is None else macros
        self.replicas = replicas
        self.directories = directories
        self.queries: list[str] = []

    def query(self, sql, parameters=None):
        self.queries.append(sql)
        if "system.table_engines" in sql:
            return _Result([[1 if self.cloud else 0]])
        if "system.tables" in sql:
            return _Result([[1 if self.keeper else 0]])
        if "macro = 'cluster'" in sql:
            return _Result([[self.macros["cluster"]]] if "cluster" in self.macros else [])
        if "system.macros" in sql:
            return _Result([[name, value] for name, value in self.macros.items()])
        if "uniqExact" in sql and "WHERE cluster" in sql:
            return _Result([[self.replicas]])
        if "system.clusters" in sql:
            return _Result([["main"]] if self.replicas > 1 else [])
        if "system.user_directories" in sql:
            return _Result([[kind] for kind in self.directories])
        raise AssertionError(f"unexpected query: {sql}")


def test_cloud_passes_without_asking_anything_else():
    server = _Server(cloud=True, keeper=False, macros={})
    require_replication(server)
    assert is_cloud(server)
    assert len(server.queries) == 2


@pytest.mark.parametrize(
    ("server", "missing"),
    [
        pytest.param(_Server(keeper=False), "Keeper", id="no-keeper"),
        pytest.param(_Server(macros={"cluster": "main", "shard": "01"}), "{replica} macro", id="no-replica-macro"),
        pytest.param(_Server(macros={}), "{cluster} macro", id="no-macros"),
        pytest.param(_Server(replicas=0), "remote_servers cluster", id="macro-names-no-cluster"),
    ],
)
def test_a_self_hosted_server_missing_a_piece_is_refused(server, missing):
    with pytest.raises(ReplicationNotConfiguredError, match=missing):
        require_replication(server)


@pytest.mark.parametrize(
    ("replicas", "directories", "refused"),
    [
        pytest.param(1, ("local_directory",), None, id="single-node-local-access-ok"),
        pytest.param(3, ("users_xml", "replicated"), None, id="cluster-replicated-access"),
        pytest.param(
            3, ("users_xml", "local_directory", "replicated"), "local_directory access storage", id="local-wins"
        ),
        pytest.param(3, ("users_xml",), "no writable access storage", id="no-writable"),
        pytest.param(3, ("memory",), "memory access storage", id="memory"),
    ],
)
def test_a_cluster_keeps_roles_in_replicated_access(replicas, directories, refused):
    server = _Server(replicas=replicas, directories=directories)
    if refused is None:
        require_replication(server)
    else:
        with pytest.raises(ReplicationNotConfiguredError, match=refused):
            require_replication(server)


@pytest.mark.parametrize(
    ("server", "name"),
    [
        pytest.param(_Server(), "main", id="macro"),
        pytest.param(_Server(macros={}, replicas=2), "main", id="first-multi-host"),
        pytest.param(_Server(macros={}, replicas=1), None, id="none"),
    ],
)
def test_cluster_name(server, name):
    assert cluster_name(server) == name
