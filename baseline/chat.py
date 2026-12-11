import logging
import re
from itertools import islice

from .openai_chat import ANSWER_KINDS, DEFAULT_CHAT_MODEL, ChatUnavailable, request_answer
from .results import change_summary, measurement_change, reading, source_point

MAX_QUESTION_LENGTH = 500
MAX_CONTEXT_READINGS = 36
LOGGER = logging.getLogger(__name__)
SUGGESTIONS = (
    "What changed in my LDL cholesterol since my first test?",
    "What was my latest hemoglobin A1c?",
    "Which values were outside the lab’s reference range on my latest draw?",
)
HELP = (
    "I can explain values in your published reports. Ask for a biomarker’s latest value, "
    "how a biomarker changed between draws, or which values were outside the lab’s reference range."
)
ALIASES = {
    "ldl": ("ldl", "low density lipoprotein", "bad cholesterol"),
    "hdl": ("hdl", "high density lipoprotein", "good cholesterol"),
    "total_cholesterol": ("total cholesterol",),
    "triglycerides": ("triglycerides", "triglyceride"),
    "glucose": ("glucose", "blood sugar"),
    "hemoglobin_a1c": ("hemoglobin a1c", "a1c", "hba1c"),
    "alt": ("alt", "alanine aminotransferase"),
    "creatinine": ("creatinine",),
    "ferritin": ("ferritin",),
    "tsh": ("tsh", "thyroid stimulating hormone"),
}
OUT_OF_RANGE = re.compile(r"\b(outside|out of (?:the )?range|out of.*reference range|abnormal|flagged|above range|below range)\b")
CHANGES = re.compile(r"\b(chang(?:e[ds]?|ing)|trend|compare|since|over time|increas\w*|decreas\w*|difference)\b")
LATEST = re.compile(r"\b(latest|current|most recent|last|what is|what was|how (?:high|low))\b")
FIRST_DRAW = re.compile(r"\b(first|initial|baseline)\b")
MEDICAL_ADVICE = re.compile(r"\b(diagnos\w*|dose|treat\w*|prescri\w*|should i|recommend\w*|cure|medication)\b")


def valid_question(question):
    return isinstance(question, str) and 1 <= len(question.strip()) <= MAX_QUESTION_LENGTH


def response(kind, answer, sources=(), *, mode="report_lookup"):
    return {"kind": kind, "answer": answer, "sources": list(sources), "suggestions": list(SUGGESTIONS), "mode": mode}


def mentioned_markers(normalized):
    matches = [
        code for code, names in ALIASES.items()
        if any(re.search(rf"\b{re.escape(name)}\b", normalized) for name in names)
    ]
    if not matches and "cholesterol" in normalized.split():
        return ["total_cholesterol"]
    return matches


def prompt_context(reports, question):
    normalized = " ".join(re.findall(r"\w+", question.lower()))
    markers = mentioned_markers(normalized)
    if "cholesterol" in normalized.split() and not {"total_cholesterol", "ldl", "hdl"}.intersection(markers):
        markers.append("total_cholesterol")
    if "blood sugar" in normalized and "hemoglobin_a1c" not in markers:
        markers.append("hemoglobin_a1c")
    named_draws = [report for report in reports if report["collection_date"] in question]
    if markers and not re.search(r"\b(?:all|any other|overall|entire|whole)\b", normalized):
        preferred = named_draws + [reports[0], *reversed(reports)]
    else:
        markers = []
        preferred = named_draws + [reports[0], *reversed(reports[-2:])]
    selected = {report["id"]: report for report in preferred}
    candidates = (
        source_point(report, row)
        for report in selected.values()
        for row in report["measurements"]
        if not markers or row["code"] in markers
    )
    # Keep the earliest and latest readings when filtering a longer report history.
    points = sorted(islice(candidates, MAX_CONTEXT_READINGS), key=lambda point: point["collection_date"])
    readings = []
    series = {}
    for index, point in enumerate(points, start=1):
        readings.append([
            index, point["collection_date"], point["name"][:80], point["group"][:40],
            point["value"], point["unit"][:20], point["reference_low"], point["reference_high"], point["reference_flag"],
        ])
        series.setdefault((point["code"], point["unit"]), []).append((index, point))
    changes = []
    for readings_for_marker in series.values():
        if len(readings_for_marker) >= 2:
            first_id, first = readings_for_marker[0]
            last_id, last = readings_for_marker[-1]
            changes.append([first_id, last_id, measurement_change(first, last)["delta"]])
    return {"question": question, "readings": readings, "changes": changes}, points


