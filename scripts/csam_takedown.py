#!/usr/bin/env python3
"""One-command CSAM takedown CLI for Cloudflare CSAM alert emails.

Takes a matched public URL, R2 object key, path, or bare SHA-256 hash,
resolves the uploader and affected assets, strips and blocks links, clears
profile pictures and QR logos, evicts Redis + Edge KV, deletes the public
R2 object, writes a metadata-only incident in ``csam_incidents``, and bans
the SHA-256 in ``blocked_image_hashes``.

Usage::

    # Preview what will be affected without mutating anything
    uv run python scripts/csam_takedown.py https://media.spoo.me/og/<prefix>/<sha256>.png --dry-run

    # Execute takedown and suspend the uploader
    uv run python scripts/csam_takedown.py https://media.spoo.me/og/<prefix>/<sha256>.png --suspend-user --report-ref CF-12345
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

# Ensure repo root is importable when invoked as `python scripts/csam_takedown.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pymongo import AsyncMongoClient
from redis.asyncio import Redis

from app.config import AppSettings
from app.dependencies.wiring import build_r2_storage
from app.infrastructure.cache.url_cache import UrlCache
from app.infrastructure.cloudflare_kv import CloudflareKVClient
from app.infrastructure.http_client import HttpClient
from app.repositories.blocked_image_hash_repository import BlockedImageHashRepository
from app.repositories.csam_incident_repository import CsamIncidentRepository
from app.repositories.url_repository import UrlRepository
from app.repositories.user_repository import UserRepository
from app.services.csam_takedown_service import CsamTakedownService


async def _run(args: argparse.Namespace) -> int:
    settings = AppSettings()
    mongo_client: AsyncMongoClient = AsyncMongoClient(settings.db.mongodb_uri)
    db = mongo_client[settings.db.db_name]
    http_client = HttpClient(timeout=settings.http_client_timeout)
    redis_client: Redis | None = None

    try:
        url_cache: UrlCache | None = None
        if settings.redis.redis_uri:
            redis_client = Redis.from_url(
                settings.redis.redis_uri, decode_responses=True
            )
            url_cache = UrlCache(
                redis_client, ttl_seconds=settings.redis.redis_ttl_seconds
            )

        edge_kv: CloudflareKVClient | None = None
        if settings.edge_cache.enabled:
            edge = settings.edge_cache
            edge_kv = CloudflareKVClient(
                http_client=http_client,
                api_token=edge.cf_api_token,
                account_id=edge.cf_account_id,
                namespace_id=edge.kv_namespace_id,
                api_base=edge.api_base,
                api_host_header=edge.api_host_header,
            )

        r2_storage = build_r2_storage(settings, http_client)
        svc = CsamTakedownService(
            user_repo=UserRepository(db["users"]),
            url_repo=UrlRepository(db["urlsV2"]),
            blocked_hashes=BlockedImageHashRepository(db["blocked_image_hashes"]),
            incidents=CsamIncidentRepository(db["csam_incidents"]),
            url_cache=url_cache,
            edge_kv=edge_kv,
            r2_storage=r2_storage,
            public_base_url=settings.r2.public_base_url,
            system_default_domain=settings.system_default_domain,
        )
        result = await svc.takedown(
            args.target,
            source=args.source,
            block_links=not args.no_block_links,
            suspend_user=args.suspend_user,
            report_ref=args.report_ref,
            note=args.note,
            dry_run=args.dry_run,
        )
        print(json.dumps(asdict(result), indent=2))
        return 0
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        await http_client.aclose()
        if redis_client is not None:
            await redis_client.aclose()
        await mongo_client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "target",
        help="Flagged public URL, R2 object key, path, or 64-char SHA-256 hex digest.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve uploader and affected assets without mutating DB, cache, or R2.",
    )
    parser.add_argument(
        "--no-block-links",
        action="store_true",
        help="Strip the offending image without flipping affected links to BLOCKED.",
    )
    parser.add_argument(
        "--suspend-user",
        action="store_true",
        help="Also set the resolved uploader account status to INACTIVE.",
    )
    parser.add_argument(
        "--source",
        default="cloudflare_csam",
        help="Alert source recorded on the incident and hash blocklist.",
    )
    parser.add_argument(
        "--report-ref",
        default=None,
        help="Optional Cloudflare / NCMEC alert reference id.",
    )
    parser.add_argument(
        "--note",
        default=None,
        help="Optional operator note stored on the audit incident.",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
