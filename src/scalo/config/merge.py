"""scalo Config Merge: multi-format configuration file merging.

Auto-detect and merge configuration files across multiple formats.
Supports JSON, YAML, TOML, INI, ENV, gitignore, and more!

Quick Start
===========

    # Install
    pip install scalo

    # Auto-detect and merge
    from scalo.config import merge_files

    merge_files("base.yaml", "target.yaml")  # Deep merge YAML
    merge_files("app.json", "config.json")   # Deep merge JSON
    merge_files(".gitignore.tmpl", ".gitignore")  # Append unique lines

Supported File Types
====================

**Structured Data (Deep Merge):**
- JSON (.json) - Nested dicts and arrays
- YAML (.yaml, .yml) - Complex hierarchies
- TOML (.toml) - Tables and arrays

**Flat Key-Value (Update):**
- INI (.ini, .cfg) - Section-based
- ENV (.env, .env.<name>) - Environment variables

**Line-Based (Append + Deduplicate):**
- .gitignore - Git ignore patterns
- .dockerignore - Docker ignore patterns
- requirements.txt - Python packages
- .gitattributes - Git attributes

Auto-Detection
===============

Files are detected by:
1. Extension (.json, .yaml, .toml)
2. Content patterns (JSON starts with {, YAML with ---, etc.)
3. Fallback to text-based strategies

Merge Strategies
================

**Deep (default for structured and key-value):**
- Recursively merges nested structures
- Arrays concatenated
- Primitive values overridden
- The result is written in the target's format
- ``.env`` and ``.ini`` merge key by key, keeping the target's other lines,
  comments and key order, with new keys at the end of their section

Any other type, ``.properties`` included, is overwritten.

**Append (default for line-based):**
- Appends unique lines
- Deduplicates entries
- Preserves order

**Overwrite:**
- Replaces target with source
- No merging

Usage Examples
==============

    from scalo.config import merge_files

    # Auto-detect (recommended)
    merge_files("source.yaml", "target.yaml")

    # Explicit strategy
    merge_files("a.json", "b.json", strategy="deep")
    merge_files(".gitignore.add", ".gitignore", strategy="append")

    # Dry-run (return content without writing)
    content = merge_files("a.yaml", "b.yaml", dry_run=True)

    # Batch merge
    merge_files(["base.yaml", "prod.yaml"], "merged.yaml")
"""

import copy
import errno
import json
import os
import re
import shutil
import stat
import tempfile
import tomllib
from collections.abc import Callable
from contextlib import suppress
from io import StringIO
from pathlib import Path
from typing import Any, Literal

import tomli_w
import yaml
from dotenv.parser import parse_stream

from scalo._yaml import safe_load

# Strategy types
MergeStrategy = Literal["deep", "append", "overwrite", "auto"]

_STRUCTURED = ("json", "yaml", "toml")
_INI_SECTION = re.compile(r"\[(?P<name>.+)\]")
_INI_DELIMITER = re.compile(r"[=:]")


def detect_file_type(file_path: Path) -> str:
    """Detect file type by extension and content.

    Args:
        file_path: Path to file

    Returns:
        File type: json, yaml, toml, ini, env, gitignore, text

    Examples:
        >>> detect_file_type(Path("config.json"))
        'json'
        >>> detect_file_type(Path(".gitignore"))
        'gitignore'
    """
    # Extension-based detection (most reliable)
    ext = file_path.suffix.lower()
    name = file_path.name.lower()

    # Ahead of the extensions, because .env.local and .env.production are dotenv files whatever follows.
    if name.startswith(".env."):
        return "env"

    # Structured formats
    if ext == ".json":
        return "json"
    if ext in [".yaml", ".yml"]:
        return "yaml"
    if ext == ".toml":
        return "toml"

    # Flat key-value
    if ext in [".ini", ".cfg"]:
        return "ini"
    if ext == ".env" or name == ".env":
        return "env"
    if ext == ".properties":
        return "properties"

    # Line-based
    if name in [".gitignore", ".dockerignore"]:
        return "gitignore"
    if name == ".gitattributes":
        return "gitattributes"
    if name == "requirements.txt":
        return "requirements"

    # Content-based detection if file exists
    if file_path.exists():
        try:
            content = file_path.read_text(encoding="utf-8")
            first_line = content.lstrip()[:50]

            # JSON detection
            if first_line.startswith("{") or first_line.startswith("["):
                return "json"

            # YAML detection
            if first_line.startswith("---") or ": " in content[:200]:
                return "yaml"

            # TOML detection
            if first_line.startswith("[") and "]" in first_line:
                return "toml"

            # INI detection
            if "[" in content[:100] and "=" in content[:100]:
                return "ini"

        except UnicodeDecodeError, PermissionError:
            pass

    # Default to text
    return "text"


