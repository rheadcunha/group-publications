#!/usr/bin/env python3
"""Build the TIME-AD publications site from PubMed and ORCID.

Reads the roster (data/researchers.csv), collects each member's publications,
merges duplicates across sources and across members, and writes:

    docs/publications-by-researcher.json   machine-readable data
    docs/index.html                        interactive page (search, filters,
                                           collaboration network, CSV export)

Usage
    python scripts/build_publications.py                  # full build
    python scripts/build_publications.py --only glymour   # quick test on a few members
    python scripts/build_publications.py --render-only    # rebuild the page from the existing JSON
    python scripts/build_publications.py --skip-orcid     # PubMed only

Environment variables
    CONTACT_EMAIL   required for PubMed: NCBI asks every tool to send a contact address
    NCBI_API_KEY    optional: raises the PubMed rate limit from 3 to 10 requests/second

Roster columns (data/researchers.csv)
    name           required
    orcid          optional, but strongly recommended (gives high-confidence matches)
    pubmed_query   optional PubMed query, e.g. Glymour M[Author] AND Boston University[Affiliation]
    affiliation    optional, shown on the page; commas separate institutions
    cores          optional, semicolon-separated (e.g. "Admin Core; P4 - Social Isolation")
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import logging
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

import requests
from Bio import Entrez
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROSTER = ROOT / "data" / "researchers.csv"
DEFAULT_OUTPUT_DIR = ROOT / "docs"
TEMPLATE_PATH = Path(__file__).with_name("page_template.html")
JSON_NAME = "publications-by-researcher.json"
HTML_NAME = "index.html"
SCHEMA_VERSION = 2

GROUP_NAME = "TIME-AD"
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "").strip()

ORCID_API = "https://pub.orcid.org/v3.0"
ORCID_BULK_SIZE = 100          # ORCID allows up to 100 works per bulk request
ORCID_PAUSE_SECONDS = 0.1
REQUEST_TIMEOUT = 30

PUBMED_MAX_RESULTS = 5000
PUBMED_BATCH_SIZE = 200
NCBI_API_KEY = os.environ.get("NCBI_API_KEY", "").strip()
PUBMED_PAUSE_SECONDS = 0.12 if NCBI_API_KEY else 0.4

Entrez.email = CONTACT_EMAIL or None
Entrez.tool = "group_publications_orcid_pubmed"
if NCBI_API_KEY:
    Entrez.api_key = NCBI_API_KEY

# How a member was linked to a work. The first two are high confidence.
EVIDENCE_ORCID_PUBMED = "orcid_pubmed"         # PubMed record carries the member's ORCID iD
EVIDENCE_ORCID_PROFILE = "orcid_profile"       # work is on the member's public ORCID profile
EVIDENCE_AFFILIATION = "affiliation_search"    # name + affiliation query only: needs review
HIGH_CONFIDENCE = {EVIDENCE_ORCID_PUBMED, EVIDENCE_ORCID_PROFILE}

ORCID_PATTERN = re.compile(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]")

log = logging.getLogger("publications")


# ─────────────────────────────────────────────────────────────────────────────
# Data models
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Researcher:
    name: str
    slug: str
    orcid: str = ""
    pubmed_query: str = ""
    affiliation: str = ""
    cores: list[str] = field(default_factory=list)


@dataclass
class Publication:
    source: str                     # "PubMed" or "ORCID"
    title: str
    year: int = 0
    doi: str = ""
    pmid: str = ""
    journal: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    type: str = ""
    authors: list[str] = field(default_factory=list)
    url: str = ""
    extra_keys: list[str] = field(default_factory=list)   # extra identity keys (ORCID work groups)

    def match_keys(self) -> list[str]:
        """Identifiers that mean 'this is the same work'. Any shared key merges two records."""
        keys = list(self.extra_keys)
        if self.pmid:
            keys.append(f"pmid:{self.pmid}")
        if self.doi:
            keys.append(f"doi:{self.doi}")
        title = normalize_title(self.title)
        if len(title) >= 40:                       # long titles are distinctive on their own
            keys.append(f"title:{title}")
        elif len(title) >= 15 and self.year:       # shorter titles also need the year
            keys.append(f"title:{title}|{self.year}")
        return keys


@dataclass
class Occurrence:
    """One member's copy of one record, plus how it was found."""
    slug: str
    publication: Publication
    evidence: set[str]


# ─────────────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────────────

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "member"


def clean_orcid(value: str) -> str:
    orcid = (value or "").strip().upper()
    return re.sub(r"^(HTTPS?://)?(WWW\.)?ORCID\.ORG/", "", orcid)


