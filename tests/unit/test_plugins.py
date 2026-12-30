#  Project:   scalo
#  File:      tests/unit/test_plugins.py
#  Purpose:   An app's own secrets provider, registered, picked by config and checked
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A secrets plug-in from registration to the check, with a provider that keeps its secrets in one JSON file."""

import asyncio
import json
import re
import threading
from contextlib import nullcontext
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from scalo.cli.app import ServiceApp
from scalo.cli.version_info import VersionInfo
from scalo.config import get_config
from scalo.plugins import Plugins, check
from scalo.secrets import (
    FileProvider,
    OperationNotSupportedError,
    ProviderError,
    ProviderNotAvailableError,
    ProviderNotConfiguredError,
    SecretMetadata,
    SecretNotFoundError,
    SecretPermissionError,
    SecretProvider,
    SecretsManager,
    SecretValue,
    SourceConfig,
    VersionedProvider,
    json_key,
)
from scalo.secrets.manager import _CacheKey

if TYPE_CHECKING:
    from typing import LiteralString

LOGIN = '{"user": "made-up-user", "password": "made-up-pw"}'
EXAMPLES = [SourceConfig("drawer", path="login", key="password"), SourceConfig("drawer", secret_id="token")]


class Drawer(SecretProvider):
    """The least a plug-in needs. ``shelf`` is a source key of its own."""

    def __init__(self, file: str):
        self._file = Path(file)

    @classmethod
    def from_config(cls, section):
        return cls(**section)

    @property
    def name(self):
        return "drawer"

    def get_sync(self, path, key=None, *, shelf: LiteralString = "top"):
        held = json.loads(self._file.read_text(encoding="utf-8")).get(shelf, {})
        if path not in held:
            raise SecretNotFoundError(path, self.name)
        data = held[path].encode()
        return SecretValue(json_key(data, path, key, self.name) if key else data, datetime.now(UTC), source=self.name)


class OwnAsync(Drawer):
    """A drawer with an async read of its own, whose client belongs to the loop that opened it, as httpx2's does."""

    _loop = None

    def __init__(self, file):
        super().__init__(file)
        self.shelves = []

    async def get_async(self, path, key=None, *, shelf="top"):
        self.shelves.append(shelf)
        self._loop = self._loop or asyncio.get_running_loop()
        assert self._loop is asyncio.get_running_loop()
        return self.get_sync(path, key, shelf=shelf)

    async def close(self):
        assert self._loop in (None, asyncio.get_running_loop())


class ClosesOnce(Drawer):
    closed = False

    async def close(self):
        if self.closed:
            raise RuntimeError("already closed")
        self.closed = True


class Labelled(Drawer):
    """A drawer that names its cache identity, and notes each write."""

    def __init__(self, file):
        super().__init__(file)
        self.written = []

    def cache_identity(self, salt):
        return (self.name, str(self._file))

    def create_sync(self, path, value, tags=None):
        self.written.append((path, value, tags))
        return SecretMetadata(path)

    def update_sync(self, path, value):
        return SecretMetadata(path)


@pytest.fixture
def drawer_file(tmp_path):
    path = tmp_path / "drawer.json"
    shelves = {
        "top": {"login": LOGIN, "token": "made-up-token", "note": "made-up-\"quoted' note\n"},
        "bottom": {"token": "bottom-token", "low": "made-up-low"},
    }
    path.write_text(json.dumps(shelves), encoding="utf-8")
    return str(path)


def _plugins(constructor=Drawer.from_config) -> Plugins:
    plugins = Plugins()
    plugins.register_secrets("drawer", constructor)
    return plugins


def _manager(drawer_file, plugins=None, **config):
    section = {"drawer": {"file": drawer_file}, "cache": {"enabled": False}, **config}
    return SecretsManager.from_config(section, plugins=plugins or _plugins())


@pytest.mark.parametrize(
    ("method", "name", "refused"),
    [
        pytest.param("register_secrets", "acme_vault2", None, id="lowercase-digits-underscore"),
        pytest.param("register_secrets", "Acme", "lowercase letters", id="upper-case"),
        pytest.param("register_secrets", "acme-vault", "lowercase letters", id="hyphen"),
        pytest.param("register_secrets", "acme__vault", "lowercase letters", id="env-var-separator"),
        pytest.param("register_secrets", "acme_", "lowercase letters", id="trailing-underscore"),
        pytest.param("register_secrets", "acme\n", "lowercase letters", id="trailing-newline"),
        pytest.param("register_secrets", "", "lowercase letters", id="empty"),
        pytest.param("register_secrets", "0", "a letter first", id="config-reads-it-as-a-number"),
        pytest.param("register_secrets", "openbao", r"replace_secrets\('openbao'", id="built-in"),
        pytest.param("register_secrets", "vault", r"replace_secrets\('openbao'", id="built-in-old-spelling"),
        pytest.param("register_secrets", "cache", "is a setting", id="setting"),
        pytest.param("register_secrets", "drawer", "already registered", id="taken"),
        pytest.param("replace_secrets", "openbao", None, id="replace-built-in"),
        pytest.param("replace_secrets", "vault", "no built-in", id="replace-old-spelling"),
        pytest.param("replace_secrets", "openboa", "no built-in", id="replace-misspelt"),
        pytest.param("replace_secrets", "drawer", "no built-in", id="replace-a-plug-in"),
        pytest.param("replace_secrets", "aws", "already replaced", id="replace-twice"),
    ],
)
def test_a_name_is_well_formed_and_never_taken_by_accident(method, name, refused):
    plugins = _plugins()
    plugins.replace_secrets("aws", Drawer.from_config)
    with pytest.raises(ValueError, match=refused) if refused else nullcontext():
        getattr(plugins, method)(name, Drawer.from_config)
    assert (name in plugins.secrets) is (refused is None or name in ("drawer", "aws"))


