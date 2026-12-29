"""Presentation creator LangGraph workflow with template inheritance, brand rules, inline SVG chart, and bounded self-critique loop."""

from __future__ import annotations

import html
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

TEMPLATES: dict[str, dict[str, Any]] = {
    "base": {
        "parent": None,
        "font": "system-ui, -apple-system, Segoe UI, Roboto, sans-serif",
        "bg": "#ffffff",
        "fg": "#1e293b",
        "accent": "#0f766e",
        "muted": "#64748b",
        "footer": "Generated locally",
    },
    "lumora-corporate": {
        "parent": "base",
        "bg": "#f8fafc",
        "accent": "#1d4ed8",
        "footer": "Lumora Systems — Confidential Internal Brief",
    },
    "lumora-executive": {
        "parent": "lumora-corporate",
        "bg": "#0f172a",
        "fg": "#f8fafc",
        "accent": "#38bdf8",
        "muted": "#94a3b8",
        "footer": "Lumora Systems — Executive Summary",
    },
}


def resolve_template(name: str) -> dict[str, Any]:
    """Resolve template inheritance chain (`base -> corporate -> executive`)."""
    spec = TEMPLATES.get(name, TEMPLATES["lumora-corporate"])
    if spec.get("parent"):
        merged = dict(resolve_template(spec["parent"]))
        merged.update({k: v for k, v in spec.items() if k != "parent"})
        return merged
    return {k: v for k, v in spec.items() if k != "parent"}


def _render_svg_bar_chart(chart_data: list[dict[str, Any]], accent: str, fg: str) -> str:
    if not chart_data:
        return ""
    max_val = max(float(item.get("value", 0)) for item in chart_data) or 1.0
    bar_h = 28
    gap = 14
    width = 520
    height = len(chart_data) * (bar_h + gap) + 20
    bars = []
    for i, item in enumerate(chart_data):
        y = 10 + i * (bar_h + gap)
        val = float(item.get("value", 0))
        bw = max(4, int((val / max_val) * 320))
        label = html.escape(str(item.get("label", "")))
        bars.append(
            f'<text x="0" y="{y + 19}" fill="{fg}" font-size="13">{label}</text>'
            f'<rect x="140" y="{y}" width="{bw}" height="{bar_h}" rx="4" fill="{accent}" />'
            f'<text x="{148 + bw}" y="{y + 19}" fill="{fg}" font-size="12">{val:g}</text>'
        )
    return (
        f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="Chart" style="max-width:100%;height:auto;">'
        + "".join(bars)
        + "</svg>"
    )


class PresentationState(TypedDict, total=False):
    topic: str
    bullet_points: list[str]
    chart_data: list[dict[str, Any]]
    template: str
    slides: list[dict[str, Any]]
    critique_issues: list[str]
    revision_count: int
    max_revisions: int
    html_artifact: str


def _draft_slides_node(state: PresentationState) -> dict[str, Any]:
    topic = state.get("topic", "Update")
    bullets = state.get("bullet_points") or []
    slides: list[dict[str, Any]] = [
        {"title": topic, "bullets": [f"Brief prepared for {topic}"]},
    ]
    if bullets or state.get("chart_data"):
        slides.append({"title": "Key Highlights", "bullets": bullets[:6]})
    return {"slides": slides, "revision_count": state.get("revision_count", 0)}


def _critique_node(state: PresentationState) -> dict[str, Any]:
    issues: list[str] = []
    slides = state.get("slides") or []
    if not slides:
        issues.append("Deck should contain at least 1 slide.")
    for idx, sl in enumerate(slides, start=1):
        if len(sl.get("bullets") or []) > 5:
            issues.append(f"Slide {idx} exceeds 5 concise bullets.")
        if not sl.get("title", "").strip():
            issues.append(f"Slide {idx} is missing a title.")
    return {"critique_issues": issues}


def _revise_node(state: PresentationState) -> dict[str, Any]:
    revised: list[dict[str, Any]] = []
    for sl in state.get("slides") or []:
        revised.append(
            {
                "title": sl.get("title", "Slide").strip() or "Slide",
                "bullets": list(sl.get("bullets") or [])[:5],
            }
        )
    return {
        "slides": revised,
        "revision_count": int(state.get("revision_count", 0)) + 1,
    }


def _should_revise(state: PresentationState) -> str:
    issues = state.get("critique_issues") or []
    revs = int(state.get("revision_count", 0))
    limit = int(state.get("max_revisions", 2))
    if issues and revs < limit:
        return "revise"
    return "render"


def _render_html_node(state: PresentationState) -> dict[str, Any]:
    tpl = resolve_template(state.get("template", "lumora-corporate"))
    slides = state.get("slides") or []
    chart_svg = _render_svg_bar_chart(
        state.get("chart_data") or [], tpl["accent"], tpl["fg"]
    )
    sections = []
    for idx, sl in enumerate(slides, start=1):
        items_html = "".join(f"<li>{html.escape(b)}</li>" for b in sl.get("bullets") or [])
        extra = chart_svg if (idx == 2 and chart_svg) else ""
        sections.append(
            f'<section class="slide"><h2>{html.escape(sl["title"])}</h2>'
            f"<ul>{items_html}</ul>{extra}"
            f'<footer>{html.escape(tpl["footer"])} &middot; Slide {idx}/{len(slides)}</footer></section>'
        )
    doc = (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'/>"
        f"<title>{html.escape(state.get('topic', 'Presentation'))}</title>"
        "<style>"
        f"body{{margin:0;padding:24px;font-family:{tpl['font']};background:{tpl['bg']};color:{tpl['fg']};}}"
        ".slide{max-width:860px;margin:0 auto 24px;padding:32px;border:1px solid #33415533;"
        f"border-radius:12px;border-top:6px solid {tpl['accent']};}}"
        f"h2{{margin-top:0;color:{tpl['accent']};}}li{{margin:8px 0;font-size:18px;}}"
        f"footer{{margin-top:24px;font-size:12px;color:{tpl['muted']};}}"
        "</style></head><body>"
        + "".join(sections)
        + "</body></html>"
    )
    return {"html_artifact": doc}


class PresentationCreatorWorkflow:
    """Self-checking LangGraph deck builder emitting one self-contained HTML artifact."""

    def __init__(self) -> None:
        builder = StateGraph(PresentationState)
        builder.add_node("draft", _draft_slides_node)
        builder.add_node("critique", _critique_node)
        builder.add_node("revise", _revise_node)
        builder.add_node("render", _render_html_node)

        builder.add_edge(START, "draft")
        builder.add_edge("draft", "critique")
        builder.add_conditional_edges("critique", _should_revise, {"revise": "revise", "render": "render"})
        builder.add_edge("revise", "critique")
        builder.add_edge("render", END)
        self._graph = builder.compile()

    async def create(
        self,
        *,
        topic: str,
        bullet_points: list[str],
        chart_data: list[dict[str, Any]] | None = None,
        template: str = "lumora-corporate",
        max_revisions: int = 2,
    ) -> dict[str, Any]:
        res = await self._graph.ainvoke(
            {
                "topic": topic,
                "bullet_points": bullet_points,
                "chart_data": chart_data or [],
                "template": template,
                "max_revisions": max_revisions,
                "revision_count": 0,
            }
        )
        return dict(res)
