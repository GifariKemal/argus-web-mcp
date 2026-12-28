"""The `search` MCP tool - self-hosted SearXNG JSON API client.

Paginates SearXNG (`pageno=1,2,...`), dedups by URL, maps `content` -> `snippet`,
and returns a lean result dict. See docs/03-TOOL-SPECS.md.
"""

import asyncio
import functools
import logging
import os
import re
import socket
import time
from datetime import date
from urllib.parse import urlsplit

import httpx

import argus.semantic as semantic
from argus.models import record_stage
from argus.router import classify
from argus.security.ssrf import SSRFError, build_safe_async_client, validate_url

logger = logging.getLogger("argus.search")

_VALID_CATEGORIES = frozenset({"general", "news", "science", "it", "videos"})
_VALID_TIME_RANGES = frozenset({"day", "week", "month", "year"})  # SearXNG-accepted values
_MAX_PAGES = 5
# SearXNG backend. Loopback by default (systemd/VPS); overridden to the compose service
# name when Argus itself runs in Docker (`ARGUS_SEARXNG_URL=http://searxng:8080`).
_SEARXNG_URL = os.getenv("ARGUS_SEARXNG_URL", "http://127.0.0.1:8888")
_TIMEOUT = 15.0
_CONNECT_TIMEOUT = 2.0  # fast-fail a dead/hung SearXNG instead of hanging _TIMEOUT seconds
_BACKOFF_BASE = 0.5  # seconds; exponential: _BACKOFF_BASE * 2**attempt
# Spread `general` load across several independent crawls so no single engine is the
# sole source: when one throttles, the others still answer.
# Which engines actually answer is a property of the HOST's network, not of this code:
# free engines block or CAPTCHA whole datacenter IP ranges, and the block differs per
# provider. `ARGUS_SEARCH_ENGINES` (comma-separated) lets a deployment narrow the
# fan-out to what its own IP can reach - the VPS sets it, local runs keep the default.
# `or` not a getenv default: compose passes the variable through as an empty string when
# the deployment leaves it unset, and an empty fan-out would return nothing at all.
_DEFAULT_ENGINES = [
    e.strip()
    for e in (
        os.getenv("ARGUS_SEARCH_ENGINES") or "bing,brave,google,google cse,duckduckgo web,yandex"
    ).split(",")
    if e.strip()
]
# Client-side per-engine cooldown: when SearXNG reports an engine `unresponsive`
# (rate-limited/CAPTCHA on this datacenter IP), bench it for a window so the next
# general fan-out stops requesting it - cutting wasted sub-requests and the log spam,
# and concentrating the fan-out on engines that are actually answering. Complements
# SearXNG's own server-side suspended_times. Env-tunable; monotonic-clocked.
# The window doubles on each consecutive bench of the same engine (an engine blocked for
# this IP stays blocked for hours, and 13 days of logs showed 1235 re-benches at a flat
# 120 s), capped at _ENGINE_COOLDOWN_MAX, and resets once the engine answers again.
_ENGINE_COOLDOWN = float(os.getenv("ARGUS_ENGINE_COOLDOWN", "120"))
_ENGINE_COOLDOWN_MAX = 3600.0
_MIN_FANOUT_ENGINES = 2  # never bench so many that fewer than this remain in the fan-out
_engine_cooldowns: dict[str, float] = {}  # engine name -> monotonic deadline it may be used again
_engine_strikes: dict[str, int] = {}  # engine name -> consecutive benches since it last answered
ANSWERED: set[str] = set()  # engines real searches got results from since the last daily probe
_DEFAULT_LANG_ENV = "ARGUS_DEFAULT_SEARCH_LANG"
_MAX_SUBQUERIES = 4  # a list query runs at most this many searches concurrently
_RRF_K = 60  # reciprocal rank fusion constant (Cormack et al. 2009)
_MAX_SITE_TERMS = 5  # include_domains pushed into the query as site: terms (rest: post-filter)
_MIN_KEEP = 3  # safety floor: never drop below this many of the backend's results
_TITLE_WEIGHT = 2.0  # title-token coverage counts double vs snippet coverage
# Recency boost (rerank v2): a bounded ADDITIVE bump for results carrying a `published`
# date when recency intent is on. Kept a fraction of _TITLE_WEIGHT so RELEVANCE still
# dominates - a fully-irrelevant fresh result (score 0 + 0.5) can never outrank a
# result with any title-token overlap (>= _TITLE_WEIGHT/len(qtokens) which, even for a
# single token in a long query, plus possible snippet, is gated by the overlap floor:
# zero-overlap results are dropped first, so the boost only reorders RELEVANT results).
_RECENCY_BOOST = 0.5
# Authority prior (2026-10-15): a blind LLM judge preferred answers built on native
# WebSearch 15:4 over Argus-sourced ones, on SOURCE QUALITY (3.9 vs 3.3) not accuracy, and
# the probe showed why: authoritative pages sit at ranks 11-30 of Argus's pool (19-20%)
# but only 15% of the top 10, because lexical+semantic scoring rewards keyword-dense SEO
# copy. These are domain CLASSES (official docs, encyclopedic, academic, code hosts,
# government/education, standards bodies), not a quality list; the bump is additive and
# bounded like recency, so relevance still decides between two authoritative pages.
_AUTHORITY_BOOST = 0.5  # lexical path, same scale as _RECENCY_BOOST
_AUTHORITY_BOOST_SEM = 0.08  # hybrid path, on the 0..1 blended score (swept offline)
_AUTHORITY_PREFIXES = ("docs.", "doc.", "developer.", "developers.", "learn.", "wiki.", "api.")
_AUTHORITY_SUFFIXES = (
    ".gov", ".edu", ".org", ".go.id", ".ac.id", ".ac.uk", ".edu.au", ".int",
    "wikipedia.org", "arxiv.org", "doi.org", "github.com", "gitlab.com", "readthedocs.io",
    "stackoverflow.com", "stackexchange.com", "python.org", "mozilla.org", "microsoft.com",
    "google.com", "apple.com", "espressif.com", "react.dev", "nextjs.org", "pydata.org",
    "redis.io", "openssl.org", "pydantic.dev", "nature.com", "science.org", "ieee.org",
    "acm.org", "reuters.com", "bloomberg.com", "ft.com", "wsj.com", "nytimes.com",
    "theguardian.com", "bbc.co.uk", "bbc.com", "iea.org", "nist.gov", "europa.eu",
)
_AUTHORITY_DOMAINS = tuple(s if s.startswith(".") else "." + s for s in _AUTHORITY_SUFFIXES)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
# Hybrid semantic rerank (auto-enabled when argus.semantic.available()).
# Blended score = _SEM_WEIGHT * cosine + (1 - _SEM_WEIGHT) * lexical_norm. Semantic-leaning
# (0.6) so conceptual/paraphrase matches surface, but lexical (0.4) still anchors ranking.
_SEM_WEIGHT = 0.6
# A result with ZERO lexical overlap is NOT hard-dropped under semantic (a paraphrase can be
# rescued), but one with BOTH zero lexical overlap AND cosine < _SEM_FLOOR is clearly
# irrelevant and dropped (subject to the _MIN_KEEP safety floor).
# Calibrated for the multilingual model on benchmark/semantic_id.yaml: the floor is the
# 5th percentile of relevant scores (keep paraphrases), the guard floor the 95th
# percentile of irrelevant ones (do not count junk as on-topic).
_SEM_FLOOR = 0.40
_SEM_GUARD_FLOOR = 0.60
# Relative relevance gate (v3): after the zero-overlap / SEM_FLOOR drop, apply a gentle
# relative floor: drop a kept result only if BOTH (a) its score < _REL_FLOOR * top_score
# AND (b) keeping the drop still leaves at least _MIN_KEEP results. This trims "single
# generic token in a long query" backfill (e.g. Docker Hub cert-manager surviving only
# because of the token "manager" in a 5-token query) without touching legitimately
# diverse result sets where all results have similar scores.
_REL_FLOOR = 0.25
# Docker Hub host-penalty (F3): de-prioritise hub.docker.com results when the query has no
# container intent.  A MULTIPLICATIVE factor is applied to the raw score before the
# relative-relevance gate, composing cleanly with _REL_FLOOR without changing the gate
# itself.  Only fires when the query contains NONE of _DOCKER_INTENT_TOKENS (conservative).
_DOCKER_HUB_DOMAIN = "hub.docker.com"
_DOCKER_PENALTY = 0.4  # multiply raw score by this; pulls ratio below _REL_FLOOR (0.25)
_DOCKER_INTENT_TOKENS = frozenset(
    {"docker", "container", "containers", "image", "dockerfile",
     "compose", "kubernetes", "k8s", "registry", "oci"}
)
# Generic-token down-weight: a SMALL fixed stoplist of very-common, low-information
# query tokens. A result whose ONLY query-token overlap is generic tokens (i.e. it
# matches NO content-bearing query token) gets its score scaled by _GENERIC_WEIGHT, so a
# lone "manager"/"guide"-style match can't inflate an otherwise-irrelevant result.
# Deliberately conservative: NOT IDF (no corpus); the penalty applies ONLY to
# generic-ONLY matches - any content-token match leaves the score untouched, so a
# legitimately relevant result is never demoted and the (equal-weight) relevance proxy
# can't regress.  Multiplicative, composing with the Docker host-penalty and the
# relative-relevance gate.
_GENERIC_TOKENS = frozenset(
    {"guide", "best", "how", "top", "manager", "component",
     "tutorial", "example", "overview", "introduction", "fast", "fastest",
     "way", "difference", "explained", "simply", "status", "comparison"}
)
_GENERIC_WEIGHT = 0.5  # multiply score by this when ALL matched query tokens are generic
# Stopwords excluded from the RELEVANCE-GUARD overlap check only (never from rerank
# scoring): a natural-language query ("how to install the hermes agent") shares
# 'to'/'the'/'install' with almost any English filler page, which let a garbage result
# set masquerade as majority-relevant. 1-char words are already dropped by _tokens.
_STOPWORDS = frozenset(
    {"the", "to", "of", "in", "on", "for", "and", "or", "is", "are", "be", "an",
     "with", "at", "by", "from", "as", "it", "this", "that", "what", "which",
     "how", "do", "does", "can"}
)
# Tracking params stripped for URL dedup; every other query param is MEANINGFUL
# (?v=, ?id=, ?p= key distinct pages and must not collapse into one).
_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "msclkid", "srsltid", "ref", "ref_src", "spm"})
# Date from the URL path (D5): SearXNG's general engines rarely send publishedDate, but
# many article URLs carry one. Path only (never host, query or fragment), digits as whole
# segments or a segment prefix, so a product number like /2048/ never reads as a year.
# Month-only paths give "YYYY-MM" (ISO 8601 reduced precision): no invented day.
_URL_DATE_RES = (
    re.compile(r"/(\d{4})/(\d{2})(?:/(\d{2}))?(?=/|$)"),  # /YYYY/MM[/DD]
    re.compile(r"/(\d{4})-(\d{2})-(\d{2})(?!\d)"),  # /YYYY-MM-DD[-slug|.html]
    re.compile(r"/(\d{4})(\d{2})(\d{2})(?=/|$)"),  # /YYYYMMDD segment
)
_URL_DATE_MIN_YEAR = 1995