def _add(base: Any, top: Any) -> Any:
    """Return ``top`` merged into ``base``: mappings merge, lists and sets join, anything else is replaced.

    Neither is changed, so merging into one key leaves another key on the same YAML anchor as it was.
    """
    if isinstance(base, dict) and isinstance(top, dict):
        return base | {key: _add(base.get(key), value) for key, value in top.items()}
    if isinstance(base, list) and isinstance(top, list):
        return base + copy.deepcopy(top)
    if isinstance(base, set) and isinstance(top, set):
        return base | top
    return copy.deepcopy(top)


def _load(path: Path, kind: str, role: str) -> Any:
    """Read and parse one structured file, an empty YAML file as an empty mapping.

    Raises:
        PermissionError: The file can't be read.
        UnicodeDecodeError: The file isn't UTF-8.
    """
    try:
        # TOML forbids a lone carriage return, which newline translation would hide.
        text = path.read_text(encoding="utf-8", newline="")
    except PermissionError as e:
        raise PermissionError(f"Cannot read {role} file {path}: {e}") from e
    except UnicodeDecodeError as e:
        raise UnicodeDecodeError(e.encoding, e.object, e.start, e.end, f"Encoding error in {path}") from e
    if kind == "json":
        return json.loads(text)
    if kind == "toml":
        return tomllib.loads(text)
    data = safe_load(text)
    return {} if data is None else data


def _load_naming(path: Path, kind: str, role: str) -> Any:
    """Load as :func:`_load` does, with a parser's error raised as a ``ValueError`` naming the file."""
    try:
        return _load(path, kind, role)
    except OSError, UnicodeDecodeError:
        raise
    except Exception as e:
        raise ValueError(f"Invalid {kind.upper()} in {path}: {e}") from e


def _merge_documents(
    source: Path, source_type: str, target: Path, target_type: str, load: Callable[[Path, str, str], Any] = _load
) -> dict:
    """Return the source file's data merged into the target file's, or into nothing where there is no target.

    Raises:
        ValueError: A file holds something other than a mapping at its top level.
    """
    source_data = load(source, source_type, "source")
    target_data = load(target, target_type, "target") if target.exists() else {}
    for path, data in ((target, target_data), (source, source_data)):
        if not isinstance(data, dict):
            raise ValueError(f"{path} holds a {type(data).__name__} at its top level, and only a mapping can be merged")
    return _add(_add({}, target_data), source_data)


def merge_json(source: Path, target: Path) -> dict:
    """Deep merge JSON files with list concatenation.

    Raises:
        PermissionError: Cannot read source or target file
        json.JSONDecodeError: Invalid JSON syntax
        UnicodeDecodeError: File encoding issues
        ValueError: A file has no mapping at its top level
    """
    return _merge_documents(source, "json", target, "json")


def merge_yaml(source: Path, target: Path) -> dict:
    """Deep merge YAML files with list concatenation.

    Raises:
        PermissionError: Cannot read source or target file
        yaml.YAMLError: Invalid YAML syntax
        UnicodeDecodeError: File encoding issues
        ValueError: A file has no mapping at its top level
    """
    return _merge_documents(source, "yaml", target, "yaml")


