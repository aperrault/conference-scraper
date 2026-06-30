# conference-scraper

Scrape OpenReview (ICLR 2026 by default) into a CSV with:
- Title
- Abstract
- Authors
- Link
- Decision (if present)
- Review scores (rating) + avg/max/std

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
python scrape_conference.py --group-id ICLR.cc/2026/Conference --out iclr2026.csv
```

The script prompts for your OpenReview username and password to authenticate (helps with rate limits). You can press Enter at the username prompt to run without logging in (public data only).

### Quick test run (recommended first)

ICLR is large; to verify everything works without waiting on the full scrape:

```bash
python scrape_conference.py --no-login --max-papers 25 --max-reviews 300 --out iclr2026_sample.csv
```

### Non-interactive login

If you prefer not to type credentials into the prompt, you can set:

```bash
export OPENREVIEW_USERNAME="you@example.com"
export OPENREVIEW_PASSWORD="your_password"
python scrape_conference.py --out iclr2026.csv
```

## Notes
- Review score is extracted from the review `rating` field when present (e.g. `"7: Good paper, accept"` -> `7`).