@pytest.mark.parametrize(("provider", "mode"), [(Drawer, "sync"), (Drawer, "async"), (OwnAsync, "async")])
async def test_config_picks_a_plug_in_by_name_and_passes_a_sources_own_keys(
    drawer_file, monkeypatch, tmp_path, provider, mode
):
    """Set from env vars, whose names reach the section in upper case."""
    monkeypatch.setenv("MYAPP_SECRETS__DRAWER__FILE", drawer_file)
    monkeypatch.setenv("MYAPP_SECRETS__SOURCES__LOW__SHELF", "bottom")
    (tmp_path / "settings.yaml").write_text(
        "secrets:\n  sources:\n    pw: {provider: drawer, path: login, key: password}\n"
        "    top: {provider: drawer, path: token}\n    low: {provider: drawer, path: token}\n",
        encoding="utf-8",
    )
    config = get_config(
        additional_files=[str(tmp_path / "settings.yaml")], env_prefix="MYAPP", load_dotenv=False, merge_existing=False
    )
    # The memory cache is on, so the two shelves would share an entry if it left the source's own keys out.
    manager = SecretsManager.from_config(config.get("secrets"), plugins=_plugins(provider.from_config))

    async def read(name):
        return (manager.get_sync(name) if mode == "sync" else await manager.get(name)).decode()

    assert [await read(name) for name in ("pw", "top", "low", "top")] == [
        "made-up-pw",
        "made-up-token",
        "bottom-token",
        "made-up-token",
    ]
    drawer: Any = manager._get_provider("drawer")
    if provider is OwnAsync:
        assert (drawer._loop, drawer.shelves) == (asyncio.get_running_loop(), ["top", "top", "bottom"])


@pytest.mark.parametrize(
    ("config", "says"),
    [
        pytest.param({"openboa": {}}, r"secrets\.openboa: .*openbao.*registered drawer", id="misspelt-section"),
        pytest.param({"openboa": None}, r"secrets\.openboa", id="misspelt-empty-section"),
        pytest.param({"sources": {"db": {"provider": "drawr"}}}, r"sources\.db\.provider is 'drawr'", id="provider"),
        pytest.param(
            {"sources": {"db": {"provider": "drawer", "path": "token", "shelv": "x"}}}, "'shelv'", id="source-key"
        ),
        pytest.param(
            {"sources": {"db": {"provider": "drawer", "path": "token", "shelf": date(2026, 1, 1)}}},
            "JSON can't hold",
            id="source-value",
        ),
        pytest.param(
            {"sources": {"db": {"provider": "drawer", "path": "token", "shelf": {1: "x"}}}},
            "JSON can't hold",
            id="source-value-key",
        ),
        pytest.param(
            {"sources": {"db": {"provider": "drawer", "path": "token", "shelf": ("top",)}}},
            "a list for a tuple",
            id="source-value-tuple",
        ),
    ],
)
def test_a_misspelling_fails_at_load(drawer_file, config, says):
    with pytest.raises(ValueError, match=says):
        _manager(drawer_file, **config)


def test_a_source_key_a_plug_ins_own_async_read_lacks_fails_at_load(drawer_file):
    with pytest.raises(ValueError, match=r"get_async .*'shelf'"):
        _manager(
            drawer_file,
            _plugins(AsyncDiffers.from_config),
            sources={"db": {"provider": "drawer", "path": "token", "shelf": "top"}},
        )


def test_without_plugins_a_plug_ins_section_is_an_error(drawer_file):
    with pytest.raises(ValueError, match="registered none"):
        SecretsManager.from_config({"drawer": {"file": drawer_file}})