def merge_toml(source: Path, target: Path) -> dict:
    """Deep merge TOML files with array concatenation.

    Raises:
        PermissionError: Cannot read source or target file
        tomllib.TOMLDecodeError: Invalid TOML syntax
        UnicodeDecodeError: File encoding issues
    """
    return _merge_documents(source, "toml", target, "toml")


def merge_gitignore(source: Path, target: Path) -> list[str]:
    """Merge gitignore-style files (append unique lines).

    Works for: .gitignore, .dockerignore, requirements.txt
    """
    source_lines = source.read_text(encoding="utf-8").splitlines()

    target_lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []

    # Deduplicate while preserving order
    seen = set(target_lines)
    merged = target_lines.copy()

    for line in source_lines:
        # Skip empty lines and comments for deduplication
        stripped = line.strip()
        if stripped and stripped not in seen:
            merged.append(line)
            seen.add(stripped)

    return merged


def _merge_env(source: str, target: str) -> str:
    """Return ``target`` with each key ``source`` sets taking its line, and the keys it lacks appended.

    Raises:
        ValueError: A line of ``source`` is not an assignment, a comment or blank.
    """
    updates: dict[str, str] = {}
    for binding in parse_stream(StringIO(source)):
        if binding.error:
            raise ValueError(f"line {binding.original.line} is not a KEY=value line")
        if binding.key is not None:
            updates[binding.key] = binding.original.string.strip()

    merged: list[str] = []
    replaced: set[str] = set()
    for binding in parse_stream(StringIO(target)):
        text = binding.original.string
        if binding.key in updates:
            # The parser hands a binding the blank lines above it, which stay.
            lead = text[: len(text) - len(text.lstrip())]
            text = lead + updates[binding.key] + ("\n" if text.endswith("\n") else "")
            replaced.add(binding.key)
        merged.append(text)

    added = [f"{line}\n" for key, line in updates.items() if key not in replaced]
    if added and merged and not merged[-1].endswith("\n"):
        merged.append("\n")
    return "".join(merged + added)


type _IniEntry = tuple[str | None, list[str]]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _ini_blocks(text: str) -> list[tuple[str | None, list[str], list[_IniEntry]]]:
    """Split INI text into (section, header lines, entries), a key's continuation lines kept with it."""
    blocks: list[tuple[str | None, list[str], list[_IniEntry]]] = [(None, [], [])]
    for line in text.splitlines():
        stripped = line.strip()
        entries = blocks[-1][2]
        keyed = next((index for index in reversed(range(len(entries))) if entries[index][0] is not None), None)
        comment = stripped.startswith(("#", ";"))
        if keyed is not None and stripped and not comment and _indent(line) > _indent(entries[keyed][1][0]):
            # A blank or comment line inside a value belongs to it, as configparser reads it.
            for _, between in entries[keyed + 1 :]:
                entries[keyed][1].extend(between)
            del entries[keyed + 1 :]
            entries[keyed][1].append(line)
        elif section := _INI_SECTION.match(stripped):
            blocks.append((section["name"], [line], []))
        elif not stripped or comment:
            entries.append((None, [line]))
        else:
            # configparser reads a key without regard to case.
            entries.append((_INI_DELIMITER.split(stripped, maxsplit=1)[0].strip().lower(), [line]))
    return blocks


