"""Topic guides: short, owner-approved briefs added to an answer's context when the question is about that topic.

The 3D guide is the brief Hoops McCann approved on 2026-11-29 for the Agentic HOI4 Modding kit's 3D unit workflow.
The facts here are a summary; the authoritative text is the kit's own pages on GitHub main, which the bot indexes
(tooling root ``agentic-modding``) and pulls every hour (chaosx-tooling-pull.timer). When the two disagree, the
pages win.
"""

from __future__ import annotations

import re

# Hoops McCann's Tripo invite link (2026-11-29): the link to recommend whenever someone needs a Tripo account.
TRIPO_SIGNUP_URL = (
    "https://studio.tripo3d.ai/?utm_source=creator_invite&utm_medium=linkcopy&utm_campaign=referral_landing_page"
    "&invite_code=WZ7AIS&uid=2251799817726814"
)

THREE_D_LINKS: tuple[tuple[str, str], ...] = (
    ("Quick start", "https://github.com/hoopsmc/Agentic-HOI4-Modding/blob/main/docs/3d-quick-start.md"),
    ("Setup (Windows, macOS, Linux)", "https://github.com/hoopsmc/Agentic-HOI4-Modding/blob/main/docs/3d-setup.md"),
    ("Making units", "https://github.com/hoopsmc/Agentic-HOI4-Modding/blob/main/docs/3d-units.md"),
    ("Tripo Agentic Canvas", "https://github.com/hoopsmc/Agentic-HOI4-Modding/blob/main/docs/3d-canvas.md"),
    ("Effects", "https://github.com/hoopsmc/Agentic-HOI4-Modding/blob/main/docs/3d-effects.md"),
    ("Pipeline reference", "https://github.com/hoopsmc/Agentic-HOI4-Modding/blob/main/.tools/3d_pipeline/README.md"),
    ("HOI4 Agentic Setup", "https://github.com/hoopsmc/HOI4-Mod-Setup/releases/latest"),
)

THREE_D_INSTALL = (
    "Setup uses your newest supported Blender or installs Blender 5.3.1. "
    "It installs HOI4 Blender Tools 0.1.0 and uv for your user account."
)

_THREE_D_RE = re.compile(
    r"(?<![a-z0-9])(?:3d|3-d|tripo|meshy|blender|pdx[ _-]?mesh|\.mesh|\.anim|rigg?ing|rigged|skinning|"
    r"agentic canvas|motion library|doctor\.py|unit models?|animated units?|3d units?)(?![a-z0-9])",
    re.IGNORECASE,
)


def three_d_guide() -> str:
    links = "\n".join(f"- {label}: {url}" for label, url in THREE_D_LINKS)
    return (
        "3D UNIT WORKFLOW (Agentic HOI4 Modding kit). Answer 3D questions only from the kit's 3D pages "
        "(indexed as tooling/agentic-modding/docs/3d-*.md and tooling/agentic-modding/.tools/3d_pipeline/README.md) "
        "and these facts. If the pages do not cover something, say so plainly and point to the quick start; never guess.\n"
        "- What it does: a picture (made from references) becomes an animated HOI4 unit. Tripo makes the model, and for "
        "most types the rig and the animation clips. The kit picks the clips by measurement, fits the skin and "
        "uses HOI4 Blender Tools to write the game's .mesh and .anim files at vanilla's size. Static models (tanks, planes, ships, buildings, "
        "landmarks) take the same route.\n"
        "- Tick '3D models workflow' in HOI4 Agentic Setup 1.0.0 or later on Windows, Apple silicon Macs or Linux. "
        f"{THREE_D_INSTALL} The setup page also has manual instructions for each platform. "
        "The kit supports Python 3.11 through 3.13.\n"
        "- To edit an existing .mesh or .anim in Blender, use HOI4 Blender Tools. "
        "Link the [standalone add-on](https://github.com/hoopsmc/hoi4-blender-tools). "
        "Blender Lab MCP 1.0.3 is optional for live authoring. The add-on can open and export files on its own.\n"
        "- Something broken: send them to doctor.py first (Windows `py -3.13 .tools/3d_pipeline/doctor.py`; macOS/Linux "
        "`python .tools/3d_pipeline/doctor.py` inside the kit's Python environment). Every FAIL line prints its fix.\n"
        "- Tripo is the recommended provider. Start with Tripo Studio MCP using the user's own sign-in. "
        "The agent can also drive the website through Claude in Chrome or guide the user through it. "
        "These routes need no API key. The separately billed Tripo API is opt-in and not recommended. "
        "See the setup page for route selection and costs.\n"
        f"- Tripo account: whenever someone needs to sign up to Tripo for the 3D workflow, recommend this invite link "
        f"(signing up through it gives invite benefits): {TRIPO_SIGNUP_URL}\n"
        "- Meshy: supported (with the user's own Meshy key) for anyone who wants it; Tripo is the recommended provider "
        "because the kit's presets and checks are tuned on Tripo models.\n"
        "- Tripo Agentic Canvas: every preset has a Canvas workflow, node by node in the Canvas page. It costs about "
        "15 credits more per model, and Tripo is still rolling Canvas out by plan. Use only shared links "
        "listed on the current Canvas page.\n"
        "- Humanoids use a shared skeleton, skinning and a curated motion library (release motion-humanoid-v1), so "
        "results are more reliable.\n"
        "- Approval: before a unit is used, the kit renders a still sheet and short videos of its animations for the "
        "user to judge.\n"
        "- Which types are proven: only the table at the top of the Making units page. Check it before promising a type.\n"
        "- Status, stated honestly: in active development. Attacks and weapon handling are the main area still being "
        "improved. Never promise perfect results.\n"
        f"Links:\n{links}"
    )


def guide_for(request: str) -> str:
    """The guide(s) a question needs, or ''."""
    text = request or ""
    if _THREE_D_RE.search(text):
        return three_d_guide()
    return ""