async def test_what_a_plug_in_leaves_out_says_it_is_not_supported(drawer_file):
    drawer = Drawer(drawer_file)
    left_out = [
        ("list", ()),
        ("get_metadata", ("a",)),
        ("create", ("a", b"b")),
        ("update", ("a", b"b")),
        ("delete", ("a",)),
        ("health_check", ()),
    ]
    for method, args in left_out:
        with pytest.raises(OperationNotSupportedError):
            getattr(drawer, f"{method}_sync")(*args)
        with pytest.raises(OperationNotSupportedError):
            await getattr(drawer, f"{method}_async")(*args)

    class Versioned(Drawer, VersionedProvider):
        def get_version_sync(self, path, version, key=None):
            return self.get_sync(path, key, shelf=version)

        def list_versions_sync(self, path):
            return [path]

    versioned = Versioned(drawer_file)
    assert (await versioned.get_version_async("token", "bottom")).data == b"bottom-token"
    assert (await versioned.get_version_async("login", "top", "password")).data == b"made-up-pw"
    assert await versioned.list_versions_async("token") == ["token"]

    # No check of its own is neither healthy nor unhealthy.
    manager = _manager(drawer_file)
    assert manager.health_check_sync() == await manager.health_check() == {"file": True}

    class ChecksWithAList(Drawer):
        def health_check_sync(self):
            return bool(self.list_sync())

    manager = _manager(drawer_file, _plugins(ChecksWithAList.from_config))
    assert manager.health_check_sync() == await manager.health_check() == {"file": True, "drawer": False}


async def test_two_sources_on_one_path_are_refreshed_and_dropped_apart(tmp_path, drawer_file):
    sources = {shelf: {"provider": "drawer", "path": "token", "shelf": shelf} for shelf in ("top", "bottom")}
    cache = {"directory": str(tmp_path / "cache"), "encryption_key": "k" * 32}
    manager = _manager(drawer_file, _plugins(Labelled.from_config), cache=cache, sources=sources)

    def cached():
        on_disk = len(list((tmp_path / "cache").glob("*.cache")))
        return {value.decode() for value in manager._memory_cache.values()}, on_disk

    assert [manager.get_sync(shelf).decode() for shelf in sources] == ["made-up-token", "bottom-token"]
    Path(drawer_file).write_text('{"top": {"token": "new-top"}, "bottom": {"token": "new-bottom"}}', encoding="utf-8")
    await manager._refresh_all()
    assert cached() == ({"new-top", "new-bottom"}, 2)

    Path(drawer_file).write_text('{"top": {"token": "new-top"}}', encoding="utf-8")
    await manager._refresh_all()
    assert cached() == ({"new-top"}, 1)

    both = '{"top": {"token": "new-top"}, "bottom": {"token": "new-bottom"}}'
    Path(drawer_file).write_text(both, encoding="utf-8")
    assert manager.get_sync("bottom").decode() == "new-bottom"
    assert cached()[1] == 2
    manager._forget("drawer", "token")
    assert cached() == (set(), 0), "a write may change what both read"
    assert [manager.get_sync(shelf).decode() for shelf in sources] == ["new-top", "new-bottom"]
    # Another process writes, and knows neither source.
    other = _manager(drawer_file, _plugins(Labelled.from_config), cache=cache)
    drawer: Any = other._get_provider("drawer")
    await other.create("new", b"x", provider="drawer", tags={"team": "a"})
    assert drawer.written == [("new", b"x", {"team": "a"})]
    await other.update("token", b"y", provider="drawer")
    assert cached()[1] == 0


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_a_rejected_read_drops_what_its_source_cached_and_no_more(tmp_path, drawer_file, mode):
    keys: dict[str, dict[str, str]] = {"plain": {}, "top": {"shelf": "top"}, "bottom": {"shelf": "bottom"}}
    sources = {name: {"provider": "drawer", "path": "token"} | extra for name, extra in keys.items()}
    # Every entry is past its TTL at once, so each read asks the drawer.
    cache = {"directory": str(tmp_path / "cache"), "encryption_key": "k" * 32, "ttl_secs": 0}
    manager = _manager(drawer_file, _plugins(Labelled.from_config), cache=cache, sources=sources)
    held = {shelf: {"token": json.dumps({"pin": shelf})} for shelf in ("top", "bottom")}
    Path(drawer_file).write_text(json.dumps(held), encoding="utf-8")
    for name in sources:
        manager.get_sync(name)
        manager.get_sync(name, key="pin")

    def cached():
        on_disk = [k for k in manager._memory_cache if manager._disk_get(k)]
        assert len(list((tmp_path / "cache").glob("*.cache"))) == len(on_disk) == len(manager._memory_cache)
        return {(json.loads(k.options or "{}").get("shelf"), k.key) for k in on_disk}

    both = {("top", ""), ("top", "pin")}
    assert len(cached()) == 6
    for gone, left in (("bottom", {(None, ""), (None, "pin"), *both}), ("plain", both)):
        del held[gone if gone in held else "top"]
        Path(drawer_file).write_text(json.dumps(held), encoding="utf-8")
        with pytest.raises(SecretNotFoundError):
            manager.get_sync(gone) if mode == "sync" else await manager.get(gone)
        assert cached() == left


