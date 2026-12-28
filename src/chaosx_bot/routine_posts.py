"""Autonomous routine posts: weekly dev digest and release announcements.

These are the first ChaosX posts that go out on their own, so the module is built
around a few hard rules:

- **Kill switch per post type.** Each post type is a named automation entry, so
  ``/admin automation disable routine_dev_digest`` stops it immediately.
- **One post per period.** The ``routine_posts`` table stores a period key per post
  type; restarts, ticks and catch-up runs cannot double-post.
- **Catch-up, not drop.** A weekly post whose slot passed while the bot was down
  fires on the next tick, but never twice in the same ISO week.
- **No pings, ever.** Builders emit plain text and every post is sanitized: model
  output cannot smuggle an ``@everyone``/``@here``/role mention into a channel.
- **Real signals only.** Git history of the live mod checkout, ``descriptor.mod``
  version, ``gh`` issue/release data, and counts from the bot's own DB. If a signal
  is unavailable it is reported as unavailable, never invented.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .formatting import fix_duplicate_emoji
from .projects import release_projects

# --------------------------------------------------------------------------------------
# Post types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RoutinePostSpec:
    """One autonomous post type."""

    name: str  # automation name; also the /admin automation handle
    label: str
    description: str
    kind: str  # "weekly" | "release" | "interval" (anything not weekly polls every interval_hours)
    weekday: int = 0  # 0 = Monday (for weekly posts)
    hour_utc: int = 12  # slot hour in UTC
    interval_hours: int = 6  # how often to look for new signal (release posts)
    channel_setting: str = "routine_posts_channel_id"
    delivery: str = "channel"  # "channel" | "owner_dm" | "reporter_dm"


DEV_DIGEST = RoutinePostSpec(
    name="routine_dev_digest",
    label="Weekly dev digest",
    description=(
        "Weekly dev/community digest built from the live mod repo (commits, catalog changes, "
        "version), GitHub issue activity, and server Q&A stats. Posts once a week."
    ),
    kind="weekly",
    weekday=0,
    hour_utc=12,
)

RELEASE_POSTS = RoutinePostSpec(
    name="routine_release_posts",
    label="Release announcements",
    description=(
        "Posts a short announcement when the mod version changes in descriptor.mod (or a GitHub "
        "release/tag appears). First run records the current version as the baseline and stays quiet."
    ),
    kind="release",
    interval_hours=6,
    channel_setting="routine_release_channel_id",
)

SERVER_INTEL = RoutinePostSpec(
    name="routine_server_intel",
    label="Weekly server intel digest",
    description=(
        "Private weekly briefing to Hoops: what people asked, where ChaosX could not help, "
        "activity, moderation, and his own admin actions. Delivered by DM."
    ),
    kind="weekly",
    weekday=6,  # Sunday
    hour_utc=18,
    channel_setting="owner_dm",
    delivery="owner_dm",
)

TOOL_RELEASES = RoutinePostSpec(
    name="routine_tool_releases",
    label="Tool release announcements",
    description=(
        "Posts a short announcement in #updates when one of the modding tools (Agentic Setup, Agent Tools, Live "
        "Tools, Script Extender, Blender Tools, Engine Accelerator, hoi4-imagegen, ComfyUI portraits, Agentic "
        "HOI4 Modding) publishes a new GitHub release. First run records the current releases as the baseline "
        "and stays quiet."
    ),
    kind="release",
    interval_hours=3,
    channel_setting="routine_release_channel_id",
)

REPO_COVERAGE = RoutinePostSpec(
    name="routine_repo_coverage",
    label="Unregistered repository check",
    description=(
        "Daily private check: compares Hoops' public, non-archived repositories under hoopsmc with the bot's "
        "registries (commit feed, release announcements, /issue routes, official links). A repository no list "
        "covers is named to him by DM once, with its link; nothing is ever posted publicly."
    ),
    kind="interval",
    interval_hours=24,
    channel_setting="owner_dm",
    delivery="owner_dm",
)

ISSUE_FOLLOWUP = RoutinePostSpec(
    name="routine_issue_followup",
    label="Issue follow-up DMs",
    description=(
        "Checks the GitHub issues filed from Discord every few hours and DMs the reporter once when one is closed "
        "as completed. Never posts in a channel; skipped silently when the member's DMs are closed."
    ),
    kind="interval",
    interval_hours=3,
    channel_setting="reporter_dm",
    delivery="reporter_dm",
)

ROUTINE_POSTS: tuple[RoutinePostSpec, ...] = (
    DEV_DIGEST,
    RELEASE_POSTS,
    TOOL_RELEASES,
    SERVER_INTEL,
    ISSUE_FOLLOWUP,
    REPO_COVERAGE,
)

DIGEST_WINDOW_DAYS = 7
MAX_NOTABLE_COMMITS = 12
MAX_PLAYTEST_NOTES = 4
MAX_ISSUE_TITLES = 8
MAX_POST_CHARS = 1800
# The digest is a community post, not a report: Hoops asked for a shorter one (2026-09-23).
DIGEST_MAX_CHARS = 900
# Directories that hold internal working material (audits, plans, agent tooling). Work there is real
# but it is not player-facing, so the digest neither counts nor describes it.
_INTERNAL_PREFIXES = ("docs/", ".agents/", ".qoder/", ".github/", ".vscode/", "tools/", "mod/")
# Changed-file paths -> the thing a player would recognise. First match wins.
_AREA_RULES: tuple[tuple[str, str], ...] = (
    ("gfx/interface/goals", "focus tree icons"),
    ("gfx/interface/decisions", "decision icons"),
    ("gfx/interface/formables", "formable nation art"),
    ("gfx/interface/ideas", "idea icons"),
    ("gfx/interface/technologies", "technology icons"),
    ("gfx/interface/counters", "counter art"),
    ("gfx/interface/chaos_meter", "the chaos meter"),
    ("gfx/interface/camp_repression", "camp repression art"),
    ("gfx/interface", "interface art"),
    ("gfx/flags", "flags"),
    ("gfx/achievements", "achievements"),
    ("gfx/models", "3D models"),
    ("gfx/entities", "3D models"),
    ("gfx/particles", "effects and particles"),
    ("gfx/event_pictures", "event pictures"),
    ("gfx/leaders", "leader portraits"),
    ("gfx/texticons", "text icons"),
    ("gfx/super_events", "super-event art"),
    ("gfx/loadingscreens", "loading screens"),
    ("gfx", "other art"),
    ("art/", "art"),
    ("audio/", "sound"),
    ("events/", "event content"),
    ("common/decisions/", "decisions"),
    ("common/focus_trees/", "focus trees"),
    ("common/national_focus/", "focus trees"),
    ("common/scripted_effects/", "game scripting"),
    ("common/scripted_triggers/", "game scripting"),
    ("common/script_constants/", "game scripting"),
    ("common/on_actions/", "game scripting"),
    ("common/scripted_localisation/", "game scripting"),
    ("common/ideas/", "national ideas"),
    ("common/dynamic_modifiers/", "national ideas"),
    ("common/characters/", "characters"),
    ("common/countries/", "countries"),
    ("common/units/", "units"),
    ("common/abilities/", "units"),
    ("common", "game rules"),
    ("localisation/", "text and tooltips"),
    ("history/", "starting setup"),
    ("sound/", "sound"),
    ("music/", "music"),
    ("map/", "map"),
    ("interface/", "interface files"),
    ("descriptor.mod", "mod metadata"),
)
# Commit subjects that describe internal record-keeping rather than a change to the mod itself.
_BOOKKEEPING_RE = re.compile(
    r"^(docs(\(|:)|doc |record |document |align |clarify |reconcile |guard |gate |link |keep |promote |"
    r"preserve |refresh |crosswalk |accept |audit |research |describe |rename |point the |fold the |"
    r"scope the |merge the |update$|wip$|cleanup$|typo)",
    re.IGNORECASE,
)
# Commits that only rename the project's own links, owner name or attribution — never a change to the mod.
# On the week of the GitHub owner rename they were the only commits on master, and the digest described them as
# "event content" and "art and portrait work" because their file names mention events and portraits (2026-12-28).
_LINK_RENAME_RE = re.compile(
    r"^(links? to the|use public developer name|rename (the )?github owner|update (the )?ko-?fi link|"
    r"update (the )?(public )?(links?|urls?|owner name)\b)",
    re.IGNORECASE,
)


# ZIN's work branches coordinate through the backup repo ("Join zin/… at <sha> for round 1") and save WIP points
# ("Save point: …"): neither is a change a player would notice.
_COORDINATION_RE = re.compile(r"^(join\s+\S+\s+at\s+\S+|save point\s*:)", re.IGNORECASE)


def _muted_subject(subject: str) -> bool:
    """True for bookkeeping, coordination or link/owner-rename subjects: not a change to the mod itself."""
    text = (subject or "").strip()
    return bool(text) and bool(
        _BOOKKEEPING_RE.match(text) or _LINK_RENAME_RE.match(text) or _COORDINATION_RE.match(text)
    )


# --------------------------------------------------------------------------------------
# Time / scheduling helpers (pure)
# --------------------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def weekly_period_key(now: datetime) -> str:
    iso = now.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def weekly_slot(spec: RoutinePostSpec, now: datetime) -> datetime:
    """The scheduled slot for ``now``'s ISO week (always <= 7 days in the past)."""
    start_of_week = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return start_of_week + timedelta(days=spec.weekday, hours=spec.hour_utc)


