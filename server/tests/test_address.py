import pytest

from mt.address import (
    ADDRESS_CAP,
    ADDRESS_PROMPT_RULES,
    MAX_VISUAL_CHECKS,
    VI_ADDRESS_FORMS,
    apply_pronoun_repairs,
    detect_pronoun_suspects,
    direction_key,
    merge_address_rules,
    normalize_address_entry,
    parse_address_decisions,
    validate_address_decision,
)


class ModelLike:
    """Stands in for a Pydantic model exposing `model_dump`."""

    def __init__(self, **values):
        self._values = values

    def model_dump(self):
        return dict(self._values)


class AttrLike:
    def __init__(self, **values):
        self.__dict__.update(values)


def entry(**overrides):
    base = {
        "speaker": "An",
        "listener": "Binh",
        "scene": "rooftop",
        "self_form": "tôi",
        "address_form": "cậu",
        "verified": False,
    }
    base.update(overrides)
    return base


def test_constants():
    assert ADDRESS_CAP == 30
    assert MAX_VISUAL_CHECKS == 3
    assert isinstance(VI_ADDRESS_FORMS, frozenset)
    for form in (
        "tôi",
        "tao",
        "mày",
        "ngài",
        "sư phụ",
        "bệ hạ",
        "chúng ta",
        "bọn mình",
        "anh ấy",
        "công chúa",
    ):
        assert form in VI_ADDRESS_FORMS
    assert "address_decisions" in ADDRESS_PROMPT_RULES
    assert "speaker" in ADDRESS_PROMPT_RULES


class TestNormalize:
    def test_dict(self):
        out = normalize_address_entry(entry(speaker="  An \n  Le ", scene=" a  b "))
        assert out == {
            "speaker": "An Le",
            "listener": "Binh",
            "scene": "a b",
            "self_form": "tôi",
            "address_form": "cậu",
            "verified": False,
        }

    def test_model_dump(self):
        out = normalize_address_entry(ModelLike(**entry(verified=True)))
        assert out["speaker"] == "An"
        assert out["verified"] is True

    def test_attribute_object(self):
        out = normalize_address_entry(AttrLike(**entry()))
        assert out["listener"] == "Binh"
        assert out["verified"] is False

    def test_length_bounds_and_non_strings(self):
        out = normalize_address_entry(
            entry(
                speaker="x" * 200,
                listener=5,
                scene=None,
                self_form="a" * 60,
                address_form="b" * 60,
            )
        )
        assert len(out["speaker"]) == 80
        assert out["listener"] == ""
        assert out["scene"] == ""
        assert len(out["self_form"]) == 40
        assert len(out["address_form"]) == 40

    def test_verified_only_true_when_explicit(self):
        assert normalize_address_entry(entry(verified="yes"))["verified"] is False


def test_direction_key_is_casefolded_and_collapsed():
    key = direction_key({"speaker": "  An ", "listener": "BINH", "scene": "Rooftop"})
    assert key == ("an", "binh", "rooftop")
    assert direction_key(entry()) != direction_key(entry(speaker="Binh", listener="An"))


class TestValidate:
    def test_accepts_forms_present_in_text(self):
        out = validate_address_decision(
            entry(), "Tôi biết cậu sẽ đến.", "I knew you'd come."
        )
        assert out is not None
        assert out["verified"] is False
        assert out["address_form"] == "cậu"

    def test_preserves_explicit_verified(self):
        out = validate_address_decision(entry(verified=True), "Tôi biết cậu sẽ đến.")
        assert out["verified"] is True

    @pytest.mark.parametrize(
        "raw",
        [
            "not a dict",
            ["x"],
            entry(speaker=""),
            entry(listener=""),
            entry(speaker="An", listener="an"),
            entry(speaker="?"),
            entry(listener="Unknown"),
            entry(speaker="người nói"),
            entry(listener="người nghe"),
            entry(self_form="", address_form=""),
        ],
    )
    def test_rejects(self, raw):
        assert validate_address_decision(raw, "Tôi biết cậu sẽ đến.") is None

    def test_rejects_form_missing_from_translation(self):
        assert validate_address_decision(entry(), "Tôi biết anh sẽ đến.") is None
        assert validate_address_decision(entry(self_form=""), "Bỏ đi.") is None

    def test_word_boundary_is_unicode_aware(self):
        # "cậu" inside "cậu ấy" is still a whole word, but "tôi" inside a longer
        # word such as "tôii" is not.
        assert validate_address_decision(entry(), "Tôi gặp cậu ấy.") is not None
        assert validate_address_decision(entry(), "Tôii gặp cậu.") is None

    @pytest.mark.parametrize(
        "source,expect_form",
        [
            ("She looked at her child.", ""),
            ("Where is our son?", ""),
            ("I'm sorry about the baby.", ""),
            ("Is your child okay?", "con"),
            ("You should rest, my son.", "con"),
            ("The kid is asleep.", "con"),
        ],
    )
    def test_third_person_child_guard(self, source, expect_form):
        raw = entry(self_form="bố", address_form="con")
        out = validate_address_decision(raw, "Bố hỏi con.", source)
        assert out is not None
        assert out["address_form"] == expect_form

    def test_child_guard_returns_none_when_nothing_is_left(self):
        raw = entry(self_form="", address_form="con")
        assert validate_address_decision(raw, "Đi nào.", "She held her child.") is None


