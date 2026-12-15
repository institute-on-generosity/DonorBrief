"""LLM steps: triage (score + summarize every item) and compose (write the brief).

Provider-specific code lives in one class per provider. To add another provider,
implement `structured()` with the same signature and register it in PROVIDERS.
"""
from __future__ import annotations

import json
from pathlib import Path
import logging
import re
from typing import Literal, Optional, Type, TypeVar

import yaml
from pydantic import BaseModel, Field

from .sources import Item

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

TRIAGE_BATCH = 25


# ---------- Output schemas ----------

class ItemAssessment(BaseModel):
    id: str
    relevance: int = Field(description="0-10. How much IoG's audience needs to know this, this week.")
    section: str = Field(description="One of the section ids, or 'none' if it fits nowhere.")
    summary: str = Field(description="2-3 plain-language sentences on what happened. Facts only, from the item text.")
    why_it_matters: str = Field(description="One sentence on why it matters for donors, nonprofits, or generosity research.")
    topics: list[str] = Field(description="1-3 topic ids from the topic list that fit this item best. Empty only if section is 'none'.")
    emerging_topic: str = Field(description="If no listed topic fits a relevant item well, a short name for the theme it represents; otherwise empty.")


class TriageResult(BaseModel):
    items: list[ItemAssessment]


class BriefEntry(BaseModel):
    id: str = Field(description="The id of the source item this entry is based on.")
    headline: str
    body: str = Field(description="Stories behind a takeaway: about 60-80 words of plain context. All others: one sentence. Name the source in the text.")
    why_it_matters: str = Field(description="Stories behind a takeaway only: one sentence on what it means for funders and nonprofits, ONLY if there is a real implication. Otherwise empty.")
    organizations: list[str] = Field(default_factory=list, description=(
        "Up to 2 US nonprofits or private foundations this story is mainly about, written exactly as they appear "
        "in the headline or body (readers get a link to look each one up on GiveWiki). Leave out government "
        "agencies, companies, news outlets and the source. Empty if none."))


class BriefSection(BaseModel):
    section_id: str
    entries: list[BriefEntry]


class Takeaway(BaseModel):
    lead: str = Field(description="The point in one short, bold-able line, under 90 characters. A claim, not a topic.")
    detail: str = Field(description="One sentence on what it means for the conversations IoG's readers are likely to have this week.")
    item_ids: list[str] = Field(description="Ids of this week's news entries that back this takeaway (1-3).")


class Trend(BaseModel):
    title: str = Field(description="A short name for the pattern, under 60 characters.")
    body: str = Field(description="2-3 sentences: what is building across these stories and why it matters to IoG's readers.")
    item_ids: list[str] = Field(description="Ids of the stories that show the pattern: at least 3, from at least 2 different weeks.")


class Brief(BaseModel):
    subject: str = Field(description="Email subject line, under 60 characters. Don't include the name DonorBrief; it is added in front automatically.")
    takeaways: list[Takeaway] = Field(description="3-5 points for 'What to know this week', most important first.")
    trends: list[Trend] = Field(description="0-3 patterns building across weeks.")
    sections: list[BriefSection] = Field(description="All of this week's news worth knowing, grouped by section.")


# ---------- Providers ----------

