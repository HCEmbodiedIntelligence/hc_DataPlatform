"""Durable physical OSS aliases; immutable business manifests keep their identity."""

from __future__ import annotations

import hashlib
import re
import time

from hc_data_platform.core.dbapi import normalize_postgres_dsn, pooled_psycopg_connect


def compact_alias(key: str) -> tuple[str, str] | None:
    parts = key.split("/")
    kind = parts[0]
    if kind in {"episodes", "collections"}:
        marker = "dv_" if kind == "episodes" else "cv_"
        for index, part in enumerate(parts):
            if re.fullmatch("id-" + marker + "[a-f0-9]{64}", part):
                return "/".join(parts[: index + 1]), kind + "/" + part[3:]
    if kind == "raw" and len(parts) >= 5 and re.fullmatch("[a-f0-9]{32}", parts[3]):
        return "/".join(parts[:4]), "raw/" + parts[3]
    if kind == "derived" and len(parts) >= 6 and parts[1] == "lerobot-imports":
        group = "/".join(parts[:5])
        return group, "derived/" + hashlib.sha256(group.encode()).hexdigest()[:32]
    if (
        kind in {"derived-mcap", "recording-previews"}
        and len(parts) >= 6
        and re.fullmatch("[a-f0-9]{64}", parts[4])
    ):
        return "/".join(parts[:5]), kind + "/" + parts[4]
    if kind == "episode-previews" and len(parts) >= 4 and re.fullmatch("dv_[a-f0-9]{64}", parts[2]):
        return key, kind + "/" + hashlib.sha256(key.encode()).hexdigest() + "." + parts[-1].rsplit(
            ".", 1
        )[-1]
    if (
        kind == "episode-deliveries"
        and len(parts) == 4
        and re.fullmatch("ed_[a-f0-9]{64}", parts[2])
        and re.fullmatch("[a-f0-9]{64}\\.zip", parts[3])
    ):
        return key, kind + "/" + parts[2] + ".zip"
    return None


def replace_prefix(key, aliases, *, reverse=False, ordered=None):
    items = (
        ordered
        if ordered is not None
        else sorted(aliases.items(), key=lambda p: -len(p[1 if reverse else 0]))
    )
    for logical, physical in items:
        source, target = (physical, logical) if reverse else (logical, physical)
        if key == source or key.startswith(source + "/"):
            return target + key[len(source) :]
    return key


def _candidate_logical_prefixes(key: str) -> tuple[str, ...]:
    parts = [part for part in key.split("/") if part]
    return tuple("/".join(parts[:i]) for i in range(len(parts), 0, -1))