def _merge_ini(source: str, target: str) -> str:
    """Return ``target`` with each key ``source`` sets taking its lines, section by section.

    A key the target's section lacks follows that section's last key, and a section it lacks goes at the end.
    """
    updates: dict[str | None, dict[str, list[str]]] = {}
    headers: dict[str | None, list[str]] = {}
    for name, header, entries in _ini_blocks(source):
        headers.setdefault(name, header)
        updates.setdefault(name, {}).update((key, lines) for key, lines in entries if key is not None)

    blocks = _ini_blocks(target)
    last = {name: index for index, (name, _, _) in enumerate(blocks)}
    present: dict[str | None, set[str]] = {}
    for name, _, entries in blocks:
        for index, (key, _lines) in enumerate(entries):
            if key in updates.get(name, {}):
                entries[index] = (key, updates[name][key])
            if key is not None:
                present.setdefault(name, set()).add(key)

    for name, values in updates.items():
        added: list[_IniEntry] = [(key, lines) for key, lines in values.items() if key not in present.get(name, set())]
        if name in last:
            entries = blocks[last[name]][2]
            after = max((index + 1 for index, (key, _) in enumerate(entries) if key is not None), default=0)
            entries[after:after] = added
        else:
            blocks.append((name, headers[name], added))

    out: list[str] = []
    for _, header, entries in blocks:
        out.extend(header)
        for _, lines in entries:
            out.extend(lines)
    return "".join(f"{line}\n" for line in out)


def _merge_structured(source: Path, source_type: str, target: Path, target_type: str) -> str:
    """Deep merge ``source`` into ``target``, each read in its own format, and return the target's format."""
    merged = _merge_documents(source, source_type, target, target_type, _load_naming)
    if target_type == "json":
        return json.dumps(merged, indent=2)
    if target_type == "toml":
        return tomli_w.dumps(merged)
    return yaml.safe_dump(merged, default_flow_style=False)


def _replace_file(target: Path, write: Callable[[Path], object]) -> None:
    """Put a new file in ``target``'s place with one rename, so a failed write leaves the old one.

    A symlinked target keeps its link, and an existing file keeps its mode and, where allowed, its owner.
    An existing file is written in place where it is a mount point or its directory is not writable.

    Raises:
        PermissionError: The existing file is not writable.
        OSError: The write or the rename failed.
    """
    real = target.resolve()
    old = real.stat() if real.exists() else None
    if old is not None:
        if not stat.S_ISREG(old.st_mode):
            write(real)
            return
        if not os.access(real, os.W_OK):
            raise PermissionError(f"{real} is not writable")
    staged = real.with_name(f".{real.name}.{os.urandom(4).hex()}")
    # Created no wider than the file it replaces, which may hold secrets.
    mode = 0o666 if old is None else stat.S_IMODE(old.st_mode)
    try:
        os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode))
    except PermissionError:
        if old is None:
            raise
        write(real)
        return
    try:
        write(staged)
        if old is not None:
            os.chmod(staged, mode)
            if hasattr(os, "chown"):
                with suppress(PermissionError):
                    os.chown(staged, old.st_uid, old.st_gid)
        try:
            os.replace(staged, real)
        except OSError as error:
            # A file mounted by itself into a container can be written but not replaced.
            if error.errno != errno.EBUSY:
                raise
            write(real)
    finally:
        staged.unlink(missing_ok=True)


def merge_files(
    source: Path | str | list[Path | str],
    target: Path | str,
    strategy: MergeStrategy = "auto",
    dry_run: bool = False,
) -> Any:
    """Intelligently merge configuration files.

    Auto-detects file type and applies appropriate merge strategy. The target is replaced with one rename
    where its directory allows it, so a failed write leaves it as it was.

    Args:
        source: Source file(s) to merge from. A list merges in order into a scratch
            copy of ``target``, which replaces ``target`` only once every source merged.
        target: Target file to merge into
        strategy: Merge strategy (auto, deep, append, overwrite)
        dry_run: If True, return merged content without writing

    Returns:
        Merged content if dry_run=True, None otherwise

    Raises:
        FileNotFoundError: If source file doesn't exist
        ValueError: If file type unsupported or merge fails
        ImportError: If required library missing (e.g., tomli_w)

    Examples:
        # Auto-detect and merge
        merge_files("source.yaml", "target.yaml")

        # Explicit strategy
        merge_files("a.json", "b.json", strategy="deep")

        # Dry-run
        content = merge_files("a.yaml", "b.yaml", dry_run=True)
    """
    # Convert to Path
    target = Path(target)

    if isinstance(source, list):
        return _merge_batch(source, target, strategy, dry_run)

    source = Path(source)

    # Validate source exists
    if not source.exists():
        raise FileNotFoundError(f"Source file not found: {source}")

    content = _merged_text(source, target, detect_file_type(target if target.exists() else source), strategy)

    # Return or write
    if dry_run:
        return content

    # Write merged content
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError) as e:
        raise OSError(f"Cannot create target directory {target.parent}: {e}") from e

    try:
        _replace_file(target, lambda staged: staged.write_text(content, encoding="utf-8"))
    except PermissionError as e:
        raise PermissionError(f"Cannot write to {target}: {e}") from e
    except OSError as e:
        raise OSError(f"Error writing {target}: {e}") from e
    except UnicodeEncodeError as e:
        raise UnicodeEncodeError(e.encoding, e.object, e.start, e.end, f"Cannot encode content to {target}") from e

    return None