class TestParseDecisions:
    def test_plain_json(self):
        raw = '{"address_decisions":[{"id":1,"speaker":"An","listener":"Binh","scene":"s","self_form":"tôi","address_form":"cậu"}]}'
        out = parse_address_decisions(raw, {1: "Tôi gặp cậu."})
        assert out[1]["speaker"] == "An"

    def test_fences_and_prose(self):
        raw = (
            "Sure!\n```json\n"
            '{"address_decisions":[{"id":2,"speaker":"An","listener":"Binh",'
            '"self_form":"tao","address_form":"mày"}]}\n```\nDone.'
        )
        out = parse_address_decisions(raw, {2: "Tao gặp mày."})
        assert out[2]["self_form"] == "tao"

    @pytest.mark.parametrize(
        "item",
        [
            {"id": True, "speaker": "An", "listener": "Binh", "self_form": "tôi"},
            {"id": "1", "speaker": "An", "listener": "Binh", "self_form": "tôi"},
            {"id": 9, "speaker": "An", "listener": "Binh", "self_form": "tôi"},
            {"speaker": "An", "listener": "Binh", "self_form": "tôi"},
            "junk",
        ],
    )
    def test_rejects_bad_items(self, item):
        raw = '{"address_decisions":[' + json_of(item) + "]}"
        if item == "junk":
            raw = '{"address_decisions":["junk"]}'
        assert parse_address_decisions(raw, {1: "Tôi."}) == {}

    def test_caps_at_twelve(self):
        items = [
            {"id": i, "speaker": "An", "listener": "Binh", "self_form": "tôi"}
            for i in range(1, 20)
        ]
        import json

        raw = json.dumps({"address_decisions": items})
        out = parse_address_decisions(raw, dict.fromkeys(range(1, 20), "Tôi."))
        assert len(out) == 12
        assert max(out) == 12

    def test_sources_are_used_for_child_guard(self):
        import json

        raw = json.dumps(
            {
                "address_decisions": [
                    {
                        "id": 1,
                        "speaker": "An",
                        "listener": "Binh",
                        "self_form": "bố",
                        "address_form": "con",
                    }
                ]
            }
        )
        out = parse_address_decisions(
            raw, {1: "Bố gọi con."}, {1: "She held her child."}
        )
        assert out[1]["address_form"] == ""

    def test_invalid_json(self):
        assert parse_address_decisions("nope", {1: "Tôi."}) == {}


def json_of(item):
    import json

    return json.dumps(item)


