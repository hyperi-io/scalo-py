"""Unit tests for secrets disk cache."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scalo.secrets.cache import DiskCache
from scalo.secrets.types import CacheConfig, SecretValue

# The version 1 envelope scalo-rs sealed under "kat-key" for slot "kat_slot", keyed through HKDF-SHA256.
RETIRED_ENVELOPE = b'{"v":1,"nonce":"e6lzvA4Se6gKh6aj","ct":"3YO8ohZ66vGVtcUY3Tv9tgEgzuCFLCA3le_fTcM"}'


class TestDiskCache:
    """Tests for DiskCache.

    Tests of the disk tier's mechanics opt in to the plaintext disk path, which
    is off by default.
    """

    def test_cache_disabled(self, tmp_path):
        """Test that disabled cache always returns None."""
        config = CacheConfig(enabled=False, directory=str(tmp_path))
        cache = DiskCache(config)

        # Set should be no-op
        value = SecretValue(data=b"test", fetched_at=datetime.now(UTC))
        cache.set("my-secret", value)

        # Get should return None
        assert cache.get("my-secret") is None

    def test_set_and_get(self, tmp_path):
        """Test basic set and get."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        value = SecretValue(
            data=b"secret-data",
            fetched_at=datetime.now(UTC),
            version="v1",
            source="test",
        )
        cache.set("my-secret", value)

        result = cache.get("my-secret")
        assert result is not None
        assert result.data == b"secret-data"
        assert result.version == "v1"
        assert result.source == "test"

    def test_cache_miss(self, tmp_path):
        """Test cache miss returns None."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        assert cache.get("nonexistent") is None

    def test_ttl_expiration(self, tmp_path):
        """Test that expired cache entries are not returned."""
        config = CacheConfig(
            enabled=True,
            directory=str(tmp_path),
            allow_plaintext_disk_cache=True,
            ttl_secs=60,
            stale_grace_secs=0,  # No grace period
        )
        cache = DiskCache(config)

        # Create value that's already expired
        old_time = datetime.now(UTC) - timedelta(minutes=5)
        value = SecretValue(data=b"old-data", fetched_at=old_time)
        cache.set("expired-secret", value)

        # Should return None because TTL exceeded and no grace
        result = cache.get("expired-secret")
        assert result is None

    def test_stale_grace_period(self, tmp_path):
        """Test that stale entries within grace period are returned."""
        config = CacheConfig(
            enabled=True,
            directory=str(tmp_path),
            allow_plaintext_disk_cache=True,
            ttl_secs=60,  # 1 minute TTL
            stale_grace_secs=3600,  # 1 hour grace
        )
        cache = DiskCache(config)

        # Create value that's past TTL but within grace
        old_time = datetime.now(UTC) - timedelta(minutes=30)
        value = SecretValue(data=b"stale-data", fetched_at=old_time)
        cache.set("stale-secret", value)

        # Should return stale value because within grace period
        result = cache.get("stale-secret")
        assert result is not None
        assert result.data == b"stale-data"

    def test_beyond_grace_period(self, tmp_path):
        """Test that entries beyond grace period are deleted."""
        config = CacheConfig(
            enabled=True,
            directory=str(tmp_path),
            allow_plaintext_disk_cache=True,
            ttl_secs=60,
            stale_grace_secs=60,  # Only 1 minute grace
        )
        cache = DiskCache(config)

        # Create value that's way past grace period
        old_time = datetime.now(UTC) - timedelta(hours=2)
        value = SecretValue(data=b"very-old", fetched_at=old_time)
        cache.set("very-old-secret", value)

        # Should return None and delete the file
        result = cache.get("very-old-secret")
        assert result is None

    def test_delete(self, tmp_path):
        """Test deleting cache entry."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        value = SecretValue(data=b"data", fetched_at=datetime.now(UTC))
        cache.set("to-delete", value)

        assert cache.get("to-delete") is not None
        assert cache.delete("to-delete") is True
        assert cache.get("to-delete") is None

    def test_delete_nonexistent(self, tmp_path):
        """Test deleting nonexistent entry."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        # Should not raise, returns True (idempotent)
        assert cache.delete("nonexistent") is True

    def test_clear(self, tmp_path):
        """Test clearing all cache entries."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        # Add multiple entries
        for i in range(5):
            value = SecretValue(data=f"data-{i}".encode(), fetched_at=datetime.now(UTC))
            cache.set(f"secret-{i}", value)

        count = cache.clear()
        assert count == 5

        # All should be gone
        for i in range(5):
            assert cache.get(f"secret-{i}") is None

    def test_encrypted_cache(self, tmp_path):
        """Test cache with encryption enabled."""
        config = CacheConfig(
            enabled=True,
            directory=str(tmp_path),
            encryption_key=b"my-secret-encryption-key",
        )
        cache = DiskCache(config)

        value = SecretValue(data=b"sensitive-data", fetched_at=datetime.now(UTC))
        cache.set("encrypted-secret", value)

        cache_files = list(tmp_path.glob("*.cache"))
        assert len(cache_files) == 1

        raw_content = cache_files[0].read_bytes()
        # The AES-256-GCM envelope is JSON, but must not leak the
        # plaintext secret (nor its hex-encoded plaintext payload).
        assert b"sensitive-data" not in raw_content
        assert b"sensitive-data".hex().encode() not in raw_content
        assert b"data_hex" not in raw_content
        envelope = json.loads(raw_content.decode("utf-8"))
        assert envelope["v"] == 2
        assert "nonce" in envelope
        assert "ct" in envelope

        # But cache.get should decrypt and return original value
        result = cache.get("encrypted-secret")
        assert result is not None
        assert result.data == b"sensitive-data"

    def test_encryption_key_mismatch(self, tmp_path):
        """Test that wrong encryption key fails gracefully."""
        # Create cache with one key
        config1 = CacheConfig(
            enabled=True,
            directory=str(tmp_path),
            encryption_key=b"key-one",
        )
        cache1 = DiskCache(config1)

        value = SecretValue(data=b"data", fetched_at=datetime.now(UTC))
        cache1.set("secret", value)

        # Try to read with different key
        config2 = CacheConfig(
            enabled=True,
            directory=str(tmp_path),
            encryption_key=b"key-two",
        )
        cache2 = DiskCache(config2)

        # Should return None (decryption fails gracefully)
        result = cache2.get("secret")
        assert result is None

    def test_a_retired_envelope_reads_as_a_miss_and_is_dropped(self, tmp_path, caplog):
        """A version 1 entry from before HKDF-SHA384 is a quiet miss, and the file goes so a fetch rewrites it."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), encryption_key=b"kat-key")
        cache = DiskCache(config)
        cache.set("kat_slot", SecretValue(data=b"data", fetched_at=datetime.now(UTC)))
        path = cache._key_to_path("kat_slot")
        path.write_bytes(RETIRED_ENVELOPE)
        with caplog.at_level("DEBUG", logger="scalo.secrets.cache"):
            assert cache.get("kat_slot") is None
        assert not path.exists()
        assert [r.levelname for r in caplog.records if "envelope" in r.getMessage()] == ["DEBUG"]
        assert not any(r.getMessage() == "Cache decryption failed" for r in caplog.records)

    def test_string_encryption_key(self, tmp_path):
        """Test that string encryption keys work."""
        config = CacheConfig(
            enabled=True,
            directory=str(tmp_path),
            encryption_key="my-string-key",
        )
        cache = DiskCache(config)

        value = SecretValue(data=b"data", fetched_at=datetime.now(UTC))
        cache.set("secret", value)

        result = cache.get("secret")
        assert result is not None
        assert result.data == b"data"

    def test_special_characters_in_name(self, tmp_path):
        """Test handling secret names with special characters."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        # Names that might cause filesystem issues
        names = [
            "path/to/secret",
            "secret:with:colons",
            "secret with spaces",
            "émojis-🔐-work",
        ]

        for name in names:
            value = SecretValue(data=f"value-for-{name}".encode(), fetched_at=datetime.now(UTC))
            cache.set(name, value)

            result = cache.get(name)
            assert result is not None, f"Failed for name: {name}"
            assert result.decode() == f"value-for-{name}"

    @pytest.mark.parametrize(
        ("platform", "env", "new", "legacy"),
        [
            ("linux", {"XDG_CACHE_HOME": "{tmp}/xdg"}, "{tmp}/xdg/scalo/secrets", "{tmp}/xdg/hs-secrets"),
            ("linux", {}, "{tmp}/home/.cache/scalo/secrets", "{tmp}/home/.cache/scalo/secrets-cache"),
            ("linux", {"XDG_CACHE_HOME": "relative"}, "{tmp}/home/.cache/scalo/secrets", "relative/hs-secrets"),
            ("darwin", {}, "{tmp}/home/Library/Caches/scalo/secrets", "{tmp}/home/.cache/scalo/secrets-cache"),
            ("win32", {"LOCALAPPDATA": "{tmp}/app"}, "{tmp}/app/scalo/secrets", "{tmp}/app/scalo/secrets-cache"),
        ],
    )
    def test_default_directory_is_scalo_rs_user_cache_dir(self, tmp_path, monkeypatch, platform, env, new, legacy):
        """The default is ``<user cache dir>/scalo/secrets``, and the old default is read beside it."""
        import sys

        for name in ("XDG_CACHE_HOME", "LOCALAPPDATA", "SECRETS_CACHE_DIR"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value.format(tmp=tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(sys, "platform", platform)

        cache = DiskCache(CacheConfig(enabled=True, directory=None))

        assert cache._directory == Path(new.format(tmp=tmp_path))
        assert cache._legacy_directory == Path(legacy.format(tmp=tmp_path))

    @pytest.mark.parametrize("explicit", ["directory", "SECRETS_CACHE_DIR"])
    def test_a_chosen_directory_reads_no_legacy_one(self, tmp_path, monkeypatch, explicit):
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv("SECRETS_CACHE_DIR", raising=False)
        directory = None
        if explicit == "directory":
            directory = str(tmp_path / "chosen")
        else:
            monkeypatch.setenv("SECRETS_CACHE_DIR", str(tmp_path / "chosen"))

        cache = DiskCache(CacheConfig(enabled=True, directory=directory))

        assert cache._directory == tmp_path / "chosen"
        assert cache._legacy_directory is None

    @pytest.fixture
    def moved(self, tmp_path, monkeypatch):
        """A cache filled at the old default, and a cache built at the new one."""
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv("SECRETS_CACHE_DIR", raising=False)
        old = DiskCache(
            CacheConfig(enabled=True, directory=str(tmp_path / "xdg" / "hs-secrets"), encryption_key="k" * 32)
        )
        salt = old.salt()
        now = datetime.now(UTC)
        old.set("plain", SecretValue(data=b"one", fetched_at=now))
        old.set("grouped", SecretValue(data=b"two", fetched_at=now), group="g")
        new = DiskCache(CacheConfig(enabled=True, directory=None, encryption_key="k" * 32))
        return old, new, salt

    def test_legacy_entries_still_serve_from_the_new_default(self, moved):
        old, new, salt = moved

        assert new._directory != old._directory
        assert new.salt() == salt
        assert new.get("plain").decode() == "one"
        assert new.get("grouped", group="g").decode() == "two"
        assert new.get("absent") is None

    @pytest.mark.parametrize(
        ("drop", "gone"),
        [
            (lambda cache: cache.delete("plain"), "plain"),
            (lambda cache: cache.delete_group("g"), "grouped"),
            (lambda cache: cache.clear(), "plain"),
        ],
    )
    def test_a_delete_reaches_the_legacy_directory(self, moved, drop, gone):
        """A changed secret must not keep serving from the old directory."""
        _, new, _ = moved
        group = "g" if gone == "grouped" else None

        drop(new)

        assert new.get(gone, group=group) is None

    def test_a_groups_file_name_is_what_released_versions_wrote(self, moved):
        old, _, _ = moved
        assert old._key_to_path("grouped", "g").name == "cd0aa9856147b6c5-053d4d953dfbf779.cache"

    def test_a_part_is_deleted_apart_from_the_rest_of_its_group(self, moved):
        cache, _, _ = moved
        for part in ("a", "b"):
            cache.set("grouped", SecretValue(data=part.encode(), fetched_at=datetime.now(UTC)), "g", part)

        def left():
            return [value.decode() for part in ("", "a", "b") if (value := cache.get("grouped", "g", part))]

        assert left() == ["two", "a", "b"]
        assert cache.delete("grouped", "g", "a")
        assert left() == ["two", "b"]
        cache.delete_group("g", "")
        assert left() == ["b"]
        cache.delete_group("g")
        assert left() == []

    def test_auto_directory_resolution_env(self, tmp_path, monkeypatch):
        """Test automatic directory resolution with SECRETS_CACHE_DIR."""
        custom_dir = tmp_path / "custom-cache"
        monkeypatch.setenv("SECRETS_CACHE_DIR", str(custom_dir))

        config = CacheConfig(enabled=True, directory=None)
        cache = DiskCache(config)

        assert cache._directory == custom_dir

    def test_atomic_write(self, tmp_path):
        """Test that writes are atomic (temp file then rename)."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        value = SecretValue(data=b"data", fetched_at=datetime.now(UTC))
        cache.set("atomic-test", value)

        # Should not have any .tmp files left over
        tmp_files = list(tmp_path.glob("*.tmp"))
        assert len(tmp_files) == 0

        # Should have one .cache file
        cache_files = list(tmp_path.glob("*.cache"))
        assert len(cache_files) == 1

    def test_config_property(self, tmp_path):
        """Test that config property returns the configuration."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), ttl_secs=1234)
        cache = DiskCache(config)

        assert cache.config is config
        assert cache.config.ttl_secs == 1234

    def test_binary_data_roundtrip(self, tmp_path):
        """Test caching binary data with various byte values."""
        config = CacheConfig(enabled=True, directory=str(tmp_path), allow_plaintext_disk_cache=True)
        cache = DiskCache(config)

        # Include all byte values
        binary_data = bytes(range(256))
        value = SecretValue(data=binary_data, fetched_at=datetime.now(UTC))
        cache.set("binary-secret", value)

        result = cache.get("binary-secret")
        assert result is not None
        assert result.data == binary_data


class TestDiskCacheLogsNameNotValue:
    """Every cache log record names the secret and never carries its value."""

    NAME = "vault:app/db:password"
    VALUE = b"s3cr3t-value-7f3a9c"

    def _assert_no_value_logged(self, caplog) -> None:
        records = [r for r in caplog.records if r.name == "scalo.secrets.cache"]
        assert records, "expected at least one cache log record"
        for record in records:
            fields = " ".join(str(v) for v in vars(record).values())
            assert self.VALUE.decode() not in fields
            assert self.VALUE.hex() not in fields
            assert getattr(record, "secret_name", None) == self.NAME

    def _entry(self, fetched_at: datetime) -> SecretValue:
        return SecretValue(data=self.VALUE, fetched_at=fetched_at)

    def _plaintext_cache(self, caplog, directory: Path, **overrides) -> DiskCache:
        """Build an opted-in plaintext cache and drop its construction warning, which names no secret."""
        cache = DiskCache(
            CacheConfig(enabled=True, directory=str(directory), allow_plaintext_disk_cache=True, **overrides)
        )
        caplog.clear()
        return cache

    def test_hit_stale_and_expired_paths(self, tmp_path, caplog):
        caplog.set_level("DEBUG", logger="scalo.secrets.cache")
        cache = self._plaintext_cache(caplog, tmp_path, ttl_secs=60, stale_grace_secs=600)
        cache.set(self.NAME, self._entry(datetime.now(UTC)))
        assert cache.get(self.NAME) is not None
        cache.set(self.NAME, self._entry(datetime.now(UTC) - timedelta(minutes=5)))
        assert cache.get(self.NAME) is not None
        cache.set(self.NAME, self._entry(datetime.now(UTC) - timedelta(hours=2)))
        assert cache.get(self.NAME) is None
        messages = {r.getMessage() for r in caplog.records}
        assert {"Cache set", "Cache hit", "Using stale cached secret", "Cache expired beyond grace period"} <= messages
        self._assert_no_value_logged(caplog)

    @pytest.mark.parametrize(
        "corrupt",
        [
            b"{not json",
            # Truncated mid-document with the hex payload already written.
            b'{"data_hex": "' + VALUE.hex().encode() + b'", "fetched_at": ',
            b'{"data_hex": "' + VALUE.hex().encode() + b'", "fetched_at": "not-a-time"}',
            b"\xff\xfe" + VALUE,
        ],
        # Named ids keep the fixture value out of test output.
        ids=["not-json", "truncated-holding-hex", "bad-timestamp-holding-hex", "non-utf8-holding-value"],
    )
    def test_read_failure_does_not_log_the_value(self, tmp_path, caplog, corrupt):
        caplog.set_level("DEBUG", logger="scalo.secrets.cache")
        cache = self._plaintext_cache(caplog, tmp_path)
        cache.set(self.NAME, self._entry(datetime.now(UTC)))
        cache._key_to_path(self.NAME).write_bytes(corrupt)
        assert cache.get(self.NAME) is None
        assert any(r.getMessage() == "Cache read failed" for r in caplog.records)
        self._assert_no_value_logged(caplog)

    def test_decryption_failure_does_not_log_the_value(self, tmp_path, caplog):
        caplog.set_level("DEBUG", logger="scalo.secrets.cache")
        DiskCache(CacheConfig(enabled=True, directory=str(tmp_path), encryption_key=b"key-one")).set(
            self.NAME, self._entry(datetime.now(UTC))
        )
        other = DiskCache(CacheConfig(enabled=True, directory=str(tmp_path), encryption_key=b"key-two"))
        assert other.get(self.NAME) is None
        assert any(r.getMessage() == "Cache decryption failed" for r in caplog.records)
        self._assert_no_value_logged(caplog)

    def test_write_failure_does_not_log_the_value(self, tmp_path, caplog):
        caplog.set_level("DEBUG", logger="scalo.secrets.cache")
        cache_dir = tmp_path / "cache"
        cache = self._plaintext_cache(caplog, cache_dir)
        cache_dir.rmdir()
        cache.set(self.NAME, self._entry(datetime.now(UTC)))
        assert any(r.getMessage() == "Cache write failed" for r in caplog.records)
        self._assert_no_value_logged(caplog)