def _merged_text(source: Path, target: Path, target_type: str, strategy: MergeStrategy) -> str:
    """Return ``source`` merged into ``target``, which is read as ``target_type``.

    Raises:
        ValueError: The strategy or file type isn't supported, or a file doesn't parse.
    """
    if strategy == "auto":
        if target_type in (*_STRUCTURED, "env", "ini"):
            strategy = "deep"
        elif target_type in ("gitignore", "requirements", "gitattributes"):
            strategy = "append"
        else:
            strategy = "overwrite"

    try:
        if strategy == "deep":
            if target_type in ("env", "ini"):
                merge_lines = _merge_env if target_type == "env" else _merge_ini
                current = target.read_text(encoding="utf-8") if target.exists() else ""
                updates = source.read_text(encoding="utf-8")
                try:
                    content = merge_lines(updates, current)
                except ValueError as e:
                    raise ValueError(f"Invalid {target_type.upper()} in {source}: {e}") from e
            elif (source_type := detect_file_type(source)) in _STRUCTURED:
                kind = target_type if target_type in _STRUCTURED else source_type
                content = _merge_structured(source, source_type, target, kind)
            else:
                raise ValueError(f"Deep merge not supported for file type: {source_type}")

        elif strategy == "append":
            merged_lines = merge_gitignore(source, target)
            content = "\n".join(merged_lines) + "\n"

        elif strategy == "overwrite":
            content = source.read_text(encoding="utf-8")

        else:
            raise ValueError(f"Unknown strategy: {strategy}")

    except OSError, ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Merge failed: {e}") from e
    return content


def _merge_batch(sources: list[Path | str], target: Path, strategy: MergeStrategy, dry_run: bool) -> str | None:
    """Merge ``sources`` in order into a scratch file, so nothing touches ``target`` until all succeed.

    Returns:
        The merged text when ``dry_run``, else None once ``target`` holds it.
    """
    if not sources:
        return target.read_text(encoding="utf-8") if dry_run and target.exists() else None
    with tempfile.TemporaryDirectory(prefix="scalo-merge-") as scratch:
        working = Path(scratch) / target.name
        previous = None
        for path in map(Path, sources):
            if not path.exists():
                raise FileNotFoundError(f"Source file not found: {path}")
            # The first merge reads the target itself, so an error in it names the real path.
            current = working if working.exists() else target
            target_type = detect_file_type(current if current.exists() else path)
            if target_type == "text" and previous is not None:
                # Neither the name nor the text shows the type, so it is the type of the source just written there.
                target_type = detect_file_type(previous)
            try:
                text = _merged_text(path, current, target_type, strategy)
            except UnicodeDecodeError:
                raise
            except ValueError as e:
                raise ValueError(str(e).replace(str(working), str(target))) from e
            working.write_text(text, encoding="utf-8")
            previous = path
        if dry_run:
            return working.read_text(encoding="utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        _replace_file(target, lambda staged: shutil.copyfile(working, staged))
    return None


__all__ = [
    "detect_file_type",
    "merge_files",
    "merge_gitignore",
    "merge_json",
    "merge_toml",
    "merge_yaml",
]