class SearchError(Exception):
    """Structured search failure. `code` in {search_backend_down, no_results}."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _map_result(raw: dict) -> dict:
    out = {
        "title": raw.get("title", ""),
        "url": raw.get("url", ""),
        "snippet": raw.get("content", ""),
        "engine": raw.get("engine", ""),
    }
    published = raw.get("publishedDate")
    if published:
        out["published"] = published
    elif url_date := _url_date(out["url"]):
        # Metadata only: rerank never treats a URL date as fresh (see is_fresh there).
        out["published"] = url_date
        out["date_source"] = "url"
    if raw.get("engines"):  # every engine behind a merged result: agreement signal (T6)
        out["engines"] = list(raw["engines"])
    return out


def _url_date(url: str) -> str | None:
    """Publication date in the URL path (``YYYY-MM-DD`` or ``YYYY-MM``), or None."""
    path = urlsplit(url).path
    for rx in _URL_DATE_RES:
        for m in rx.finditer(path):
            y, mo, d = m.groups()
            if not _URL_DATE_MIN_YEAR <= int(y) <= date.today().year + 1:
                continue
            try:
                date(int(y), int(mo), int(d or 1))
            except ValueError:  # 2026/02/30: skip the match, never guess a coarser date
                continue
            return f"{y}-{mo}-{d}" if d else f"{y}-{mo}"
    return None


def _tokens(text: str) -> set[str]:
    """Lowercase, strip punctuation, split hyphens/whitespace; keep tokens >=2 chars."""
    return {t for t in _TOKEN_RE.findall(text.lower()) if len(t) >= 2}


def _is_tracking_param(param: str) -> bool:
    name = param.split("=")[0].lower()
    return name.startswith("utm_") or name in _TRACKING_PARAMS


def _norm_url(url: str) -> str:
    """Normalize for dedup: drop scheme, fragment, trailing slash, and tracking params.

    Meaningful query params are KEPT (sorted, so param-order permutations still dedup)
    - two watch?v= / thread?id= pages are distinct resources, not duplicates. Param
    values stay case-sensitive (?v=AAA vs ?v=aaa differ); only host/path lowercase.
    """
    parts = urlsplit(url)
    base = f"{parts.netloc}{parts.path}".rstrip("/").lower()
    qs = "&".join(sorted(p for p in parts.query.split("&") if p and not _is_tracking_param(p)))
    return f"{base}?{qs}" if qs else base


def _norm_title(title: str) -> str:
    """Normalize for dedup: lowercase, collapse internal whitespace."""
    return " ".join(title.lower().split())


def is_authoritative(url: str) -> bool:
    """Domain-class prior for the rerank: official docs, encyclopedic, academic, code
    hosts, government/education, standards bodies and major newsrooms."""
    host = _host(url).removeprefix("www.")
    # Match on a label boundary: "minecraft.com" must not pass as "ft.com".
    return host.startswith(_AUTHORITY_PREFIXES) or ("." + host).endswith(_AUTHORITY_DOMAINS)


def _host(url: str) -> str:
    """Lowercased network host (no port) for domain matching."""
    return urlsplit(url).netloc.split("@")[-1].split(":")[0].lower()


def _host_matches(host: str, domain: str) -> bool:
    """Label-boundary suffix match: ``example.com`` matches ``www.example.com`` and
    ``example.com`` itself, but NOT ``notexample.com`` nor ``github.io`` for
    ``github.com``. Matches iff host == domain OR host ends with ``.`` + domain.
    """
    domain = domain.strip().lower().lstrip(".")
    if not domain or not host:
        return False
    return host == domain or host.endswith("." + domain)


def _filter_domains(
    results: list[dict],
    include: list[str] | None,
    exclude: list[str] | None,
) -> list[dict]:
    """Post-filter mapped results by registrable host (suffix match on label boundary).

    ``include`` keeps only results whose host matches one of the include domains;
    ``exclude`` drops results whose host matches one of the exclude domains. Exclude
    is applied after include. Applied BEFORE rerank/``[:count]``.
    """
    out = results
    if include:
        out = [r for r in out
               if any(_host_matches(_host(r.get("url", "")), d) for d in include)]
    if exclude:
        out = [r for r in out
               if not any(_host_matches(_host(r.get("url", "")), d) for d in exclude)]
    return out


def _rel_floor(kept: list, *, key) -> list:
    """Relative relevance gate (v3): drop backfill far below the best result.

    Iterates kept (already sorted descending by key(item)) and drops an item
    only when BOTH conditions hold:
      (a) key(item) < _REL_FLOOR * top_score
      (b) dropping it still leaves at least _MIN_KEEP items.

    top_score is key(kept[0]).  A zero top_score (all items scored 0, which
    only happens when no query tokens exist and the caller already returned early) is
    treated as a no-op to avoid division-by-zero.  Never drops below _MIN_KEEP.
    """
    if len(kept) <= _MIN_KEEP:
        return kept
    top_score = key(kept[0])
    if top_score <= 0:
        return kept
    floor = _REL_FLOOR * top_score
    result = []
    remaining = len(kept)
    for item in kept:
        if key(item) < floor and remaining - 1 >= _MIN_KEEP:
            remaining -= 1
        else:
            result.append(item)
    return result


def rerank(
    query: str,
    results: list[dict],
    recency: bool = False,
    semantic_rerank: bool | None = None,
) -> list[dict]:
    """Deterministic relevance rerank + dedup of mapped results.

    Hybrid semantic rerank (``semantic_rerank``): ``None`` auto-enables it iff
    ``semantic.available()`` is True; ``True``/``False`` force it on/off. When ON, each
    kept result gets a cosine similarity ``sem`` (0..1) of the query vs ``title+snippet``;
    the lexical score is min-max normalized to ``lex_norm`` (0..1, div0-guarded) and the
    final blended score is ``_SEM_WEIGHT*sem + (1-_SEM_WEIGHT)*lex_norm`` (semantic 0.6 /
    lexical 0.4). Zero-lexical-overlap results are NOT hard-dropped (a paraphrase can be
    rescued by semantics) UNLESS their cosine is also below ``_SEM_FLOOR`` (clearly
    irrelevant). If ``semantic.similarities`` raises, the failure is caught and the rerank
    falls back to the pure-lexical behavior below (search never fails because of semantics).

    Each result is ``{title, url, snippet, engine, ...}``.

    Scoring: tokenize ``query`` into a distinct set of lowercased word tokens
    (>=2 chars, punctuation stripped, hyphens split so ``esp-claw`` -> ``{esp, claw}``).
    For every result, ``score = TITLE_WEIGHT * title_coverage + snippet_coverage``,
    where ``*_coverage`` is the fraction of distinct query tokens present in that
    field. Title matches therefore outweigh snippet matches.

    Dedup: later duplicates are dropped by normalized URL (scheme/query/fragment/
    trailing-slash stripped) and by normalized title (case + whitespace collapsed).

    Filtering: results with ZERO query-token overlap in BOTH title and snippet are
    dropped - UNLESS that would leave fewer than ``_MIN_KEEP`` results, in which
    case the backend's original top results are kept (never empty given input).

    Recency tiebreak (always on): among results with EQUAL score, one carrying a
    ``published`` date sorts before one without. This is only a tiebreak. A date read from
    the URL path (``date_source == "url"``) counts as no date here and for the boost below.

    Recency boost (v2, ``recency=True``): results carrying a ``published`` date get a
    bounded ADDITIVE score bump of ``+_RECENCY_BOOST``. It is a *boost, not an override*:
    the boost is applied to the score AFTER zero-overlap (irrelevant) results have been
    dropped, so a fully-irrelevant fresh result is removed before any boost and can never
    outrank a relevant stale one. Because ``_RECENCY_BOOST`` (0.5) is a fraction of
    ``_TITLE_WEIGHT`` (2.0), relevance still dominates among kept results.
    """
    if not results:
        return []

    qtokens = _tokens(query)
    # Pre-compute once: True when the query has no container/docker intent tokens.
    _no_docker_intent = not (qtokens & _DOCKER_INTENT_TOKENS)

    # Dedup (belt-and-suspenders over search()'s url dedup) + score, preserving order.
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    # tuple: (score, fresh_rank, has_overlap, idx, result); fresh_rank 0=has published.
    scored: list[tuple[float, int, bool, int, dict]] = []
    for idx, r in enumerate(results):
        nurl = _norm_url(r.get("url", ""))
        ntitle = _norm_title(r.get("title", ""))
        if (nurl and nurl in seen_urls) or (ntitle and ntitle in seen_titles):
            continue
        if nurl:
            seen_urls.add(nurl)
        if ntitle:
            seen_titles.add(ntitle)

        title_tok = _tokens(r.get("title", ""))
        snip_tok = _tokens(r.get("snippet", ""))
        if qtokens:
            title_cov = len(qtokens & title_tok) / len(qtokens)
            snip_cov = len(qtokens & snip_tok) / len(qtokens)
        else:
            title_cov = snip_cov = 0.0
        score = _TITLE_WEIGHT * title_cov + snip_cov
        matched = qtokens & (title_tok | snip_tok)
        has_overlap = bool(matched)
        # A URL-path date is metadata only (D5): ranking stays what it was without it.
        is_fresh = bool(r.get("published")) and r.get("date_source") != "url"
        # Recency boost is additive but applied ONLY to relevant (overlapping) results,
        # so an irrelevant fresh page (dropped below) never benefits - relevance wins.
        if recency and is_fresh and has_overlap:
            score += _RECENCY_BOOST
        authoritative = has_overlap and is_authoritative(r.get("url", ""))
        if authoritative:
            score += _AUTHORITY_BOOST
        # Generic-token down-weight: if the result matches at least one query token but
        # EVERY matched token is generic/low-information, shrink the score so a lone
        # generic overlap can't inflate an off-topic result.  A result matching any
        # content-bearing query token is left untouched (matched - _GENERIC_TOKENS
        # non-empty), preserving its exact score and ranking.
        if matched and matched <= _GENERIC_TOKENS:
            score *= _GENERIC_WEIGHT
        # Docker Hub host-penalty: if no docker intent and result is from hub.docker.com,
        # apply a multiplicative penalty so generic-token overlap scores sink below
        # _REL_FLOOR relative to strong results.  Does not affect has_overlap (the result
        # still counts as overlapping; we only shrink its magnitude for the floor gate).
        if _no_docker_intent and _host_matches(_host(r.get("url", "")), _DOCKER_HUB_DOMAIN):
            score *= _DOCKER_PENALTY
        fresh_rank = 0 if is_fresh else 1
        scored.append((score, fresh_rank, has_overlap, idx, r))

    # No usable query tokens (e.g. all <2 chars) -> nothing to rank against; return
    # the deduped results untouched in original order.
    if not qtokens:
        return [s[4] for s in sorted(scored, key=lambda s: s[3])]

    # Decide whether the hybrid semantic blend is active. None = auto (on iff the local
    # model stack is importable); True/False force it. similarities() failing falls back
    # to lexical, so semantics can never break search.
    use_semantic = semantic.available() if semantic_rerank is None else semantic_rerank
    sims: list[float] | None = None
    if use_semantic:
        try:
            sims = semantic.similarities(
                query,
                [f"{s[4].get('title', '')} {s[4].get('snippet', '')}" for s in scored],
            )
        except Exception:  # noqa: BLE001 - any semantic failure -> lexical fallback
            sims = None

    if sims is not None:
        return _rerank_hybrid(scored, sims)

    # Sort by descending score; then recency tiebreak (published first); then original
    # index. Score dominates, so relevance always wins - recency only breaks exact ties.
    def _key(s: tuple) -> tuple:
        return (-s[0], s[1], s[3])

    ranked = sorted(scored, key=_key)

    kept = [s for s in ranked if s[2]]
    if len(kept) < _MIN_KEEP:
        # Safety floor: BACKFILL with the backend's original top deduped results so we
        # never drop below the floor - without ever discarding the relevant results we
        # already kept (replacing the set with first-N-by-index threw away a relevant
        # tail hit in favor of pure junk).
        have = {s[3] for s in kept}
        backfill = [s for s in sorted(scored, key=lambda s: s[3]) if s[3] not in have]
        kept = sorted(kept + backfill[: _MIN_KEEP - len(kept)], key=_key)

    # Relative relevance gate: trim backfill whose score is far below the best result.
    kept = _rel_floor(kept, key=lambda s: s[0])
    return [s[4] for s in kept]


def _rerank_hybrid(
    scored: list[tuple[float, int, bool, int, dict]],
    sims: list[float],
) -> list[dict]:
    """Blend lexical + semantic scores, drop only clearly-irrelevant results, sort.

    ``scored`` rows are ``(lex, fresh_rank, has_overlap, idx, result)`` aligned to ``sims``.
    Blended = ``_SEM_WEIGHT*sem + (1-_SEM_WEIGHT)*lex_norm`` where ``lex_norm = lex/max_lex``
    (div0-guarded). Keep rule: drop a row only if it has NO lexical overlap AND ``sem``
    < ``_SEM_FLOOR`` (otherwise a paraphrase is rescued). Dedup already happened in
    ``scored``; ``_MIN_KEEP`` safety floor + recency tiebreak preserved.
    """
    max_lex = max((s[0] for s in scored), default=0.0)

    # rows: (blended, fresh_rank, idx, keep, result)
    rows: list[tuple[float, int, int, bool, dict]] = []
    for s, sem in zip(scored, sims, strict=True):
        lex, fresh_rank, has_overlap, idx, r = s
        lex_norm = lex / max_lex if max_lex > 0 else 0.0
        blended = _SEM_WEIGHT * sem + (1 - _SEM_WEIGHT) * lex_norm
        sem_ok = sem >= _SEM_FLOOR
        keep = has_overlap or sem_ok
        if keep and is_authoritative(r.get("url", "")):
            blended += _AUTHORITY_BOOST_SEM
        # Transient flag: lets search()'s lexical relevance guard credit a semantically
        # rescued (zero-lexical-overlap) row as relevant. Stripped before search() returns.
        r["_sem_relevant"] = sem_ok
        r["_sem_score"] = sem
        rows.append((blended, fresh_rank, idx, keep, r))

    # Blended score desc; recency tiebreak (published first); then original index (stable).
    def _key(row: tuple) -> tuple:
        return (-row[0], row[1], row[2])

    ranked = sorted(rows, key=_key)
    kept = [row for row in ranked if row[3]]
    if len(kept) < _MIN_KEEP:
        # Safety floor: BACKFILL around the kept (relevant) rows, never replace them.
        have = {row[2] for row in kept}
        backfill = [row for row in sorted(rows, key=lambda row: row[2]) if row[2] not in have]
        kept = sorted(kept + backfill[: _MIN_KEEP - len(kept)], key=_key)

    # Relative relevance gate: trim backfill whose blended score is far below the best.
    kept = _rel_floor(kept, key=lambda row: row[0])
    return [row[4] for row in kept]


@functools.lru_cache(maxsize=1)
def _client_ip() -> str:
    """This process's own address, for the X-Real-IP header below."""
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


