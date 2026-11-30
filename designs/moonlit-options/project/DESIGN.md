# Manga Translator · Moonlit Violet

## Brief

Editable, interactive Options design for the existing Manga Translator extension. The user requested an anime atmosphere that is cute and alluring and delegated the choice among their Reze, Nazuna Nanakusa and haimiyamio references. Selected direction: a quiet midnight reading room, warm lilac controls, blush details, and genuine anime stills. Visual expressiveness 6/10, motion 2/10, density 6/10.

The canvas uses the existing product name and Vietnamese UI. Its first view prioritizes the two distinct connections: the Manga Translator image/OCR server and the translation provider. Other existing settings remain available through the navigation.

## Source contract

- `extension/src/options.html`: existing fields, copy, actions and source-language options.
- `extension/src/options.ts`: OpenAI-compatible URL/model validation; Google Translate hides URL/model/vision; independent provider and general settings saves; reader site management.
- `extension/src/settings.ts`: local server defaults to `http://127.0.0.1:8765`, Vietnamese target language, vision enabled, consent threshold 10, maximum pages 60. Provider profile is stored in `chrome.storage.local` in the real extension.
- There is no server token field. Google Translate does not require an API key.

## Design decisions

- Navigation groups: **Kết nối & API**, **Tuỳ chọn dịch**, **Trang đọc truyện**.
- The lower-left sidebar shows a GitHub icon linking to https://github.com/IamBread2007/VTranslator (confirmed from the repository's origin remote). The user requested removal of both decorative Moonlit Violet labels from the product UI.
- Two connection sections retain separate save actions. A single primary filled action emphasizes saving the translation provider.
- Inputs use native form semantics, visible labels and explicit optional-key guidance. Vision is a checkbox because it is saved with the provider profile.
- Nazuna is the main portrait; Reze uses the user's supplied pink-background portrait (2026-11-12). Reze's full square image scales with `width: 100%`, `height: auto` and `object-fit: contain`; its `moon-reze-portrait` class keeps it independent of the older fixed-height mobile image rule. The caption sits below the image so the face stays clear on both artboards.
- The mobile header uses a small Nazuna portrait. Forms precede the larger artwork, and the navigation becomes a compact three-item row.
- Carbon's public form guidance supplies three functional principles: group by task, keep validation next to its field, distinguish saved checkbox fields from immediate toggles. The visual language is specific to this canvas.

## Visual roles

| Role | Value |
| --- | --- |
| Ground | `#15111b` |
| Panel | `#201a28` |
| Input | `#17121e` |
| Primary text | `#f5eefb` |
| Secondary text | `#b7a9c6` |
| Primary accent | `#ceb8ee` |
| Blush detail | `#efbfd0` |
| Structural border | `#44364f` |
| Input border | `#806e8f` |
| Error text | `#ffc3ca` |

Typography: Be Vietnam Pro, with a system sans-serif fallback. Desktop heading 38px, section heading 18px, body 14px, helper 12–13px. Code and URLs use the system monospace stack. Base spacing 4px, section padding 24px, panel gaps 20px, control height 48px. Rounded corners: 12px controls, 22px sections, 24px artwork. No text gradients or ambient animation.

## Prototype behavior

Play supports navigation, switching provider, editing fields, revealing a typed key, vision selection, inline validation, local draft saves, and adding/removing reader sites. Changes exist only in the component's in-memory state; reload resets them. Save feedback explicitly identifies the preview. The connection button explains that the actual health check runs in the extension, rather than inventing a successful connection. No credentials are loaded, persisted, sent, or logged.

`Mobile.dc.html` imports the existing `Main` component inside a 390 × 844 phone artboard. The same fluid layout and responsive rules power both artboards. The mobile frame scrolls; there is no fake browser or phone chrome.

## Editing

Copy and base layout live inline in `Main.dc.html`. The `accent` tweak changes repeated accent surfaces. Responsive and interaction rules come from the uploaded `moonlit.css`; if it changes, upload the new file and replace its stylesheet URL in both artboards. Images use uploaded blob URLs. Source URLs are listed in `reference/SOURCES.md`.

Verification for this canvas is limited to the claude-design `check` command, as requested by the invoked workflow. Browser rendering and visual QA are not part of this delivery.