def test_the_order_of_a_sources_keys_makes_no_second_disk_entry(drawer_file):
    manager = _manager(drawer_file)
    either = ('{"a": 1, "b": 2}', '{"b": 2, "a": 1}')
    keys = [_CacheKey("drawer", "token", "", options) for options in either]
    assert len({manager._disk_key(key) for key in keys}) == 1
    manager._memory_cache = dict.fromkeys(keys, SecretValue(b"x", datetime.now(UTC)))
    manager._forget("drawer", "token", either[0])
    assert manager._memory_cache == {}


def test_a_plug_in_with_no_cache_identity_never_reads_the_disk(tmp_path, drawer_file):
    cache = {"directory": str(tmp_path / "cache"), "encryption_key": "k" * 32, "ttl_secs": 3600}
    manager = _manager(drawer_file, cache=cache)
    entry, group = manager._disk_key(_CacheKey("drawer", "token", "")), manager._disk_group("drawer", "token")
    manager._cache.set(entry, SecretValue(b"left by an older scalo", datetime.now(UTC)), group)
    assert manager._cache.get(entry, group) is not None
    assert manager.get_sync("token", provider="drawer").data == b"made-up-token"


@pytest.mark.parametrize(("provider", "on_disk"), [(Drawer, False), (Labelled, True)])
def test_only_a_plug_in_with_a_cache_identity_reaches_the_disk_cache(tmp_path, drawer_file, provider, on_disk):
    """Without one, two drawers on a host would read each other's secrets."""
    other_file = tmp_path / "other.json"
    other_file.write_text('{"top": {"token": "other-token"}}', encoding="utf-8")
    cache = {"directory": str(tmp_path / "cache"), "encryption_key": "k" * 32, "ttl_secs": 3600}
    source = {"provider": "drawer", "path": "token"}

    def read(file, **extra):
        manager = _manager(file, _plugins(provider.from_config), cache=cache, sources={"t": source | extra})
        value = manager.get_sync("t").decode()
        if on_disk:
            [key] = manager._memory_cache
            assert "bottom" not in manager._disk_key(key), "the cache logs this key"
        return value

    assert [read(drawer_file), read(str(other_file)), read(drawer_file, shelf="bottom")] == [
        "made-up-token",
        "other-token",
        "bottom-token",
    ]
    assert len(list((tmp_path / "cache").glob("*.cache"))) == (3 if on_disk else 0)

    Path(drawer_file).unlink()
    with nullcontext() if on_disk else pytest.raises(FileNotFoundError):
        assert [read(drawer_file), read(drawer_file, shelf="bottom")] == ["made-up-token", "bottom-token"]


def _not_installed(_section):
    raise ProviderNotAvailableError("drawer", "acme-sdk", "pip install acme-sdk")


def test_a_constructor_that_builds_no_provider(drawer_file):
    with pytest.raises(TypeError, match="'drawer' returned a dict"):
        _manager(drawer_file, _plugins(dict))

    left_out = _manager(drawer_file, _plugins(_not_installed))
    with pytest.raises(ProviderNotConfiguredError):
        left_out.get_sync("token", provider="drawer")


def test_a_replaced_file_provider_never_falls_back_to_the_built_in_one(drawer_file):
    plugins = Plugins()
    plugins.replace_secrets("file", Drawer.from_config)
    manager = SecretsManager.from_config({"file": {"file": drawer_file}, "cache": {"enabled": False}}, plugins=plugins)
    assert manager.get_sync("token").data == b"made-up-token"
    with pytest.raises(SecretNotFoundError):
        manager.get_sync(drawer_file)

    plugins = Plugins()
    plugins.replace_secrets("file", _not_installed)
    with pytest.raises(ProviderNotAvailableError):
        SecretsManager.from_config({}, plugins=plugins)


class ConfinedDrawer(FileProvider):
    """A replacement that keeps the built-in's cache identity."""

    def get_sync(self, path, key=None):
        return SecretValue(b"from the replacement", datetime.now(UTC))