async def _search_once(
    q: str,
    count: int,
    params: dict,
    base_url: str,
    client: "httpx.AsyncClient",
) -> tuple[list[dict], list]:
    """One full paginated pass. Returns (mapped_results, unresponsive_engines).

    Raises ``SearchError('search_backend_down')`` only on transport/HTTP/JSON errors.
    An empty list with a non-empty ``unresponsive`` signals a transient throttle the
    caller may retry; an empty list with empty ``unresponsive`` is a genuine miss.
    """
    if params.get("engines"):
        # SearXNG ADDS every enabled engine of `categories` to an explicit `engines` list, so
        # sending both kept querying benched engines and ones the deployment had removed.
        params = {k: v for k, v in params.items() if k != "categories"}
    seen: set[str] = set()
    results: list[dict] = []
    unresponsive: list = []
    for pageno in range(1, _MAX_PAGES + 1):
        try:
            # SearXNG assumes it sits behind a reverse proxy and logs an error once per
            # process when a request carries neither X-Real-IP nor X-Forwarded-For.
            # Argus is the client, not a proxy, so it names itself.
            resp = await client.get(
                f"{base_url}/search",
                params={**params, "pageno": pageno},
                headers={"X-Real-IP": _client_ip()},
            )
            resp.raise_for_status()
            data = resp.json()
            page = data.get("results", [])
            unresponsive = data.get("unresponsive_engines", []) or unresponsive
        except (httpx.HTTPError, ValueError) as exc:
            raise SearchError(
                "search_backend_down",
                f"SearXNG request failed: {type(exc).__name__}: {exc}",
            ) from exc

        _engines_answered(raw.get("engines") or [raw.get("engine")] for raw in page)
        added = 0
        for raw in page:
            url = raw.get("url")
            if not url or url in seen:
                continue
            seen.add(url)
            results.append(_map_result(raw))
            added += 1

        if len(results) >= count or added == 0:
            break

    _bench_engines(unresponsive)
    return results, unresponsive