def is_weekly_due(spec: RoutinePostSpec, *, now: datetime, last_period_key: str | None) -> bool:
    """Due when this week's slot has passed and this week has no recorded post."""
    if weekly_period_key(now) == (last_period_key or ""):
        return False
    return now >= weekly_slot(spec, now)


def is_interval_due(spec: RoutinePostSpec, *, now: datetime, checked_at: str | None) -> bool:
    last = parse_iso(checked_at)
    if last is None:
        return True
    return now - last >= timedelta(hours=max(1, spec.interval_hours))


def plan_due_posts(
    specs: Iterable[RoutinePostSpec],
    *,
    now: datetime,
    states: dict[str, dict[str, Any]],
    enabled: dict[str, bool],
) -> list[RoutinePostSpec]:
    """Pure decision: which post types should run on this tick.

    ``states`` maps post name -> stored state row (period_key/checked_at/status/detail).
    Release posts are *always* returned when their poll interval is due; the caller
    then decides whether the version actually changed.
    """
    due: list[RoutinePostSpec] = []
    for spec in specs:
        if not enabled.get(spec.name, False):
            continue
        state = states.get(spec.name) or {}
        if spec.kind == "weekly":
            if is_weekly_due(spec, now=now, last_period_key=str(state.get("period_key") or "")):
                due.append(spec)
        else:
            if is_interval_due(spec, now=now, checked_at=str(state.get("checked_at") or "")):
                due.append(spec)
    return due


# --------------------------------------------------------------------------------------
# Text hygiene
# --------------------------------------------------------------------------------------

_MENTION_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here", re.IGNORECASE)


def sanitize_post(text: str, *, max_chars: int = MAX_POST_CHARS) -> str:
    """Strip pings from generated text and cap length (hooked to a line boundary)."""
    cleaned = _MENTION_RE.sub("", text or "").strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    # A heading emoji must not be repeated by the bullet right under it.
    cleaned = fix_duplicate_emoji(cleaned)
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[: max(0, max_chars - 1)]
    if "\n" in cut[-120:]:
        cut = cut[: cut.rfind("\n")]
    return cut.rstrip() + "…"


# --------------------------------------------------------------------------------------
# Signals
# --------------------------------------------------------------------------------------


async def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 90) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "", f"timeout after {timeout}s"
    return proc.returncode or 0, out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace")


def _git_window_args(
    *, since_days: int, since: datetime | None = None, until: datetime | None = None
) -> list[str]:
    """`--since/--until` as explicit ISO boundaries when given, else a rolling "N days ago"."""
    if since is None and until is None:
        return [f"--since={since_days} days ago"]
    args: list[str] = []
    if since is not None:
        args.append(f"--since={since.astimezone(timezone.utc).isoformat()}")
    if until is not None:
        args.append(f"--until={until.astimezone(timezone.utc).isoformat()}")
    return args


async def refresh_repo(repo: Path, *, timeout: int = 120) -> bool:
    """Fetch the tracked branches before reading history.

    The host checkout is shallow and only updates when someone fetches it. Without this the digest read a
    checkout whose HEAD was twelve days old and reported "no changes landed this week" while hundreds of
    commits had been pushed (Hoops, 2026-10-19). All branch heads are fetched too: work on a feature branch
    (``cr-phase1-foundation``) is part of the week even before it reaches master (Hoops, 2026-12-28).
    """
    code, _out, _err = await _run(
        ["git", "fetch", "--quiet", "origin", "+refs/heads/*:refs/remotes/origin/*"], cwd=repo, timeout=timeout
    )
    ok = code == 0
    # A second remote (e.g. "backup": chaos-redux-backup) carries the live-folder branches that never reach the
    # public repo; fetch its heads too and let the digest read them (Hoops, 2026-12-28).
    code, remotes, _ = await _run(["git", "remote"], cwd=repo)
    if code == 0:
        for remote in str(remotes or "").split():
            if not remote or remote == "origin":
                continue
            code, _out, _err = await _run(
                ["git", "fetch", "--quiet", remote, f"+refs/heads/*:refs/remotes/{remote}/*"],
                cwd=repo,
                timeout=max(timeout, 600),
            )
            ok = ok or code == 0
    return ok


