"""Fetch publication & citation stats for the academic homepage.

Primary source: Google Scholar (via ``scholarly``).
Fallback source: Semantic Scholar Graph API + OpenAlex DOI enrichment, so the
GitHub Action stays reliable even if Google Scholar rate-limits Actions IPs.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

DEFAULT_GOOGLE_SCHOLAR_ID = "Yz673_UAAAAJ"
DEFAULT_SEMANTIC_SCHOLAR_ID = "2282083410"

# Older papers that may live under a split author record on Semantic Scholar.
# Used only when falling back from Google Scholar.
FALLBACK_EXTRA_DOIS = [
    "10.1109/QCE57702.2023.00120",  # DISQ (QCE 2023)
    "10.1109/IV48863.2021.9576045",  # Trust-Aware Control (IV 2021)
    "10.65109/prjw5260",  # A General Trust Framework (AAMAS 2021, OpenAlex)
]

RESULTS_DIR = Path("results")


def normalize_title(title: str) -> str:
    """Normalize a paper title to lowercase alphanumeric characters for matching."""
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def fetch_from_google_scholar(scholar_id: str) -> dict[str, Any]:
    """Fetch author metrics and publications from Google Scholar."""
    from scholarly import ProxyGenerator, scholarly

    def _query() -> dict[str, Any]:
        author = scholarly.search_author_id(scholar_id)
        scholarly.fill(author, sections=["basics", "indices", "counts", "publications"])
        return author

    last_err: Exception | None = None
    # 1. Direct request first (fast when not rate-limited).
    try:
        author = _query()
    except Exception as exc:
        last_err = exc
        print(f"[warn] Direct Google Scholar fetch failed: {exc}", file=sys.stderr)
        # 2. Retry once with FreeProxies.
        try:
            pg = ProxyGenerator()
            if pg.FreeProxies():
                scholarly.use_proxy(pg)
                author = _query()
            else:
                raise RuntimeError("No free proxies available")
        except Exception as proxy_exc:
            raise RuntimeError(
                f"Google Scholar fetch failed (direct: {last_err}; proxy: {proxy_exc})"
            ) from proxy_exc

    publications_by_id: dict[str, Any] = {}
    publications_by_title: dict[str, Any] = {}
    for pub in author.get("publications", []):
        pub_id = pub.get("author_pub_id") or ""
        title = pub.get("bib", {}).get("title", "")
        num_citations = int(pub.get("num_citations", 0) or 0)
        entry = {
            "author_pub_id": pub_id,
            "title": title,
            "year": pub.get("bib", {}).get("pub_year"),
            "num_citations": num_citations,
        }
        if pub_id:
            publications_by_id[pub_id] = entry
        norm = normalize_title(title)
        if norm:
            publications_by_title[norm] = entry

    return {
        "source": "google_scholar",
        "scholar_id": scholar_id,
        "name": author.get("name", ""),
        "citedby": int(author.get("citedby", 0) or 0),
        "citedby5y": int(author.get("citedby5y", 0) or 0),
        "hindex": int(author.get("hindex", 0) or 0),
        "hindex5y": int(author.get("hindex5y", 0) or 0),
        "i10index": int(author.get("i10index", 0) or 0),
        "i10index5y": int(author.get("i10index5y", 0) or 0),
        "cites_per_year": author.get("cites_per_year", {}),
        "publications": publications_by_id,
        "publications_by_title": publications_by_title,
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


def fetch_from_semantic_scholar(s2_author_id: str) -> dict[str, Any]:
    """Fallback fetcher using the Semantic Scholar Graph API (+ OpenAlex for older DOIs)."""
    headers = {"User-Agent": "academic-homepage-citation-bot/1.0"}
    url = (
        f"https://api.semanticscholar.org/graph/v1/author/{s2_author_id}"
        "?fields=name,citationCount,hIndex,papers.title,papers.year,papers.citationCount,papers.paperId"
    )
    resp = requests.get(url, headers=headers, timeout=20)
    resp.raise_for_status()
    author = resp.json()

    publications_by_id: dict[str, Any] = {}
    publications_by_title: dict[str, Any] = {}

    for paper in author.get("papers", []):
        title = paper.get("title") or ""
        norm = normalize_title(title)
        if not norm:
            continue
        cites = int(paper.get("citationCount") or 0)
        pid = paper.get("paperId") or norm
        entry = {
            "author_pub_id": pid,
            "title": title,
            "year": paper.get("year"),
            "num_citations": cites,
        }
        publications_by_id[pid] = entry
        if norm not in publications_by_title or cites > publications_by_title[norm]["num_citations"]:
            publications_by_title[norm] = entry

    # Enrich older papers by DOI via OpenAlex if not present in the S2 author profile.
    extra_cites = 0
    for doi in FALLBACK_EXTRA_DOIS:
        try:
            oa_resp = requests.get(
                f"https://api.openalex.org/works/https://doi.org/{doi}",
                headers={"User-Agent": "mailto:jzzjy0822@gmail.com"},
                timeout=15,
            )
            if oa_resp.status_code != 200:
                continue
            work = oa_resp.json()
            title = work.get("title") or ""
            norm = normalize_title(title)
            if not norm or norm in publications_by_title:
                continue
            cites = int(work.get("cited_by_count") or 0)
            entry = {
                "author_pub_id": doi,
                "title": title,
                "year": work.get("publication_year"),
                "num_citations": cites,
            }
            publications_by_id[doi] = entry
            publications_by_title[norm] = entry
            extra_cites += cites
        except Exception as exc:
            print(f"[warn] OpenAlex enrichment failed for {doi}: {exc}", file=sys.stderr)

    all_cites = sorted(
        (p["num_citations"] for p in publications_by_title.values()),
        reverse=True,
    )
    computed_h = sum(1 for idx, c in enumerate(all_cites, start=1) if c >= idx)
    computed_i10 = sum(1 for c in all_cites if c >= 10)
    total_cites = int(author.get("citationCount") or 0) + extra_cites

    return {
        "source": "semantic_scholar",
        "scholar_id": os.environ.get("GOOGLE_SCHOLAR_ID") or DEFAULT_GOOGLE_SCHOLAR_ID,
        "name": author.get("name", "Junyao Zhang"),
        "citedby": max(total_cites, sum(all_cites)),
        "hindex": max(int(author.get("hIndex") or 0), computed_h),
        "i10index": computed_i10,
        "publications": publications_by_id,
        "publications_by_title": publications_by_title,
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


def load_existing_data() -> dict[str, Any] | None:
    existing_path = RESULTS_DIR / "gs_data.json"
    if not existing_path.exists():
        return None
    try:
        return json.loads(existing_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def write_outputs(data: dict[str, Any]) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    (RESULTS_DIR / "gs_data.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    shields_citations = {
        "schemaVersion": 1,
        "label": "citations",
        "message": str(data.get("citedby", 0)),
        "color": "2d78ad",
    }
    (RESULTS_DIR / "gs_data_shieldsio.json").write_text(
        json.dumps(shields_citations, ensure_ascii=False),
        encoding="utf-8",
    )

    shields_hindex = {
        "schemaVersion": 1,
        "label": "h-index",
        "message": str(data.get("hindex", 0)),
        "color": "2d78ad",
    }
    (RESULTS_DIR / "gs_hindex_shieldsio.json").write_text(
        json.dumps(shields_hindex, ensure_ascii=False),
        encoding="utf-8",
    )


def main() -> None:
    scholar_id = os.environ.get("GOOGLE_SCHOLAR_ID") or DEFAULT_GOOGLE_SCHOLAR_ID
    s2_id = os.environ.get("SEMANTIC_SCHOLAR_ID") or DEFAULT_SEMANTIC_SCHOLAR_ID
    existing = load_existing_data()

    data: dict[str, Any] | None = None
    try:
        data = fetch_from_google_scholar(scholar_id)
        print(
            f"[ok] Google Scholar: citedby={data['citedby']}, "
            f"hindex={data['hindex']}, pubs={len(data['publications_by_title'])}"
        )
    except Exception as gs_err:
        print(f"[warn] {gs_err}", file=sys.stderr)
        if existing and existing.get("source") == "google_scholar" and existing.get("citedby", 0) > 0:
            print("[info] Preserving previously fetched Google Scholar stats.", file=sys.stderr)
            data = existing
        else:
            print("[info] Falling back to Semantic Scholar + OpenAlex API...", file=sys.stderr)
            try:
                data = fetch_from_semantic_scholar(s2_id)
                print(
                    f"[ok] Semantic Scholar fallback: citedby={data['citedby']}, "
                    f"hindex={data['hindex']}, pubs={len(data['publications_by_title'])}"
                )
            except Exception as s2_err:
                print(f"[error] Semantic Scholar fallback failed: {s2_err}", file=sys.stderr)
                if existing:
                    print("[info] Preserving existing cached stats.", file=sys.stderr)
                    data = existing
                else:
                    raise

    write_outputs(data)


if __name__ == "__main__":
    main()
