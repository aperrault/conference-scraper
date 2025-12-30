#!/usr/bin/env python3

from __future__ import annotations

import argparse
import csv
import getpass
import os
import math
import re
import statistics
import sys
from dataclasses import dataclass
from itertools import islice
from typing import Any, Dict, Iterable, List, Optional, Tuple


@dataclass(frozen=True)
class PaperRow:
    title: str
    abstract: str
    authors: List[str]
    review_scores: List[float]
    link: str


def _prompt_credentials() -> Tuple[Optional[str], Optional[str]]:
    env_username = os.getenv("OPENREVIEW_USERNAME", "").strip()
    env_password = os.getenv("OPENREVIEW_PASSWORD", "")
    if env_username and env_password:
        return env_username, env_password

    username = input("OpenReview username/email (press Enter to skip login): ").strip()
    if not username:
        return None, None
    password = getpass.getpass("OpenReview password: ")
    return username, password


def _try_import_openreview():
    try:
        import openreview  # type: ignore

        return openreview
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            "Missing dependency 'openreview-py'. Install with: pip install -r requirements.txt"
        ) from exc


def _make_clients(openreview_mod, username: Optional[str], password: Optional[str]):
    """Return (api2_client, api1_client) where either can be None."""

    api2_client = None
    api1_client = None

    # API2 (preferred)
    try:
        api2_client = openreview_mod.api.OpenReviewClient(
            baseurl="https://api2.openreview.net",
            username=username,
            password=password,
        )
    except Exception:
        api2_client = None

    # API1 (fallback)
    try:
        api1_client = openreview_mod.Client(
            baseurl="https://api.openreview.net",
            username=username,
            password=password,
        )
    except Exception:
        api1_client = None

    if api2_client is None and api1_client is None:
        raise RuntimeError("Failed to create any OpenReview client (api2/api1).")

    return api2_client, api1_client


def _extract_numeric_rating(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        # Sometimes content fields are wrapped as {'value': '7: ...'}
        inner = value.get("value")
        return _extract_numeric_rating(inner)

    text = str(value).strip()
    if not text:
        return None

    # Common ICLR style: "7: Good paper, accept"
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:[:/]|$)", text)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None

    # Fallback: first number anywhere
    m2 = re.search(r"([0-9]+(?:\.[0-9]+)?)", text)
    if m2:
        try:
            return float(m2.group(1))
        except ValueError:
            return None

    return None


def _content_get(content: Dict[str, Any], key: str, default: Any = "") -> Any:
    if key not in content:
        return default
    val = content.get(key)
    if isinstance(val, dict) and "value" in val:
        return val.get("value", default)
    return val if val is not None else default


def _safe_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, dict) and "value" in value:
        return _safe_list(value.get("value"))
    # Some venues store authors as a string
    text = str(value).strip()
    if not text:
        return []
    return [text]


