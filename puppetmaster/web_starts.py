"""A different starting place on the web for each research worker of a job.

Workers that all start with the same general search read the same first pages
and come back with the same common answers. Here each one gets its own place to
start. The task of the worker stays the first rule: a place is where it looks
first, not a limit.
"""
from __future__ import annotations

from dataclasses import replace

from puppetmaster.workers import WorkerSpec, spec_edits_files, spec_has_side_effects

PLACES: dict[str, str] = {
    "general": "a general web search. Use the words of a specialist, and look past the first results.",
    "papers": ("papers, theses and technical reports, also old ones and ones that few people cite. Read the PDF "
               "itself, and its reference list. (web_search with source=papers, when your tool has it.)"),
    "independent": ("small independent sites: personal blogs, notes of practitioners, club and hobby pages. Follow "
                    "their link lists and blogrolls two steps from each good page."),
    "forum": ("forums, mailing lists and comment threads, also old ones, where people say what failed. "
              "(web_search with source=forum, when your tool has it.)"),
    "other-fields": ("another field, another country or another language that has the same problem under a "
                     "different name. Find that name first, then search with it."),
    "code": ("code and its history: small repositories, issues, changelogs and design notes. "
             "(web_search with source=code, when your tool has it.)"),
    "archive": ("old books, magazines, manuals and archives, from before this subject was popular. "
                "(web_search with source=archive, when your tool has it.)"),
    "references": ("the reference list of a survey or an encyclopedia article. Go from there to the sources "
                   "that other pages do not name."),
}


def _text(place: str) -> str:
    return (
        f"Where to start on the web: {PLACES.get(place, place)}\n"
        "Other workers of this job start from other places, and one of them has the general search. Make at least "
        "your first three searches for your place, and open its pages before others. Report what it shows and a "
        "general search does not. A rare finding is welcome, but open its page, give the address, and say when no "
        "other page confirms it. Your task comes first: if it names a source, or if your place has nothing for it "
        "after these searches, use the rest of the web and say so."
    )


def with_web_starts(specs: list[WorkerSpec]) -> list[WorkerSpec]:
    """Give each web research worker its place to start.

    ``payload.web_start`` is a name from :data:`PLACES`, or a place in your own
    words, or false for none; each worker can have one. Without it, the places go round when two or more
    workers of the job search the web. An editor, a worker that acts on a site
    and a worker that reads the results of others are left out then.
    """
    from puppetmaster.adapters import is_on, wants_web

    chosen: dict[int, str] = {}
    waiting: list[int] = []
    for index, spec in enumerate(specs):
        place = spec.payload.get("web_start")
        if not wants_web(spec.payload) or not is_on(True if place is None else place):
            continue
        if isinstance(place, str) and place.strip().lower() not in ("1", "true", "yes", "on"):
            name = place.strip()
            chosen[index] = name.lower() if name.lower() in PLACES else name
        elif not (spec.depends_on_roles or spec_edits_files(spec) or spec_has_side_effects(spec)):
            waiting.append(index)
    if len(waiting) > 1:
        names = list(PLACES)
        chosen.update((index, names[turn % len(names)]) for turn, index in enumerate(waiting))
    result = list(specs)
    for index, place in chosen.items():
        spec, text = specs[index], _text(place)
        if text in spec.instruction:
            continue
        payload = {**spec.payload, "web_start": place}
        if isinstance(payload.get("prompt"), str) and payload["prompt"]:
            # Adapters send payload.prompt in place of instruction.
            payload["prompt"] = f"{payload['prompt']}\n\n{text}"
        result[index] = replace(spec, instruction=f"{spec.instruction}\n\n{text}", payload=payload)
    return result
