#!/usr/bin/env python3
"""
update_card.py — render card.svg from card.template.svg with live GitHub stats.

card.template.svg holds the {{PLACEHOLDER}} tokens and is never overwritten;
card.svg is regenerated from it on every run. Standard library only.

Env: GITHUB_TOKEN (required), GITHUB_USERNAME (required)
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from xml.sax.saxutils import escape

TOKEN = os.environ["GITHUB_TOKEN"]
USERNAME = os.environ["GITHUB_USERNAME"]
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "profile-card-updater",
}
API = "https://api.github.com"
ROOT = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(ROOT, "card.template.svg")
CARD_PATH = os.path.join(ROOT, "card.svg")
LOC_CACHE_PATH = os.path.join(ROOT, "loc_cache.json")

WEEKS_SHOWN = 12
TOP_LANGS = 5
EXCLUDED_LANGS = {"Jupyter Notebook"}  # notebook JSON/output dwarfs real code
FONT = "'JetBrains Mono', monospace"


# ── HTTP ──────────────────────────────────────────────────────────────────────

def request(url: str, payload: dict | None = None) -> tuple[int, object]:
    """Returns (status, parsed JSON or None). Retries transient failures."""
    data = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(4):
        req = urllib.request.Request(url, data=data, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read()
                return r.status, (json.loads(body) if body else None)
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 3:
                raise
        except urllib.error.URLError:
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def graphql(query: str, variables: dict) -> dict:
    _, data = request(f"{API}/graphql", {"query": query, "variables": variables})
    if data.get("errors"):
        raise RuntimeError(f"GraphQL error: {data['errors']}")
    return data["data"]


# ── Fetch ─────────────────────────────────────────────────────────────────────

QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    followers { totalCount }
    following { totalCount }
    contributionsCollection {
      totalCommitContributions
      contributionCalendar {
        weeks { contributionDays { contributionCount date } }
      }
    }
    repositories(first: 100, after: $cursor, ownerAffiliations: OWNER, privacy: PUBLIC) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        isFork
        stargazerCount
        languages(first: 20, orderBy: {field: SIZE, direction: DESC}) {
          edges { size node { name color } }
        }
      }
    }
  }
}
"""


def fetch_profile() -> dict:
    repos, cursor, user = [], None, None
    while True:
        user = graphql(QUERY, {"login": USERNAME, "cursor": cursor})["user"]
        page = user["repositories"]
        repos.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    langs: dict[str, dict] = {}
    for repo in repos:
        if repo["isFork"]:
            continue
        for edge in repo["languages"]["edges"]:
            if edge["node"]["name"] in EXCLUDED_LANGS:
                continue
            entry = langs.setdefault(
                edge["node"]["name"], {"bytes": 0, "color": edge["node"]["color"]}
            )
            entry["bytes"] += edge["size"]

    cc = user["contributionsCollection"]
    return {
        "repos": user["repositories"]["totalCount"],
        "stars": sum(r["stargazerCount"] for r in repos),
        "followers": user["followers"]["totalCount"],
        "following": user["following"]["totalCount"],
        "commits": cc["totalCommitContributions"],
        "weeks": cc["contributionCalendar"]["weeks"][-WEEKS_SHOWN:],
        "langs": langs,
        "own_repos": [r["name"] for r in repos if not r["isFork"]],
    }


def fetch_loc(repo_names: list[str]) -> tuple[int, int]:
    """Lines added/deleted by USERNAME across their repos (default branches).

    GitHub computes these stats lazily and answers 202 until they are ready,
    so poll; any repo still not ready falls back to its last cached value.
    """
    try:
        with open(LOC_CACHE_PATH, encoding="utf-8") as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {}

    result: dict[str, list[int]] = {}
    pending = list(repo_names)
    for attempt in range(8):
        still_pending = []
        for name in pending:
            try:
                status, stats = request(f"{API}/repos/{USERNAME}/{name}/stats/contributors")
            except urllib.error.HTTPError as e:
                print(f"  LOC: {name}: HTTP {e.code}, using cache", file=sys.stderr)
                continue
            if status == 202:
                still_pending.append(name)
            elif status == 204 or not stats:
                result[name] = [0, 0]  # empty repo
            else:
                added = deleted = 0
                for c in stats:
                    if ((c.get("author") or {}).get("login") or "").lower() == USERNAME.lower():
                        added = sum(w["a"] for w in c["weeks"])
                        deleted = sum(w["d"] for w in c["weeks"])
                result[name] = [added, deleted]
        pending = still_pending
        if not pending:
            break
        time.sleep(5)
    if pending:
        print(f"  LOC: stats not ready for {pending}, using cache", file=sys.stderr)

    # Drop repos that no longer exist; keep cached values for ones that failed.
    merged = {n: result.get(n, cache.get(n, [0, 0])) for n in repo_names}
    with open(LOC_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2, sort_keys=True)
        f.write("\n")
    return sum(v[0] for v in merged.values()), sum(v[1] for v in merged.values())