async def preferred_revision(repo: Path) -> str:
    """The freshest revision available: the fetched remote branch, else HEAD."""
    code, out, _err = await _run(["git", "rev-parse", "--verify", "origin/master"], cwd=repo)
    return "origin/master" if code == 0 and out.strip() else "HEAD"


async def digest_revisions(
    repo: Path, *, since: datetime, until: datetime, base: str = "origin/master"
) -> list[str]:
    """Revisions the digest reads: the mainline plus every remote branch with commits inside the window.

    Hoops (2026-12-28): the week's real work (the 1.20.3 port, the 155-event catalog plan) sat on
    ``cr-phase1-foundation`` while master only had owner-link renames, so the digest reported a quiet week.
    """
    revs = [base]
    code, out, _ = await _run(["git", "for-each-ref", "--format=%(refname:short)", "refs/remotes"], cwd=repo)
    if code != 0:
        return revs
    for name in sorted(line.strip() for line in out.splitlines()):
        if not name or name in revs or "/" not in name or name.endswith("/HEAD"):
            continue
        code, log, _ = await _run(
            ["git", "log", name, *_git_window_args(since_days=0, since=since, until=until), "--oneline", "-1"],
            cwd=repo,
        )
        if code == 0 and log.strip():
            revs.append(name)
    return revs


def _rev_args(rev: str | Iterable[str]) -> list[str]:
    """One revision or a union of revisions (git log with several revs dedupes shared history)."""
    if isinstance(rev, str):
        return [rev]
    return [str(item) for item in rev if str(item)]


async def revision_commit_date(repo: Path, rev: str = "HEAD") -> datetime | None:
    code, out, _err = await _run(["git", "log", "-1", "--format=%cI", rev], cwd=repo)
    if code != 0 or not out.strip():
        return None
    try:
        return datetime.fromisoformat(out.strip())
    except ValueError:
        return None


async def git_commit_summary(
    repo: Path,
    *,
    since_days: int = DIGEST_WINDOW_DAYS,
    since: datetime | None = None,
    until: datetime | None = None,
    rev: str | Iterable[str] = "HEAD",
) -> dict[str, Any]:
    """Commit activity in the live mod checkout (real history, not a cache)."""
    code, out, err = await _run(
        ["git", "log", *_rev_args(rev), *_git_window_args(since_days=since_days, since=since, until=until),
         "--pretty=%h|%ad|%an|%s", "--date=short"],
        cwd=repo,
    )
    if code != 0:
        return {"available": False, "count": 0, "subjects": [], "authors": [], "error": (err or out)[:200]}
    rows = [line for line in out.splitlines() if line.strip()]
    subjects = [row.split("|", 3)[3].strip() for row in rows if row.count("|") >= 3]
    authors = sorted({row.split("|", 3)[2].strip() for row in rows if row.count("|") >= 3})
    content = [s for s in subjects if s and not _muted_subject(s)]
    notable = [s for s in content if s]
    # One bulk pass ("Restore historical eventN localisation wording" x39) used to fill every notable slot,
    # hiding the rest of the week's work. Keep the first of each subject shape, so the sample spans topics.
    seen_shapes: set[str] = set()
    diverse: list[str] = []
    for subject in notable:
        shape = re.sub(r"\d+", "N", subject.lower())
        if shape in seen_shapes:
            continue
        seen_shapes.add(shape)
        diverse.append(subject)
        if len(diverse) >= MAX_NOTABLE_COMMITS:
            break
    return {
        "available": True,
        "count": len(rows),
        "changes": len(content),
        "subjects": subjects,
        "notable": diverse or notable[:MAX_NOTABLE_COMMITS],
        "authors": authors,
        "latest": subjects[0] if subjects else "",
    }


_THEME_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("event content", re.compile(r"\bevents?\b|super[- ]event", re.I)),
    ("restoring older content", re.compile(r"restor", re.I)),
    ("scripting", re.compile(r"script|trigger|effect", re.I)),
    ("decisions", re.compile(r"decision", re.I)),
    ("AI behaviour", re.compile(r"\bai\b|ai_", re.I)),
    ("localisation and wording", re.compile(r"localis|loc\b|wording|tooltip|text", re.I)),
    ("interface and logs", re.compile(r"\bui\b|interface|event log", re.I)),
    ("art and portraits", re.compile(r"\bart\b|icon|portrait|picture|render", re.I)),
    ("bug fixes", re.compile(r"\bfix|bug", re.I)),
)


async def git_themes(
    repo: Path,
    *,
    since_days: int = DIGEST_WINDOW_DAYS,
    limit: int = 6,
    since: datetime | None = None,
    until: datetime | None = None,
    rev: str | Iterable[str] = "HEAD",
) -> list[dict[str, Any]]:
    """How many commits touch each theme.

    Areas say where files went; themes say what the work was about. Event work and art both produce large
    diffs, so the digest needs the subjects read as a whole, not a handful of samples.
    """
    code, out, _ = await _run(
        ["git", "log", *_rev_args(rev), *_git_window_args(since_days=since_days, since=since, until=until), "--pretty=%s"],
        cwd=repo,
    )
    if code != 0:
        return []
    subjects = [line for line in out.splitlines() if line.strip() and not _muted_subject(line)]
    counted: list[dict[str, Any]] = []
    for label, pattern in _THEME_RULES:
        n = sum(1 for s in subjects if pattern.search(s))
        if n:
            counted.append({"theme": label, "commits": n})
    counted.sort(key=lambda item: item["commits"], reverse=True)
    return counted[:limit]


def themes_facts_line(themes: list[dict[str, Any]]) -> str:
    if not themes:
        return "not available"
    return ", ".join(f"{t['theme']} ({t['commits']})" for t in themes)


def area_label(path: str) -> str | None:
    """Player-facing area for a changed file, or None when the path is internal working material."""
    cleaned = (path or "").strip().lstrip("/")
    if not cleaned or cleaned.startswith(_INTERNAL_PREFIXES):
        return None
    for prefix, label in _AREA_RULES:
        if cleaned.startswith(prefix):
            return label
    return "other content"