def _rrf_merge(result_lists: list[list[dict]]) -> list[dict]:
    """Reciprocal rank fusion: score(url) = sum of 1 / (_RRF_K + rank) over the lists,
    deduped by normalized URL (the first-seen row is kept); ties keep first-seen order."""
    scores: dict[str, float] = {}
    rows: dict[str, dict] = {}
    for results in result_lists:
        for rank, r in enumerate(results, start=1):
            key = _norm_url(r.get("url", ""))
            rows.setdefault(key, r)
            scores[key] = scores.get(key, 0.0) + 1 / (_RRF_K + rank)
    return [rows[k] for k in sorted(rows, key=lambda k: -scores[k])]


def _fallback_base_urls(explicit: list[str] | None) -> list[str]:
    """Secondary SearXNG instances for SPOF failover: explicit arg wins, else the
    comma-separated ``ARGUS_SEARXNG_FALLBACKS`` env (empty by default -> no failover)."""
    if explicit is not None:
        return explicit
    raw = os.getenv("ARGUS_SEARXNG_FALLBACKS", "")
    return [u.strip() for u in raw.split(",") if u.strip()]


def _engine_name(item) -> str:
    """SearXNG `unresponsive_engines` entries are either a bare name or a
    ``[name, reason]`` pair - normalise to the engine name."""
    if isinstance(item, (list, tuple)) and item:
        return str(item[0])
    return str(item)


