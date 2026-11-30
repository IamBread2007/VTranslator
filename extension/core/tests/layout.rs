#[test]
fn ink_ratio_matches_the_extension() {
    assert_eq!(mt_layout::ink_ratio(), 0.72);
}

fn box_of(w: f64, h: f64, slices: Option<Vec<f64>>) -> mt_layout::Box {
    mt_layout::Box { w, h, slice_widths: slices }
}

#[test]
fn missing_profile_is_the_full_width() {
    let box_ = box_of(100.0, 40.0, None);
    assert_eq!(mt_layout::width_at(&box_, 0.5), 100.0);
    assert_eq!(mt_layout::caps_from_slice_widths(&box_, 3), vec![100.0, 100.0, 100.0]);
}

#[test]
fn hourglass_pinches_the_middle() {
    let box_ = box_of(100.0, 40.0, Some(vec![1.0, 0.4, 1.0]));
    let caps = mt_layout::caps_from_slice_widths(&box_, 3);
    assert!(caps[1] < caps[0] && caps[1] < caps[2]);
    assert!(caps.iter().all(|c| *c <= 100.0));
}

#[test]
fn samples_outside_zero_one_cannot_widen_the_box() {
    let box_ = box_of(100.0, 40.0, Some(vec![1.5, -1.0]));
    assert!(mt_layout::width_at(&box_, 0.0) <= 100.0);
    assert!(mt_layout::width_at(&box_, 1.0) >= 0.0);
}

fn mono(text: &str, px: f64) -> f64 {
    text.chars().count() as f64 * px
}

#[test]
fn wraps_on_words_and_keeps_every_character() {
    let lines = mt_layout::wrap_text("xin chào bạn", 8.0, 1.0, &mono);
    let joined = lines.join("");
    assert_eq!(joined.replace(' ', ""), "xinchàobạn");
}

#[test]
fn hangs_one_mark_and_not_a_run() {
    let one = mt_layout::wrap_text("ab.", 2.0, 1.0, &mono);
    let run = mt_layout::wrap_text("ab?!", 2.0, 1.0, &mono);
    assert_eq!(one, vec!["ab.".to_string()]);
    assert_ne!(run, vec!["ab?!".to_string()]);
}

fn opts(min_px: f64, max_px: f64) -> mt_layout::FitOptions {
    mt_layout::FitOptions { min_px, max_px, line_height: 1.2, shape: mt_layout::Shape::Rect }
}

#[test]
fn largest_size_that_fits() {
    let box_ = box_of(100.0, 40.0, None);
    let fit = mt_layout::fit_text("hello", &box_, &mono, opts(10.0, 40.0));
    assert!(!fit.overflow);
    assert!(fit.font_px >= 10.0 && fit.font_px <= 40.0);
}

#[test]
fn never_below_eight() {
    let box_ = box_of(10.0, 10.0, None);
    let fit = mt_layout::fit_text("a long sentence that cannot fit", &box_, &mono, opts(10.0, 20.0));
    assert!(fit.overflow);
    assert!(fit.font_px >= 8.0);
}

#[test]
fn degenerate_box_fails_closed() {
    let box_ = box_of(0.0, -1.0, None);
    let fit = mt_layout::fit_text("hello", &box_, &mono, opts(12.0, 20.0));
    assert!(fit.overflow);
    assert_eq!(fit.font_px, 12.0);
    assert_eq!(fit.lines, vec!["hello".to_string()]);
}

#[test]
fn empty_text_is_one_empty_line() {
    let box_ = box_of(100.0, 40.0, None);
    let fit = mt_layout::fit_text("", &box_, &mono, opts(10.0, 20.0));
    assert_eq!(fit.lines, vec!["".to_string()]);
}

#[test]
fn a_bad_measure_cannot_pick_an_unbounded_font() {
    let box_ = box_of(100.0, 40.0, None);
    let fit = mt_layout::fit_text("hello", &box_, &|_, _| f64::NAN, opts(10.0, 20.0));
    assert!(fit.overflow);
}

#[test]
fn tall_box_stays_within_max_lines() {
    let box_ = box_of(20.0, 100_000.0, None);
    let started = std::time::Instant::now();
    let fit = mt_layout::fit_text("word ".repeat(80).trim(), &box_, &mono, opts(8.0, 12.0));
    assert!(started.elapsed().as_secs() < 1);
    assert!(fit.lines.len() <= 64);
}

/// The vitest measure: half a pixel per character per px of font size.
fn half(text: &str, px: f64) -> f64 {
    text.chars().count() as f64 * px * 0.5
}