# ── SVG builders ──────────────────────────────────────────────────────────────

CONTRIBUTION_COLORS = [(0, "#161b22"), (1, "#0e4429"), (4, "#006d32"), (10, "#26a641"), (20, "#39d353")]


def contribution_color(count: int) -> str:
    return [c for threshold, c in CONTRIBUTION_COLORS if count >= threshold][-1]


def build_contribution_grid(weeks: list) -> str:
    cell, step, x0, y0 = 10, 12, 408, 202
    rects = []
    for wi, week in enumerate(weeks):
        for day in week["contributionDays"]:
            count = day["contributionCount"]
            # Position by weekday so a partial first/last week stays aligned.
            di = (datetime.strptime(day["date"], "%Y-%m-%d").weekday() + 1) % 7
            rects.append(
                f'  <rect x="{x0 + wi * step}" y="{y0 + di * step}" width="{cell}" height="{cell}" '
                f'rx="2" ry="2" fill="{contribution_color(count)}">'
                f'<title>{count} contributions on {day["date"]}</title></rect>'
            )
    return "\n".join(rects)


def build_languages(langs: dict[str, dict]) -> str:
    """Stacked bar (clipped to rounded corners by #langClip) plus legend."""
    bar_x, bar_y, bar_w, bar_h = 408, 322, 372, 12
    total = sum(v["bytes"] for v in langs.values())
    if not total:
        return (f'  <text x="{bar_x}" y="{bar_y + 10}" fill="#8b949e" font-size="10" '
                f'font-family="{FONT}">No language data</text>')

    ranked = sorted(langs.items(), key=lambda kv: kv[1]["bytes"], reverse=True)
    items = [(name, v["bytes"], v["color"] or "#8b949e") for name, v in ranked[:TOP_LANGS]]
    other = sum(v["bytes"] for _, v in ranked[TOP_LANGS:])
    if other:
        items.append(("Other", other, "#484f58"))

    parts = ['  <g clip-path="url(#langClip)">']
    acc = 0
    for name, size, color in items:
        start = round(acc / total * bar_w)
        acc += size
        end = max(round(acc / total * bar_w), start + 1)
        parts.append(
            f'    <rect x="{bar_x + start}" y="{bar_y}" width="{end - start}" '
            f'height="{bar_h}" fill="{color}"/>'
        )
    parts.append("  </g>")

    lx, ly = bar_x, bar_y + 22
    for name, size, color in items:
        pct = size / total * 100
        label = f"{name} {pct:.1f}%" if pct >= 0.1 else f"{name} <0.1%"
        width = 14 + len(label) * 6 + 12  # dot + text (10px mono ≈ 6px/char) + gap
        if lx > bar_x and lx + width - 12 > bar_x + bar_w:
            lx, ly = bar_x, ly + 16
        parts.append(
            f'  <circle cx="{lx + 5}" cy="{ly + 5}" r="4" fill="{color}"/>'
            f'<text x="{lx + 13}" y="{ly + 9}" fill="#8b949e" font-size="10" '
            f'font-family="{FONT}">{escape(label)}</text>'
        )
        lx += width
    return "\n".join(parts)


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    print(f"Fetching stats for: {USERNAME}")
    p = fetch_profile()
    loc_add, loc_del = fetch_loc(p["own_repos"])
    print(f"  Repos {p['repos']}, commits {p['commits']}, stars {p['stars']}, "
          f"followers {p['followers']}, following {p['following']}, LOC +{loc_add}/-{loc_del}")

    updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    replacements = {
        "{{REPOS}}": str(p["repos"]),
        "{{COMMITS}}": f"{p['commits']:,}",
        "{{STARS}}": str(p["stars"]),
        "{{FOLLOWERS}}": str(p["followers"]),
        "{{FOLLOWING}}": str(p["following"]),
        "{{LOC_ADDED}}": f"+{loc_add:,}",
        "{{LOC_DELETED}}": f"-{loc_del:,}",
        "{{CONTRIBUTION_GRID}}": build_contribution_grid(p["weeks"]),
        "{{LANGUAGES}}": build_languages(p["langs"]),
        "{{UPDATED_AT}}": updated_at,
    }

    with open(TEMPLATE_PATH, encoding="utf-8") as f:
        svg = f.read()
    for token, value in replacements.items():
        if token not in svg:
            sys.exit(f"error: {token} missing from card.template.svg")
        svg = svg.replace(token, value)
    with open(CARD_PATH, "w", encoding="utf-8") as f:
        f.write(svg)
    print(f"card.svg rendered at {updated_at}")


if __name__ == "__main__":
    main()