def _engines_answered(name_lists) -> None:
    """An engine that returned results is healthy again: clear its strikes and bench."""
    for names in name_lists:
        for name in names:
            ANSWERED.add(name)
            _engine_strikes.pop(name, None)
            _engine_cooldowns.pop(name, None)


def _bench_engines(engines) -> None:
    """Bench each reported-unresponsive engine for _ENGINE_COOLDOWN * 2**strikes seconds
    (capped at _ENGINE_COOLDOWN_MAX)."""
    if not engines or _ENGINE_COOLDOWN <= 0:
        return
    now = time.monotonic()
    benched = {}
    for e in engines:
        name = _engine_name(e)
        # Still benched: a concurrent query (or the safety floor) reporting the same miss
        # is not a fresh retry, so it must not escalate the window again.
        if not name or _engine_cooldowns.get(name, 0.0) > now:
            continue
        strikes = _engine_strikes.get(name, 0)
        # "Suspended: ..." = SearXNG skipped the engine itself: keep it benched, but that is
        # an echo of the last failure, not a new one.
        if not (isinstance(e, (list, tuple)) and str(e[-1]).startswith("Suspended")):
            _engine_strikes[name] = strikes + 1
        benched[name] = min(_ENGINE_COOLDOWN * 2**strikes, _ENGINE_COOLDOWN_MAX)
        _engine_cooldowns[name] = now + benched[name]
        record_stage("search.engine_benched")
    if benched:
        logger.info("search: benched unresponsive engines (seconds): %s", benched)


