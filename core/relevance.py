"""LLM-based relevance scoring.

Sends each new posting plus the researcher's profile to Claude Haiku and
gets back a 1-5 fit score with a one-line rationale. Haiku is plenty smart
for this task and costs roughly 5-15 cents per weekly run.

Postings scoring below MIN_SCORE_TO_INCLUDE are dropped from the digest.

Session #5 changes:
  - Calibration rules in the prompt: field fit comes first; a preferred
    institution or location can't lift a wrong-field posting; missing
    institution/location is missing data, not a negative.
  - DETAIL PASS: listing pages (Euraxess especially) only give a title and
    a sentence or two. After the first pass, every posting that scored
    >= DETAIL_PASS_MIN_SCORE has its own page fetched, and is re-scored on
    the full ad text. If the fetch fails, the first score stands.
  - Total-failure guard: if EVERY scoring call fails (e.g. a bad API key),
    raise instead of returning, so the run stops before main.py can mark
    the postings as seen.

Session #6 fix (2026-12-07):
  - Removed temperature=0. The anthropic Python SDK dropped the
    `temperature` argument from version 1.0 onward, so on a fresh install
    (GitHub Actions) every call failed with "unexpected keyword argument
    'temperature'". The call below uses only arguments that both the old
    0.x SDK and the current 2.x SDK accept.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Iterable

import anthropic
import requests
from bs4 import BeautifulSoup

from .models import Posting


logger = logging.getLogger(__name__)

MODEL = "claude-haiku-4-5"
MIN_SCORE_TO_INCLUDE = 3

# Detail pass settings
DETAIL_PASS_MIN_SCORE = 2      # re-score postings that scored at least this
DETAIL_PASS_MAX = 40           # safety cap on detail fetches per run
DETAIL_TEXT_MAX_CHARS = 6000   # how much of the ad text to send the LLM
DETAIL_TIMEOUT = 20            # seconds per detail-page fetch

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)


SYSTEM_PROMPT = """You are an academic job-fit evaluator. You are given:

1. A researcher's profile (CV summary, research interests, career stage, preferences).
2. A single job posting.

Your job: rate how well the posting fits the researcher on a 1-5 scale, and
give a one-line rationale (<=20 words).

Scale:
  5 = excellent fit (clearly in their field, right career stage, no obvious blockers)
  4 = strong fit (mostly aligned, maybe one mismatch)
  3 = possible fit (adjacent field or area, worth a look)
  2 = weak fit (some overlap, but probably not their thing)
  1 = no fit (different field, wrong stage, or excluded by their preferences)

Rules, applied in this order:

A. FIELD FIRST. Decide the score mainly on whether the posting's field or
   department matches the profile's primary or adjacent fields. Judge the
   field from what the posting actually says, not from the school's name
   alone (e.g. a public-policy or public-administration post is not
   geography or area studies just because it is at a famous school).
B. If the posting does not state its field or department at all, score at
   most 3, and say in the rationale that the field is unstated.
C. CAREER STAGE. Apply the profile's career-stage rules exactly as written.
   Postdocs, PhD positions, adjunct/sessional and pure administration are 1.
   Do not invent stricter rules than the profile states.
D. PREFERENCES ADJUST, THEY DON'T DECIDE. A named-preference university or
   a preferred location can raise a score by at most one step. They can
   never lift a wrong-field posting above 2.
E. MISSING DATA IS NOT A NEGATIVE. If institution or location is
   "(unknown)" or "unknown", treat it as missing information: do not lower
   the score for it, and do not guess it.
F. Do not claim facts the posting doesn't state (e.g. "tenure-track") in
   the rationale.

Be honest. Most postings will be 1-2. A 5 should be rare.

Reply with ONLY a JSON object, no other text:
{"score": <int 1-5>, "rationale": "<one-line reason>"}
"""


def _build_user_message(profile: str, posting: Posting, detail_text: str | None = None) -> str:
    if detail_text:
        desc_block = (
            f"Description (short listing text): {posting.description or '(none)'}\n"
            f"Full ad text (from the posting's own page):\n{detail_text}\n"
        )
    else:
        desc_block = f"Description: {posting.description or '(no description)'}\n"
    return (
        f"=== RESEARCHER PROFILE ===\n{profile}\n\n"
        f"=== JOB POSTING ===\n"
        f"Title: {posting.title}\n"
        f"Institution: {posting.institution}\n"
        f"Location: {posting.location or 'unknown'}\n"
        f"Source: {posting.source}\n"
        f"{desc_block}"
        f"URL: {posting.url}\n"
    )


def _parse_response(text: str) -> tuple[int, str]:
    """Parse Claude's JSON response, with a fallback for stray prose."""
    # Strip code fences if Claude wrapped the JSON
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.MULTILINE)
    try:
        data = json.loads(text)
        score = int(data["score"])
        rationale = str(data["rationale"]).strip()
        if not 1 <= score <= 5:
            raise ValueError(f"score out of range: {score}")
        return score, rationale
    except (json.JSONDecodeError, KeyError, ValueError, TypeError) as e:
        logger.warning("Failed to parse relevance response: %s | text=%r", e, text)
        # Conservative fallback: score 2 so it's logged but not surfaced
        return 2, f"(parse error: {e})"