class TestMerge:
    def test_directions_stay_distinct(self):
        out = merge_address_rules([entry()], [entry(speaker="Binh", listener="An")])
        assert len(out) == 2
        assert {e["speaker"] for e in out} == {"An", "Binh"}

    def test_verified_survives_unverified_update(self):
        out = merge_address_rules(
            [entry(verified=True, self_form="tao", address_form="mày")],
            [entry(self_form="tôi", address_form="cậu")],
        )
        assert out == [entry(verified=True, self_form="tao", address_form="mày")]

    def test_verified_update_replaces(self):
        out = merge_address_rules(
            [entry(verified=True)], [entry(verified=True, self_form="tao")]
        )
        assert out[0]["self_form"] == "tao"
        assert out[0]["verified"] is True

    def test_unverified_is_updated_and_upgrades_to_verified(self):
        out = merge_address_rules([entry()], [entry(verified=True, self_form="ta")])
        assert out == [entry(self_form="ta", verified=True)]

    def test_blank_side_filled_from_older(self):
        out = merge_address_rules([entry()], [entry(self_form="", address_form="")])
        assert out[0]["self_form"] == "tôi"
        assert out[0]["address_form"] == "cậu"

    def test_cap_keeps_most_recent_preferring_verified(self):
        existing = [entry(speaker=f"s{i}") for i in range(ADDRESS_CAP)]
        # The oldest entry is verified; the third one is not.
        existing[0]["verified"] = True
        incoming = [entry(speaker="new")]
        out = merge_address_rules(existing, incoming)
        assert len(out) == ADDRESS_CAP
        speakers = [e["speaker"] for e in out]
        assert "new" in speakers
        assert "s0" in speakers
        assert "s1" not in speakers
        assert out[-1]["speaker"] == "new"

    def test_accepts_plain_and_model_entries(self):
        out = merge_address_rules([ModelLike(**entry())], [AttrLike(**entry())])
        assert len(out) == 1

    def test_all_verified_over_cap_returns_strictly_cap_most_recent(self):
        entries = [
            entry(speaker=f"s{i}", verified=True) for i in range(ADDRESS_CAP + 5)
        ]
        out = merge_address_rules(entries, [])
        assert len(out) == ADDRESS_CAP
        assert [e["speaker"] for e in out] == [f"s{i}" for i in range(5, 35)]