def answer_question(reports, question, *, api_key=None, model=DEFAULT_CHAT_MODEL):
    if api_key and reports:
        context, points = prompt_context(reports, question)
        try:
            result = request_answer(api_key, model, context)
            kind, answer, source_ids = result["kind"], result["answer"].strip(), result["source_ids"]
            if kind not in ANSWER_KINDS or not answer or not isinstance(source_ids, list):
                raise ChatUnavailable("invalid answer fields")
            if any(type(index) is not int or not 1 <= index <= len(points) for index in source_ids):
                raise ChatUnavailable("unknown source")
            unique_ids = list(dict.fromkeys(source_ids))
            minimum_sources = 2 if kind == "change" else int(kind in {"latest", "first", "outside_range"})
            if len(unique_ids) < minimum_sources:
                raise ChatUnavailable("missing sources")
            return response(kind, answer, (points[index - 1] for index in unique_ids), mode="ai")
        except (ChatUnavailable, AttributeError, KeyError, TypeError) as error:
            LOGGER.warning("OpenAI chat unavailable (%s)", error if isinstance(error, ChatUnavailable) else "invalid response")
    return answer_from_reports(reports, question)


def answer_from_reports(reports, question):
    normalized = " ".join(re.findall(r"\w+", question.lower()))
    if MEDICAL_ADVICE.search(normalized):
        return response("unsupported", HELP)
    matches = mentioned_markers(normalized)
    marker = matches[0] if len(matches) == 1 else None
    outside = OUT_OF_RANGE.search(normalized)
    wants_change = CHANGES.search(normalized)
    if len(matches) > 1 or (not outside and not (marker and (wants_change or LATEST.search(normalized)))):
        return response("unsupported", HELP)
    if not reports:
        return response("insufficient_data", "Your account has no published results yet. " + HELP)

    first_draw = FIRST_DRAW.search(normalized)
    if outside:
        report = reports[0] if first_draw else reports[-1]
        points = [
            source_point(report, row) for row in report["measurements"] if marker is None or row["code"] == marker
        ]
        if not points:
            return response("insufficient_data", "The selected draw has no published values for that question.")
        flagged = [point for point in points if point["reference_flag"] in {"above", "below"}]
        if flagged:
            facts = "; ".join(f"{point['name']}: {reading(point)}" for point in flagged)
            return response("outside_range", f"Outside the lab’s reference range: {facts}.", flagged)
        with_ranges = [point for point in points if point["reference_flag"] != "unavailable"]
        if not with_ranges:
            return response(
                "insufficient_data", f"The report from {report['collection_date']} supplies no reference ranges for those values.", points
            )
        return response(
            "outside_range",
            f"On {report['collection_date']}, none of the selected values with a lab reference range were outside it.",
            with_ranges,
        )

    points = [
        source_point(report, row)
        for report in reports
        for row in report["measurements"]
        if row["code"] == marker
    ]
    if not points:
        return response("insufficient_data", "There is no published value for that biomarker yet.")
    if first_draw and points[0]["report_id"] != reports[0]["id"]:
        return response("insufficient_data", "Your first published report does not include that biomarker.")
    latest = points[-1]
    if wants_change:
        if len(points) < 2:
            return response(
                "insufficient_data", f"One published {latest['name']} value is available: {reading(latest)}. A second draw is needed to show change.", points
            )
        first = points[0]
        change = measurement_change(first, latest)
        if change is None:
            return response(
                "insufficient_data",
                f"The first and latest {latest['name']} values use different units: {reading(first)} and {reading(latest)}.",
                [first, latest],
            )
        return response("change", change_summary(first, latest, change), [first, latest])
    if first_draw:
        first = points[0]
        return response("first", f"Your first {first['name']} was {reading(first)}.", [first])
    return response("latest", f"Your latest {latest['name']} was {reading(latest)}.", [latest])