def _ask_claude(client, profile: str, posting: Posting, detail_text: str | None = None) -> tuple[int, str]:
    """One scoring call. Raises on API failure (caller decides what to do)."""
    resp = client.messages.create(
        model=MODEL,
        max_tokens=200,
        system=SYSTEM_PROMPT,
        messages=[{
            "role": "user",
            "content": _build_user_message(profile, posting, detail_text),
        }],
    )
    # resp.content is a list of content blocks; join the text ones
    text = "".join(
        block.text for block in resp.content if getattr(block, "type", None) == "text"
    )
    return _parse_response(text)


def _fetch_detail_text(url: str) -> str | None:
    """Fetch a posting's own page and return its main text, or None.

    Generic on purpose (works for Euraxess, jobs.uzh.ch, Basel, etc.):
    prefer <main>, then <article>, then <body>; drop scripts, styles and
    navigation. Non-HTML responses (PDFs) return None.
    """
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.7,de;q=0.5,fr;q=0.5",
            },
            timeout=DETAIL_TIMEOUT,
        )
        resp.raise_for_status()
    except Exception as e:
        logger.info("Detail fetch failed for %s: %s", url, e)
        return None

    ctype = resp.headers.get("Content-Type", "")
    if "html" not in ctype.lower():
        return None

    soup = BeautifulSoup(resp.text, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "form"]):
        tag.decompose()
    root = soup.find("main") or soup.find("article") or soup.body
    if root is None:
        return None
    text = re.sub(r"\s+", " ", root.get_text(" ", strip=True)).strip()
    if len(text) < 200:  # too little to be a real ad (JS-only page, error page)
        return None
    return text[:DETAIL_TEXT_MAX_CHARS]


def score_postings(
    postings: Iterable[Posting],
    profile_path: Path,
    client: anthropic.Anthropic | None = None,
) -> list[Posting]:
    """Score each posting in place. Returns postings sorted by fit_score desc,
    filtered to those at or above MIN_SCORE_TO_INCLUDE.
    """
    postings = list(postings)
    if not postings:
        return []

    profile = Path(profile_path).read_text(encoding="utf-8")
    client = client or anthropic.Anthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY")
    )

    # ---- Pass 1: score on the listing text ----
    failures = 0
    last_error: Exception | None = None
    for p in postings:
        try:
            p.fit_score, p.fit_rationale = _ask_claude(client, profile, p)
        except Exception as e:
            failures += 1
            last_error = e
            logger.error("Relevance API call failed for %s: %s", p.title, e)
            p.fit_score = 2
            p.fit_rationale = f"(scoring failed: {e})"

    # ---- Total-failure guard ----
    # If nothing could be scored (bad key, API down, SDK mismatch), stop the
    # run here so main.py never reaches the step that marks these postings
    # as seen.
    if failures == len(postings):
        raise RuntimeError(
            f"All {failures} relevance scoring calls failed "
            f"(last error: {last_error}). Stopping so postings are NOT "
            f"marked as seen. Check ANTHROPIC_API_KEY and the anthropic "
            f"package version."
        )
    if failures:
        logger.warning("%d of %d scoring calls failed", failures, len(postings))

    # ---- Pass 2: re-score promising postings on their full ad text ----
    candidates = [
        p for p in postings
        if (p.fit_score or 0) >= DETAIL_PASS_MIN_SCORE
        and not (p.fit_rationale or "").startswith("(scoring failed")
    ]
    candidates.sort(key=lambda p: p.fit_score or 0, reverse=True)
    candidates = candidates[:DETAIL_PASS_MAX]

    rescored = 0
    for p in candidates:
        detail = _fetch_detail_text(p.url)
        if not detail:
            continue
        try:
            new_score, new_rationale = _ask_claude(client, profile, p, detail)
        except Exception as e:
            logger.warning("Detail re-score failed for %s: %s (keeping first score)", p.title, e)
            continue
        if new_score != p.fit_score:
            logger.info("Detail pass: %s  %d -> %d", p.title[:60], p.fit_score, new_score)
        p.fit_score, p.fit_rationale = new_score, new_rationale
        rescored += 1
    logger.info("Detail pass: re-scored %d of %d candidates", rescored, len(candidates))

    # Filter and sort
    kept = [p for p in postings if (p.fit_score or 0) >= MIN_SCORE_TO_INCLUDE]
    kept.sort(key=lambda p: p.fit_score or 0, reverse=True)
    return kept