def _compute_stats(scores: List[float]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    if not scores:
        return None, None, None
    avg = sum(scores) / len(scores)
    mx = max(scores)
    if len(scores) == 1:
        std = 0.0
    else:
        # population stddev (more stable for our use-case)
        std = statistics.pstdev(scores)
    return avg, mx, std


def _get_all_submissions(api2_client, api1_client, group_id: str):
    """Return list of notes for submissions. Tries API2 first."""

    # API2: query by invitation (most reliable) with fallback names.
    api2_invitations = [
        f"{group_id}/-/Blind_Submission",
        f"{group_id}/-/Submission",
    ]

    if api2_client is not None:
        for inv in api2_invitations:
            try:
                notes = list(api2_client.get_all_notes(invitation=inv))
                if notes:
                    return notes
            except Exception:
                pass

        # Fallback: try content.venueid style queries if invitations differ.
        try:
            notes = list(api2_client.get_all_notes(content={"venueid": group_id}))
            if notes:
                return notes
        except Exception:
            pass

    # API1 fallback
    if api1_client is not None:
        for inv in api2_invitations:
            try:
                notes = list(api1_client.get_all_notes(invitation=inv))
                if notes:
                    return notes
            except Exception:
                pass

    raise RuntimeError(
        "Could not find submissions. Tried invitations: " + ", ".join(api2_invitations)
    )


def _get_all_official_reviews(api2_client, api1_client, group_id: str):
    """Return list of review notes. Tries API2 first."""

    invitations = [
        f"{group_id}/-/Official_Review",
        f"{group_id}/-/Review",
    ]

    if api2_client is not None:
        for inv in invitations:
            try:
                notes = list(api2_client.get_all_notes(invitation=inv))
                if notes:
                    return notes
            except Exception:
                pass

    if api1_client is not None:
        for inv in invitations:
            try:
                notes = list(api1_client.get_all_notes(invitation=inv))
                if notes:
                    return notes
            except Exception:
                pass

    # If no reviews are public yet, return empty list rather than error.
    return []


def _scores_by_forum_from_review_notes(reviews: Iterable[Any]) -> Dict[str, List[float]]:
    scores_by_forum: Dict[str, List[float]] = {}
    for review in reviews:
        forum = _note_forum(review)
        if not forum:
            continue
        content = _note_content(review)
        rating_val = _content_get(content, "rating", None)
        score = _extract_numeric_rating(rating_val)
        if score is None:
            continue
        scores_by_forum.setdefault(forum, []).append(score)
    return scores_by_forum


def _scores_by_forum_from_forums(api2_client, api1_client, forums: Iterable[str]) -> Dict[str, List[float]]:
    """Fallback path: fetch each forum thread and extract numeric `rating` values.

    Many venues (including ICLR 2026 at the moment) store reviews as per-paper replies
    with per-paper invitations, so there may be no single global Official_Review invitation.
    """

    scores_by_forum: Dict[str, List[float]] = {}
    for forum in forums:
        if not forum:
            continue

        notes: List[Any] = []
        if api2_client is not None:
            try:
                notes = list(api2_client.get_all_notes(forum=forum))
            except Exception:
                notes = []
        if not notes and api1_client is not None:
            try:
                notes = list(api1_client.get_all_notes(forum=forum))
            except Exception:
                notes = []

        if not notes:
            continue

        for n in notes:
            content = _note_content(n)
            rating_val = _content_get(content, "rating", None)
            score = _extract_numeric_rating(rating_val)
            if score is None:
                continue
            scores_by_forum.setdefault(forum, []).append(score)

    return scores_by_forum


def _note_content(note) -> Dict[str, Any]:
    # API2 Note has .content dict; API1 note too.
    content = getattr(note, "content", None)
    if isinstance(content, dict):
        return content
    return {}


def _note_forum(note) -> Optional[str]:
    forum = getattr(note, "forum", None)
    if isinstance(forum, str) and forum:
        return forum
    # Some replies use "forum" or "original"; keep simple.
    return None


def scrape(group_id: str) -> List[PaperRow]:
    openreview = _try_import_openreview()
    username, password = _prompt_credentials()
    api2_client, api1_client = _make_clients(openreview, username, password)

    submissions = _get_all_submissions(api2_client, api1_client, group_id)

    # Try the fast path first (global review invitation). If empty, fall back to
    # per-forum fetching (slower but correct for venues with per-paper invitations).
    reviews = _get_all_official_reviews(api2_client, api1_client, group_id)
    scores_by_forum = _scores_by_forum_from_review_notes(reviews)
    if not scores_by_forum:
        forums = [str(_note_forum(n) or getattr(n, "id", "")) for n in submissions]
        scores_by_forum = _scores_by_forum_from_forums(api2_client, api1_client, forums)

    rows: List[PaperRow] = []
    for note in submissions:
        content = _note_content(note)
        title = str(_content_get(content, "title", "")).strip()
        abstract = str(_content_get(content, "abstract", "")).strip()
        authors = _safe_list(_content_get(content, "authors", []))

        forum = _note_forum(note) or getattr(note, "id", None)
        review_scores = scores_by_forum.get(str(forum), []) if forum else []

        link = ""
        if forum:
            link = f"https://openreview.net/forum?id={forum}"

        rows.append(
            PaperRow(
                title=title,
                abstract=abstract,
                authors=authors,
                review_scores=review_scores,
                link=link,
            )
        )

    return rows


def scrape_limited(group_id: str, *, max_papers: Optional[int], max_reviews: Optional[int], no_login: bool) -> List[PaperRow]:
    openreview = _try_import_openreview()

    if no_login:
        username, password = None, None
    else:
        username, password = _prompt_credentials()

    api2_client, api1_client = _make_clients(openreview, username, password)

    submissions_iter = iter(_get_all_submissions(api2_client, api1_client, group_id))

    submissions = list(islice(submissions_iter, max_papers)) if max_papers else list(submissions_iter)

    reviews_iter = iter(_get_all_official_reviews(api2_client, api1_client, group_id))
    reviews = list(islice(reviews_iter, max_reviews)) if max_reviews else list(reviews_iter)

    scores_by_forum = _scores_by_forum_from_review_notes(reviews)
    if not scores_by_forum:
        forums = [str(_note_forum(n) or getattr(n, "id", "")) for n in submissions]
        scores_by_forum = _scores_by_forum_from_forums(api2_client, api1_client, forums)

    rows: List[PaperRow] = []
    for note in submissions:
        content = _note_content(note)
        title = str(_content_get(content, "title", "")).strip()
        abstract = str(_content_get(content, "abstract", "")).strip()
        authors = _safe_list(_content_get(content, "authors", []))

        forum = _note_forum(note) or getattr(note, "id", None)
        review_scores = scores_by_forum.get(str(forum), []) if forum else []

        link = ""
        if forum:
            link = f"https://openreview.net/forum?id={forum}"

        rows.append(
            PaperRow(
                title=title,
                abstract=abstract,
                authors=authors,
                review_scores=review_scores,
                link=link,
            )
        )

    return rows


def write_csv(rows: List[PaperRow], out_path: str) -> None:
    fieldnames = [
        "title",
        "abstract",
        "authors",
        "link",
        "review_scores",
        "review_avg",
        "review_max",
        "review_std",
    ]

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()

        for row in rows:
            avg, mx, std = _compute_stats(row.review_scores)
            writer.writerow(
                {
                    "title": row.title,
                    "abstract": row.abstract,
                    "authors": "; ".join(row.authors),
                    "link": row.link,
                    "review_scores": "; ".join(
                        str(int(s)) if float(s).is_integer() else str(s) for s in row.review_scores
                    ),
                    "review_avg": "" if avg is None else avg,
                    "review_max": "" if mx is None else mx,
                    "review_std": "" if std is None else std,
                }
            )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Scrape OpenReview conference submissions + reviews")
    parser.add_argument(
        "--group-id",
        default="ICLR.cc/2026/Conference",
        help="OpenReview venue/group id (default: ICLR.cc/2026/Conference)",
    )
    parser.add_argument(
        "--out",
        default="iclr2026.csv",
        help="Output CSV path (default: iclr2026.csv)",
    )
    parser.add_argument(
        "--max-papers",
        type=int,
        default=None,
        help="For quick testing: only process the first N submissions (default: no limit)",
    )
    parser.add_argument(
        "--max-reviews",
        type=int,
        default=None,
        help="For quick testing: only process the first N review notes (default: no limit)",
    )
    parser.add_argument(
        "--no-login",
        action="store_true",
        help="Skip login prompt (public data only); useful for non-interactive runs",
    )

    args = parser.parse_args(argv)

    if args.max_papers or args.max_reviews or args.no_login:
        rows = scrape_limited(
            args.group_id,
            max_papers=args.max_papers,
            max_reviews=args.max_reviews,
            no_login=args.no_login,
        )
    else:
        rows = scrape(args.group_id)
    write_csv(rows, args.out)
    print(f"Wrote {len(rows)} rows -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
