#  Project:   scalo
#  File:      tests/unit/test_secrets_cache_isolation.py
#  Purpose:   Two SecretsManager instances must not share cached secrets
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Two SecretsManager instances must not share cached secrets."""

import asyncio
import json
import os
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scalo.secrets.manager import SecretsManager, _CacheKey, _openbao_config
from scalo.secrets.providers.file import FileProvider
from scalo.secrets.types import CacheConfig, ProviderType, SecretValue, SourceConfig


def _write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def test_two_managers_with_distinct_file_providers_do_not_share_cache(tmp_path):
    """Two managers, two tmpdirs, same logical secret name + path.
    Manager A and Manager B must each return their OWN backend's value.
    """
    tenant_a = tmp_path / "tenant_a"
    tenant_b = tmp_path / "tenant_b"

    secret_path_a = tenant_a / "api_key"
    secret_path_b = tenant_b / "api_key"
    _write(secret_path_a, b"TENANT_A_SECRET")
    _write(secret_path_b, b"TENANT_B_SECRET")

    mgr_a = SecretsManager(
        providers={"file": FileProvider()},
        sources={"shared": SourceConfig(provider=ProviderType.FILE, path=str(secret_path_a))},
        cache_config=CacheConfig(enabled=True, directory=str(tmp_path / "cache_a")),
    )
    mgr_b = SecretsManager(
        providers={"file": FileProvider()},
        sources={"shared": SourceConfig(provider=ProviderType.FILE, path=str(secret_path_b))},
        cache_config=CacheConfig(enabled=True, directory=str(tmp_path / "cache_b")),
    )

    val_a = mgr_a.get_sync("shared")
    val_b = mgr_b.get_sync("shared")

    assert val_a.data == b"TENANT_A_SECRET"
    assert val_b.data == b"TENANT_B_SECRET"
    # And neither manager has the other's value lingering in memory cache
    a_cached_keys = list(mgr_a._memory_cache.keys())
    # Both should have populated their OWN cache, not shared one
    assert all(isinstance(k, _CacheKey) for k in a_cached_keys)
    a_values = {v.data for v in mgr_a._memory_cache.values()}
    b_values = {v.data for v in mgr_b._memory_cache.values()}
    assert b"TENANT_B_SECRET" not in a_values
    assert b"TENANT_A_SECRET" not in b_values


def test_same_provider_name_different_path_no_bleed(tmp_path):
    """Two managers, same logical provider key ("file"), DIFFERENT paths.
    Sanity check that the structured cache key keeps them apart."""
    p1 = tmp_path / "secret_1"
    p2 = tmp_path / "secret_2"
    _write(p1, b"VALUE_ONE")
    _write(p2, b"VALUE_TWO")

    mgr = SecretsManager(
        providers={"file": FileProvider()},
        sources={
            "one": SourceConfig(provider=ProviderType.FILE, path=str(p1)),
            "two": SourceConfig(provider=ProviderType.FILE, path=str(p2)),
        },
        cache_config=CacheConfig(enabled=True, directory=str(tmp_path / "cache")),
    )

    assert mgr.get_sync("one").data == b"VALUE_ONE"
    assert mgr.get_sync("two").data == b"VALUE_TWO"
    # Both must be cached under DIFFERENT keys
    assert len(mgr._memory_cache) == 2


def test_path_containing_colons_round_trips(tmp_path):
    """The previous string-based key used split(':', 2), which broke for
    paths containing colons. The structured cache key handles them cleanly."""
    weird_path = tmp_path / "ns:tenant-1:key" / "secret"
    _write(weird_path, b"COLON_HEAVY_VALUE")

    mgr = SecretsManager(
        providers={"file": FileProvider()},
        sources={"weird": SourceConfig(provider=ProviderType.FILE, path=str(weird_path))},
        cache_config=CacheConfig(enabled=True, directory=str(tmp_path / "cache")),
    )

    val = mgr.get_sync("weird")
    assert val.data == b"COLON_HEAVY_VALUE"
    # Cache key should preserve the original path verbatim, no parsing damage
    keys = list(mgr._memory_cache.keys())
    assert len(keys) == 1
    assert keys[0].path == str(weird_path)


def test_memory_cache_is_instance_not_class_attribute():
    """Defensive: confirms the cache is no longer class-level. A new manager
    instance starts with an empty cache regardless of what other instances
    did."""
    mgr1 = SecretsManager(cache_config=CacheConfig(enabled=False))
    mgr2 = SecretsManager(cache_config=CacheConfig(enabled=False))
    # Different dict objects (instance attribute, not shared class attribute)
    assert mgr1._memory_cache is not mgr2._memory_cache
    # And not present on the class itself
    assert "_memory_cache" not in vars(SecretsManager)


# Seals disk-cache entries, so the disk tier is on.
_CACHE_KEY = "k" * 32


def _disk_cached(cache_dir: Path) -> CacheConfig:
    return CacheConfig(enabled=True, directory=str(cache_dir), encryption_key=_CACHE_KEY)


def test_a_colon_in_path_or_key_never_shares_a_disk_entry(tmp_path):
    """``(path="x:y", key="c")`` and ``(path="x", key="y:c")`` once both became ``file:x:y:c`` on disk."""
    base = tmp_path / "secrets"
    _write(base / "x:y", b'{"c": "ONE"}')
    _write(base / "x", b'{"y:c": "TWO"}')
    cache = _disk_cached(tmp_path / "cache")

    first = SecretsManager(cache_config=cache).get_sync(str(base / "x:y"), key="c")
    # A second manager starts with an empty memory tier, so its read reaches the disk tier.
    second = SecretsManager(cache_config=cache).get_sync(str(base / "x"), key="y:c")

    assert first.data == b"ONE"
    assert second.data == b"TWO"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        pytest.param({"address": "https://bao-a:8200"}, {"address": "https://bao-b:8200"}, id="address"),
        pytest.param({"namespace": "tenant-a"}, {"namespace": "tenant-b"}, id="namespace"),
        pytest.param({"mount": "kv-a"}, {"mount": "kv-b"}, id="mount"),
        pytest.param({"token": "s.one"}, {"token": "s.two"}, id="credential"),
        pytest.param(
            {"auth_method": "approle", "role_id": "r1"}, {"auth_method": "approle", "role_id": "r2"}, id="role"
        ),
    ],
)
def test_two_openbao_backends_named_alike_never_share_a_disk_entry(tmp_path, a, b):
    from scalo.secrets.providers.openbao import OpenBaoProvider
    from scalo.secrets.types import OpenBaoConfig

    def manager(fields: dict[str, Any]) -> SecretsManager:
        settings: dict[str, Any] = {"address": "https://bao:8200", **fields}
        config = OpenBaoConfig(**settings)
        return SecretsManager(providers={"openbao": OpenBaoProvider(config)}, cache_config=_disk_cached(tmp_path))

    key = _CacheKey("openbao", "secret/data/app", "password")
    first, second = manager(a)._disk_key(key), manager(b)._disk_key(key)
    assert first != second
    # A credential reaches the cache file name only as a digest.
    assert "s.one" not in first
    assert "r1" not in first


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("change", ["update", "create", "delete"])
def test_an_update_create_or_delete_is_never_answered_from_either_cache_tier(tmp_path, change, mode):
    """Both tiers hold the old value and a sub-key of it, and neither may answer once it changed."""
    import asyncio

    from scalo.secrets.exceptions import SecretNotFoundError

    secret = tmp_path / "secrets" / "db"
    _write(secret, b'{"password": "OLD"}')
    cache = _disk_cached(tmp_path / "cache")
    manager = SecretsManager(cache_config=cache)
    assert manager.get_sync(str(secret)).data == b'{"password": "OLD"}'
    assert manager.get_sync(str(secret), key="password").data == b"OLD"

    if change == "create":
        secret.unlink()  # another process removed it, so the manager still holds the old value
    if change == "create" and mode == "sync":
        manager.create_sync(str(secret), b'{"password": "NEW"}')
    elif change == "create":
        asyncio.run(manager.create(str(secret), b'{"password": "NEW"}'))
    elif change == "update" and mode == "sync":
        manager.update_sync(str(secret), b'{"password": "NEW"}')
    elif change == "update":
        asyncio.run(manager.update(str(secret), b'{"password": "NEW"}'))
    elif mode == "sync":
        manager.delete_sync(str(secret))
    else:
        asyncio.run(manager.delete(str(secret)))

    # A second manager on the same directory starts with an empty memory tier, so it reads the disk tier.
    for reader in (manager, SecretsManager(cache_config=cache)):
        if change != "delete":
            assert reader.get_sync(str(secret), key="password").data == b"NEW"
            assert reader.get_sync(str(secret)).data == b'{"password": "NEW"}'
        else:
            with pytest.raises(SecretNotFoundError):
                reader.get_sync(str(secret), key="password")
            with pytest.raises(SecretNotFoundError):
                reader.get_sync(str(secret))


class _Failing(FileProvider):
    """The file provider, failing every read with ``fail`` once it is set."""

    fail: Exception | None = None

    def get_sync(self, path: str, key: str | None = None) -> SecretValue:
        if self.fail is not None:
            raise self.fail
        return super().get_sync(path, key)

    async def get_async(self, path: str, key: str | None = None) -> SecretValue:
        return self.get_sync(path, key)


def _failure(kind: str, path: str) -> Exception:
    from scalo.secrets.exceptions import (
        AuthenticationError,
        ProviderError,
        SecretNotFoundError,
        SecretPendingDeletionError,
        SecretPermissionError,
    )

    return {
        "not-found": SecretNotFoundError(path, "file"),
        "permission": SecretPermissionError("file", "read", path),
        "pending-deletion": SecretPendingDeletionError("file", "read", path),
        "outage": ProviderError("file", "connection reset by peer"),
        "timeout": ProviderError("file", "read timed out"),
        "auth-backend": AuthenticationError("file", "login endpoint returned 503"),
    }[kind]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    ("kind", "stale_served"),
    [
        pytest.param("not-found", False, id="not-found-is-authoritative"),
        pytest.param("permission", False, id="permission-is-authoritative"),
        pytest.param("pending-deletion", False, id="pending-deletion-is-authoritative"),
        pytest.param("outage", True, id="outage-serves-stale"),
        pytest.param("timeout", True, id="timeout-serves-stale"),
        pytest.param("auth-backend", True, id="auth-backend-down-serves-stale"),
    ],
)
def test_only_an_outage_is_answered_from_the_stale_grace_window(tmp_path, kind, stale_served, mode):
    """With ttl 0 every read goes to the provider, so a failure decides between stale and raise."""
    import asyncio

    secret = tmp_path / "secrets" / "db"
    _write(secret, b"OLD")
    provider = _Failing()
    cache_dir = tmp_path / "cache"
    config = CacheConfig(
        enabled=True, directory=str(cache_dir), encryption_key=_CACHE_KEY, ttl_secs=0, stale_grace_secs=3600
    )
    manager = SecretsManager(providers={"file": provider}, cache_config=config)
    assert manager.get_sync(str(secret)).data == b"OLD"

    provider.fail = _failure(kind, str(secret))

    def read() -> SecretValue:
        if mode == "sync":
            return manager.get_sync(str(secret))
        return asyncio.run(manager.get(str(secret)))

    if stale_served:
        assert read().data == b"OLD"
        assert list(cache_dir.glob("*.cache")), "an outage keeps the entry"
    else:
        with pytest.raises(type(provider.fail)):
            read()
        assert not [k for k in manager._memory_cache if k.path == str(secret)]
        assert not list(cache_dir.glob("*.cache")), "a disk entry outlived an authoritative refusal"


@pytest.mark.parametrize(
    ("change", "served"),
    [
        ("refused", None),
        ("written", None),
        ("cleared", None),
        ("other-source-refused", b"OLD"),
        ("read-again", b"NEW"),
        ("restarted", b"OLD"),
    ],
)
@pytest.mark.parametrize("disk", [True, False], ids=["disk", "memory-only"])
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_a_failing_read_is_answered_from_the_cache_as_it_then_is(tmp_path, mode, disk, change, served):
    from scalo.secrets.exceptions import ProviderError

    if change == "restarted" and not disk:
        served = None
    secret = tmp_path / "secrets" / "db"
    _write(secret, b"OLD")

    class DownAfterAChange(FileProvider):
        __module__ = FileProvider.__module__
        down = False

        def get_sync(self, path: str, key: str | None = None) -> SecretValue:
            if not self.down:
                return super().get_sync(path, key)
            if change == "cleared":
                manager.clear_cache()
            elif change == "restarted":
                manager._memory_cache.clear()
            elif change == "read-again":
                self.down = False
                _write(secret, b"NEW")
                manager.get_sync(path)
                self.down = True
            else:
                manager._forget("file", path, {"refused": "", "written": None}.get(change, '{"shelf": "top"}'))
            raise ProviderError("file", "connection refused")

        async def get_async(self, path: str, key: str | None = None) -> SecretValue:
            return self.get_sync(path, key)

    provider = DownAfterAChange()
    config = CacheConfig(directory=str(tmp_path / "cache"), encryption_key=_CACHE_KEY if disk else None, ttl_secs=0)
    manager = SecretsManager(providers={"file": provider}, cache_config=config)
    assert manager.get_sync(str(secret)).data == b"OLD"
    provider.down = True

    with pytest.raises(ProviderError, match="connection refused") if served is None else nullcontext():
        value = manager.get_sync(str(secret)) if mode == "sync" else await manager.get(str(secret))
        assert value.data == served


class _Shelved(FileProvider):
    """The file provider with a ``shelf`` option, raising what ``faults`` holds for a path, and keeping ``held`` waiting."""

    # A class of scalo's own, so its disk entries are the ones a FileProvider reads.
    __module__ = FileProvider.__module__

    def __init__(self) -> None:
        super().__init__()
        self.faults: dict[str, Exception] = {}
        self.held: dict[str, asyncio.Event] = {}
        self.asked: list[str] = []

    def get_sync(self, path: str, key: str | None = None, *, shelf: str = "") -> SecretValue:
        self.asked.append(path)
        if path in self.faults:
            raise self.faults[path]
        return super().get_sync(path, key)

    async def get_async(self, path: str, key: str | None = None, *, shelf: str = "") -> SecretValue:
        if path in self.held:
            await self.held[path].wait()
        return self.get_sync(path, key)


@pytest.mark.parametrize("kind", ["not-found", "permission", "pending-deletion"])
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_a_batch_drops_the_secrets_the_provider_rejects(tmp_path, mode, kind):
    from scalo.secrets.exceptions import ProviderError

    paths = {name: str(tmp_path / "secrets" / name) for name in ("rejected", "down", "fine")}
    for path in paths.values():
        _write(Path(path), b'{"k": "OLD"}')
    provider = _Shelved()
    cache = _disk_cached(tmp_path / "cache")
    sources = {"top": SourceConfig(provider="file", path=paths["rejected"], options={"shelf": "top"})}
    manager = SecretsManager(providers={"file": provider}, sources=sources, cache_config=cache)
    for name in (*paths.values(), "top"):
        manager.get_sync(name)
    manager.get_sync(paths["rejected"], key="k")
    provider.asked.clear()

    provider.faults = {paths["rejected"]: _failure(kind, paths["rejected"]), paths["down"]: _failure("outage", "x")}
    asked = [*paths.values(), paths["rejected"]]
    answers = manager.batch_get_sync(asked) if mode == "sync" else await manager.batch_get(asked)
    assert list(answers) == [paths["fine"]]
    assert sorted(provider.asked) == sorted(paths.values()), "a path asked for twice is read once"

    provider.faults = dict.fromkeys(paths.values(), ProviderError("file", "connection refused"))
    for later in (manager, SecretsManager(providers={"file": provider}, sources=sources, cache_config=cache)):
        for name in (paths["down"], paths["fine"], "top"):
            assert later.get_sync(name).data == b'{"k": "OLD"}', name
        for key in (None, "k"):
            with pytest.raises(ProviderError, match="connection refused"):
                later.get_sync(paths["rejected"], key=key)


async def test_a_batch_drops_a_rejected_secret_at_once_and_leaves_its_replacement(tmp_path):
    from scalo.secrets.exceptions import ProviderError

    gone, slow = str(tmp_path / "secrets" / "gone"), str(tmp_path / "secrets" / "slow")
    for path in (gone, slow):
        _write(Path(path), b"OLD")
    provider = _Shelved()
    manager = SecretsManager(providers={"file": provider}, cache_config=_disk_cached(tmp_path / "cache"))
    manager.get_sync(gone)
    provider.faults[gone] = _failure("permission", gone)
    provider.held[slow] = asyncio.Event()

    batch = asyncio.create_task(manager.batch_get([gone, slow]))
    async with asyncio.timeout(10):
        while _CacheKey("file", gone, "") in manager._memory_cache:
            await asyncio.sleep(0)
    del provider.faults[gone]
    _write(Path(gone), b"NEW")
    manager.get_sync(gone)
    provider.held[slow].set()
    await batch

    provider.faults[gone] = ProviderError("file", "connection refused")
    assert manager.get_sync(gone).data == b"NEW"


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, reason="needs a directory it can't write"
)
async def test_a_rejected_secret_whose_file_cannot_be_removed_is_served_no_more(tmp_path, caplog):
    from scalo.secrets.exceptions import ProviderError

    paths = [str(tmp_path / "secrets" / name) for name in ("batch", "sync", "refresh", "fine")]
    for path in paths:
        _write(Path(path), b"OLD")
    provider = _Shelved()
    cache_dir = tmp_path / "cache"
    manager = SecretsManager(providers={"file": provider}, cache_config=_disk_cached(cache_dir))
    for path in paths:
        manager.get_sync(path)
    provider.faults = {path: _failure("permission", path) for path in paths[:3]}

    cache_dir.chmod(0o500)
    try:
        errors = []
        assert manager.batch_get_sync(paths[1:2]) == {}
        for drop in (manager.batch_get(paths[:1]), manager._refresh_all()):
            provider.asked.clear()
            await drop
            errors.append(
                [r.path for r in caplog.records if r.name == "scalo.secrets.manager" and r.levelname == "ERROR"]
            )
        assert errors == [[paths[1], paths[0]], [paths[1], paths[0], paths[2]]]
        assert sorted(provider.asked) == sorted(paths[2:]), "the refresh goes on past the file it can't remove"
        provider.faults = dict.fromkeys(paths, ProviderError("file", "connection refused"))
        assert manager.get_sync(paths[3]).data == b"OLD"
        for path in paths[:3]:
            with pytest.raises(ProviderError, match="connection refused"):
                manager.get_sync(path)
    finally:
        cache_dir.chmod(0o700)

    # Once the file can go, the disk tier serves that path again.
    manager._forget("file", paths[0])
    provider.faults = {}
    manager.get_sync(paths[0])
    manager._memory_cache.clear()
    provider.faults = dict.fromkeys(paths, ProviderError("file", "connection refused"))
    assert manager.get_sync(paths[0]).data == b"OLD"


@pytest.mark.parametrize(
    ("read", "changed"),
    [
        ("secret/db", "secret/data/db"),
        ("secret/data/db", "secret/db"),
        ("/v1/secret/data/db", "secret/db"),
        ("secret/db", "secret/metadata/db"),
        ("secret/db", "v1/secret/metadata/db"),
        # The secret is named metadata/db: a delete takes one metadata/ for the endpoint, a read none.
        ("secret/data/metadata/db", "secret/metadata/metadata/db"),
        ("secret/metadata/db", "secret/metadata/metadata/db"),
        ("v1/org/kv/data/db", "v1/org/kv/metadata/db"),
    ],
)
def test_a_change_through_another_spelling_of_an_openbao_path_drops_the_secret(tmp_path, read, changed):
    from scalo.secrets.providers.openbao import OpenBaoProvider
    from scalo.secrets.types import OpenBaoConfig

    provider = OpenBaoProvider(OpenBaoConfig(address="https://127.0.0.1:1", token="made-up"))
    manager = SecretsManager(providers={"openbao": provider}, cache_config=_disk_cached(tmp_path / "cache"))
    value = SecretValue(data=b"OLD", fetched_at=datetime.now(UTC))
    for path in (read, "secret/other", "team/db"):
        manager._store(_CacheKey("openbao", path, ""), value, manager._generation("openbao", path), fetched=True)
    before = manager._generation("openbao", read)

    manager._forget("openbao", changed)

    assert manager._memory_get(_CacheKey("openbao", read, "")) is None
    assert manager._disk_get(_CacheKey("openbao", read, "")) is None
    for kept in ("secret/other", "team/db"):
        assert manager._memory_get(_CacheKey("openbao", kept, "")) is not None
        assert manager._disk_get(_CacheKey("openbao", kept, "")) is not None
    assert manager._generation("openbao", read) != before


@pytest.mark.parametrize("secret", ["db", "versions"])
def test_a_gcp_secret_has_one_spelling_whatever_path_names_it(secret):
    pytest.importorskip("google.cloud.secretmanager")
    from scalo.secrets.providers.gcp import GCPProvider
    from scalo.secrets.types import GCPConfig

    provider = GCPProvider(GCPConfig(project_id="p"))
    full = f"projects/p/secrets/{secret}"
    for name in (secret, full, f"{full}/versions/latest", f"{full}/versions/3"):
        assert provider.canonical_path(name) == full
    assert provider.canonical_path(f"projects/other/secrets/{secret}") != full


def test_a_rejected_read_leaves_the_other_spellings_cached(tmp_path):
    """A missing version, or a secret whose own name starts ``metadata/``, says nothing about the other path."""
    from scalo.secrets.providers.openbao import OpenBaoProvider
    from scalo.secrets.types import OpenBaoConfig

    provider = OpenBaoProvider(OpenBaoConfig(address="https://127.0.0.1:1", token="made-up"))
    manager = SecretsManager(providers={"openbao": provider}, cache_config=_disk_cached(tmp_path / "cache"))
    paths = ("secret/db", "secret/data/db", "secret/metadata/db")
    keys = [_CacheKey("openbao", path, "", options) for path in paths for options in ("", '{"shelf": "top"}')]
    for rejected in keys:
        for key in keys:
            value = SecretValue(data=repr(key).encode(), fetched_at=datetime.now(UTC))
            manager._store(key, value, manager._generation("openbao", key.path), fetched=True)

        manager._forget("openbao", rejected.path, rejected.options)

        for key in keys:
            held = [value and value.data for value in (manager._memory_get(key), manager._disk_get(key))]
            assert held == [None if key == rejected else repr(key).encode()] * 2, (rejected, key)


async def test_a_rejected_spelling_leaves_another_secret_s_read_to_cache(tmp_path):
    """``secret/db`` and ``secret/metadata/db`` are two secrets to a read, and one spelling to a delete."""
    from scalo.secrets.providers.openbao import OpenBaoProvider
    from scalo.secrets.types import OpenBaoConfig

    provider = OpenBaoProvider(OpenBaoConfig(address="https://127.0.0.1:1", token="made-up"))
    manager = SecretsManager(providers={"openbao": provider}, cache_config=_disk_cached(tmp_path / "cache"))
    key = _CacheKey("openbao", "secret/db", "")
    for other, kept in (("secret/metadata/db", True), ("secret/db", False)):
        before = manager._generation("openbao", key.path)
        manager._forget("openbao", other, "")
        manager._store(key, SecretValue(data=b"NEW", fetched_at=datetime.now(UTC)), before, fetched=True)
        assert (manager._memory_get(key) is not None) is kept, other


class _Spelled(FileProvider):
    """The file provider, to which every spelling of a path is one secret."""

    # A class of scalo's own, so its entries reach the disk tier.
    __module__ = FileProvider.__module__

    def canonical_path(self, path: str) -> str:
        return os.path.normpath(path)


@pytest.mark.parametrize("change", ["create", "update", "delete"])
@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_a_change_under_one_spelling_reaches_the_reads_under_another(tmp_path, mode, change):
    from scalo.secrets.exceptions import SecretAlreadyExistsError, SecretNotFoundError

    secret, other = tmp_path / "secrets" / "db", tmp_path / "secrets" / "other"
    for path in (secret, other):
        _write(path, b"OLD")
    cache = _disk_cached(tmp_path / "cache")
    manager = SecretsManager(providers={"file": _Spelled()}, cache_config=cache)
    read_as = f"{secret.parent}/./db"
    for path in (read_as, str(other)):
        manager.get_sync(path)
    _write(other, b"NEW")
    if change == "create":
        # Made again behind the cache's back, so the manager's create is refused and still drops it.
        _write(secret, b"NEW")

    args = (str(secret),) if change == "delete" else (str(secret), b"NEW")
    with pytest.raises(SecretAlreadyExistsError) if change == "create" else nullcontext():
        if mode == "sync":
            getattr(manager, f"{change}_sync")(*args)
        else:
            await getattr(manager, change)(*args)

    for later in (manager, SecretsManager(providers={"file": _Spelled()}, cache_config=cache)):
        assert later.get_sync(str(other)).data == b"OLD", "another secret stays cached"
        with pytest.raises(SecretNotFoundError) if change == "delete" else nullcontext():
            assert later.get_sync(read_as).data == b"NEW"


class _Paused(FileProvider):
    """The file provider, pausing its first read after the file is read and before it returns."""

    # A class of scalo's own, so its disk entries are the ones a FileProvider reads.
    __module__ = FileProvider.__module__

    def __init__(self) -> None:
        import threading

        self.read_done = threading.Event()
        self.release = threading.Event()
        self._paused = False

    def get_sync(self, path: str, key: str | None = None) -> SecretValue:
        value = super().get_sync(path, key)
        if not self._paused:
            self._paused = True
            self.read_done.set()
            assert self.release.wait(10), "the test never released the read"
        return value


@pytest.mark.parametrize("change", ["update", "delete", "clear"])
def test_a_read_in_flight_across_a_change_never_caches_the_old_value(tmp_path, change):
    """A read holds OLD from the provider while an update, delete or cache clear lands, then tries to cache it."""
    import threading

    from scalo.secrets.exceptions import SecretNotFoundError

    secret = tmp_path / "secrets" / "db"
    _write(secret, b"OLD")
    provider = _Paused()
    cache = _disk_cached(tmp_path / "cache")
    manager = SecretsManager(providers={"file": provider}, cache_config=cache)

    in_flight: list[bytes] = []
    reader = threading.Thread(target=lambda: in_flight.append(manager.get_sync(str(secret)).data))
    reader.start()
    assert provider.read_done.wait(10)
    if change == "update":
        manager.update_sync(str(secret), b"NEW")
    elif change == "clear":
        _write(secret, b"NEW")
        manager.clear_cache()
    else:
        manager.delete_sync(str(secret))
    provider.release.set()
    reader.join(10)

    assert in_flight == [b"OLD"], "the read in flight still answers with what it read"
    # Neither the reader's own manager nor a fresh one on the same disk may now see OLD.
    for later in (manager, SecretsManager(providers={"file": FileProvider()}, cache_config=cache)):
        if change != "delete":
            assert later.get_sync(str(secret)).data == b"NEW"
        else:
            with pytest.raises(SecretNotFoundError):
                later.get_sync(str(secret))


def test_a_credential_reaches_the_disk_cache_only_through_a_salted_kdf(tmp_path):
    """A fast hash of a low-entropy token in a cache key or file name can be brute-forced offline."""
    import hashlib
    import stat as stat_module

    from scalo.secrets.providers.openbao import OpenBaoProvider
    from scalo.secrets.types import OpenBaoConfig

    token = "s.hunter2"
    fast = hashlib.sha256(token.encode()).hexdigest()

    def disk_key(cache_dir: Path) -> str:
        provider = OpenBaoProvider(OpenBaoConfig(address="https://bao:8200", token=token))
        manager = SecretsManager(providers={"openbao": provider}, cache_config=_disk_cached(cache_dir))
        return manager._disk_key(_CacheKey("openbao", "secret/data/app", "password"))

    first, again, elsewhere = disk_key(tmp_path / "a"), disk_key(tmp_path / "a"), disk_key(tmp_path / "b")
    for length in (16, 32, 64):
        assert fast[:length] not in first, "the key holds a fast digest of the token"
    assert first == again, "one directory keys a credential the same way every time"
    assert first != elsewhere, "each directory salts its own keys"
    salt = tmp_path / "a" / ".salt"
    assert stat_module.S_IMODE(salt.stat().st_mode) == 0o600
    assert len(salt.read_bytes()) == 16


@pytest.mark.parametrize("salt", [b"", b"short"], ids=["empty", "truncated"])
def test_a_salt_that_cannot_be_used_leaves_the_provider_readable(tmp_path, salt):
    """A cache fault is no reason to fail a read the provider can answer."""
    secret = tmp_path / "secrets" / "db"
    _write(secret, b"made-up")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / ".salt").write_bytes(salt)
    manager = SecretsManager(cache_config=_disk_cached(cache_dir))

    assert manager.get_sync(str(secret)).data == b"made-up"
    manager.update_sync(str(secret), b"changed")
    assert manager.get_sync(str(secret)).data == b"changed"
    assert not list(cache_dir.glob("*.cache"))


def test_a_cache_directory_that_cannot_be_made_leaves_the_provider_readable(tmp_path, caplog):
    """A read-only filesystem gives the same error."""
    caplog.set_level("DEBUG")
    secret = tmp_path / "db"
    _write(secret, b"made-up")
    (tmp_path / "file").write_text("", encoding="utf-8")
    manager = SecretsManager(cache_config=_disk_cached(tmp_path / "file" / "cache"))

    assert manager._cache._disk_enabled is False
    assert manager.get_sync(str(secret)).data == b"made-up"
    assert "its directory cannot be created" in caplog.text
    assert "no encryption_key" not in caplog.text


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root removes any file")
@pytest.mark.parametrize("disk_enabled", [True, False], ids=["disk-on", "disk-off"])
def test_an_entry_that_cannot_be_removed_fails_a_write_only_where_the_disk_is_read(tmp_path, caplog, disk_enabled):
    """The write itself went through, and this process serves the old entry no more."""
    secret = tmp_path / "db"
    _write(secret, b"made-up")
    cache_dir = tmp_path / "cache"
    manager = SecretsManager(cache_config=_disk_cached(cache_dir))
    manager.get_sync(str(secret))
    assert list(cache_dir.glob("*.cache"))
    manager._cache._disk_enabled = disk_enabled
    cache_dir.chmod(0o500)
    try:
        with pytest.raises(PermissionError) if disk_enabled else nullcontext():
            manager.update_sync(str(secret), b"changed")
    finally:
        cache_dir.chmod(0o700)
    assert secret.read_bytes() == b"changed"
    assert manager.get_sync(str(secret)).data == b"changed"
    assert ("An old secrets cache entry cannot be removed" in caplog.text) is not disk_enabled


_IDENTITY = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "secrets_cache_identity_parity.json").read_text("utf-8")
)
_PAIRS = [pair for pair in _IDENTITY["pairs"] if pair.get("only", "scalo-py") == "scalo-py"]
_AWS_VARS = ("AWS_ROLE_ARN", "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID")
_SALT = b"0123456789abcdef"


def _aws_identity(monkeypatch, environment: dict[str, str], **configured: Any) -> tuple[str, ...]:
    pytest.importorskip("boto3")
    from scalo.secrets.providers.aws import AWSProvider
    from scalo.secrets.types import AWSConfig

    for name in _AWS_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    return AWSProvider(AWSConfig(region="ap-southeast-2", **configured)).cache_identity(_SALT)


def _login_identity(monkeypatch, login: dict[str, Any]) -> tuple[str, ...]:
    if "openbao" not in login:
        return _aws_identity(monkeypatch, login["env"])
    from scalo.secrets.providers.openbao import OpenBaoProvider

    config = _openbao_config({"address": "https://bao:8200", "auth": login["openbao"]})
    return OpenBaoProvider(config).cache_identity(_SALT)


@pytest.mark.parametrize("pair", _PAIRS, ids=[pair["name"] for pair in _PAIRS])
def test_two_logins_share_an_entry_where_scalo_rs_says_so(monkeypatch, pair):
    first, second = (_login_identity(monkeypatch, pair[side]) for side in "ab")

    assert (first == second) is pair["shares"]


def test_configured_aws_keys_are_the_principal_whatever_the_environment_names(monkeypatch):
    keys = {"access_key_id": "AKIA" + "EXAMPLE" * 2, "secret_access_key": "x"}

    alone = _aws_identity(monkeypatch, {}, **keys)

    assert _aws_identity(monkeypatch, {"AWS_PROFILE": "prod"}, **keys) == alone
    assert keys["access_key_id"] not in "".join(alone)