class TestDetectSuspects:
    def test_history_conflict(self):
        history = [entry(self_form="tao", address_form="mày", verified=True)]
        decisions = {1: entry(self_form="tôi")}
        out = detect_pronoun_suspects(
            [(1, None, "x")], {1: "Tôi gặp cậu."}, decisions, history
        )
        assert out == {1: "panel"}

    def test_history_agreement_and_blank_side_are_not_conflicts(self):
        history = [entry(self_form="tao", address_form="mày", verified=True)]
        assert (
            detect_pronoun_suspects(
                [(1, None, "x")],
                {1: "Tao gặp mày."},
                {1: entry(self_form="tao", address_form="mày")},
                history,
            )
            == {}
        )
        # A history rule without a self form cannot conflict on that side.
        assert (
            detect_pronoun_suspects(
                [(1, None, "x")],
                {1: "Tao gặp mày."},
                {1: entry(self_form="", address_form="mày")},
                [entry(self_form="", address_form="mày")],
            )
            == {}
        )

    @pytest.mark.parametrize(
        "pair",
        [
            ("ta", "ngài"),
            ("thần", "cậu"),
            ("thần", "ngươi"),
            ("tao", "ngài"),
            ("con", "mày"),
        ],
    )
    def test_rank_clash_inside_bubble(self, pair):
        decisions = {3: entry(self_form=pair[0], address_form=pair[1])}
        out = detect_pronoun_suspects([(3, None, "x")], {3: "x"}, decisions, [])
        assert out == {3: "panel"}

    def test_consistent_pair_is_not_a_clash(self):
        decisions = {3: entry(self_form="tao", address_form="mày")}
        assert detect_pronoun_suspects([(3, None, "x")], {3: "x"}, decisions, []) == {}

    def test_adjacent_register_flip_flags_the_unlabelled_bubble(self):
        items = [(1, None, "a"), (2, None, "b")]
        translations = {1: "Anh có khỏe không?", 2: "Tôi ổn, cảm ơn cậu."}
        out = detect_pronoun_suspects(items, translations, {1: entry()}, [])
        assert out == {2: "panel"}
        out = detect_pronoun_suspects(items, translations, {2: entry()}, [])
        assert out == {1: "previous"}

    def test_flip_on_first_bubble_asks_for_previous_page(self):
        items = [(1, None, "a"), (2, None, "b")]
        translations = {1: "Tôi ổn.", 2: "Em cảm ơn anh."}
        assert detect_pronoun_suspects(items, translations, {}, []) == {1: "previous"}
        assert (
            detect_pronoun_suspects(items, translations, {1: entry(), 2: entry()}, [])
            == {}
        )

    def test_no_flip_when_both_bubbles_share_a_register(self):
        items = [(1, None, "a"), (2, None, "b")]
        assert (
            detect_pronoun_suspects(items, {1: "Anh ơi.", 2: "Em không biết."}, {}, [])
            == {}
        )

    def test_borrowed_kinship_transfer(self):
        items = [(1, None, "Mom, wait!"), (2, None, "I'm coming too.")]
        translations = {1: "Mẹ đợi con.", 2: "Bố cũng đến."}
        assert detect_pronoun_suspects(items, translations, {}, []) == {2: "panel"}
        # An explicit decision for the line means the form was chosen on purpose.
        assert detect_pronoun_suspects(items, translations, {2: entry()}, []) == {}
        # Without a parent word on the neighbouring line there is nothing to borrow.
        items = [(1, None, "Wait!"), (2, None, "I'm coming too.")]
        assert detect_pronoun_suspects(items, translations, {}, []) == {}

    @pytest.mark.parametrize(
        "source",
        [
            "Thank you for coming.",
            '"Thanks, I owe you one."',
            "I'm sorry I'm late.",
            "I'm glad you like it.",
        ],
    )
    def test_thanks_and_apology_risk_previous_page(self, source):
        items = [(1, None, source)]
        translations = {1: "Cảm ơn anh, tôi rất biết ơn."}
        assert detect_pronoun_suspects(items, translations, {}, []) == {1: "previous"}

    def test_long_or_single_form_reply_is_not_flagged(self):
        assert (
            detect_pronoun_suspects(
                [
                    (
                        1,
                        None,
                        "Thank you for coming all this way to see us " + "really " * 8,
                    )
                ],
                {1: "Cảm ơn anh, tôi rất biết ơn."},
                {},
                [],
            )
            == {}
        )
        assert (
            detect_pronoun_suspects(
                [(1, None, "Thank you for coming.")], {1: "Cảm ơn anh."}, {}, []
            )
            == {}
        )
        assert (
            detect_pronoun_suspects(
                [(1, None, "Did you thank him?")], {1: "Cảm ơn anh, tôi biết."}, {}, []
            )
            == {}
        )

    def test_cap(self):
        items = [(i, None, "x") for i in range(1, 6)]
        decisions = {
            i: entry(self_form="tao", address_form="ngài") for i in range(1, 6)
        }
        out = detect_pronoun_suspects(
            items, dict.fromkeys(range(1, 6), "x"), decisions, []
        )
        assert len(out) == MAX_VISUAL_CHECKS
        assert sorted(out) == [1, 2, 3]
        assert detect_pronoun_suspects(
            items, dict.fromkeys(range(1, 6), "x"), decisions, [], cap=2
        ) == {1: "panel", 2: "panel"}

    def test_panel_wins_over_previous(self):
        items = [(1, None, "Thank you."), (2, None, "x")]
        decisions = {1: entry(self_form="tao", address_form="ngài")}
        out = detect_pronoun_suspects(
            items, {1: "Cảm ơn anh, tôi biết ơn.", 2: "x"}, decisions, []
        )
        assert out == {1: "panel"}


