"""Brain API router — thin wrapper over brain_db operations.

Contract-first: storage and ranking live in brain_db.py. This module
handles HTTP serialization, validation and routing; its search route also
embeds the query and falls back to keywords when it cannot.

IMPORTANT: Routes with sub-paths (timeline, links, tags, versions)
MUST be defined before the catch-all {slug:path} routes, otherwise
Starlette's path converter will greedily consume the sub-path segment.
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import AfterValidator, BaseModel, StringConstraints, field_validator

import brain_db
import embeddings
from brain_db import BrainDB, LinkType, PageType, clamp_limit

# ─── Request/Response Models ──────────────────────────────────────


# What may follow a slug in a page's URL (the routes below).
SUB_RESOURCES = frozenset({"timeline", "links", "tags", "versions", "chunks", "graph"})


def _one_segment(v: str) -> str:
    if "/" in v or v in (".", ".."):
        raise ValueError('must not hold "/" or be "." or ".."')
    return v


# A name that ends a URL. One with "/", or one a client folds away, could be
# created and then never read or deleted.
PathSegment = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
    AfterValidator(_one_segment),
]


class PageCreate(BaseModel):
    slug: str
    title: str
    page_type: str
    compiled: str = ""

    @field_validator("slug")
    @classmethod
    def _reachable(cls, v: str) -> str:
        """Refuse a slug whose URL would reach another page's links or tags."""
        if not v.strip():
            raise ValueError("slug must not be blank")
        parts = v.split("/")
        if len(parts) > 1 and parts[-1] in SUB_RESOURCES:
            raise ValueError(f"slug must not end in /{parts[-1]}")
        # DELETE .../links/{id} and .../tags/{name}
        if len(parts) > 2 and parts[-2] in ("links", "tags"):
            raise ValueError(f"slug must not end in /{parts[-2]}/<name>")
        return v


class TimelineCreate(BaseModel):
    content: str
    source: str = ""


class LinkCreate(BaseModel):
    to_slug: str
    link_type: str = "related_to"


class TagsUpdate(BaseModel):
    tags: list[PathSegment]


# SQLite reads a negative LIMIT as "no limit", and a number past 64 bits is an
# error there.
Limit = Annotated[int, Query(ge=1, le=1000)]
LinkId = Annotated[int, Path(ge=1, le=2**63 - 1)]


# ─── Routes, by subject ───────────────────────────────────────────


def _add_search_route(router: APIRouter, db: BrainDB) -> None:
    """Search (no slug conflict), embedding the query unless mode is keyword."""

    @router.get("/search")
    async def search(q: str = "", mode: str = "hybrid", limit: int = 10):
        if not q.strip():
            return {"results": [], "query": q, "mode": mode, "total": 0}
        if mode not in ("keyword", "vector", "hybrid"):
            raise HTTPException(
                400, f"Invalid search mode: {mode}. Use keyword, vector, or hybrid"
            )
        limit = clamp_limit(limit)

        fallback = None  # why hybrid ran keyword-only, when it did
        if mode == "keyword":
            results = await run_in_threadpool(db.search_keyword, q, limit)
            for r in results:
                r["match_type"] = "keyword"
        else:
            # Embed the query with the configured model: the same model whose
            # table search_vector reads, so the vectors are comparable.
            vector = None
            vec = db.vec_status()
            if not vec["enabled"]:
                fallback = f"sqlite-vec unavailable: {vec['reason']}"
            elif not db.has_embeddings():
                fallback = "no embeddings yet"
            else:
                vector = await embeddings.embed_query(q)
                if vector is None:
                    fallback = "query embedding failed"
            if mode == "vector":
                if vector is None:
                    raise HTTPException(503, f"Vector search unavailable ({fallback})")
                results = await run_in_threadpool(db.search_vector, vector, limit)
            else:
                # Keyword + vector via RRF; keyword-only when no vector.
                results = await run_in_threadpool(db.search_hybrid, q, vector, limit)
                if vector is None:
                    mode = "keyword"

        body = {
            "results": results,
            "query": q,
            "mode": mode,
            "total": len(results),
        }
        if fallback:
            body["fallback"] = fallback
        return body


def _add_listing_routes(router: APIRouter, db: BrainDB) -> None:
    """The routes with no slug in their path."""

    # Tags listing (no slug conflict)
    @router.get("/tags")
    def list_all_tags():
        tags = db.list_all_tags()
        return {"tags": tags, "total": len(tags)}

    # Page listing (no slug conflict — matches before {slug:path})
    @router.get("/pages")
    def list_pages(page_type: PageType | None = None, limit: Limit = 50):
        # Typed as the enum so an unknown ?page_type= is a 422, not a 500.
        pages = db.list_pages(page_type, limit)
        return {"pages": pages, "total": len(pages)}

    # Page create (POST, no path param conflict)
    @router.post("/pages")
    def create_or_update_page(body: PageCreate):
        try:
            pt = PageType(body.page_type)
        except ValueError:
            raise HTTPException(400, f"Invalid page_type: {body.page_type}")
        return db.upsert_page(body.slug, body.title, pt, body.compiled)


