"""Directional Vietnamese address rules and pronoun verification.

Vietnamese picks pronouns by the speaker's relation to the listener, so a rule
is stored per direction (`speaker -> listener`, per scene). `anh -> em` and
`em -> anh` are two different rules, which is why nothing here is keyed on an
unordered character pair.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

ADDRESS_CAP = 30
MAX_VISUAL_CHECKS = 3
MAX_DECISIONS_PER_PAGE = 12
MAX_EDITS_PER_REPAIR = 3

VI_ADDRESS_FORMS: frozenset[str] = frozenset(
    [
        "tôi",
        "ta",
        "tớ",
        "mình",
        "tao",
        "mày",
        "cậu",
        "bạn",
        "anh",
        "chị",
        "em",
        "cô",
        "chú",
        "bác",
        "ông",
        "bà",
        "mẹ",
        "cha",
        "bố",
        "con",
        "cháu",
        "ngài",
        "ngươi",
        "thần",
        "thiếp",
        "huynh",
        "đệ",
        "tỷ",
        "muội",
        "sư phụ",
        "tiền bối",
        "hậu bối",
        "công chúa",
        "bệ hạ",
        "điện hạ",
        "phu nhân",
        "tiểu thư",
        "chủ nhân",
        "chỉ huy",
        "mọi người",
        "các cậu",
        "các anh",
        "các chị",
        "các em",
        "các cô",
        "chúng tôi",
        "chúng ta",
        "bọn tôi",
        "bọn ta",
        "bọn em",
        "bọn mình",
        "nó",
        "hắn",
        "họ",
        "anh ấy",
        "chị ấy",
        "cô ấy",
        "cậu ấy",
        "ông ấy",
        "bà ấy",
    ]
)

ADDRESS_PROMPT_RULES = """\
- Before translating Vietnamese dialogue, identify the speaker, the listener and \
their relationship or scene for each line.
- Pronoun choice is directional: keep `speaker -> listener` separate from \
`listener -> speaker`. Apply these rules only to direct speech, never to \
narration, inner thoughts, quotations or third-person references.
- Optionally add "address_decisions": \
[{"id": <int>, "speaker": "<name/role>", "listener": "<name/role>", \
"scene": "<short label>", "self_form": "<vi self pronoun or ''>", \
"address_form": "<vi listener form or ''>"}] (at most 12 items, only for lines of \
clear direct speech)."""

_PLACEHOLDERS = frozenset(
    {"?", "unknown", "unclear", "speaker", "listener", "người nói", "người nghe"}
)
_LABEL_MAX = 80
_FORM_MAX = 40

_CHILD_WORD = re.compile(r"\b(child|baby|son|daughter)\b", re.IGNORECASE)
_PARENT_WORD = re.compile(r"\b(mom|mother|dad|father|mama|papa)\b", re.IGNORECASE)
_SECOND_PERSON = re.compile(r"\b(you|your|yours|yourself)\b", re.IGNORECASE)
_OPENING_REPLY = re.compile(
    r"^\W*(`|\"|')?\W*(thank you|thanks|i'm sorry|i'm glad)\b", re.IGNORECASE
)
_VI_PARENT = re.compile(r"\b(mẹ|bố|cha)\b", re.IGNORECASE)
_INTIMATE = frozenset({"anh", "em"})
_NEUTRAL = frozenset({"tôi", "cậu", "bạn"})
# Self/address pairs that mix registers a speaker would never combine.
_RANK_CLASHES = frozenset(
    {
        ("ta", "ngài"),
        ("thần", "cậu"),
        ("thần", "ngươi"),
        ("tao", "ngài"),
        ("con", "mày"),
    }
)


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _flag(value: object) -> bool:
    # Only an explicit True counts: "yes" or 1 from a loose reply must not mark
    # a rule verified, since verified rules survive later updates.
    return value is True


def _entry_dict(entry: object) -> dict[str, Any]:
    if isinstance(entry, dict):
        return entry
    dump = getattr(entry, "model_dump", None)
    if callable(dump):
        try:
            dumped = dump()
        except (TypeError, ValueError, AttributeError):
            dumped = None
        if isinstance(dumped, dict):
            return dumped
    return vars(entry) if hasattr(entry, "__dict__") else {}


def normalize_address_entry(entry: object) -> dict[str, Any]:
    data = _entry_dict(entry)
    return {
        "speaker": _text(data.get("speaker"), _LABEL_MAX),
        "listener": _text(data.get("listener"), _LABEL_MAX),
        "scene": _text(data.get("scene"), _LABEL_MAX),
        "self_form": _text(data.get("self_form"), _FORM_MAX),
        "address_form": _text(data.get("address_form"), _FORM_MAX),
        "verified": _flag(data.get("verified")),
    }


def _fold(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).casefold()


def direction_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        _fold(entry.get("speaker")),
        _fold(entry.get("listener")),
        _fold(entry.get("scene")),
    )


def _whole_word(form: str, text: str) -> bool:
    # \w is Unicode-aware under the re module, so "tôi" matches as a word and
    # does not match inside a longer Vietnamese token.
    pattern = rf"(?<!\w){re.escape(form)}(?!\w)"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _matches_case(template: str, original: str) -> str:
    if original == original.upper() and len(original.strip()) > 1:
        return template.upper()
    if original == original.capitalize():
        return template.capitalize()
    return template.lower()


def validate_address_decision(
    raw: object, translated_text: str, source_text: str = ""
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    entry = normalize_address_entry(raw)
    if not entry["speaker"] or not entry["listener"]:
        return None
    if entry["speaker"].casefold() == entry["listener"].casefold():
        return None
    for role in ("speaker", "listener"):
        if entry[role].casefold() in _PLACEHOLDERS:
            return None
    if not entry["self_form"] and not entry["address_form"]:
        return None
    for role in ("self_form", "address_form"):
        if entry[role] and not _whole_word(entry[role], translated_text):
            return None
    # English "my/our/the child" in the source names a third person; "con" in
    # the draft then addresses someone who is not the listener, so drop it. A
    # second-person pronoun proves the listener is the child being addressed.
    if (
        entry["address_form"].casefold() == "con"
        and source_text
        and _CHILD_WORD.search(source_text)
        and not _SECOND_PERSON.search(source_text)
    ):
        entry["address_form"] = ""
        if not entry["self_form"]:
            return None
    return entry


def _extract_obj(raw: str) -> dict | None:
    candidates = [raw]
    candidates += re.findall(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL)
    start, end = raw.find("{"), raw.rfind("}")
    if 0 <= start < end:
        candidates.append(raw[start : end + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_address_decisions(
    raw_json: str,
    translations: Mapping[int, str],
    sources: Mapping[int, str] | None = None,
) -> dict[int, dict[str, Any]]:
    obj = _extract_obj(raw_json or "")
    entries = obj.get("address_decisions") if obj else None
    if not isinstance(entries, list):
        return {}
    out: dict[int, dict[str, Any]] = {}
    for raw in entries[:MAX_DECISIONS_PER_PAGE]:
        if not isinstance(raw, dict):
            continue
        raw_id = raw.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            continue
        if raw_id not in translations:
            continue
        source = sources.get(raw_id, "") if sources else ""
        entry = validate_address_decision(raw, translations[raw_id], source)
        if entry is not None:
            out[raw_id] = entry
    return out


def merge_address_rules(
    existing: Sequence[object], incoming: Sequence[object], cap: int = ADDRESS_CAP
) -> list[dict[str, Any]]:
    """Merge by direction; a verified rule only yields to another verified rule."""
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in [*existing, *incoming]:
        norm = normalize_address_entry(entry)
        key = direction_key(norm)
        if not key[0] or not key[1]:
            continue
        old = by_key.get(key)
        if old is None:
            by_key[key] = norm
            continue
        # Unverified updates are cheap guesses from one page; they must not
        # overwrite the forms a user or a visual check already confirmed.
        if old["verified"] and not norm["verified"]:
            continue
        for field in ("self_form", "address_form"):
            if not norm[field]:
                norm[field] = old[field]
        by_key[key] = norm
    ordered = list(by_key.values())
    if len(ordered) > cap:
        # Verified rules are the most expensive to recover, so when the cap bites
        # the oldest unverified ones go first, and verified entries are trimmed
        # from the front so the list never exceeds `cap`.
        indexed = list(enumerate(ordered))
        verified = [(i, e) for i, e in indexed if e["verified"]]
        unverified = [(i, e) for i, e in indexed if not e["verified"]]
        kept_verified = verified[-cap:]
        remaining = cap - len(kept_verified)
        kept_unverified = unverified[-remaining:] if remaining > 0 else []
        kept = sorted(kept_verified + kept_unverified, key=lambda pair: pair[0])
        return [e for _, e in kept]
    return ordered


def _history_rules(
    history: Sequence[object],
) -> dict[tuple[str, str, str], dict[str, Any]]:
    rules: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in history:
        norm = normalize_address_entry(entry)
        if norm["speaker"] and norm["listener"]:
            rules[direction_key(norm)] = norm
    return rules


def _register_of(text: str) -> str | None:
    words = set(re.findall(r"\w+", text.casefold()))
    if words & _INTIMATE and not words & _NEUTRAL:
        return "intimate"
    if words & _NEUTRAL and not words & _INTIMATE:
        return "neutral"
    return None


def detect_pronoun_suspects(
    items: Sequence[tuple[int, Any, str]],
    translations: Mapping[int, str],
    decisions: Mapping[int, dict[str, Any]],
    history: Sequence[object],
    cap: int = MAX_VISUAL_CHECKS,
) -> dict[int, str]:
    """Bubbles whose pronouns need a closer look at the artwork.

    `panel` means the bubble's own panel; `previous` means the page before it,
    which is where a speaker's identity was last made clear.
    """
    suspects: dict[int, str] = {}
    ordered = [it for it in items if isinstance(it[0], int)]
    ids = [it[0] for it in ordered]
    rules = _history_rules(history)
    for bid in ids:
        decision = decisions.get(bid)
        if decision is None:
            continue
        rule = rules.get(direction_key(decision))
        if rule is not None and (
            (
                decision["self_form"]
                and rule["self_form"]
                and decision["self_form"] != rule["self_form"]
            )
            or (
                decision["address_form"]
                and rule["address_form"]
                and decision["address_form"] != rule["address_form"]
            )
        ):
            suspects[bid] = "panel"
            continue
        pair = (decision["self_form"].casefold(), decision["address_form"].casefold())
        if pair in _RANK_CLASHES:
            suspects[bid] = "panel"

    for prev_id, bid in pairwise(ids):
        if bid in decisions and prev_id in decisions:
            continue
        prev_reg = _register_of(translations.get(prev_id, ""))
        cur_reg = _register_of(translations.get(bid, ""))
        if prev_reg and cur_reg and prev_reg != cur_reg:
            unlabelled = prev_id if prev_id not in decisions else bid
            if unlabelled not in suspects:
                suspects[unlabelled] = "panel"

    for prev_id, bid in pairwise(ids):
        if bid in decisions or prev_id in decisions:
            continue
        sources = {it[0]: it[2] for it in ordered}
        if (
            _PARENT_WORD.search(sources.get(prev_id, ""))
            and not _PARENT_WORD.search(sources.get(bid, ""))
            and _VI_PARENT.search(translations.get(bid, ""))
        ):
            suspects.setdefault(bid, "panel")

    for bid, _, source in ordered:
        if bid in decisions or len(source) > 45:
            continue
        text = translations.get(bid, "")
        if (
            _OPENING_REPLY.search(source)
            and _register_of(text) is None
            and re.search(
                r"\b(anh|chị|em|cô|chú|bác|ông|bà|cậu|bạn)\b", text, re.IGNORECASE
            )
            and re.search(
                r"\b(tôi|tao|tớ|em|con|thần|thiếp|đệ|muội)\b", text, re.IGNORECASE
            )
        ):
            suspects.setdefault(bid, "previous")

    # When the page's first bubble is flagged, its speaker is established on
    # the previous page rather than in a panel of this one.
    if (
        ids
        and ids[0] in suspects
        and suspects[ids[0]] == "panel"
        and ids[0] not in decisions
    ):
        suspects[ids[0]] = "previous"

    if len(suspects) > cap:
        kept = sorted(suspects)[:cap]
        return {bid: suspects[bid] for bid in kept}
    return suspects


@dataclass(frozen=True)
class _RepairEdit:
    start: int
    end: int
    replacement: str


def apply_pronoun_repairs(
    translations: Mapping[int, str],
    raw_repairs: object,
    eligible_ids: set[int],
) -> tuple[dict[int, str], list[dict[str, Any]]]:
    """Apply exact, unambiguous word substitutions from a visual follow-up.

    Each edit must match exactly one whole word in the draft: a VLM that cannot
    say which occurrence to change is guessing, and guessing with pronouns
    swaps the roles of the two speakers.
    """
    updated = dict(translations)
    rules: list[dict[str, Any]] = []
    if not isinstance(raw_repairs, list):
        return updated, rules
    for raw in raw_repairs:
        if not isinstance(raw, dict):
            continue
        raw_id = raw.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            continue
        if raw_id not in eligible_ids or raw_id not in updated:
            continue
        edits = raw.get("edits", [])
        if not isinstance(edits, list) or len(edits) > MAX_EDITS_PER_REPAIR:
            continue
        entry = normalize_address_entry({**raw, "verified": True})
        if not entry["speaker"] or not entry["listener"]:
            continue
        if entry["speaker"].casefold() == entry["listener"].casefold():
            continue
        if any(
            entry[role].casefold() in _PLACEHOLDERS for role in ("speaker", "listener")
        ):
            continue
        for field in ("self_form", "address_form"):
            if entry[field] and entry[field].casefold() not in VI_ADDRESS_FORMS:
                break
        else:
            original = updated[raw_id]
            spans = _resolve_edits(original, edits)
            if spans is None:
                continue
            text = original
            for span in sorted(spans, key=lambda s: s.start, reverse=True):
                text = text[: span.start] + span.replacement + text[span.end :]
            if any(not span.replacement for span in spans):
                # Deleting a word must not leave the surrounding gap behind.
                text = re.sub(r"[ \t]{2,}", " ", text).strip()
                if original[:1].isupper() and text[:1].islower():
                    text = text[0].upper() + text[1:]
            if not edits or _repair_forms_match(entry, text, original):
                rule = validate_address_decision(entry, text)
                if rule is not None:
                    updated[raw_id] = text
                    rules.append(rule)
    return updated, rules


def _resolve_edits(text: str, edits: list[Any]) -> list[_RepairEdit] | None:
    spans: list[_RepairEdit] = []
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        src, dst = edit.get("from"), edit.get("to")
        if not isinstance(src, str) or not src.strip():
            return None
        if not isinstance(dst, str) or (
            dst and dst.strip().casefold() not in VI_ADDRESS_FORMS
        ):
            return None
        src = " ".join(src.split())
        dst = " ".join(dst.split())
        # Repairs may only swap address forms; a content word here would let the
        # model rewrite dialogue under the guise of a pronoun fix.
        if src.casefold() not in VI_ADDRESS_FORMS:
            return None
        matches = list(
            re.finditer(rf"(?<!\w){re.escape(src)}(?!\w)", text, re.IGNORECASE)
        )
        if len(matches) != 1:
            return None
        m = matches[0]
        replacement = _matches_case(dst, m.group()) if dst else ""
        spans.append(_RepairEdit(m.start(), m.end(), replacement))
    ordered_spans = sorted(spans, key=lambda s: s.start)
    for a, b in pairwise(ordered_spans):
        if a.end > b.start:
            return None
    return spans


def _repair_forms_match(entry: dict[str, Any], text: str, original: str) -> bool:
    # After edits, the claimed forms must be what the text now says; otherwise
    # the "repair" would record a rule the bubble does not follow.
    for field in ("self_form", "address_form"):
        form = entry[field]
        if form and not _whole_word(form, text):
            return False
    return True