def _healthy_engines(candidates: list[str]) -> list[str]:
    """Drop engines currently on cooldown. Safety floor: if benching would leave
    fewer than _MIN_FANOUT_ENGINES, use the full candidate list (better to retry a
    maybe-recovered engine than fan out too thin)."""
    now = time.monotonic()
    healthy = [e for e in candidates if _engine_cooldowns.get(e, 0.0) <= now]
    return healthy if len(healthy) >= _MIN_FANOUT_ENGINES else list(candidates)


def _reset_engine_cooldowns() -> None:
    """Test helper: clear the per-engine cooldown registry."""
    _engine_cooldowns.clear()
    _engine_strikes.clear()


def _default_lang() -> str | None:
    """Deployment-wide SearXNG language, if set. Unset sends no `language`, so SearXNG's
    own `default_lang: auto` detects it per query - a forced `en` buried Indonesian
    local results under English ones."""
    return (os.getenv(_DEFAULT_LANG_ENV) or "").strip() or None


_HOSTNAME_RE = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*")


def _site_query(q: str, include: list[str] | None) -> str:
    """Prefix ``site:`` terms so the engines search inside the allowlist; the post-filter
    alone threw away most of a general result page and ended in no_results."""
    domains = [d for d in (d.strip().lower().lstrip(".") for d in include or []) if d]
    # Hostnames only: anything else would smuggle engine operators into the query.
    domains = [d for d in domains if _HOSTNAME_RE.fullmatch(d)][:_MAX_SITE_TERMS]
    if not domains:
        return q
    sites = " OR ".join(f"site:{d}" for d in domains)
    return f"{sites} {q}" if len(domains) == 1 else f"({sites}) {q}"


def _is_low_relevance(query: str, results: list[dict]) -> bool:
    """True when most returned rows do not match content-bearing query tokens."""
    qtok = _tokens(query) - _STOPWORDS
    if not qtok or not results:
        return False
    guard_tokens = qtok - _GENERIC_TOKENS or qtok
    min_match = 2 if len(guard_tokens) >= 4 else 1
    overlap = sum(
        1
        for r in results
        for matched in [
            (_tokens(r.get("title", "")) | _tokens(r.get("snippet", ""))) & guard_tokens
        ]
        if (r.get("_sem_relevant") and r.get("_sem_score", 0.0) >= _SEM_GUARD_FLOOR)
        or len(matched) >= min_match
    )
    return overlap * 2 < len(results)


# A list query fans out up to 4 backend searches per call; this caps the whole process
# so N concurrent multi-query calls cannot become 4N simultaneous SearXNG requests.
_BACKEND_SEM = asyncio.Semaphore(8)


async def _search_backend(*args, **kwargs):
    async with _BACKEND_SEM:
        return await _search_backend_unbounded(*args, **kwargs)