class PostgresOssPrefixAliases:
    def __init__(
        self, dsn: str, bucket: str, root_prefix: str, *, cache_ttl_seconds: float = 30.0
    ):
        self.dsn = normalize_postgres_dsn(dsn)
        self.bucket, self.root_prefix = bucket, root_prefix.rstrip("/")
        self._known = {}
        self._cache_ttl_seconds = cache_ttl_seconds
        self._all_loaded_at = None
        self._ordered_forward = None
        self._ordered_reverse = None

    def _connect(self):
        return pooled_psycopg_connect(self.dsn)

    def _invalidate_order_cache(self) -> None:
        self._ordered_forward = None
        self._ordered_reverse = None

    def _replace_with_cache(self, key: str, aliases, *, reverse: bool = False) -> str:
        known = getattr(self, "_known", None)
        if aliases is not known:
            return replace_prefix(key, aliases, reverse=reverse)
        attr = "_ordered_reverse" if reverse else "_ordered_forward"
        ordered = getattr(self, attr, None)
        if ordered is None:
            ordered = tuple(sorted(aliases.items(), key=lambda p: -len(p[1 if reverse else 0])))
            setattr(self, attr, ordered)
        return replace_prefix(key, aliases, reverse=reverse, ordered=ordered)

    def _lookup_logical(self, logical_prefixes) -> dict[str, str]:
        candidates = tuple(dict.fromkeys(p for p in logical_prefixes if p))
        if not candidates:
            return {}
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT logical_prefix,physical_prefix
                FROM platform.object_store_prefix_aliases
                WHERE bucket=%s AND root_prefix=%s AND logical_prefix = ANY(%s)""",
                (self.bucket, self.root_prefix, list(candidates)),
            )
            found = dict(cursor.fetchall())
        if found:
            self._known.update(found)
            self._invalidate_order_cache()
        return found

    def all(self):
        ttl = getattr(self, "_cache_ttl_seconds", 30.0)
        loaded_at = getattr(self, "_all_loaded_at", None)
        if loaded_at is not None and (time.monotonic() - loaded_at) < ttl:
            return self._known
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT logical_prefix,physical_prefix
                FROM platform.object_store_prefix_aliases
                WHERE bucket=%s AND root_prefix=%s""",
                (self.bucket, self.root_prefix),
            )
            self._known = dict(cursor.fetchall())
            self._all_loaded_at = time.monotonic()
            self._invalidate_order_cache()
            return self._known

    def register(self, logical, physical):
        # A distinct logical owner can never overwrite another owner's short prefix.
        with self._connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO platform.object_store_prefix_aliases
                (bucket,root_prefix,logical_prefix,physical_prefix) VALUES (%s,%s,%s,%s)
                ON CONFLICT (bucket,root_prefix,logical_prefix) DO NOTHING""",
                (self.bucket, self.root_prefix, logical, physical),
            )
            cursor.execute(
                """SELECT physical_prefix FROM platform.object_store_prefix_aliases
                WHERE bucket=%s AND root_prefix=%s AND logical_prefix=%s""",
                (self.bucket, self.root_prefix, logical),
            )
            if cursor.fetchone()[0] != physical:
                raise ValueError("OSS prefix alias conflicts with existing location")
        self._known[logical] = physical
        self._invalidate_order_cache()

    def physical(self, key, *, create=False):
        from .oss_readable import MARKER, asset_subfolder, readable_prefixes, scoped_group

        prefixes = readable_prefixes(key)
        known = self._known
        if prefixes and MARKER in known and prefixes[-1] in known:
            return known[prefixes[-1]] + key[len(prefixes[-1]):]
        result = self._replace_with_cache(key, known)
        if result != key and MARKER not in known:
            return result
        if type(self).all is PostgresOssPrefixAliases.all and hasattr(self, "dsn"):
            candidates = [MARKER, *prefixes, *_candidate_logical_prefixes(key)]
            self._lookup_logical(candidates)
            known = self._known
            if prefixes and MARKER in known:
                if create:
                    group = prefixes[0]
                    if group not in known:
                        known[group] = self._register_readable(
                            group, scoped_group(self.dsn, group)
                        )
                        self._invalidate_order_cache()
                    if len(prefixes) == 2 and prefixes[1] not in known:
                        child = prefixes[1]
                        path = asset_subfolder(known[group], child, key)
                        known[child] = self._register_readable(child, path)
                        self._invalidate_order_cache()
                return self._replace_with_cache(key, known)
            result = self._replace_with_cache(key, known)
            if result != key or not create:
                return result
            candidate = compact_alias(key)
            if candidate is None:
                return key
            self.register(*candidate)
            return replace_prefix(key, dict([candidate]))

        aliases = self.all()
        if prefixes and MARKER in aliases:
            if create:
                group = prefixes[0]
                if group not in aliases:
                    aliases[group] = self._register_readable(group, scoped_group(self.dsn, group))
                if len(prefixes) == 2 and prefixes[1] not in aliases:
                    child = prefixes[1]
                    path = asset_subfolder(aliases[group], child, key)
                    aliases[child] = self._register_readable(child, path)
            return replace_prefix(key, aliases)
        result = replace_prefix(key, aliases)
        if result != key or not create:
            return result
        candidate = compact_alias(key)
        if candidate is None:
            return key
        self.register(*candidate)
        return replace_prefix(key, dict([candidate]))

    def _register_readable(self, logical, physical):
        # First committed label owns the directory, even if metadata changes later.
        with self._connect() as db:
            args = (self.bucket,self.root_prefix,logical)
            db.execute(
                """INSERT INTO platform.object_store_prefix_aliases
                (bucket,root_prefix,logical_prefix,physical_prefix) VALUES (%s,%s,%s,%s)
                ON CONFLICT (bucket,root_prefix,logical_prefix) DO NOTHING""",
                (*args, physical),
            )
            resolved = db.execute(
                """SELECT physical_prefix FROM platform.object_store_prefix_aliases
                WHERE bucket=%s AND root_prefix=%s AND logical_prefix=%s""",
                args,
            ).fetchone()[0]
        self._known[logical] = resolved
        self._invalidate_order_cache()
        return resolved

    def logical(self, key, aliases=None):
        resolved = self.all() if aliases is None else aliases
        return self._replace_with_cache(key, resolved, reverse=True)
