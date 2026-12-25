"""Load Akoma Ntoso XML files into the public corpus.

    python -m app.akn.load path/to/*.xml

Use only with AKN you are licensed to use (e.g. from the Laws.Africa content API
or a publisher's bulk export). This command reads local files; it fetches nothing.
"""
from __future__ import annotations

import asyncio
import sys

from .. import db as dbx
from ..config import load as load_config
from ..embeddings import make_embedder
from ..rag.graph_sync import sync_after_load
from .parser import AknParseError, parse_akn
from .store import upsert_akn


async def main(paths: list[str]) -> int:
    cfg = load_config()
    embedder = make_embedder(cfg)
    pool = await dbx.init_pool(cfg.database_url)
    failures = 0
    try:
        for path in paths:
            try:
                with open(path, "rb") as fh:
                    doc = parse_akn(fh.read())
                async with pool.acquire() as conn:
                    report = await upsert_akn(conn, doc, embedder)
                print(f"{path}: {report}")
            except (AknParseError, OSError) as exc:
                failures += 1
                print(f"{path}: skipped ({exc})", file=sys.stderr)
        await sync_after_load(cfg, pool)
    finally:
        await pool.close()
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