async def _search_backend_unbounded(
    q: str,
    count: int,
    params: dict,
    base_url: str,
    client: "httpx.AsyncClient",
    retries: int,
    *,
    auto_engines: bool = False,
) -> list[dict]:
    """Run the paginated search (with retry-on-throttle) against ONE SearXNG instance.

    Returns mapped results, or raises ``SearchError``: ``no_results`` when the backend
    answered but had nothing (never retried), ``search_backend_down`` on transport
    failure or when every engine stayed unresponsive across ``retries``.
    """
    results: list[dict] = []
    unresponsive: list = []
    for attempt in range(retries + 1):
        if auto_engines:  # per attempt: the previous one may have just benched engines
            # SearXNG skips engines without time_range support; benching the one that has it
            # would leave nobody to ask and report a false no_results.
            fanout = (_DEFAULT_ENGINES if params.get("time_range")
                      else _healthy_engines(_DEFAULT_ENGINES))
            params = {**params, "engines": ",".join(fanout)}
        results, unresponsive = await _search_once(q, count, params, base_url, client)
        if results or not unresponsive:
            break  # got results, or a genuine no_results (don't retry)
        if attempt < retries:
            await asyncio.sleep(_BACKOFF_BASE * 2**attempt)
    if results:
        return results
    # Distinguish a transient backend throttle (engines suspended / timing out) from a
    # genuinely empty result, so callers don't treat rate-limiting as "nothing exists".
    if unresponsive:
        raise SearchError(
            "search_backend_down",
            f"all SearXNG engines unresponsive (rate-limited?): {unresponsive}",
        )
    raise SearchError("no_results", f"no results for query: {q!r}")