def normalize_doi(value) -> str:
    doi = str(value or "").strip().lower()
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi)
    doi = re.sub(r"^doi:\s*", "", doi)
    return doi.rstrip(" .;,")


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())


def text_value(data, *keys) -> str:
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return ""
        current = current.get(key)
    return current.strip() if isinstance(current, str) else ""


def clean_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def with_retries(fn, *args, attempts: int = 3, label: str = "request", **kwargs):
    """Call fn, retrying with exponential backoff on any exception."""
    for attempt in range(1, attempts + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as error:  # noqa: BLE001 - network libraries raise many types
            if attempt == attempts:
                raise
            wait = 2 ** attempt
            log.warning("  %s failed (%s); retrying in %ss", label, error, wait)
            time.sleep(wait)
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Roster
# ─────────────────────────────────────────────────────────────────────────────

def read_roster(path: Path) -> list[Researcher]:
    researchers: list[Researcher] = []
    slug_counts: Counter[str] = Counter()

    with path.open(newline="", encoding="utf-8-sig") as file:
        for line_no, raw in enumerate(csv.DictReader(file), start=2):
            row = {
                key.strip().lower(): value.strip() if isinstance(value, str) else ""
                for key, value in raw.items()
                if key
            }
            name = row.get("name", "")
            if not name:
                continue

            orcid = clean_orcid(row.get("orcid", ""))
            if orcid and not ORCID_PATTERN.fullmatch(orcid):
                log.warning("Line %d: invalid ORCID for %s (%s); ignored", line_no, name, orcid)
                orcid = ""

            query = row.get("pubmed_query", "")
            if not orcid and not query:
                log.warning("Line %d: skipping %s (no ORCID or PubMed query)", line_no, name)
                continue

            slug = slugify(name)
            slug_counts[slug] += 1
            if slug_counts[slug] > 1:
                slug = f"{slug}-{slug_counts[slug]}"

            cores = [c.strip() for c in re.split(r"[;|]", row.get("cores", "")) if c.strip()]
            researchers.append(Researcher(
                name=name,
                slug=slug,
                orcid=orcid,
                pubmed_query=query,
                affiliation=row.get("affiliation", ""),
                cores=cores,
            ))

    return researchers


# ─────────────────────────────────────────────────────────────────────────────
# PubMed
# ─────────────────────────────────────────────────────────────────────────────

def pubmed_search(query: str) -> list[str]:
    def run():
        handle = Entrez.esearch(db="pubmed", term=query, retmax=PUBMED_MAX_RESULTS, sort="pub_date")
        try:
            return Entrez.read(handle)
        finally:
            handle.close()

    result = with_retries(run, label="PubMed search")
    time.sleep(PUBMED_PAUSE_SECONDS)

    total = int(result.get("Count", 0))
    if total > PUBMED_MAX_RESULTS:
        log.warning("  Query matched %d records; only the newest %d were kept.", total, PUBMED_MAX_RESULTS)

    return [str(pmid) for pmid in result.get("IdList", [])]


def pubmed_summaries(pmids: list[str]) -> list[dict]:
    records: list[dict] = []

    for start in range(0, len(pmids), PUBMED_BATCH_SIZE):
        batch = pmids[start:start + PUBMED_BATCH_SIZE]

        def run(ids=batch):
            handle = Entrez.esummary(db="pubmed", id=",".join(ids), retmode="xml")
            try:
                return Entrez.read(handle)
            finally:
                handle.close()

        records.extend(with_retries(run, label="PubMed summary"))
        time.sleep(PUBMED_PAUSE_SECONDS)

    return records


def pubmed_year(record) -> int:
    for value in (record.get("PubDate"), record.get("EPubDate"), record.get("SortPubDate")):
        match = re.search(r"\b(19|20)\d{2}\b", str(value or ""))
        if match:
            return int(match.group(0))
    return 0


def pubmed_doi(record) -> str:
    if record.get("DOI"):
        return normalize_doi(record["DOI"])
    article_ids = record.get("ArticleIds") or {}
    if hasattr(article_ids, "get"):
        return normalize_doi(article_ids.get("doi") or "")
    return ""


def pubmed_type(record) -> str:
    types = record.get("PubTypeList") or record.get("PubType") or ""
    if isinstance(types, (list, tuple)):
        return ", ".join(str(t) for t in types if t)
    return clean_text(types)


def parse_pubmed_record(record) -> Publication:
    pmid = str(record.get("Id") or "")
    authors = [clean_text(a) for a in (record.get("AuthorList") or []) if clean_text(a)]

    return Publication(
        source="PubMed",
        title=clean_text(record.get("Title")).rstrip(".") or "Untitled work",
        year=pubmed_year(record),
        doi=pubmed_doi(record),
        pmid=pmid,
        journal=clean_text(record.get("FullJournalName") or record.get("Source")),
        volume=clean_text(record.get("Volume")),
        issue=clean_text(record.get("Issue")),
        pages=clean_text(record.get("Pages")),
        type=pubmed_type(record),
        authors=authors,
        url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
    )


# ─────────────────────────────────────────────────────────────────────────────
# ORCID
# ─────────────────────────────────────────────────────────────────────────────

def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=4,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update({
        "Accept": "application/json",
        "User-Agent": "group-publications-builder",
    })
    return session


def orcid_get(session: requests.Session, path: str):
    response = session.get(f"{ORCID_API}{path}", timeout=REQUEST_TIMEOUT)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def orcid_external_ids(work) -> dict[str, str]:
    ids: dict[str, str] = {}
    for item in ((work.get("external-ids") or {}).get("external-id") or []):
        item = item or {}
        id_type = (item.get("external-id-type") or "").lower()
        value = (item.get("external-id-value") or "").strip()
        if id_type and value and id_type not in ids:
            ids[id_type] = value
    return ids


def orcid_year(work) -> int:
    year = text_value(work, "publication-date", "year", "value")
    if re.fullmatch(r"\d{4}", year):
        return int(year)
    created = text_value(work, "created-date", "value")
    if created.isdigit():
        return datetime.fromtimestamp(int(created) / 1000, tz=timezone.utc).year
    return 0


def parse_orcid_work(work) -> Publication:
    title = text_value(work, "title", "title", "value")
    subtitle = text_value(work, "title", "subtitle", "value")
    if title and subtitle:
        title = f"{title}: {subtitle}"

    ids = orcid_external_ids(work)
    authors = [
        text_value(c or {}, "credit-name", "value")
        for c in ((work.get("contributors") or {}).get("contributor") or [])
    ]

    return Publication(
        source="ORCID",
        title=clean_text(title).rstrip(".") or "Untitled work",
        year=orcid_year(work),
        doi=normalize_doi(ids.get("doi")),
        pmid=re.sub(r"\D", "", ids.get("pmid", "")),
        journal=text_value(work, "journal-title", "value"),
        type=(work.get("type") or "other").replace("_", " ").replace("-", " ").title(),
        authors=[a for a in authors if a],
        url=text_value(work, "url", "value"),
    )


def orcid_works(session: requests.Session, orcid: str) -> list[Publication]:
    summary = orcid_get(session, f"/{orcid}/works")
    if not summary:
        return []

    # ORCID groups duplicate copies of one work (e.g. from Crossref and from Scopus).
    # Remember the group so the copies merge even if their metadata differs.
    group_of: dict[str, int] = {}
    for index, group in enumerate(summary.get("group") or []):
        for work_summary in (group or {}).get("work-summary") or []:
            put_code = (work_summary or {}).get("put-code")
            if put_code is not None:
                group_of[str(put_code)] = index

    put_codes = sorted(group_of, key=lambda code: int(code) if code.isdigit() else 0)
    publications: list[Publication] = []

    for start in range(0, len(put_codes), ORCID_BULK_SIZE):
        chunk = put_codes[start:start + ORCID_BULK_SIZE]
        bulk = with_retries(orcid_get, session, f"/{orcid}/works/{','.join(chunk)}", label="ORCID works") or {}

        for item in bulk.get("bulk") or []:
            work = (item or {}).get("work")
            if not work:
                log.debug("  Skipped ORCID work: %s", (item or {}).get("error"))
                continue
            publication = parse_orcid_work(work)
            group = group_of.get(str(work.get("put-code")))
            if group is not None:
                publication.extra_keys.append(f"orcid-group:{orcid}:{group}")
            publications.append(publication)

        time.sleep(ORCID_PAUSE_SECONDS)

    return publications


# ─────────────────────────────────────────────────────────────────────────────
# Collection
# ─────────────────────────────────────────────────────────────────────────────

def collect_researcher(
    researcher: Researcher,
    session: requests.Session,
    use_orcid: bool,
    failures: list[dict],
) -> list[Occurrence]:
    def fail(source: str, error: Exception):
        failures.append({"name": researcher.name, "slug": researcher.slug, "source": source, "error": str(error)})
        log.warning("  %s failed: %s", source, error)

    evidence: dict[str, set[str]] = defaultdict(set)

    searches = []
    if researcher.orcid:
        searches.append(("PubMed ORCID search", f'"{researcher.orcid}"[AUID]', EVIDENCE_ORCID_PUBMED))
    if researcher.pubmed_query:
        searches.append(("PubMed author search", researcher.pubmed_query, EVIDENCE_AFFILIATION))

    for label, query, kind in searches:
        try:
            for pmid in pubmed_search(query):
                evidence[pmid].add(kind)
        except Exception as error:  # noqa: BLE001
            fail(label, error)

    occurrences: list[Occurrence] = []

    if evidence:
        try:
            pmids = sorted(evidence, key=int)
            for record in pubmed_summaries(pmids):
                publication = parse_pubmed_record(record)
                occurrences.append(Occurrence(researcher.slug, publication, set(evidence.get(publication.pmid, ()))))
        except Exception as error:  # noqa: BLE001
            fail("PubMed fetch", error)

    if researcher.orcid and use_orcid:
        try:
            for publication in orcid_works(session, researcher.orcid):
                occurrences.append(Occurrence(researcher.slug, publication, {EVIDENCE_ORCID_PROFILE}))
        except Exception as error:  # noqa: BLE001
            fail("ORCID works", error)

    return occurrences


# ─────────────────────────────────────────────────────────────────────────────
# Merging duplicates
# ─────────────────────────────────────────────────────────────────────────────

MERGE_FIELDS = ("title", "year", "doi", "pmid", "journal", "volume", "issue", "pages", "type", "authors", "url")


def group_occurrences(occurrences: list[Occurrence]) -> list[list[Occurrence]]:
    """Union-find: records sharing any PMID, DOI or title key end up in one group."""
    parent = list(range(len(occurrences)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_with_key: dict[str, int] = {}
    for index, occurrence in enumerate(occurrences):
        for key in occurrence.publication.match_keys():
            if key in first_with_key:
                parent[find(index)] = find(first_with_key[key])
            else:
                first_with_key[key] = index

    groups: dict[int, list[Occurrence]] = defaultdict(list)
    for index, occurrence in enumerate(occurrences):
        groups[find(index)].append(occurrence)
    return list(groups.values())


def build_work(group: list[Occurrence], roster_order: dict[str, int]) -> dict:
    # Prefer PubMed metadata, then records with a DOI, then the longest author list.
    records = sorted(
        (o.publication for o in group),
        key=lambda p: (p.source != "PubMed", not p.doi, -len(p.authors)),
    )
    work = {name: getattr(records[0], name) for name in MERGE_FIELDS}
    for record in records[1:]:
        for name in MERGE_FIELDS:
            if not work[name] and getattr(record, name):
                work[name] = getattr(record, name)

    evidence_by_member: dict[str, set[str]] = defaultdict(set)
    for occurrence in group:
        evidence_by_member[occurrence.slug] |= occurrence.evidence

    work["sources"] = sorted({r.source for r in records})
    work["members"] = [
        {
            "slug": slug,
            "evidence": sorted(evidence),
            "confirmed": bool(evidence & HIGH_CONFIDENCE),
        }
        for slug, evidence in sorted(evidence_by_member.items(), key=lambda item: roster_order[item[0]])
    ]
    return work


# ─────────────────────────────────────────────────────────────────────────────
# Dataset
# ─────────────────────────────────────────────────────────────────────────────

def build_dataset(researchers: list[Researcher], use_orcid: bool) -> dict:
    session = make_session()
    failures: list[dict] = []
    occurrences: list[Occurrence] = []

    for number, researcher in enumerate(researchers, start=1):
        log.info("[%d/%d] %s", number, len(researchers), researcher.name)
        found = collect_researcher(researcher, session, use_orcid, failures)
        log.info("  %d records", len(found))
        occurrences.extend(found)

    return assemble_dataset(researchers, occurrences, failures)


def assemble_dataset(researchers: list[Researcher], occurrences: list[Occurrence], failures: list[dict]) -> dict:
    roster_order = {r.slug: i for i, r in enumerate(researchers)}
    works = [build_work(group, roster_order) for group in group_occurrences(occurrences)]
    works.sort(key=lambda w: (-w["year"], w["title"].lower()))
    for index, work in enumerate(works, start=1):
        work["id"] = index

    stats = {r.slug: {"total": 0, "confirmed": 0, "review": 0, "years": Counter()} for r in researchers}
    pair_counts: Counter[tuple[str, str]] = Counter()
    coauthor_counts: dict[str, Counter[str]] = defaultdict(Counter)

    for work in works:
        slugs = [m["slug"] for m in work["members"]]
        for member in work["members"]:
            s = stats[member["slug"]]
            s["total"] += 1
            s["confirmed" if member["confirmed"] else "review"] += 1
            if work["year"]:
                s["years"][work["year"]] += 1
        for first, second in combinations(slugs, 2):
            pair_counts[(first, second)] += 1
            coauthor_counts[first][second] += 1
            coauthor_counts[second][first] += 1

    now = datetime.now(timezone.utc)

    return {
        "schema_version": SCHEMA_VERSION,
        "group_name": GROUP_NAME,
        "generated_at": now.isoformat(timespec="seconds"),
        "totals": {
            "researchers": len(researchers),
            "researchers_with_orcid": sum(1 for r in researchers if r.orcid),
            "publications": len(works),
            "shared_publications": sum(1 for w in works if len(w["members"]) >= 2),
            "collaborating_pairs": len(pair_counts),
            "needs_review": sum(1 for w in works if not any(m["confirmed"] for m in w["members"])),
        },
        "researchers": [
            {
                "name": r.name,
                "slug": r.slug,
                "orcid": r.orcid,
                "affiliation": r.affiliation,
                "cores": r.cores,
                "pubmed_query": r.pubmed_query,
                "publication_count": stats[r.slug]["total"],
                "confirmed_count": stats[r.slug]["confirmed"],
                "review_count": stats[r.slug]["review"],
                "publications_by_year": {str(y): n for y, n in sorted(stats[r.slug]["years"].items())},
                "group_coauthors": [
                    {"slug": other, "shared_publications": n}
                    for other, n in sorted(coauthor_counts[r.slug].items(), key=lambda i: (-i[1], roster_order[i[0]]))
                ],
            }
            for r in researchers
        ],
        "collaborating_pairs": [
            {"researchers": [a, b], "shared_publications": n}
            for (a, b), n in sorted(pair_counts.items(), key=lambda i: (-i[1], roster_order[i[0][0]], roster_order[i[0][1]]))
        ],
        "publications": works,
        "failures": failures,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Output
# ─────────────────────────────────────────────────────────────────────────────

def write_json(data: dict, path: Path) -> None:
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def render_html(data: dict, template_path: Path, output_path: Path) -> None:
    template = template_path.read_text(encoding="utf-8")
    # "<" only ever appears inside JSON strings, so escaping it keeps </script> and <!-- harmless.
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    page = template.replace("__GROUP_NAME__", html.escape(data["group_name"]))
    page = page.replace("/*__DATA__*/null", payload)
    output_path.write_text(page, encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# Command line
# ─────────────────────────────────────────────────────────────────────────────

def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"Build the {GROUP_NAME} publications page.")
    parser.add_argument("--roster", type=Path, default=DEFAULT_ROSTER, help="roster CSV (default: data/researchers.csv)")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="where to write the page and JSON (default: docs/)")
    parser.add_argument("--only", action="append", default=[], metavar="TEXT", help="only members whose name contains TEXT (repeatable)")
    parser.add_argument("--skip-orcid", action="store_true", help="skip ORCID profiles (PubMed only)")
    parser.add_argument("--render-only", action="store_true", help="rebuild index.html from the existing JSON without fetching")
    parser.add_argument("--strict", action="store_true", help="exit with an error if any lookup failed")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug output")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")

    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / JSON_NAME
    html_path = output_dir / HTML_NAME

    if args.render_only:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        if data.get("schema_version") != SCHEMA_VERSION:
            raise SystemExit(f"{json_path} was made by an older version of this script; run a full build first.")
    else:
        if not CONTACT_EMAIL:
            raise SystemExit("Set the CONTACT_EMAIL environment variable (NCBI requires a contact address).")

        researchers = read_roster(args.roster)
        if args.only:
            wanted = [text.lower() for text in args.only]
            researchers = [r for r in researchers if any(w in r.name.lower() for w in wanted)]
        if not researchers:
            raise SystemExit("No valid researcher entries found.")

        data = build_dataset(researchers, use_orcid=not args.skip_orcid)
        write_json(data, json_path)
        log.info("Wrote %s", json_path)

    render_html(data, TEMPLATE_PATH, html_path)
    log.info("Wrote %s", html_path)

    totals = data["totals"]
    log.info(
        "%d members · %d publications · %d shared · %d collaborating pairs · %d need review",
        totals["researchers"], totals["publications"], totals["shared_publications"],
        totals["collaborating_pairs"], totals["needs_review"],
    )
    if data["failures"]:
        log.warning("%d lookups failed (listed in the JSON and on the page).", len(data["failures"]))
        if args.strict:
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:  # noqa: BLE001
        print(f"Build failed: {error}", file=sys.stderr)
        sys.exit(1)