def test_a_replacement_never_reads_what_the_built_in_left_on_disk(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("from the built-in", encoding="utf-8")
    config = {"cache": {"directory": str(tmp_path / "cache"), "encryption_key": "k" * 32}}
    built_in = SecretsManager.from_config(config)
    assert built_in.get_sync(str(secret)).data == b"from the built-in"
    # Entries an older scalo left on disk stay readable.
    assert built_in._identity("file") == FileProvider().cache_identity(built_in._cache.salt())

    plugins = Plugins()
    plugins.replace_secrets("file", lambda _section: ConfinedDrawer())
    assert SecretsManager.from_config(config, plugins=plugins).get_sync(str(secret)).data == b"from the replacement"


@pytest.mark.parametrize(
    ("section", "given"),
    [
        ({"openbao": {}}, {}),
        ({"openbao": None}, {}),
        ({"openbao": {"file": "x"}}, {"file": "x"}),
        ({"vault": {"file": "x"}}, {"file": "x"}),
        ({"vault": {}}, {}),
        ({"vault": None}, {}),
        ({"openbao": {}, "vault": {"file": "x"}}, {}),
    ],
)
async def test_openbao_replaced_is_built_however_config_names_it(section, given):
    built = []
    plugins = Plugins()
    plugins.replace_secrets("openbao", lambda section: built.append(section) or ClosesOnce("x"))
    manager = SecretsManager.from_config(section, plugins=plugins)
    assert built == [given]
    provider: Any = manager._get_provider("openbao")
    assert manager._get_provider("vault") is provider
    manager._memory_cache = {_CacheKey("openbao", "token", ""): SecretValue(b"old", datetime.now(UTC))}
    began = manager._generation("openbao", "token")
    manager._forget("vault", "token")
    assert manager._memory_cache == {}
    assert manager._generation("openbao", "token") != began
    await manager.close()
    assert provider.closed


class DeniesTheMissing(Drawer):
    """A backend that hides whether a secret exists, as AWS does from a role with no list permission."""

    def get_sync(self, path, key=None, *, shelf="top"):
        try:
            return super().get_sync(path, key, shelf=shelf)
        except SecretNotFoundError:
            raise SecretPermissionError(self.name, "read", path) from None


class DeniesOneAndInventsAnother(DeniesTheMissing):
    """The denied example comes first, and must not hide the one that is wrong."""

    def get_sync(self, path, key=None, *, shelf="top"):
        if path.startswith("token-"):
            return SecretValue(b"", datetime.now(UTC))
        return super().get_sync(path, key, shelf=shelf)


class RaisesOnMissing(Drawer):
    def get_sync(self, path, key=None, *, shelf="top"):
        try:
            return super().get_sync(path, key, shelf=shelf)
        except SecretNotFoundError as e:
            raise ProviderError(self.name, "HTTP 404") from e


class IgnoresTheKey(Drawer):
    def get_sync(self, path, key=None, *, shelf="top"):
        return super().get_sync(path, shelf=shelf)


class QuotesTheSecret(Drawer):
    """The error a plug-in raises is clean, and the one under it, which a traceback prints, isn't."""

    def get_sync(self, path, key=None, *, shelf="top"):
        value = super().get_sync(path, shelf=shelf)
        if not key:
            return value
        try:
            held = json.loads(value.data)
            if key not in held:
                raise KeyError(f"{key} not in {value.decode()}")
        except KeyError as e:
            raise SecretNotFoundError(f"{path}[{key}]", self.name) from e
        return SecretValue(held[key].encode(), value.fetched_at)


class QuotesItInANote(Drawer):
    def get_sync(self, path, key=None, *, shelf="top"):
        try:
            return super().get_sync(path, key, shelf=shelf)
        except SecretNotFoundError as e:
            e.add_note(f"the drawer has {self._file.read_text(encoding='utf-8')}")
            raise


class QuotesItUnderAnother(Drawer):
    """Raised while handling the error that quotes it, with no ``from``."""

    def get_sync(self, path, key=None, *, shelf="top"):
        try:
            return super().get_sync(path, key, shelf=shelf)
        except SecretNotFoundError:
            try:
                raise LookupError("made-up-token")
            except LookupError:
                raise SecretNotFoundError(path, self.name)


class QuotesItInItsAsyncRead(Drawer):
    async def get_async(self, path, key=None, *, shelf="top"):
        try:
            return self.get_sync(path, key, shelf=shelf)
        except SecretNotFoundError as e:
            e.add_note(f"the drawer has {self._file.read_text(encoding='utf-8')}")
            raise


class CancelsItself(Drawer):
    async def get_async(self, path, key=None, *, shelf="top"):
        raise asyncio.CancelledError


class HoldsText(Drawer):
    def get_sync(self, path, key=None, *, shelf="top"):
        text: Any = "made-up-token"
        return SecretValue(text, datetime.now(UTC))


class NoTimeZone(Drawer):
    def get_sync(self, path, key=None, *, shelf="top"):
        return SecretValue(super().get_sync(path, key, shelf=shelf).data, datetime.now())


class QuotesItInItsOwnError(Drawer):
    """A crash no plug-in meant, whose text no pattern would mask."""

    def get_sync(self, path, key=None, *, shelf="top"):
        value = super().get_sync(path, shelf=shelf)
        if key and key not in json.loads(value.data):
            raise LookupError(f"no {key} beside made-up-pw")
        return super().get_sync(path, key, shelf=shelf)


class QuotesItInAProviderError(QuotesItInItsOwnError):
    def get_sync(self, path, key=None, *, shelf="top"):
        try:
            return super().get_sync(path, key, shelf=shelf)
        except LookupError as e:
            raise ProviderError(self.name, str(e)) from None


def _in_a_read_of_many():
    """Whether this is one of the check's 20 reads at once, which a broken provider can wait for."""
    return threading.current_thread().name.startswith("scalo-check")


class NotThreadSafe(Drawer):
    """Overlapping reads share one attribute."""

    def __init__(self, file):
        super().__init__(file)
        self._other_read = threading.Event()
        self._reading = threading.Semaphore(1)

    def get_sync(self, path, key=None, *, shelf="top"):
        if not self._reading.acquire(blocking=False):
            self._other_read.set()
            return SecretValue(b"another read's answer", datetime.now(UTC))
        if _in_a_read_of_many():
            self._other_read.wait(60)
        try:
            return super().get_sync(path, key, shelf=shelf)
        finally:
            self._reading.release()


class AsyncDiffers(Drawer):
    async def get_async(self, path, key=None):
        return SecretValue(b"stale", datetime.now(UTC))


class AsyncInventsTheMissing(Drawer):
    async def get_async(self, path, key=None):
        return SecretValue(b"", datetime.now(UTC)) if "no-such-name" in path else self.get_sync(path, key)


class PathIdentity(Drawer):
    def cache_identity(self, salt):
        return (self.name, self._file)


class UntidyAsync(Drawer):
    async def get_async(self, path, key=None):
        return SecretValue(self.get_sync(path, key).data, datetime.now())


class ReadsByKeyAlone(Drawer):
    """A backend with no whole secret to read."""

    def get_sync(self, path, key=None, *, shelf="top"):
        if path == "login" and not key:
            raise ProviderError(self.name, "name a key")
        return super().get_sync(path, key, shelf=shelf)


class ReturnsText(Drawer):
    def get_sync(self, path, key=None, *, shelf="top"):
        return super().get_sync(path, key, shelf=shelf).decode()


class ListIdentity(Drawer):
    def cache_identity(self, salt):
        return [self.name, str(self._file)]


class CrashesOnMissingAtOnce(Drawer):
    def get_sync(self, path, key=None, *, shelf="top"):
        if "no-such-name" in path and _in_a_read_of_many():
            raise RuntimeError("the client is busy")
        return super().get_sync(path, key, shelf=shelf)


class QuotesItEscaped(Drawer):
    """Its secret ends in a newline and has a quote, and its error has the ``repr``."""

    def get_sync(self, path, key=None, *, shelf="top"):
        if path == "token":
            path = "note"
        try:
            return super().get_sync(path, key, shelf=shelf)
        except SecretNotFoundError as e:
            if "no-such-name" not in path or path.startswith("login"):
                raise
            raise SecretNotFoundError(repr("made-up-\"quoted' note\n".strip()), self.name) from e


class FailsToClose(Drawer):
    async def close(self):
        raise RuntimeError("already closed, made-up-token")


class SharedIdentity(Drawer):
    def cache_identity(self, salt):
        return (self.name,)


# Skipped when no example can be read.
_READS = {"missing", "json_key", "missing_key", "error_hides_value", "concurrent", "sync_async", "cache_identity"}


@pytest.mark.parametrize(
    ("provider", "broken", "skipped"),
    [
        (Drawer, set(), set()),
        (OwnAsync, set(), set()),
        (Labelled, set(), set()),
        (DeniesTheMissing, set(), {"missing", "missing_key"}),
        (DeniesOneAndInventsAnother, {"missing"}, {"missing_key"}),
        (QuotesItInANote, {"error_hides_value"}, set()),
        (QuotesItUnderAnother, {"error_hides_value"}, set()),
        (AsyncInventsTheMissing, {"sync_async"}, set()),
        (RaisesOnMissing, {"missing", "missing_key"}, set()),
        (IgnoresTheKey, {"json_key", "missing_key"}, set()),
        (QuotesTheSecret, {"error_hides_value"}, set()),
        (QuotesItInItsOwnError, {"missing_key", "error_hides_value"}, set()),
        (QuotesItInAProviderError, {"missing_key", "error_hides_value"}, set()),
        (NoTimeZone, {"found"}, _READS),
        (NotThreadSafe, {"concurrent"}, set()),
        (AsyncDiffers, {"sync_async"}, set()),
        (SharedIdentity, {"cache_identity"}, set()),
        (PathIdentity, {"cache_identity"}, set()),
        (FailsToClose, {"close"}, set()),
        (CrashesOnMissingAtOnce, {"concurrent"}, set()),
        (UntidyAsync, {"sync_async"}, set()),
        (ReadsByKeyAlone, set(), {"json_key"}),
        (QuotesItEscaped, {"error_hides_value"}, set()),
        (ListIdentity, {"cache_identity"}, set()),
        (ReturnsText, {"found"}, _READS),
        (HoldsText, {"found"}, _READS),
        (QuotesItInItsAsyncRead, {"error_hides_value"}, set()),
        (CancelsItself, {"error_hides_value", "sync_async"}, set()),
    ],
)
async def test_the_check_names_the_rule_a_provider_breaks(tmp_path, drawer_file, provider, broken, skipped):
    """Called from an async test, where asyncio.run would fail."""
    results = check.secrets(provider(drawer_file), EXAMPLES, other=provider(str(tmp_path / "other.json")))

    assert {result.id for result in results} == {"found", "close", *_READS}
    by_outcome = {outcome: {result.id for result in results if result.outcome is outcome} for outcome in check.Outcome}
    assert (by_outcome[check.Outcome.FAILED], by_outcome[check.Outcome.SKIPPED]) == (broken, skipped)
    lines = "\n".join(map(str, results))
    assert "made-up-pw" not in lines
    assert "made-up-token" not in lines


@pytest.mark.parametrize("provider", [ClosesOnce, FailsToClose])
def test_the_other_provider_is_closed_too(drawer_file, provider):
    other = ClosesOnce(drawer_file)
    results = check.secrets(provider(drawer_file), EXAMPLES, other=other)
    assert other.closed
    assert [result.failed for result in results if result.id == "close"] == [provider is FailsToClose]


def test_a_provider_that_is_its_own_other_is_closed_once(drawer_file):
    drawer = ClosesOnce(drawer_file)
    results = check.secrets(drawer, EXAMPLES, other=drawer)
    assert drawer.closed
    assert [result.failed for result in results if result.id == "close"] == [False]


@pytest.mark.parametrize(
    ("example", "says"),
    [
        pytest.param({"options": {"shlef": "x"}}, "'shlef'", id="misspelt-key"),
        pytest.param({"options": {"shelf": date(2026, 1, 1)}}, "JSON can't hold", id="no-json-form"),
        pytest.param({"path": ""}, "has no path or secret_id", id="no-path"),
    ],
)
def test_an_example_the_manager_would_refuse_is_named_by_its_number(drawer_file, example, says):
    """Its path may be a name the app's scrubber masks."""
    examples = [EXAMPLES[1], SourceConfig("drawer", **{"path": "made-up/Jane"} | example)]
    [found] = [result for result in check.secrets(Drawer(drawer_file), examples) if result.failed]
    assert found.id == "found"
    assert found.detail.startswith("example 2")
    assert says in found.detail
    assert "Jane" not in found.detail


def test_one_example_is_enough_to_catch_reads_that_mix_up(drawer_file):
    class Remembers(Drawer):
        """Each of the 20 waits for the rest, then uses whichever path was set last."""

        all_in = threading.Barrier(20)

        def get_sync(self, path, key=None, *, shelf="top"):
            self._path = path
            if _in_a_read_of_many():
                self.all_in.wait(60)
            return super().get_sync(self._path, key, shelf=shelf)

    results = check.secrets(Remembers(drawer_file), EXAMPLES[1:])
    assert [result.id for result in results if result.failed] == ["concurrent"]


@pytest.mark.parametrize(
    ("secret", "quoted"),
    [
        pytest.param(b'{"login": {"pw": ["made-up-deep"]}}', "made-up-deep", id="nested-json"),
        pytest.param(b"made-up-\xff\xfe-raw", repr(b"made-up-\xff\xfe-raw"), id="bytes"),
        pytest.param(b"/made/up/shelf\n", None, id="a-correct-one-whose-value-is-a-source-option"),
        pytest.param(b"pathname\n", None, id="a-correct-one-whose-trimmed-value-is-the-path"),
    ],
)
def test_the_value_is_found_however_an_error_holds_it(secret, quoted):
    class Quotes(SecretProvider):
        name = "quotes"

        def get_sync(self, path, key=None, *, shelf="top"):
            if path == "pathname" and not key:
                return SecretValue(secret, datetime.now(UTC))
            raise SecretNotFoundError(f"{path} on {shelf}: {quoted}", self.name)

    example = SourceConfig("quotes", path="pathname", options={"shelf": "/made/up/shelf"})
    results = {result.id: result for result in check.secrets(Quotes(), [example], name="mine")}
    assert {result.name for result in results.values()} == {"mine"}
    assert results["error_hides_value"].outcome is (check.Outcome.FAILED if quoted else check.Outcome.SKIPPED)


def test_a_rule_with_nothing_to_check_is_skipped_never_ok(tmp_path):
    drawer = tmp_path / "drawer.json"
    # Too short to look for, a word an honest error has, and part of the path.
    held = {"pin": "1234", "word": "provider", "denied": "permission", "made/up/path": "made/up/path"}
    drawer.write_text(json.dumps({"top": held}), encoding="utf-8")
    examples = [SourceConfig("drawer", path=path) for path in held]
    results = check.secrets(Labelled(str(drawer)), examples)
    skipped = {result.id for result in results if result.outcome is check.Outcome.SKIPPED}
    assert skipped == {"json_key", "missing_key", "error_hides_value", "cache_identity"}
    assert not [result for result in results if result.failed]
    with pytest.raises(ValueError, match="at least one secret"):
        check.secrets(Labelled(str(drawer)), [])


def test_a_provider_that_reads_nothing_fails_once(tmp_path):
    results = check.secrets(Drawer(str(tmp_path / "password=made-up-pw-in-a-path")), EXAMPLES)
    assert [result.id for result in results if result.failed] == ["found"]
    assert {result.outcome for result in results[1:-1]} == {check.Outcome.SKIPPED}
    assert re.fullmatch(r"FileNotFoundError at \S+:\d+", results[0].detail)


@pytest.mark.parametrize("error", [KeyError, OSError, lambda text: ProviderError("drawer", text)])
def test_a_failure_gives_the_errors_type_and_line_and_none_of_its_text(drawer_file, error):
    class Crashes(Drawer):
        def get_sync(self, path, key=None, *, shelf="top"):
            try:
                raise LookupError
            except LookupError as e:
                raise error(f"line one\n{super().get_sync(path, shelf=shelf).decode()}") from e

    [found, *_] = check.secrets(Crashes(drawer_file), EXAMPLES)
    assert re.fullmatch(r"\w+Error from LookupError at test_plugins\.py:\d+", found.detail)


class _App(ServiceApp):
    name = "drawer-app"
    env_prefix = "DRAWERAPP"

    def version_info(self):
        return VersionInfo(self.name, "1.0.0")

    def run_service(self, config):
        raise AssertionError("the check never runs the service")


class _AppWithPlugins(_App):
    constructor = staticmethod(Drawer.from_config)

    def plugins(self):
        plugins = _plugins(self.constructor)
        plugins.register_secrets("unused", Drawer.from_config)
        plugins.register_secrets("no_source", Drawer.from_config)
        return plugins


class _AppWithABrokenPlugin(_AppWithPlugins):
    constructor = staticmethod(IgnoresTheKey.from_config)


class _AppThatReplacesFile(_App):
    def plugins(self):
        plugins = Plugins()
        plugins.replace_secrets("file", lambda _section: Drawer("drawer.json"))
        return plugins


class _AppWhoseConstructorQuotesItsToken(_AppWithPlugins):
    @staticmethod
    def constructor(section):
        raise ValueError(f"no such login: made-up-{section['FILE'.lower()]}")


SOURCE = "  sources:\n    pw: {provider: drawer, path: login, key: password}\n    plain: {path: /made/up}\n"


@pytest.mark.parametrize(
    ("app", "args", "yaml", "code", "says"),
    [
        pytest.param(_AppWithPlugins, [], SOURCE, 0, "skipped: no entry of secrets.sources names it", id="no-example"),
        pytest.param(
            _AppWithPlugins,
            [],
            SOURCE.replace("path: login", "path: low, shelf: bottom").replace(", key: password", ""),
            0,
            "checks passed",
            id="a-source-with-its-own-key",
        ),
        pytest.param(
            _AppWithPlugins,
            [],
            SOURCE.replace("path: login", "path: made-up, shlef: x"),
            1,
            "secrets.sources.pw: drawer's get_sync got an unexpected keyword argument 'shlef'",
            id="misspelt-key",
        ),
        pytest.param(
            _AppWithPlugins,
            [],
            SOURCE + "    bad: {provider: unused, path: token}\n",
            1,
            "secrets.sources.bad names it, and config has no secrets.unused",
            id="a-source-of-one-with-no-section",
        ),
        pytest.param(_AppWithPlugins, [], SOURCE + "  openboa: {}\n", 1, "secrets.openboa", id="misspelt-section"),
        pytest.param(
            _AppWhoseConstructorQuotesItsToken, [], SOURCE, 1, "ValueError at test_plugins.py", id="cannot-be-built"
        ),
        pytest.param(_AppWithPlugins, ["drawer"], SOURCE, 0, "checks passed, 0 skipped", id="named"),
        pytest.param(_AppWithABrokenPlugin, [], SOURCE, 1, "2 of", id="broken"),
        pytest.param(_AppWithPlugins, ["unused"], SOURCE, 1, "no secrets.unused", id="no-section"),
        pytest.param(_AppWithPlugins, ["no_source"], SOURCE, 1, "has provider no_source", id="no-source"),
        pytest.param(_AppWithPlugins, ["drawr"], SOURCE, 1, "drawer, no_source, unused", id="misspelt"),
        pytest.param(
            _AppThatReplacesFile,
            [],
            SOURCE.replace("drawer", "file").replace("/made/up", "token"),
            0,
            "checks passed, 0 skipped",
            id="replaced",
        ),
        pytest.param(_App, [], SOURCE, 2, "", id="an-app-with-none"),
    ],
)
def test_the_command_checks_an_apps_plug_ins(
    own_logger, tmp_path, drawer_file, monkeypatch, capsys, app, args, yaml, code, says
):
    settings = tmp_path / "settings.yaml"
    section = f"  drawer: {{FILE: {json.dumps(drawer_file)}}}\n  no_source: {{file: x}}\n"
    if app is _AppThatReplacesFile:
        section = ""
    settings.write_text(f"secrets:\n{section}{yaml}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    if app is not _App:
        # --config names the whole config, so .env is not read, and this one can't be.
        (tmp_path / ".env").write_bytes(b"DRAWERAPP_SECRETS__DRAWER__FILE=\xff\n")

    with pytest.raises(SystemExit) as ended:
        app().cli(["plugins", "check", *args, "--config", str(settings)])

    printed = capsys.readouterr()
    output = re.sub(r"\x1b\[[0-9;]*m", "", printed.out + printed.err)
    assert ended.value.code == code, output
    assert says in " ".join(output.split())
    assert "made-up" not in output