class TestRepairs:
    def raw(self, **overrides):
        base = {
            "id": 1,
            "speaker": "An",
            "listener": "Binh",
            "scene": "rooftop",
            "self_form": "tao",
            "address_form": "mày",
            "edits": [{"from": "tôi", "to": "tao"}, {"from": "cậu", "to": "mày"}],
        }
        base.update(overrides)
        return [base]

    def test_happy_path_preserves_casing(self):
        translations = {1: "Tôi biết Cậu sẽ đến."}
        updated, rules = apply_pronoun_repairs(translations, self.raw(), {1})
        assert updated == {1: "Tao biết Mày sẽ đến."}
        assert rules == [entry(self_form="tao", address_form="mày", verified=True)]
        assert translations == {1: "Tôi biết Cậu sẽ đến."}

    def test_lowercase_and_upper_replacements(self):
        translations = {1: "TÔI biết cậu."}
        updated, _ = apply_pronoun_repairs(
            translations,
            self.raw(
                self_form="ta",
                address_form="bà",
                edits=[{"from": "tôi", "to": "ta"}, {"from": "cậu", "to": "bà"}],
            ),
            {1},
        )
        assert updated == {1: "TA biết bà."}

    def test_delete_redundant_pronoun(self):
        translations = {1: "Tôi cảm ơn cậu."}
        updated, _ = apply_pronoun_repairs(
            translations,
            self.raw(
                self_form="", address_form="cậu", edits=[{"from": "tôi", "to": ""}]
            ),
            {1},
        )
        assert updated == {1: "Cảm ơn cậu."}

    @pytest.mark.parametrize(
        "edits",
        [
            [{"from": "chó", "to": "mèo"}],
            [{"from": "tôi", "to": "không"}],
            [{"from": "tôi", "to": "tao"}] * 4,
            [{"from": "tin", "to": "mày"}],
        ],
    )
    def test_rejects_bad_edits(self, edits):
        translations = {1: "Tôi biết cậu, tôi tin cậu."}
        updated, rules = apply_pronoun_repairs(translations, self.raw(edits=edits), {1})
        assert updated == translations
        assert rules == []

    def test_rejects_ambiguous_multi_match_and_zero_match(self):
        translations = {1: "Tôi biết cậu, tôi tin cậu."}
        updated, rules = apply_pronoun_repairs(
            translations, self.raw(edits=[{"from": "tôi", "to": "tao"}]), {1}
        )
        assert updated == translations
        assert rules == []
        updated, rules = apply_pronoun_repairs(
            translations, self.raw(edits=[{"from": "bố", "to": "mày"}]), {1}
        )
        assert updated == translations
        assert rules == []

    def test_rejects_overlapping_spans(self):
        translations = {1: "Tôi biết cậu ấy."}
        updated, rules = apply_pronoun_repairs(
            translations,
            self.raw(
                edits=[{"from": "cậu", "to": "mày"}, {"from": "cậu ấy", "to": "hắn"}]
            ),
            {1},
        )
        assert updated == translations
        assert rules == []

    def test_rejects_ineligible_and_malformed_items(self):
        translations = {1: "Tôi biết cậu."}
        for repairs in (
            self.raw(id=2),
            self.raw(id=True),
            self.raw(speaker="?"),
            self.raw(self_form=" XYZ ", address_form="mày"),
            self.raw(self_form="tao", address_form="bất kỳ"),
            "junk",
            {"id": 1},
        ):
            updated, rules = apply_pronoun_repairs(translations, repairs, {1})
            assert updated == translations
            assert rules == []

    def test_empty_edits_record_verified_rule(self):
        translations = {1: "Tao gặp mày hôm qua."}
        updated, rules = apply_pronoun_repairs(translations, self.raw(edits=[]), {1})
        assert updated == {1: "Tao gặp mày hôm qua."}
        assert rules == [entry(self_form="tao", address_form="mày", verified=True)]

    def test_empty_edits_with_missing_form_rejected(self):
        translations = {1: "Tao gặp cậu hôm qua."}
        assert apply_pronoun_repairs(translations, self.raw(edits=[]), {1}) == (
            {1: "Tao gặp cậu hôm qua."},
            [],
        )

    def test_empty_edits_with_both_forms_blank_rejected(self):
        translations = {1: "Gặp hôm qua."}
        assert apply_pronoun_repairs(
            translations, self.raw(self_form="", address_form="", edits=[]), {1}
        ) == ({1: "Gặp hôm qua."}, [])

    def test_not_a_list(self):
        translations = {1: "Tôi."}
        assert apply_pronoun_repairs(translations, None, {1}) == (translations, [])
        assert apply_pronoun_repairs(translations, {"id": 1}, {1}) == (translations, [])

    def test_rejects_non_pronoun_from_even_with_empty_self_form(self):
        translations = {1: "Tôi gặp cậu hôm qua."}
        raw = self.raw(
            self_form="",
            address_form="cậu",
            edits=[{"from": "hôm", "to": "mày"}],
        )
        assert apply_pronoun_repairs(translations, raw, {1}) == (translations, [])

    def test_rejects_non_adjacent_overlapping_spans(self):
        translations = {1: "Tôi gặp cậu ấy."}
        # The two overlapping edits ("cậu ấy", "cậu") sit at positions 0 and 2
        # in the list, so an unsorted adjacent-only check would miss them.
        edits = [
            {"from": "cậu ấy", "to": "hắn"},
            {"from": "tôi", "to": "tao"},
            {"from": "cậu", "to": "mày"},
        ]
        result, rules = apply_pronoun_repairs(translations, self.raw(edits=edits), {1})
        assert result == translations
        assert rules == []