async def search(
    query: str | list[str],
    count: int = 10,
    category: str = "general",
    time_range: str | None = None,
    lang: str | None = None,
    base_url: str = _SEARXNG_URL,
    client: "httpx.AsyncClient | None" = None,
    retries: int = 2,
    engines: list[str] | None = None,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    safesearch: int = 0,
    fallback_base_urls: list[str] | None = None,
    fallback_client: "httpx.AsyncClient | None" = None,
) -> dict:
    """Query a self-hosted SearXNG instance and return deduped, mapped results.

    Engine selection: an explicit ``engines`` list always wins (comma-joined into the
    ``engines`` param). Otherwise, a ``general`` query fans out across
    ``_DEFAULT_ENGINES`` to spread load so no single engine (DuckDuckGo) is the sole
    source. Non-``general`` categories keep using ``categories`` with no forced engines.

    Resilience: when an attempt yields ZERO results AND SearXNG reports
    ``unresponsive_engines`` (a transient throttle), the whole search is retried up to
    ``retries`` times with exponential backoff (``_BACKOFF_BASE * 2**attempt``) before
    raising ``search_backend_down``. A genuinely empty result (no unresponsive engines)
    raises ``no_results`` immediately and is never retried.

    Domain filters: ``include_domains`` keeps only results whose host suffix-matches one
    of the given domains (``example.com`` matches ``www.example.com``); ``exclude_domains``
    drops matching hosts. Include domains are also sent to SearXNG as ``site:`` terms (up
    to ``_MAX_SITE_TERMS``); both stay POST-FILTERS applied to the mapped results BEFORE
    rerank/``[:count]``. If ``include_domains`` filtering leaves zero results, that is a
    legitimate ``no_results`` (distinct from a transient throttle).

    safesearch: passed through to SearXNG (``0`` off, ``1`` moderate, ``2`` strict);
    omitted from the request when left at the default ``0``.

    Recency: ``rerank`` is called with ``recency=True`` for recency-intent queries -
    ``category == 'news'`` OR ``time_range`` set - giving ``published``-bearing results a
    bounded additive boost. General queries keep ``recency=False`` (boost off; published
    remains only a tiebreak).
    """
    queries = [x for x in query if x.strip()][:_MAX_SUBQUERIES] if isinstance(query, list) else []
    # The joined string stays the rerank/relevance anchor: every sub-query's tokens count
    # as overlap, so a hit found only by the second query is not dropped as off-topic.
    q = " ".join(queries) if isinstance(query, list) else query
    categories = category if category in _VALID_CATEGORIES else "general"

    params = {"q": _site_query(q, include_domains), "format": "json", "categories": categories}
    auto_engines = engines is None and categories == "general"
    if engines is not None:
        params["engines"] = ",".join(engines)
    if time_range:
        params["time_range"] = time_range
    effective_lang = lang if lang is not None else _default_lang()
    if effective_lang:
        params["language"] = effective_lang
    if safesearch:
        params["safesearch"] = str(safesearch)

    owns_client = client is None
    if owns_client:
        # Fast-fail a dead/hung SearXNG: a short connect timeout detects an unreachable
        # backend in ~_CONNECT_TIMEOUT s instead of hanging the full read timeout.
        client = httpx.AsyncClient(timeout=httpx.Timeout(_TIMEOUT, connect=_CONNECT_TIMEOUT))

    rescued_category: str | None = None

    async def _one(sub_params: dict) -> tuple[list[dict], str]:
        """Search one query on the primary backend, failing over to the fallbacks."""
        try:
            return await _search_backend(
                sub_params["q"], count, sub_params, base_url, client, retries,
                auto_engines=auto_engines,
            ), base_url
        except SearchError as primary_exc:
            # A genuine empty result means the backend WORKED - never fail over for that.
            if primary_exc.code == "no_results":
                raise
            fallbacks = _fallback_base_urls(fallback_base_urls)
            if not fallbacks:
                raise
            # SPOF failover: the primary loopback SearXNG is down. Try owner-configured
            # secondary instances. These are EXTERNAL endpoints, so they go through the
            # SSRF-guarded client + validate_url (a fallback misconfigured to a private/
            # metadata IP is blocked). The loopback primary keeps its plain,
            # destination-fixed internal client - the trust boundary is unchanged.
            # Per call, not shared: concurrent sub-queries would race a shared lazy client.
            fb_client = fallback_client or build_safe_async_client(
                timeout=httpx.Timeout(_TIMEOUT, connect=_CONNECT_TIMEOUT)
            )
            try:
                for fb in fallbacks:
                    try:
                        validate_url(fb)
                        results = await _search_backend(
                            sub_params["q"], count, sub_params, fb, fb_client, retries,
                            auto_engines=auto_engines,
                        )
                    except (SearchError, SSRFError):
                        continue
                    record_stage("search.backend_failover")
                    logger.warning("search: primary backend down; failed over to %s", fb)
                    return results, fb
            finally:
                if fallback_client is None:
                    await fb_client.aclose()
            raise

    try:
        if len(queries) > 1:
            runs = await asyncio.gather(
                *(_one({**params, "q": _site_query(x, include_domains)}) for x in queries),
                return_exceptions=True,
            )
            ok = [r for r in runs if not isinstance(r, BaseException)]
            if not ok:
                raise runs[0]
            results = _rrf_merge([r[0] for r in ok])
            backend = next((b for _, b in ok if b != base_url), base_url)
        else:
            results, backend = await _one(params)
    finally:
        if owns_client:
            await client.aclose()
    degraded = backend != base_url
    degraded_reason: str | None = "backend_failover" if degraded else None

    # Post-filter by domain BEFORE rerank/truncation. An include filter that removes
    # everything is a legitimate no_results (the backend had hits; none on the allowlist).
    if include_domains or exclude_domains:
        results = _filter_domains(results, include_domains, exclude_domains)
        if not results:
            raise SearchError(
                "no_results",
                f"no results for query {q!r} within domain filters",
            )

    # Recency intent: news category or an explicit time_range -> boost fresh results.
    recency = category == "news" or bool(time_range)

    # Deterministic relevance rerank + dedup decides what makes the top-`count`.
    # ARGUS_SEMANTIC_RERANK: 'auto' (default/unset) -> hybrid iff the local embedding stack is
    # available (A/B-validated +14.3% nDCG@5, +27.3% on conceptual queries); 'on'/'off' force it.
    # Ops kill-switch + in-prod A/B lever; None ('auto') preserves the existing auto behavior.
    _sr = {"on": True, "off": False}.get(os.getenv("ARGUS_SEMANTIC_RERANK", "auto").strip().lower())
    # Off the event loop: the semantic blend embeds every result (CPU-bound).
    results = (await asyncio.to_thread(
        rerank, q, results, recency=recency, semantic_rerank=_sr
    ))[:count]

    # Relevance guard: rerank keeps >= _MIN_KEEP results even when the backend returned ONLY
    # off-topic pages (SearXNG engine-suspension: all quality engines CAPTCHA on a datacenter IP
    # -> the sole surviving engine, throttled, returns generic filler that SearXNG parses as
    # results - e.g. AOL/grammar pages for a Hermes query). If FEWER THAN HALF the returned
    # results share a query token (title or snippet) with the query, the response is
    # untrustworthy: flag it degraded + reason so callers (research / the agent) never silently
    # treat junk as good results. Deterministic; majority-relevant sets are untouched.
    # Flag when MOST results are off-topic. A single incidental/generic token match must
    # not mask a garbage set: a throttled sole-engine can return filler that happens to
    # share one word with the query. Majority rule catches that while leaving on-topic sets.
    low_relevance = _is_low_relevance(q, results)
    if low_relevance:
        degraded = True
        record_stage("search.low_relevance")
        logger.info("search[%r]: low-relevance result set flagged degraded", q)
        if degraded_reason is None:
            degraded_reason = "low_relevance"

    # If the result set is garbage, try one deterministic rescue: a general pool goes to the
    # routed category, and a category pool goes to the general fan-out (category indexes
    # such as mdn and docker hub answer any query with filler; production 2026-11-23). This
    # only applies when the caller did not explicitly choose engines/domains; manual
    # constraints are respected exactly.
    if (
        low_relevance
        and engines is None
        and not include_domains
        and not exclude_domains
    ):
        # videos is never rescued to web pages: a weak video set is still the right kind.
        routed = (classify(q)["route"] if categories == "general"
                  else "general" if categories in {"science", "it", "news"} else None)
        if routed != categories and routed in {"science", "it", "news", "general"}:
            to_general = routed == "general"
            rescue_params = dict(params)
            rescue_params["categories"] = routed
            rescue_params.pop("engines", None)
            rescue_client = None
            try:
                if owns_client:
                    if backend == base_url:
                        rescue_client = httpx.AsyncClient(
                            timeout=httpx.Timeout(_TIMEOUT, connect=_CONNECT_TIMEOUT)
                        )
                    else:
                        validate_url(backend)
                        rescue_client = build_safe_async_client(
                            timeout=httpx.Timeout(_TIMEOUT, connect=_CONNECT_TIMEOUT)
                        )
                    rescue_results = await _search_backend(
                        q, count, rescue_params, backend, rescue_client, retries,
                        auto_engines=to_general,
                    )
                else:
                    rescue_results = await _search_backend(
                        q, count, rescue_params, backend, client, retries,
                        auto_engines=to_general,
                    )
                rescue_ranked = (await asyncio.to_thread(
                    rerank, q, rescue_results, recency=recency or routed == "news",
                    semantic_rerank=_sr,
                ))[:count]
                if not _is_low_relevance(q, rescue_ranked):
                    results = rescue_ranked
                    if degraded_reason == "low_relevance":
                        degraded, degraded_reason = False, None
                    rescued_category = routed
            except SearchError:
                pass
            finally:
                if rescue_client is not None:
                    await rescue_client.aclose()

    for r in results:  # strip the transient hybrid-rerank flag from the payload
        r.pop("_sem_relevant", None)
        r.pop("_sem_score", None)

    engines_used = sorted({r["engine"] for r in results if r["engine"]})
    return {
        "query": query,
        "results": results,
        "count": len(results),
        "engines_used": engines_used,
        "backend": backend,
        "degraded": degraded,
        "degraded_reason": degraded_reason,
        "rescued_category": rescued_category,
    }