def _add_timeline_routes(router: APIRouter, db: BrainDB) -> None:
    """A page's timeline."""

    @router.post("/pages/{slug:path}/timeline")
    def append_timeline(slug: str, body: TimelineCreate):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        return db.append_timeline(slug, body.content, body.source)

    @router.get("/pages/{slug:path}/timeline")
    def get_timeline(slug: str, limit: Limit = 50):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        entries = db.get_timeline(slug, limit)
        return {"entries": entries, "total": len(entries)}


def _add_link_routes(router: APIRouter, db: BrainDB) -> None:
    """Typed links between pages."""

    @router.post("/pages/{slug:path}/links")
    def add_link(slug: str, body: LinkCreate):
        if not db.get_page(slug):
            raise HTTPException(404, "Source page not found")
        if not db.get_page(body.to_slug):
            raise HTTPException(404, "Target page not found")
        try:
            lt = LinkType(body.link_type)
        except ValueError:
            raise HTTPException(400, f"Invalid link_type: {body.link_type}")
        return db.add_link(slug, body.to_slug, lt)

    @router.get("/pages/{slug:path}/links")
    def get_links(slug: str):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        links = db.get_links(slug)
        return {"links": links, "total": len(links)}

    @router.delete("/pages/{slug:path}/links/{link_id}")
    def delete_link(slug: str, link_id: LinkId):
        if not db.delete_link(slug, link_id):
            raise HTTPException(404, "Link not found")
        return {"deleted": True}


def _add_tag_routes(router: APIRouter, db: BrainDB) -> None:
    """One page's tags."""

    @router.post("/pages/{slug:path}/tags")
    def set_tags(slug: str, body: TagsUpdate):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        tags = db.set_tags(slug, body.tags)
        return {"tags": tags}

    @router.get("/pages/{slug:path}/tags")
    def get_tags(slug: str):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        return {"tags": db.get_tags(slug)}

    @router.delete("/pages/{slug:path}/tags/{tag_name}")
    def remove_tag(slug: str, tag_name: str):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        db.remove_tag(slug, tag_name)
        return {"tags": db.get_tags(slug)}


def _add_version_and_chunk_routes(router: APIRouter, db: BrainDB) -> None:
    """What the store derives from a page: old versions and search chunks."""

    # Page versions
    @router.get("/pages/{slug:path}/versions")
    def get_page_versions(slug: str):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        versions = db.get_page_versions(slug)
        return {"versions": versions, "total": len(versions)}

    # Chunks
    @router.get("/pages/{slug:path}/chunks")
    def get_chunks(slug: str):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        chunks = db.get_chunks(slug)
        return {"chunks": chunks, "total": len(chunks)}


def _add_graph_route(router: APIRouter, db: BrainDB) -> None:
    """The pages reachable from one page over its links."""

    @router.get("/pages/{slug:path}/graph")
    def traverse_graph(slug: str, depth: int = 2, link_type: str | None = None):
        if not db.get_page(slug):
            raise HTTPException(404, "Page not found")
        lt = None
        if link_type:
            try:
                lt = LinkType(link_type)
            except ValueError:
                raise HTTPException(400, f"Invalid link_type: {link_type}")
        nodes = db.traverse_graph(slug, depth=depth, link_type=lt)
        return {
            "root": slug,
            "depth": depth,
            "nodes": nodes,
            "total": len(nodes),
            # At the cap there may be more pages than these.
            "truncated": len(nodes) >= brain_db.MAX_GRAPH_NODES,
        }


def _add_page_routes(router: APIRouter, db: BrainDB) -> None:
    """One page by slug. ``{slug:path}`` matches any URL below /pages/."""

    @router.get("/pages/{slug:path}")
    def get_page(slug: str):
        page = db.get_page(slug)
        if not page:
            raise HTTPException(404, "Page not found")
        page["timeline"] = db.get_timeline(slug)
        page["tags"] = db.get_tags(slug)
        return page

    @router.delete("/pages/{slug:path}")
    def delete_page(slug: str):
        if not db.delete_page(slug):
            raise HTTPException(404, "Page not found")
        return {"deleted": True}


# ─── Router Factory ───────────────────────────────────────────────


def create_brain_router(db: BrainDB) -> APIRouter:
    router = APIRouter(tags=["brain"])

    # ─── Fixed-suffix routes FIRST (before catch-all {slug:path}) ──
    _add_search_route(router, db)
    _add_listing_routes(router, db)

    # ─── Sub-resource routes (MUST come before catch-all) ─────────
    _add_timeline_routes(router, db)
    _add_link_routes(router, db)
    _add_tag_routes(router, db)
    _add_version_and_chunk_routes(router, db)
    _add_graph_route(router, db)

    # ─── Catch-all slug routes LAST ──────────────────────────────
    _add_page_routes(router, db)

    return router