#[test]
fn balanced_wrap_leaves_no_one_word_final_line() {
    let text = "Anh không cần phải lo lắng về chuyện đó đâu";
    let box_ = box_of(95.0, 66.0, None);
    let fit = mt_layout::fit_text(text, &box_, &half, opts(8.0, 64.0));
    assert!(!fit.overflow);
    let last = fit.lines.last().unwrap();
    assert!(last.split(' ').count() > 1, "widowed final line: {:?}", fit.lines);
}

#[test]
fn balanced_wrap_never_widens_the_final_line_past_the_cap() {
    let box_ = box_of(110.0, 55.0, None);
    let fit = mt_layout::fit_text(
        "Chúng ta phải rời khỏi đây ngay lập tức",
        &box_,
        &half,
        opts(8.0, 64.0),
    );
    let widest = fit.lines.iter().map(|l| half(l, fit.font_px)).fold(0.0, f64::max);
    assert!(widest <= 110.0, "final line widened to {widest}");
}

#[test]
fn balanced_wrap_keeps_every_character() {
    let cases = [
        ("AAAAAAAAAAAAAAAAAAAAAAAA", 120.0, 120.0),
        ("iiiiiiiiiiiiiiiiiiiiiiiiiiiiii", 150.0, 90.0),
        ("một hai ba bốn năm sáu bảy tám chín mười", 100.0, 60.0),
        ("Tôi... không hiểu?!", 100.0, 60.0),
    ];
    for (text, w, h) in cases {
        let fit = mt_layout::fit_text(text, &box_of(w, h, None), &half, opts(8.0, 64.0));
        let joined: String = fit.lines.join("");
        let strip = |s: &str| s.chars().filter(|c| !c.is_whitespace()).collect::<String>();
        assert_eq!(strip(&joined), strip(text), "text={text:?} lines={:?}", fit.lines);
    }
}

#[test]
fn fit_text_never_returns_below_eight_even_when_requested_range_is_lower() {
    let fit = mt_layout::fit_text("x", &box_of(100.0, 100.0, None), &mono, opts(1.0, 1.0));
    assert_eq!(fit.font_px, 8.0);
    assert!(fit.overflow);
}

#[test]
fn capped_overflow_lines_do_not_invent_characters() {
    let text = "A".repeat(65);
    let fit = mt_layout::fit_text(&text, &box_of(1.0, 1.0, None), &mono, opts(8.0, 8.0));
    assert!(fit.overflow);
    assert!(fit.lines.len() <= 64);
    assert_eq!(fit.lines.concat(), text);
}

#[test]
fn tokenizer_normalizes_decomposed_unicode_before_measurement() {
    let lines = mt_layout::wrap_text("e\u{301} e\u{301}", 3.0, 1.0, &mono);
    assert_eq!(lines, vec!["é é".to_string()]);
}

#[test]
fn hanging_marks_keep_the_original_supported_set() {
    // The full TypeScript HANGING set, in source order. The last three are the
    // ones the plan's earlier abbreviated set (`.,!?` plus the ellipsis) omitted.
    for mark in ['.', ',', '!', '?', '…', ':', ';', '”', '’'] {
        let text = format!("ab{mark}");
        assert_eq!(mt_layout::wrap_text(&text, 2.0, 1.0, &mono), vec![text]);
    }
}

#[test]
fn balanced_wrap_agrees_with_a_brute_force_scan() {
    for (text, w, h, min_px, max_px) in [
        ("Chuyện này thật sự rất khó tin và phức tạp", 100.0, 60.0, 8.0, 40.0),
        ("AA BB CC DD EE FF GG HH", 150.0, 90.0, 8.0, 40.0),
        (&"chữ ".repeat(60), 120.0, 120.0, 8.0, 30.0),
    ] {
        let box_ = box_of(w, h, None);
        let fit = mt_layout::fit_text(&text, &box_, &half, opts(min_px, max_px));
        if fit.overflow {
            continue;
        }
        let mut brute = 0.0;
        let mut px = min_px;
        while px <= max_px {
            let pinned = mt_layout::fit_text(
                &text,
                &box_,
                &half,
                mt_layout::FitOptions { min_px: px, max_px: px, line_height: fit.line_height, shape: mt_layout::Shape::Rect },
            );
            if !pinned.overflow && pinned.font_px == px && pinned.line_height == fit.line_height {
                brute = px;
            }
            px += 1.0;
        }
        assert_eq!(fit.font_px, brute, "text={text:.24?} lh={}", fit.line_height);
    }
}