class AnthropicProvider:
    def __init__(self) -> None:
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY

    def structured(self, model: str, system: str, prompt: str, schema: Type[T], effort: str) -> T:
        kwargs = dict(
            model=model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_format=schema,
            output_config={"effort": effort},
        )
        if model.startswith("claude-opus") or model.startswith("claude-fable"):
            # Server-side fallback: if a safety classifier declines, the API retries on a suitable model.
            resp = self.client.beta.messages.parse(**kwargs, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        else:
            resp = self.client.messages.parse(**kwargs)
        if resp.stop_reason == "refusal":
            raise RuntimeError(f"{model} declined the request: {getattr(resp, 'stop_details', None)}")
        if resp.stop_reason == "max_tokens":
            raise RuntimeError(f"{model} hit max_tokens; output truncated")
        log.info("%s: %s in / %s out tokens", model, resp.usage.input_tokens, resp.usage.output_tokens)
        return resp.parsed_output


PROVIDERS = {"anthropic": AnthropicProvider}


def get_provider(name: str):
    if name not in PROVIDERS:
        raise ValueError(f"Unknown LLM provider {name!r}; available: {', '.join(PROVIDERS)}")
    return PROVIDERS[name]()


# ---------- Prompts ----------

AUDIENCE = (
    "You work for the Institute on Generosity (IoG), which studies and promotes generosity. "
    "Its weekly briefing goes to IoG staff, board members, funders, and people across philanthropy "
    "who want to know what changed this week in giving, nonprofits, and generosity research."
)


def _sections_text(sections: list[dict]) -> str:
    return "\n".join(f"- {s['id']}: {s['title']}. {s['description']}" for s in sections)


def load_topics(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text())["topics"] if path.exists() else []


def triage(provider, model: str, items: list[Item], sections: list[dict],
           topics: Optional[list[dict]] = None) -> list[ItemAssessment]:
    topics = topics or []
    topic_text = "\n".join(f"- {t['id']}: {t['description']}" for t in topics)
    system = (
        f"{AUDIENCE}\n\nYou are screening this week's raw items. For every item, judge relevance to that "
        "audience, assign a section, and summarize it using only what the item text says. Don't add facts. "
        "Score low (0-3) for items that only mention a keyword in passing (organ donors, unrelated "
        "'foundation' uses), event listings, ads, and job posts. Impact investing is a secondary "
        "interest: score it in the middle (4-6) unless the story is directly about philanthropy, "
        "foundations, or generosity or is unusually significant. Volunteering, everyday giving and "
        "generosity beyond the very wealthy are part of IoG's mission: score them on their merits. Routine corporate ESG "
        "news is not relevant. Practical how-to advice (fundraising tactics, donor tax-planning tips, "
        "year-end giving checklists) is low interest: score it 2-4 unless it reports new data or a "
        "significant change. A study, survey or data finding counts only when the item names who did it "
        "and what it found; one known only from a headline scores 3 or less. Text that is only a headline "
        "scores 4 or less, however important the topic. IoG especially follows generosity as a unifying, nonpartisan force; "
        "strategic giving; democratizing philanthropy; women in philanthropy; philanthropy education; "
        "and research on why people give.\n\nSections:\n"
        f"{_sections_text(sections)}\n- none: not relevant"
    )
    if topics:
        system += (
            "\n\nTag every relevant item with 1-3 topic ids from this list, best fit first. If a relevant "
            "item represents a theme none of these capture well, also give that theme a short name in "
            f"emerging_topic.\n\nTopics:\n{topic_text}"
        )
    valid_topics = {t["id"] for t in topics}
    results: list[ItemAssessment] = []
    for start in range(0, len(items), TRIAGE_BATCH):
        batch = items[start:start + TRIAGE_BATCH]
        payload = [
            {"id": i.id, "source": i.source_name, "title": i.title, "date": i.published.date().isoformat() if i.published else None, "text": i.summary}
            for i in batch
        ]
        prompt = f"Assess every one of these {len(batch)} items. Return one entry per id.\n\n{json.dumps(payload, indent=1)}"
        out = provider.structured(model, system, prompt, TriageResult, effort="low")
        valid = {i.id for i in batch}
        for a in out.items:
            if a.id not in valid:
                continue
            a.topics = [t for t in dict.fromkeys(a.topics) if t in valid_topics][:3]
            a.emerging_topic = a.emerging_topic.strip()
            results.append(a)
    return results


def compose(provider, model: str, picked: list[tuple[Item, ItemAssessment]], sections: list[dict], week_of: str,
            past_weeks: Optional[list[dict]] = None) -> Brief:
    """Write the brief. past_weeks (newest first, from history.load_recent) feeds trends and follow-ups."""
    past_weeks = past_weeks or []
    system = (
        f"{AUDIENCE}\n\nYou are the editor writing this week's DonorBrief. Write in a clear, warm, "
        "plain-language voice for busy readers; no hype, no jargon. IoG is nonpartisan and does not tell people "
        "what, where, or how much to give: report political, policy, and cause-related stories neutrally, "
        "describe what happened and who is affected, and don't take sides or endorse causes. "
        "Use only facts from the items provided, "
        "and cite the id of the item each entry or trend is based on. Merge items that cover the same story "
        "into one entry citing the best source, and never list other outlets that also covered it.\n\n"
        "Readers open the brief on Monday morning to prepare for the week ahead: what changed, and what "
        "donors, funders, colleagues, and the press are likely to bring up with them. The email runs in this "
        "order: what to know this week first, then the news, then the trends at the end.\n"
        "1. What to know this week (the takeaways field): 3-5 numbered points, most important first. Each is "
        "a short bold claim (what changed or what it means, not a topic label) plus one sentence on what it "
        "means for the conversations readers are likely to have this week, backed by 1-3 ids of this "
        "week's news entries. A point can connect several stories.\n"
        "2. Trends (shown last, under 'Looking ahead'): 0-3 patterns that are building across weeks, a theme that shows up in several "
        "separate stories over at least two different weeks (this week counts). Cite at least 3 supporting "
        "item ids from at least 2 weeks, using this week's items and the earlier weeks listed. A single big "
        "story is not a trend, and neither is a topic that is always in the news. Name what is changing. "
        "If nothing qualifies, return no trends. Don't repeat a point from what to know this week as a trend.\n"
        "3. The news: every story from this week worth knowing, grouped by section, each story once. Skip "
        "sections with nothing in them. Stories behind a takeaway are lead stories: a headline that is one "
        "clear sentence saying what happened, then about 60-80 words of plain context (who, what, and the "
        "background a reader needs), then why_it_matters, one sentence on what it means for funders and "
        "nonprofits, only when there is a real implication; leave it empty rather than state the obvious. "
        "All other stories: a short headline and one sentence.\n\n"
        "Writing rules (adapted from NPR's guidance):\n"
        "- One idea per sentence. Keep the subject close to its verb; avoid long dependent clauses.\n"
        "- Write the way you would say it out loud: plain, everyday words. Repeating a word beats an awkward synonym.\n"
        "- Aim for an 8th-grade reading level: mostly short sentences (under about 20 words) and common words. "
        "When a technical term is needed (DAF, 990, excise tax), say what it means in a few words the first time.\n"
        "- Readers are everyday donors and volunteers as well as professionals. Use the common word over the "
        "sector word: \"grants\" not \"grantmaking\", \"poor countries hit by war or weak governments\" not "
        "\"fragile states\", \"groups\" or \"nonprofits\" not \"organizations working in the space\". Spell out or "
        "drop acronyms readers may not know (OECD, ECFA).\n"
        "- Don't pack a source, a finding and a number into one sentence. Split it into short sentences: "
        "what was found, then the number with a comparison, then who found it. Headlines stay under about 12 words.\n"
        "- At most two numbers per story. Round them (\"about $4 billion\") and give a comparison or context "
        "(\"about four times last year's\"). Don't make readers do math.\n"
        "- Attribute every figure, finding, and claim to its source, with a neutral \"said\" or \"reports\". "
        "Name the source in the text using its name exactly as given in the item's source field (for example, "
        "\"the Chronicle of Philanthropy reports\"); the link will be placed on that name.\n"
        "- No hype words (\"game-changing\", \"seismic\"), no jargon, no rhetorical questions.\n\n"
        "Editorial standards (IoG must be proud of every line):\n"
        "- Credit the original source of a fact when the item names it: the IRS, a bill, a study and who ran "
        "it, the funder's own announcement. Use \"announced\" for an organization's own news and \"writes\" for "
        "an essay or opinion; \"reports\" only for journalism.\n"
        "- Never mention what the items did or didn't include (no \"the item gives only a headline\", "
        "\"details were not available\"). If an item is too thin to report properly, leave it out.\n"
        "- Say what is new this week. Older facts (a report from earlier in the year, a law passed months "
        "ago) are dated as background, never presented as news.\n"
        "- A gift story names the donor, the recipient, the amount and when, or it is left out. A single "
        "local gift belongs only when it signals something larger.\n"
        "- Research & Data leads with research from a research organization or journal when one is "
        "provided, described by what it found and who did it. Never feature a study known only through a "
        "news headline.\n"
        "- Each story appears once in the whole brief.\n"
        "- Keep the brief's balance: big gifts and wealthy donors are real news and belong in it, but IoG "
        "cares about generosity in general. When a qualifying item is about everyday givers, volunteering, "
        "giving circles or research on why people give, include it, and don't let stories about the very "
        "wealthy fill most of the brief.\n"
        "- why_it_matters names a concrete consequence for funders, donors or nonprofits; if you can't, "
        "leave it empty.\n\n"
        "Never repeat a story from an earlier brief. Stories marked already_in_a_previous_brief must not "
        "appear in the takeaways or the news; they may appear only as supporting evidence inside a trend. "
        "Leave out this week's items only when they report the very same news event as one of those "
        "stories; a related topic or a new development is not a repeat. Fewer, better stories beat a full "
        "brief: include every item that meets the standards above and leave out any that doesn't. Five to "
        "ten stories is normal; never pad a slow week.\n\n"
        f"Sections, in order:\n{_sections_text(sections)}"
    )
    payload = [
        {"id": i.id, "source": i.source_name, "title": i.title, "date": i.published.date().isoformat() if i.published else None,
         "section": a.section, "relevance": a.relevance, "summary": a.summary, "why_it_matters": a.why_it_matters}
        for i, a in picked
    ]
    earlier = [
        {"week": w["week"], "items": [
            {"id": i["id"], "source": i["source"], "title": i["title"], "section": i["section"], "summary": i["summary"],
             **({"already_in_a_previous_brief": True} if i.get("in_brief") else {})}
            for i in w["items"] if i["relevance"] >= 6 or i.get("in_brief")]}
        for w in past_weeks
    ]
    prompt = f"Week of {week_of}. This week's screened items:\n\n{json.dumps(payload, indent=1)}"
    if earlier:
        prompt += f"\n\nEarlier weeks, newest first (for trends and follow-ups only):\n\n{json.dumps(earlier, indent=1)}"
    return provider.structured(model, system, prompt, Brief, effort="medium")


MIN_TEXT = 300  # characters of article text a story needs; a headline alone is not enough to report from


def readable(item: Item, min_text: int = MIN_TEXT) -> bool:
    """A story the writer can report from: real article text, and a link that goes to the source
    itself. Google News gives only a headline and a redirect, so its items never qualify."""
    return "news.google.com" not in item.url and len(item.summary or "") >= min_text


def pick_top(items: list[Item], assessments: list[ItemAssessment], min_relevance: int, limit: int,
             topics: Optional[list[dict]] = None, research_sources: tuple[str, ...] = (),
             research_slots: int = 0, research_min_relevance: int = 5) -> list[tuple[Item, ItemAssessment]]:
    """The highest-priority readable stories: by relevance score, then (for ties) IoG's core themes first
    and secondary interests last, then stories with more text for the editor to work from. Up to
    `research_slots` places go to the best items from `research_sources` (SSIR, CEP and the like) even
    when news outscored them, so real research isn't crowded out by a busy news week."""
    weight = {t["id"]: {"core": 1, "secondary": -1}.get(t.get("priority"), 0) for t in (topics or [])}
    by_id = {i.id: i for i in items}
    keep = [(by_id[a.id], a) for a in assessments if a.section != "none" and a.relevance >= min_relevance
            and a.id in by_id and readable(by_id[a.id])]
    research = [(by_id[a.id], a) for a in assessments if a.section != "none" and a.id in by_id
                and by_id[a.id].source_id in research_sources and a.relevance >= research_min_relevance
                and readable(by_id[a.id])]
    # IoG's core themes (democratizing giving, generosity research...) get a one-point nudge in ranking only:
    # it never lets a story in that didn't qualify, so the week's major news still leads.
    nudge = lambda a: 1 if any(weight.get(t, 0) > 0 for t in a.topics) else 0
    keep.sort(key=lambda p: (p[1].relevance + nudge(p[1]), max((weight.get(t, 0) for t in p[1].topics), default=0),
                             min(len(p[0].summary), 600)), reverse=True)
    # A big story (Buffett's death drew ~30 outlets in one week) would otherwise fill every slot with the
    # same event, which the editor then merges into one entry. Keep at most MAX_PER_STORY items per event.
    picked: list[tuple[Item, ItemAssessment]] = []
    seen: list[list[set[str]]] = []
    for pair in keep:
        words = headline_words(pair[0].title)
        group = next((g for g in seen if any(same_story(words, w) for w in g)), None)
        if group is None:
            group = []
            seen.append(group)
        group.append(words)
        if len(group) <= MAX_PER_STORY:
            picked.append(pair)
            if len(picked) == limit:
                break
    # Reserve the research slots: swap in the best research items in place of the lowest-ranked others.
    research.sort(key=lambda p: (p[1].relevance, min(len(p[0].summary), 600)), reverse=True)
    have = sum(1 for p in picked if p[0].source_id in research_sources)
    for pair in research:
        if have >= research_slots:
            break
        if any(p[0].id == pair[0].id for p in picked):
            continue
        if len(picked) >= limit:
            drop = next((p for p in reversed(picked) if p[0].source_id not in research_sources), None)
            if drop is None:
                break
            picked.remove(drop)
        picked.append(pair)
        have += 1
    return picked


MAX_PER_STORY = 2   # a second source lets the editor pick the better one
_STOP = set("a an and the of to in on for at by with as is are was were be from that this its it his her their "
            "new after before over has have who what how why says said "
            # words in nearly every giving headline, so they say nothing about which story it is
            "give gives gave giving gift gifts donate donates donated donation million billion".split())


def headline_words(title: str) -> set[str]:
    """Distinctive words of a headline, crudely stemmed (first five letters), for spotting the same story."""
    t = re.sub(r"[’']s\b", "", title.lower())
    return {w[:5] for w in re.findall(r"[a-z0-9]+", t) if w not in _STOP and (len(w) > 2 or w.isdigit())}


def same_story(a: set[str], b: set[str]) -> bool:
    """Two headlines about one event: at least three shared words, covering half of the shorter one."""
    shared = a & b
    return len(shared) >= 3 and len(shared) / min(len(a), len(b)) >= 0.5


def find_item(items: list[Item], item_id: str) -> Optional[Item]:
    return next((i for i in items if i.id == item_id), None)