def size_band(weight: int, *, total: int | None = None) -> str:
    """Plain-language weight of an area, so the model can order emphasis without quoting statistics.

    With ``total`` (the sum of all area counts) the bands are shares of the whole week: a busy week with 1,000+
    commits across branches would otherwise label every area "took most of the week's work" (2026-12-28).
    """
    if total and total > 0:
        share = weight / total
        if share >= 0.45:
            return "took most of the week's work"
        if share >= 0.2:
            return "took a large share of the week"
        if share >= 0.1:
            return "saw solid work"
        if share >= 0.04:
            return "saw a few changes"
        return "was touched lightly"
    if weight >= 120:
        return "took most of the week's work"
    if weight >= 60:
        return "took a large share of the week"
    if weight >= 25:
        return "saw solid work"
    if weight >= 8:
        return "saw a few changes"
    return "was touched lightly"


async def git_change_areas(
    repo: Path,
    *,
    since_days: int = DIGEST_WINDOW_DAYS,
    limit: int = 8,
    since: datetime | None = None,
    until: datetime | None = None,
    rev: str | Iterable[str] = "HEAD",
) -> list[dict[str, Any]]:
    """Where the week's changes actually landed, biggest first.

    Commit subjects skew towards whatever the committer documented most (this project's log is full of
    internal audit commits naming one event), so the digest weights its story by changed files instead.
    """
    # --no-renames: rename detection diffs blob contents, which makes a blob:none partial clone (the ZIN backup
    # clone) lazily fetch hundreds of MB and take minutes; the area map only needs the paths.
    code, out, _ = await _run(
        ["git", "log", *_rev_args(rev), *_git_window_args(since_days=since_days, since=since, until=until), "--name-only",
         "--no-renames", "--pretty=format:@@%h|%s"],
        cwd=repo,
        timeout=300,
    )
    if code != 0:
        return []
    # Count COMMITS per area, not files. One bulk icon export touches thousands of .dds files and used to
    # dominate the digest, so a week of systems work was reported as "focus tree icons took the biggest slice"
    # (Hoops, 2026-10-19). A commit counts once per area however many files it carries.
    counts: dict[str, int] = {}
    seen_areas: set[str] = set()
    muted = False
    for line in out.splitlines():
        if line.startswith("@@"):
            _sha, _, subject = line[2:].partition("|")
            muted = _muted_subject(subject)
            seen_areas = set()
            continue
        if muted:
            continue
        label = area_label(line)
        if label and label not in seen_areas:
            seen_areas.add(label)
            counts[label] = counts.get(label, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[: max(1, limit)]
    total = sum(counts.values())
    return [
        {"area": label, "commits": commits, "band": size_band(commits, total=total)}
        for label, commits in ranked
    ]


def change_area_facts_line(areas: list[dict[str, Any]]) -> str:
    if not areas:
        return "change areas unavailable"
    return "; ".join(f"{row.get('area')} ({row.get('band')})" for row in areas)


async def git_files_touched(
    repo: Path,
    *,
    since_days: int = DIGEST_WINDOW_DAYS,
    prefix: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
    rev: str | Iterable[str] = "HEAD",
) -> int:
    args = ["git", "log", *_rev_args(rev), *_git_window_args(since_days=since_days, since=since, until=until), "--name-only",
            "--no-renames", "--pretty=format:"]
    if prefix:
        args += ["--", prefix]
    code, out, _ = await _run(args, cwd=repo)
    if code != 0:
        return 0
    return len({line.strip() for line in out.splitlines() if line.strip()})


async def git_commits_between(repo: Path, *, old_sha: str, new_sha: str = "HEAD") -> list[str]:
    if not old_sha:
        return []
    code, out, _ = await _run(["git", "log", f"{old_sha}..{new_sha}", "--pretty=%s", "--no-merges"], cwd=repo)
    if code != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


async def git_head_sha(repo: Path, *, rev: str = "HEAD") -> str:
    code, out, _ = await _run(["git", "rev-parse", "--short", rev], cwd=repo)
    return out.strip() if code == 0 else ""


async def descriptor_version(repo: Path) -> str:
    """Mod version from descriptor.mod (the real release signal for this project)."""
    path = repo / "descriptor.mod"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r'^\s*version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1).strip() if match else ""


async def github_issue_activity(
    repo_slug: str,
    *,
    since_days: int = DIGEST_WINDOW_DAYS,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[str, Any]:
    """Issues touched in the window, via the authenticated gh CLI (same path as /issue)."""
    since = (since or (utcnow() - timedelta(days=since_days))).strftime("%Y-%m-%d")
    search = f"updated:>={since}"
    if until is not None:
        search += f" updated:<{until.astimezone(timezone.utc).strftime('%Y-%m-%d')}"
    code, out, err = await _run(
        [
            "gh", "issue", "list", "--repo", repo_slug, "--state", "all",
            "--search", search, "--limit", str(MAX_ISSUE_TITLES * 3),
            "--json", "number,title,state,updatedAt",
        ]
    )
    if code != 0:
        return {"available": False, "opened": [], "closed": [], "error": (err or out)[:200]}
    try:
        items = json.loads(out or "[]")
    except json.JSONDecodeError:
        return {"available": False, "opened": [], "closed": [], "error": "unparseable gh output"}
    opened = [f"#{i['number']} {i['title']}" for i in items if str(i.get("state", "")).upper() == "OPEN"]
    closed = [f"#{i['number']} {i['title']}" for i in items if str(i.get("state", "")).upper() == "CLOSED"]
    open_total = 0
    code, out, _ = await _run(
        ["gh", "issue", "list", "--repo", repo_slug, "--state", "open", "--limit", "200", "--json", "number"]
    )
    if code == 0:
        try:
            open_total = len(json.loads(out or "[]"))
        except json.JSONDecodeError:
            open_total = 0
    return {
        "available": True,
        "opened": opened[:MAX_ISSUE_TITLES],
        "closed": closed[:MAX_ISSUE_TITLES],
        "opened_count": len(opened),
        "closed_count": len(closed),
        "open_total": open_total,
    }


async def github_latest_release(repo_slug: str) -> dict[str, Any] | None:
    """Latest published GitHub release, or None when the repo has none (it currently has none)."""
    code, out, _ = await _run(["gh", "api", f"repos/{repo_slug}/releases?per_page=1"])
    if code != 0:
        return None
    try:
        items = json.loads(out or "[]")
    except json.JSONDecodeError:
        return None
    if not items:
        return None
    release = items[0]
    return {
        "tag": str(release.get("tag_name") or ""),
        "name": str(release.get("name") or ""),
        "url": str(release.get("html_url") or ""),
        "published_at": str(release.get("published_at") or ""),
        "body": str(release.get("body") or "")[:1200],
    }


def tool_releases_facts_line(releases: Iterable[dict[str, Any]]) -> str:
    """Tool releases published in the window, grouped per tool (Hoops, 2026-12-28: the digest ignored them)."""
    grouped: dict[str, list[str]] = {}
    for row in releases or []:
        name = str(row.get("project") or row.get("key") or "").strip()
        tag = str(row.get("tag") or "").strip()
        if not name:
            continue
        grouped.setdefault(name, [])
        if tag and tag not in grouped[name]:
            grouped[name].append(tag)
    if not grouped:
        return "none published this week"
    return "; ".join(
        f"{name} ({', '.join(tags[:8])})" if tags else name for name, tags in grouped.items()
    )


async def github_tool_releases(
    *, since: datetime, until: datetime, projects: Iterable[Any] | None = None
) -> list[dict[str, Any]]:
    """Releases published inside the window for every tool that announces releases (real gh data only).

    One call per tool repository through the authenticated gh CLI (same path as the issue lookup); a repo that
    cannot be read is skipped rather than failing the whole list.
    """
    projects = list(projects) if projects is not None else list(release_projects())
    found: list[dict[str, Any]] = []
    for project in projects:
        code, out, _ = await _run(
            ["gh", "api", f"repos/{project.repo}/releases?per_page=30"], timeout=60
        )
        if code != 0:
            continue
        try:
            items = json.loads(out or "[]")
        except json.JSONDecodeError:
            continue
        if not isinstance(items, list):
            continue
        for release in items:
            if not isinstance(release, dict) or release.get("draft"):
                continue
            published = parse_iso(str(release.get("published_at") or ""))
            if published is None or not (since <= published < until):
                continue
            found.append(
                {
                    "key": project.key,
                    "project": project.name,
                    "tag": str(release.get("tag_name") or ""),
                    "name": str(release.get("name") or ""),
                    "url": str(release.get("html_url") or ""),
                    "published_at": published.isoformat(),
                }
            )
    found.sort(key=lambda row: row["published_at"])
    return found


# --------------------------------------------------------------------------------------
# Prompt + fallback builders (pure)
# --------------------------------------------------------------------------------------


def _bullet(lines: Iterable[str], limit: int = MAX_NOTABLE_COMMITS) -> str:
    out = [f"- {line}" for line in list(lines)[:limit] if line]
    return "\n".join(out) if out else "- (none)"


def playtest_observation(report_json: str | None) -> str:
    """The human observation text from a stored playtest report (skips empty/unreadable reports)."""
    raw = (report_json or "").strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("observation") or "").strip()


def playtest_facts_line(playtests: list[dict[str, Any]]) -> str:
    if not playtests:
        return "no playtest observations were recorded this week"
    lines: list[str] = []
    for row in playtests[:MAX_PLAYTEST_NOTES]:
        observation = str(row.get("observation") or "").strip()
        target = str(row.get("target") or "playtest").strip()
        if observation:
            lines.append(f"{target}: {observation[:200]}")
    return " | ".join(lines) if lines else f"{len(playtests)} playtest observations recorded"


def _capture_name(summary: str) -> str:
    """Note name from a `vault event-idea` / `vault suggestion` audit row (path -> stem)."""
    text = (summary or "").strip()
    if not text:
        return ""
    stem = text.rsplit("/", 1)[-1]
    if stem.endswith(".md"):
        stem = stem[:-3]
    return stem.strip()


def community_facts_line(captures: list[dict[str, Any]]) -> str:
    """Community ideas/suggestions written up through ChaosX this week.

    Sourced from the bot's own audit rows, so the count is exactly what members submitted and the bot
    wrote up. Vault file mtimes are never used — the vault syncs in bulk and rewrites them.
    """
    ideas: list[str] = []
    suggestions: list[str] = []
    for row in captures:
        name = _capture_name(str(row.get("summary") or ""))
        if not name:
            continue
        if str(row.get("command") or "") == "vault suggestion":
            suggestions.append(name)
        else:
            ideas.append(name)
    parts: list[str] = []
    if ideas:
        parts.append(f"{len(ideas)} event idea(s) written up: {', '.join(ideas[:3])}")
    if suggestions:
        parts.append(f"{len(suggestions)} suggestion(s) captured: {', '.join(suggestions[:3])}")
    return "; ".join(parts) if parts else "no member event ideas or suggestions were submitted this week"


def server_facts_line(server: dict[str, Any], *, include_online: bool = True) -> str:
    """Server-side facts, skipping zeros so a quiet week does not read as a wall of 0s.

    The member count comes from Discord (`GuildCounts`), never from the bot's `users` table: that table
    counts people who talked to the bot (36) and is not the server's size (69). When Discord did not
    answer, the count is left out entirely rather than replaced with a plausible-looking local number.
    """
    parts: list[str] = []
    if server.get("answers"):
        parts.append(f"{server['answers']} questions auto-answered by the bot")
    if server.get("qa_saved"):
        # "asked", not "answered": the model must not upgrade a question into a resolved answer.
        parts.append(f"{server['qa_saved']} questions asked in the server")
    if server.get("warnings"):
        parts.append(f"{server['warnings']} soft moderation warnings")
    if server.get("playtests"):
        parts.append(f"{server['playtests']} playtests logged")
    members = server.get("members")
    if members and str(server.get("members_source") or "discord") == "discord":
        online = server.get("online")
        label = f"{members} members in the server"
        # Public posts never name the online count: Hoops, 2026-09-23 - "the how many online information
        # will get outdated very quick so it shouldnt be included." The member count moves slowly; the
        # online count is stale within minutes.
        if include_online and isinstance(online, int) and online >= 0:
            label += f" ({online} online right now)"
        parts.append(label)
    return ", ".join(parts) if parts else "no tracked server activity in this window"


def issues_facts_line(issues: dict[str, Any]) -> str:
    if not issues.get("available"):
        return "GitHub issue data unavailable for this window"
    opened = issues.get("opened") or []
    closed = issues.get("closed") or []
    open_total = int(issues.get("open_total") or 0)
    if not opened and not closed:
        return f"no issue movement ({open_total} open)" if open_total else "no GitHub issue activity"
    parts: list[str] = []
    if opened:
        parts.append(f"{len(opened)} opened/touched ({', '.join(opened)})")
    if closed:
        parts.append(f"{len(closed)} closed ({', '.join(closed)})")
    if open_total:
        parts.append(f"{open_total} still open")
    return "; ".join(parts)


_ONLINE_RE = re.compile(
    r"(?P<pre>[,.\s]|\band\b|\bwith\b|\bwhile\b)*(?P<count>\d[\d,]*)\s*(?:members?|people|users)?\s*"
    r"online(?:\s+right\s+now)?(?P<post>[).,])?",
    re.IGNORECASE,
)


def strip_online_count(text: str) -> str:
    """Remove any "N online right now" figure from a public post.

    Belt-and-braces for Hoops' rule that the online count is too volatile for a weekly digest: the facts
    line no longer carries it and the prompt forbids it, and this catches the model adding it anyway.
    """
    lines_out: list[str] = []
    for line in str(text or "").splitlines():
        cleaned = _ONLINE_RE.sub("", line)
        # tidy what the removal leaves behind: stray brackets, doubled separators, dangling dashes
        if cleaned.count("(") != cleaned.count(")"):
            excess = cleaned.count("(") - cleaned.count(")")
            if excess > 0:
                cleaned = cleaned.replace("(", "", excess)
            else:
                cleaned = cleaned.replace(")", "", -excess)
        cleaned = re.sub(r"\(\s*\)", "", cleaned)
        cleaned = re.sub(r"\s+([,.!?;:])", r"\1", cleaned)
        cleaned = re.sub(r"([,;:])\s*(?=[,;:.!?])", "", cleaned)
        cleaned = re.sub(r"\s+-\s*-\s+", " - ", cleaned)
        cleaned = re.sub(r"\s+-\s+(?=[.,;:]|$)", "", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        lines_out.append(cleaned)
    return "\n".join(lines_out)


def iso_week_start(moment: datetime) -> datetime:
    """Monday 00:00 UTC of the week `moment` falls in."""
    moment = moment.astimezone(timezone.utc)
    start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return start - timedelta(days=start.weekday())


def iso_week_key(moment: datetime) -> str:
    """The ISO week key of `moment` (`2026-W38`), the same shape the routine-post guard stores."""
    iso = moment.astimezone(timezone.utc).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def last_complete_week(now: datetime | None = None) -> tuple[datetime, datetime]:
    """(start, end) of the last complete ISO week: Monday 00:00 to the next Monday 00:00, UTC.

    Hoops (2026-09-23) chose this over a rolling window so the post's dates, its ISO-week key and the
    Monday-noon schedule all describe the same week.
    """
    start = iso_week_start(now or utcnow()) - timedelta(days=7)
    return start, start + timedelta(days=7)


def digest_window_note(*, window_start: datetime, window_end: datetime) -> str:
    """The small-print line naming the dates a digest covers ("-# Covering Mon 14 – Sun 20 September 2026").

    Hoops (2026-09-23): "what week? What dates does it span to?" The reader should never have to guess, so
    the post always states its own range.
    """
    start = window_start.astimezone(timezone.utc)
    end = (window_end - timedelta(days=1)).astimezone(timezone.utc)  # inclusive: Sunday, not next Monday
    if start.year == end.year and start.month == end.month:
        span = f"{start.strftime('%a')} {start.day} – {end.strftime('%a')} {end.day} {end.strftime('%B %Y')}"
    elif start.year == end.year:
        span = f"{start.strftime('%a')} {start.day} {start.strftime('%B')} – {end.strftime('%a')} {end.day} {end.strftime('%B %Y')}"
    else:
        span = f"{start.strftime('%a')} {start.day} {start.strftime('%B %Y')} – {end.strftime('%a')} {end.day} {end.strftime('%B %Y')}"
    return f"-# Covering {span}"


def with_window_note(text: str, *, window_start: datetime, window_end: datetime) -> str:
    """Insert the window note directly under the digest title line."""
    lines = str(text or "").splitlines()
    note = digest_window_note(window_start=window_start, window_end=window_end)
    if note in lines:
        return text
    for index, line in enumerate(lines):
        if line.strip():
            lines.insert(index + 1, "")
            lines.insert(index + 2, note)
            break
    else:
        return note
    return "\n".join(lines)


def _has_significant_community(signals: dict[str, Any]) -> bool:
    """Community news worth a section: playtests, written-up ideas/suggestions or issue movement.

    A week of only question counts and a member count is not news (Hoops, 2026-12-28: "quiet on the playtests,
    etc like you don't have to mention it then, if there were no significant community contributions, then just
    leave that header out").
    """
    issues = signals.get("issues") or {}
    return bool(
        signals.get("playtests")
        or signals.get("community_captures")
        or issues.get("opened")
        or issues.get("closed")
    )


def build_digest_prompt(*, signals: dict[str, Any], max_chars: int = DIGEST_MAX_CHARS) -> str:
    commits = signals.get("commits") or {}
    issues = signals.get("issues") or {}
    server = signals.get("server") or {}
    playtests = signals.get("playtests") or []
    areas = signals.get("change_areas") or []
    # Commits that are only bookkeeping or link/owner renames never count as mod work: on the week of the
    # GitHub owner rename they were the only commits on master and the digest invented "event content" and
    # "art and portrait work" from their file names (Hoops, 2026-12-28).
    content_count = int(commits.get("changes", commits.get("count", 0)) or 0)
    quiet = int(commits.get("count", 0) or 0) > 0 and content_count == 0
    areas_line = (
        "none — no player-facing work landed this week"
        if quiet
        else change_area_facts_line(areas)
    )
    naming_line = (
        "- No player-facing mod change landed this week (every commit was internal bookkeeping or a link/owner "
        "rename): say plainly that no mod changes landed this week, and mention only the tool releases listed "
        "above if there are any."
        if quiet
        else "- Work worth naming, in the committer's own shorthand (translate it, never quote it): \n"
        f"{_bullet(commits.get('notable') or [])}"
    )
    zin = signals.get("zin") or {}
    zin_commits = zin.get("commits") or {}
    zin_changes = int(zin_commits.get("changes", zin_commits.get("count", 0)) or 0)
    zin_section = ""
    zin_facts = ""
    if zin:
        zin_section = (
            'Heading "### 🗺️ ZIN" followed by at most 2 bullets, one line each, on this week\'s ZIN work — same '
            'style: "- " + one emoji per bullet, say what a ZIN player notices, translate the committer shorthand, '
            "never quote it; no file names, counts or internal shorthand. Always write the mod as ZIN in "
            'capitals, never "Zin" or "zin".'
            if zin_changes > 0
            else 'Heading "### 🗺️ ZIN" followed by one line saying no ZIN changes landed this week; always write '
            'the mod as ZIN in capitals.'
        )
        zin_facts = (
            f"- ZIN (the second mod; always write ZIN in capitals): {zin_changes} changes; where they landed: "
            f"{change_area_facts_line(zin.get('change_areas') or [])}; subjects about: "
            f"{themes_facts_line(zin.get('themes') or [])}\n"
            "- ZIN work worth naming, in the committer's shorthand (translate it, never quote it): \n"
            f"{_bullet(zin_commits.get('notable') or [], limit=8)}\n"
        )
    has_community = _has_significant_community(signals)
    mod_section = (
        'Heading "### 🛠️ This week in the mod" followed by at most 3 bullets, one line each (roughly 20 words),\n'
        "   covering the areas that saw the most work. Group related work into one bullet instead of listing every\n"
        '   change. Every bullet MUST start with "- " and then one fitting emoji (art 🎨, models 🧊, scripting ⚙️,\n'
        "   sound 🔊, text ✍️, flags 🚩, balance ⚖️) — a Discord bullet list, never bare emoji lines.\n"
        "   If the facts list tool releases, one of the bullets must cover them (prefix 🔧, name the tools and their\n"
        "   versions) — a tool release is part of the week's work even when the mod itself saw little."
    )
    community_section = (
        'Heading "### 💬 From the community" followed by one short line: playtests, reported issues, ideas\n'
        "   written up, server activity.\n"
        "   Always include the server's member count exactly as the facts give it (Discord's own figure). NEVER\n"
        "   mention how many members are online right now - that number is stale within minutes of posting, so the\n"
        "   public digest never carries it. Mention only what actually happened: when playtests or ideas are empty,\n"
        '   leave them out instead of opening with "quiet on ...". Never print zeros.'
        if has_community
        else 'OMIT the "From the community" section entirely this week: the facts show no playtests, no ideas\n'
        '   written up and no issue movement, so there is no community section — no heading and no "quiet on ..."\n'
        "   line; go straight from the mod bullets to \"What's next\"."
    )
    next_section = (
        "Heading \"### 🔎 What's next\" followed by one short line naming the testing focus from the facts.\n"
        "   Never mention plans, notes, audits, checklists, validation or internal documents: say what players can\n"
        "   look at next, or what is being finished from this week's work. Do NOT\n"
        "   start that line with 🔎 (or any emoji) — the heading already carries it, and a repeated emoji looks like\n"
        "   a mistake. Never\n"
        '   promise future features, say something is "coming", or give dates/release timelines.'
    )
    blocks = [mod_section]
    if zin_section:
        blocks.append(zin_section)
    blocks += [community_section, next_section]
    sections_block = "\n".join(
        f"{index}. {block}" for index, block in enumerate(blocks, start=2)
    )
    return f"""Write the weekly Chaos Redux community digest. It is a short community post, not a report.

Facts (use only these, invent nothing, no pings/mentions):
- Mod version: {signals.get('version') or 'unknown'}
- Week covered: {signals.get('window_label') or signals.get('window_start') or 'the last complete week'}
- Work completed in that week: {content_count} changes
- Where that work landed, biggest share first (counted in commits, not files): {areas_line}
- What the commit subjects were about, most common first: {themes_facts_line(signals.get('themes') or [])}
- Tool releases published this week (from the tools' own GitHub releases): {tool_releases_facts_line(signals.get('tool_releases') or [])}
{naming_line}
{zin_facts}- GitHub issues: {issues_facts_line(issues)}
- Playtest observations recorded this week: {playtest_facts_line(playtests)}
- Community ideas/suggestions submitted this week: {community_facts_line(signals.get('community_captures') or [])}
- Server activity: {server_facts_line(server, include_online=False)}

Audience: players, testers and friends of the mod — not programmers. Someone who has never opened the
repo must understand every line.

Hard rules:
- The digest never names members. No thank-you list, no "most active" shout-outs, no player names - only the
  server's member count from the facts. (Hoops, 2026-09-23: the thank-you line was removed outright.)
- Weight the post by where the work landed, not by which subject lines are noisiest. If a large share of
  the week went into art, sound, text or scripting, say that. NEVER describe the whole week as one event
  or one task unless the facts really are that narrow. Spread the bullets over the areas that saw work.
- Art, icons, portraits and wording are SUPPORTING detail, never the lead. One bulk art or localisation
  export can outnumber every systems change; if the themes include event content, scripting, decisions,
  AI or restoration, the first bullet must be about that gameplay work, with art mentioned at most as a
  closing clause. Do not judge importance by file counts.
- If one theme dominates the week (for example "restoring older content"), the first bullet must name that
  work and say what actually came back in player terms (event text that had gone missing, super-event
  recordings), not just the word "restored".
- Describe what a player would notice ("the zombie outbreak now…", "convoys pay out correctly now").
- NEVER use file names, paths, repo hashes, branch names, commit counts as the headline, code blocks, or
  internal shorthand/acronyms (FSM, SCN-xxx, IW-xxx, FORM-xx, MCP, receipts, audits, crosswalks). If a term
  is internal, describe the effect instead. Event names and their numbers are fine — players know those.
- No statistics, no repository metrics, no counts of files or commits. Hoops does not want numbers he
  cannot verify from the post itself.
- No pings, no invented features, versions, dates or release promises.

Sections (exactly these, nothing else, in this order, each heading on its own line):
1. Title line: "🌟 **Weekly Chaos Redux digest — <version>** 🌟"
{sections_block}

Emoji are for orientation only: one per heading as above, at most one per bullet, never a wall of them.
NEVER repeat a heading's emoji at the start of a line directly under it (no "### 🔎 What's next" followed by
"🔎 …"); the heading emoji belongs to the heading alone.
Blank line between sections; no section may sit inside another; never end a bullet mid-word.
Keep the whole post under {max_chars} characters and keep it tight — Hoops called the previous digest
bloated. Short and concrete beats complete. Plain Discord markdown."""


def digest_fallback(signals: dict[str, Any]) -> str:
    """Facts-only digest used when the model is unavailable.

    Deliberately jargon-free and short: areas that saw work, community signals and a pointer to the raw
    history, so the fallback never reads worse than the model version (no commit subjects or hashes).
    """
    commits = signals.get("commits") or {}
    issues = signals.get("issues") or {}
    server = signals.get("server") or {}
    playtests = signals.get("playtests") or []
    areas = signals.get("change_areas") or []
    repo = str(signals.get("repo_url") or "").rstrip("/")
    window = signals.get("window_days", DIGEST_WINDOW_DAYS)
    area_names = [str(row.get("area")) for row in areas[:3] if row.get("area")]
    content_count = int(commits.get("changes", commits.get("count", 0)) or 0)
    if area_names:
        work_line = f"- Work in the last {window} days went into {', '.join(area_names)}."
    elif content_count:
        work_line = f"- {content_count} changes landed in the last {window} days."
    else:
        work_line = "- No mod changes landed this week."
    releases = signals.get("tool_releases") or []
    release_lines = (
        [f"- 🔧 Tool releases: {tool_releases_facts_line(releases)}"] if releases else []
    )
    zin = signals.get("zin") or {}
    zin_commits = zin.get("commits") or {}
    zin_changes = int(zin_commits.get("changes", zin_commits.get("count", 0)) or 0)
    zin_lines: list[str] = []
    if zin:
        zin_areas = [str(row.get("area")) for row in (zin.get("change_areas") or [])[:3] if row.get("area")]
        if zin_changes and zin_areas:
            zin_line = f"- ZIN work went into {', '.join(zin_areas)}."
        elif zin_changes:
            zin_line = f"- {zin_changes} ZIN changes landed this week."
        else:
            zin_line = "- No ZIN changes landed this week."
        zin_lines = ["**🗺️ ZIN**", zin_line, ""]
    # No playtests, no ideas written up and no issue movement: no community section this week (Hoops, 2026-12-28).
    community_lines = (
        [
            "**💬 From the community**",
            (
                f"- {playtest_facts_line(playtests)}; {community_facts_line(signals.get('community_captures') or [])}; "
                f"{issues_facts_line(issues)}; {server_facts_line(server, include_online=False)}"
            ),
            "",
        ]
        if _has_significant_community(signals)
        else []
    )
    lines = [
        f"🌟 **Weekly Chaos Redux digest** — {signals.get('version') or 'in development'} 🌟",
        "",
        "**🛠️ This week in the mod**",
        work_line,
        *release_lines,
        "- 📜 Details are in the repo history if you want the technical view.",
        "",
        *zin_lines,
        *community_lines,
        "**🔎 What's next**",
        "- Testing focus stays open until the current area is confirmed; the digest updates weekly.",
    ]
    if repo:
        lines.append(f"- Full change list: {repo}/commits")
    return sanitize_post("\n".join(lines), max_chars=DIGEST_MAX_CHARS)


def build_release_prompt(*, signals: dict[str, Any], max_chars: int = MAX_POST_CHARS) -> str:
    return f"""Write a short Chaos Redux release announcement for the community.

Facts (use only these, invent nothing, no pings/mentions):
- New version: {signals.get('version') or 'unknown'} (previous: {signals.get('previous_version') or 'not recorded'})
- Repo HEAD: {signals.get('head') or 'unknown'}
- GitHub release: {signals.get('release_tag') or 'none published'}
- Commits since the previous version ({signals.get('commit_count', 0)}):
{_bullet(signals.get('commits') or [])}

Write:
1. A title line: "**Chaos Redux {signals.get('version')}**".
2. Two to five bullets of what changed, grouped from the commit subjects (no file paths, no invented features).
3. One line telling testers what to focus on, plus that bug reports are welcome in the issues channel.

Keep it under {max_chars} characters, plain Discord markdown, no pings, no promises about dates."""


def release_fallback(signals: dict[str, Any]) -> str:
    return sanitize_post(
        "\n".join(
            [
                f"**Chaos Redux {signals.get('version') or 'update'}**",
                "",
                _bullet(signals.get("commits") or []),
                "",
                "Bug reports and test notes are welcome in the issues channel.",
            ]
        )
    )


def release_signal_changed(*, state: dict[str, Any], version: str, tag: str) -> bool:
    """True when the version or release tag differs from what was last recorded."""
    if not version and not tag:
        return False
    detail = state.get("detail")
    if not detail:
        # First observation: record the baseline, do not announce history.
        return False
    try:
        previous = json.loads(str(detail))
    except (json.JSONDecodeError, TypeError):
        return False
    previous_version = str(previous.get("version") or "")
    previous_tag = str(previous.get("tag") or "")
    version_changed = bool(version) and version != previous_version
    tag_changed = bool(tag) and tag != previous_tag
    return version_changed or tag_changed


def release_state_detail(*, version: str, tag: str, head: str, commits: list[str]) -> str:
    return json.dumps(
        {"version": version, "tag": tag, "head": head, "commits": commits[:MAX_NOTABLE_COMMITS]},
        ensure_ascii=False,
    )


@dataclass
class RoutinePostResult:
    name: str
    action: str  # "posted" | "skipped" | "disabled" | "error" | "baseline"
    detail: str = ""
    channel_id: int | None = None
    message_id: int | None = None
    text: str = ""
    facts: dict[str, Any] = field(default_factory=dict)


RELEASE_NOTES_MAX_CHARS = 9000


RELEASE_FOOTER_MARKERS = (
    "setup installs hoi4-imagegen",
    "live testing is optional",
    "see the [readme]",
    "the windows installer uses the community certificate",
    "community macos packages",
    "these free builds are not signed",
    "the source is public under",
    "**full changelog**",
)


def release_change_notes(body: str) -> str:
    """The change list of a release body: skips the title and download list, and the closing boilerplate.

    Release bodies open with per-platform download links and end with standard notes; cutting the raw body at a
    fixed length kept the download list plus the first bullet or two, so announcements missed the rest of the
    changes (HOI4 Agentic Setup 1.0.6, 2026-12-28). Some releases split their notes over several sections ("The new
    part", "What is better", "Changes"), so everything from the first section heading up to the closing boilerplate
    is kept.
    """
    text = (body or "").replace("\r\n", "\n").strip()
    if not text:
        return ""
    heading = re.search(r"(?m)^##\s+\S", text)
    if heading:
        text = text[heading.start():].strip()
    kept: list[str] = []
    for line in text.split("\n"):
        low = line.strip().lower()
        if any(low.startswith(marker) for marker in RELEASE_FOOTER_MARKERS):
            break
        kept.append(line)
    return "\n".join(kept).strip()


def build_tool_release_prompt(*, project_name: str, release: dict[str, Any], max_chars: int = 1200) -> str:
    notes = release_change_notes(release.get("body") or "")[:RELEASE_NOTES_MAX_CHARS]
    return f"""Write a short release announcement for the Chaos Redux Discord #updates channel.

Facts (use only these, invent nothing, no pings/mentions):
- Tool: {project_name}
- Release: {release.get('name') or release.get('tag')} (tag {release.get('tag')})
- Link: {release.get('url')}
- Changes in this release (from the release notes):
{notes or '(none)'}

Write:
1. A title line: "**{project_name} {release.get('tag')}**".
2. Three to five bullets covering the changes for users: every change a user would notice should be represented;
   group closely related points into one bullet. Use only the changes listed above (no file paths, no internal
   refactors, no platform/installer lines).
3. One closing line: update through HOI4 Agentic Setup (or the tool's usual update path), the link, and that questions go
   to the help center.

Keep it under {max_chars} characters, plain Discord markdown, no pings, no promises."""


def tool_release_fallback(*, project_name: str, release: dict[str, Any]) -> str:
    notes = [
        line.strip("-* ").strip()
        for line in release_change_notes(release.get("body") or "").splitlines()
        if line.strip().startswith(("-", "*"))
    ]
    lines = [f"**{project_name} {release.get('tag')}**", ""]
    # One long bullet must not push the rest past the post limit.
    lines += [f"- {n[:240]}" for n in notes[:6] if n]
    lines += ["", f"Release notes: <{release.get('url')}> · questions go to the help center."]
    return sanitize_post("\n".join(lines))