fn lines_in(text: &str, w: f64) -> Vec<String> {
    // Pinned font, so only the choice of break points is under test.
    let fit = mt_layout::fit_text(
        text,
        &box_of(w, 25.0, None),
        &mono,
        mt_layout::FitOptions { min_px: 10.0, max_px: 10.0, line_height: 1.2, shape: mt_layout::Shape::Rect },
    );
    assert!(!fit.overflow, "{text:?} must fit in {w}");
    fit.lines
}

fn strands(lines: &[String], words: &[&str]) -> bool {
    lines[..lines.len() - 1]
        .iter()
        .any(|l| words.iter().any(|w| l.rsplit(' ').next() == Some(w)))
}

#[test]
fn a_line_does_not_end_on_a_vietnamese_preposition() {
    // Today: ["tôi nói với", "anh rồi"] strands "với" from the word it governs.
    for (text, w) in [("tôi nói với anh rồi", 90.0), ("đó là áo của em", 50.0)] {
        let lines = lines_in(text, w);
        assert!(!strands(&lines, &["với", "của"]), "{lines:?}");
    }
}

#[test]
fn english_articles_and_prepositions_stay_with_their_noun() {
    // Today: ["look at", "the moon"] is fine but ["a gift for", "the boy"] and
    // ["I went to", "the store"] strand the preposition. ("look at the moon"
    // at width 50 has no clean break at all, so it is not a case.)
    for (text, w) in [("a gift for the boy", 110.0), ("I went to the store", 120.0)] {
        let lines = lines_in(text, w);
        assert!(!strands(&lines, &["the", "for", "at"]), "{lines:?}");
    }
}

#[test]
fn a_sentence_end_is_the_preferred_break() {
    assert_eq!(lines_in("Đi thôi! ok rồi nhé", 100.0), vec!["Đi thôi!", "ok rồi nhé"]);
}

#[test]
fn fit_shrinks_the_font_instead_of_cutting_a_word() {
    // "C\u{01B0}\u{01A1}p" is 4 chars, so at px it measures 4*px and fits whole in a 50-wide
    // box only up to px=12. The fitter must pick 12 with the word intact rather
    // than a larger size that cuts it mid-word.
    let box_ = box_of(50.0, 200.0, None);
    let fit = mt_layout::fit_text("C\u{01B0}\u{01A1}p á!?", &box_, &mono, opts(8.0, 64.0));
    assert!(!fit.overflow);
    assert_eq!(fit.font_px, 12.0, "lines={:?}", fit.lines);
    assert_eq!(fit.lines.join(" "), "C\u{01B0}\u{01A1}p á!?");
}

#[test]
fn fit_still_cuts_a_word_that_cannot_fit_whole_even_at_the_floor() {
    // 4 chars * 8px = 32 > 15 at the absolute floor too, so chunking is the only
    // way to place it; pieces must rejoin with no invented separator.
    let box_ = box_of(15.0, 300.0, None);
    let fit = mt_layout::fit_text("C\u{01B0}\u{01A1}p á!?", &box_, &mono, opts(8.0, 64.0));
    assert!(!fit.overflow);
    assert_ne!(fit.lines.join(" "), "C\u{01B0}\u{01A1}p á!?", "expected a cut: {:?}", fit.lines);
    let strip = |s: &str| s.chars().filter(|c| !c.is_whitespace()).collect::<String>();
    assert_eq!(strip(&fit.lines.join(" ")), strip("C\u{01B0}\u{01A1}p á!?"));
}

#[test]
fn line_caps_use_the_narrowest_contour_point_of_each_drawn_line() {
    // Notch at slices 7-8 (t in ~0.64-0.73). Line 4 of 5 is drawn at
    // t in [0.704, 0.776], so its cap must be the notch width (20), not a wider
    // sample elsewhere in the box.
    let slices: Vec<f64> = (0..12).map(|i| if (7..=8).contains(&i) { 0.2 } else { 1.0 }).collect();
    let box_ = box_of(100.0, 100.0, Some(slices));
    let caps = mt_layout::line_caps(&box_, mt_layout::Shape::Rect, 5, 10.0, 1.2);
    assert!(caps[4] <= 20.0 + 1e-9, "caps={caps:?}");
    assert!(caps[0] > 20.0, "caps={caps:?}");
}

#[test]
fn line_caps_flat_profile_gives_the_full_width() {
    let box_ = box_of(100.0, 100.0, Some(vec![1.0; 12]));
    assert_eq!(mt_layout::line_caps(&box_, mt_layout::Shape::Rect, 3, 10.0, 1.2), vec![100.0; 3]);
}
