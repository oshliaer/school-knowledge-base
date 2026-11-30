#!/usr/bin/env python3
"""Convert markdown card files to Anki .apkg decks.

Usage:
    python scripts/build.py                          # build all subjects
    python scripts/build.py "Вероятность и статистика 7-9"
    python scripts/build.py --output dist/
"""

import argparse
import hashlib
import re
import sys
import uuid
from html import escape as html_escape
from html import unescape as html_unescape
from pathlib import Path
from urllib.parse import quote

import genanki
import markdown
import yaml
from slugify import slugify


_SAFE_ID_MAX = 2**53 - 1  # IEEE 754 double precision safe integer limit


def make_id(name: str) -> int:
    """Generate stable integer ID from string.

    Limited to 13 hex chars (52 bits, max ~4.5e15) to stay within IEEE 754
    double precision safe integer range (integers up to 2^53-1 inclusive).
    Java's JSONObject parses JSON numbers as double, so IDs exceeding this
    range lose precision and break lookups in AnkiDroid's importer.
    """
    return int(hashlib.sha1(name.encode()).hexdigest()[:13], 16)


def _validate_id(value: int, label: str) -> None:
    """Raise ValueError if value exceeds the safe integer range for AnkiDroid."""
    if value > _SAFE_ID_MAX:
        raise ValueError(
            f"{label}: ID {value} превышает 2^53-1 ({_SAFE_ID_MAX}).\n"
            "AnkiDroid парсит JSON-числа как double и потеряет точность.\n"
            "Используйте число ≤ 9007199254740991 (например, timestamp из 13 цифр)."
        )


_md = markdown.Markdown(extensions=["tables", "fenced_code", "nl2br"])

# Python-Markdown считает \( \) \[ \] \{ \} экранированием знаков препинания
# и выбрасывает обратную косую черту. Для Anki это катастрофа: делимитеры
# MathJax \(...\) и \[...\] превращаются в обычные скобки, и формула
# показывается сырым текстом (\pm, \Delta, \frac). Поэтому математику
# вынимаем из markdown до конвертации и возвращаем в готовый HTML.
_MATH_RE = re.compile(r"\\\(.+?\\\)|\\\[.+?\\\]", re.S)


def _escape_math(text: str) -> str:
    """Экранирует только символы, ломающие HTML, не трогая LaTeX."""
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def _math_prefix(text: str) -> str:
    """Метка плейсхолдера, которой заведомо нет в тексте карточки.

    Префикс случайный и новый на каждый вызов: если в карточке встретится
    готовая последовательность вида @@MATH0@@, общая метка заменила бы
    авторский текст формулой или упала на IndexError. Восстанавливаем только
    плейсхолдеры с этим префиксом.
    """
    while True:
        prefix = f"@@MATH{uuid.uuid4().hex[:12]}"
        if prefix not in text:
            return prefix


def _split_close_braces(tex: str) -> str:
    """Раздвигает подряд идущие `}` в формулах cloze-карточек.

    Anki считает концом пропуска первую пару `}}` в поле Text. Вложенные
    группы LaTeX дают такую пару внутри формулы (`F_{\\text{упр}}`,
    `\\frac{s}{v_{\\text{ср}}}`), и пропуск обрывается на ней: остаток
    формулы становится обычным текстом, а MathJax его не рендерит. Пробел
    между закрывающими скобками в math-режиме не виден, зато пары `}}`
    больше нет.
    """
    return re.sub(r"\}(?=\})", "} ", tex)


def md_to_html(text: str, split_cloze_braces: bool = False) -> str:
    # 1. Прячем формулы: метка уникальна для вызова, markdown её не трогает,
    #    а обратная подстановка возвращает LaTeX как есть.
    prefix = _math_prefix(text)
    math_spans: list[str] = []

    def stash(m):
        span = m.group(0)
        # Пропуск, целиком лежащий внутри формулы (`\(x = {{c1::2}}\)`),
        # не трогаем: его `}}` — разделитель cloze, а не скобки LaTeX-группы.
        # Раздвигать можно только формулы без маркеров внутри.
        if split_cloze_braces and "{{c" not in span:
            span = _split_close_braces(span)
        math_spans.append(span)
        return f"{prefix}Z{len(math_spans) - 1}@@"

    text = _MATH_RE.sub(stash, text)

    # 2. Конвертируем markdown.
    _md.reset()
    html = _md.convert(text)

    # 3. Возвращаем формулы на место (экранируя лишь < > & — LaTeX не меняем).
    if math_spans:
        token_re = re.compile(re.escape(prefix) + r"Z(\d+)@@")
        html = token_re.sub(
            lambda m: _escape_math(math_spans[int(m.group(1))]), html
        )
    return html


TTS_LANG_DEFAULT = "en"

_TTS_RE = re.compile(r"\{\{tts:(.+?)\}\}", re.S)

# ^^^ on its own line (surrounded by blank lines) splits a card in two parts:
# front/back for basic, text/extra for cloze.
# Tolerates extra spaces around ^^^ and varying blank-line counts.
_SEP_RE = re.compile(r"\n[ \t]*\n[ \t]*\^\^\^[ \t]*\n[ \t]*\n")


def tts_url(phrase: str, lang: str) -> str:
    """Build a Google Translate TTS URL for a phrase.

    Возвращает именно ссылку — аудио не скачивается и не попадает в .apkg.
    Anki открывает такую ссылку во внешнем браузере, колода остаётся лёгкой.
    """
    # safe="" — в значении query-параметра экранируется всё, включая "/",
    # иначе фраза вроде "and/or" даст неоднозначный URL
    return (
        "https://translate.google.com/translate_tts"
        f"?ie=UTF-8&client=tw-ob&tl={quote(lang, safe='')}&q={quote(phrase, safe='')}"
    )


def resolve_tts(html: str, lang: str) -> str:
    """Replace {{tts:фраза}} markers with a link to the pronunciation."""

    def replace(m):
        phrase = html_unescape(m.group(1)).strip()
        if not phrase:
            return ""
        url = tts_url(phrase, lang)
        safe_phrase = html_escape(phrase, quote=True)
        # Ссылка состоит из одной иконки, поэтому доступное имя задаётся
        # через aria-label: title для скринридеров ненадёжен. lang сообщает
        # синтезатору речи, на каком языке читать фразу.
        return (
            f'<a class="tts" href="{html_escape(url, quote=True)}" '
            f'lang="{html_escape(lang, quote=True)}" '
            f'title="{safe_phrase}" aria-label="{safe_phrase}">&#128266;</a>'
        )

    return _TTS_RE.sub(replace, html)


def resolve_images(html: str, base_dir: Path, media_map: dict) -> str:
    """Replace local image src paths with flat filenames, collect media files."""

    def replace_src(m):
        src = m.group(1)
        if src.startswith(("http://", "https://", "data:")):
            return m.group(0)
        img_path = (base_dir / src).resolve()
        if not img_path.exists():
            print(f"  WARNING: image not found: {img_path}", file=sys.stderr)
            return m.group(0)
        # Hash-prefixed filename to avoid conflicts between subdeck folders
        fname = hashlib.md5(str(img_path).encode()).hexdigest()[:8] + img_path.suffix
        media_map[fname] = img_path
        return f'<img src="{fname}"'

    return re.sub(r'<img src="([^"]+)"', replace_src, html)


def parse_cards(md_file: Path, media_map: dict, tts_lang: str = TTS_LANG_DEFAULT) -> list[dict]:
    """Parse a markdown card file into a list of card dicts.

    File format:
        ---
        type: basic          # type по умолчанию: basic | basic-reversed | cloze
        tags: [tag1, tag2]   # теги по умолчанию для всех карточек файла
        ---

        ## Card with simple id

        Answer text.

        ---

        ---
        id: my-card-id       # явный id (обязательно!)
        type: basic-reversed # переопределение типа
        tags: [extra-tag]    # дополнительные теги (добавляются к общим)
        ---

        ## Card with frontmatter

        Answer text.

        ---

        ## {{c1::Cloze}} card example

        Extra info (optional)
    """
    content = md_file.read_text(encoding="utf-8").replace("\r\n", "\n")

    # Extract YAML frontmatter
    meta = {}
    if content.startswith("---\n"):
        try:
            end = content.index("\n---\n", 4)
            meta = yaml.safe_load(content[4:end]) or {}
            content = content[end + 5:].strip()
        except ValueError:
            pass

    default_type = meta.get("type", "basic")
    default_tags = [str(t) for t in meta.get("tags", [])]
    # Язык озвучки: frontmatter файла переопределяет значение из deck.yaml
    lang = str(meta.get("tts_lang") or tts_lang)

    cards = []
    # Split by card separator (--- on its own line between blank lines)
    raw_cards = re.split(r"\n\n---\n\n", content)

    for raw in raw_cards:
        raw = raw.strip()
        if not raw:
            continue

        card_type = default_type
        tags = default_tags[:]
        card_id = None

        # Проверяем, есть ли frontmatter у карточки (перед ## заголовком)
        # Формат: ---\nid: ...\ntype: ...\ntags: [...]\n---
        if raw.startswith("---\n"):
            try:
                end = raw.index("\n---\n", 4)
                card_meta = yaml.safe_load(raw[4:end]) or {}
                if "id" in card_meta:
                    card_id = card_meta["id"]
                if "type" in card_meta:
                    card_type = card_meta["type"]
                if "tags" in card_meta:
                    # Теги карточки дополняют теги файла
                    card_tags = [str(t) for t in card_meta["tags"]]
                    tags = tags + card_tags if tags else card_tags
                raw = raw[end + 5:].strip()
            except ValueError:
                pass
        else:
            # Проверяем, есть ли id: в начале карточки (перед ## заголовком)
            id_match = re.match(r"^id:\s*(\S+)\s*\n", raw)
            if id_match:
                card_id = id_match.group(1)
                raw = raw[id_match.end():].strip()

        # Auto-detect cloze by {{c1::...}} syntax
        if re.search(r"\{\{c\d+::", raw):
            card_type = "cloze"

        if card_type == "cloze":
            # Для cloze ^^^ необязателен: то, что после него, попадает в Extra
            # (перевод, пояснение) и показывается на обратной стороне.
            sep_match = _SEP_RE.search(raw)
            if sep_match:
                text_md, extra_md = raw[:sep_match.start()], raw[sep_match.end():].strip()
            else:
                text_md, extra_md = raw, ""

            text_html = resolve_tts(
                resolve_images(md_to_html(text_md, split_cloze_braces=True), md_file.parent, media_map),
                lang,
            )
            extra_html = (
                resolve_tts(resolve_images(md_to_html(extra_md), md_file.parent, media_map), lang)
                if extra_md
                else ""
            )
            cards.append({
                "type": "cloze",
                "text": text_html,
                "extra": extra_html,
                "tags": tags,
                "id": card_id,
            })
        else:
            sep_match = _SEP_RE.search(raw)
            if not sep_match:
                front_preview = raw.split('\n', 1)[0][:80]
                print(f"  WARNING: пропущена карточка без разделителя ^^^: {front_preview}...", file=sys.stderr)
                continue
            front_md, back_md = raw[:sep_match.start()], raw[sep_match.end():]
            front_md = re.sub(r"^#{1,6}\s+", "", front_md.strip())
            back_md = back_md.strip()

            front_html = resolve_tts(resolve_images(md_to_html(front_md), md_file.parent, media_map), lang)
            back_html = resolve_tts(resolve_images(md_to_html(back_md), md_file.parent, media_map), lang)

            cards.append({
                "type": card_type,
                "front": front_html,
                "back": back_html,
                "tags": tags,
                "id": card_id,
            })

    return cards


def build_models(deck_name: str, subject_dir: Path) -> dict:
    """Create genanki models with stable IDs scoped to this deck.

    Имя типа включает колоду: иначе все Markdown-колоды создают типы
    «Basic»/«Cloze», Anki делает имена уникальными в пределах коллекции и
    добавляет «+» — у пользователя появляется «Basic+++++» без указания
    колоды. ID типа считается от deck_name, а не от имени типа, поэтому
    переименование типа не ломает обновление заметок.
    """
    css_file = subject_dir / "styles.css"
    css = css_file.read_text(encoding="utf-8") if css_file.exists() else ""
    return {
        "basic": genanki.Model(
            make_id(f"{deck_name}:model:basic"),
            f"{deck_name} · Basic",
            fields=[{"name": "Front"}, {"name": "Back"}],
            templates=[{
                "name": "Card 1",
                "qfmt": "{{Front}}",
                "afmt": "{{FrontSide}}<hr id=answer>{{Back}}",
            }],
            css=css,
        ),
        "basic-reversed": genanki.Model(
            make_id(f"{deck_name}:model:basic-reversed"),
            f"{deck_name} · Basic (and reversed card)",
            fields=[{"name": "Front"}, {"name": "Back"}],
            templates=[
                {
                    "name": "Card 1",
                    "qfmt": "{{Front}}",
                    "afmt": "{{FrontSide}}<hr id=answer>{{Back}}",
                },
                {
                    "name": "Card 2",
                    "qfmt": "{{Back}}",
                    "afmt": "{{BackSide}}<hr id=answer>{{Front}}",
                },
            ],
            css=css,
        ),
        "cloze": genanki.Model(
            make_id(f"{deck_name}:model:cloze"),
            f"{deck_name} · Cloze",
            fields=[{"name": "Text"}, {"name": "Extra"}],
            templates=[{
                "name": "Cloze",
                "qfmt": "{{cloze:Text}}",
                "afmt": (
                    "{{cloze:Text}}"
                    '{{#Extra}}<hr id=answer><div class="extra">{{Extra}}</div>{{/Extra}}'
                ),
            }],
            model_type=genanki.Model.CLOZE,
            css=css,
        ),
    }


def build_subject(subject_dir: Path, output_dir: Path) -> Path | None:
    """Build a single .apkg from a subject directory.

    Returns the path to the generated .apkg, or None if the directory has no
    decks/ folder (e.g. CSV-based pipeline — skipped silently).
    """
    deck_config_path = subject_dir / "deck.yaml"
    if not deck_config_path.exists():
        raise FileNotFoundError(f"deck.yaml not found in {subject_dir}")

    config = yaml.safe_load(deck_config_path.read_text(encoding="utf-8"))
    deck_name = config["name"]
    deck_id = config.get("id") or make_id(deck_name)
    tts_lang = str(config.get("tts_lang") or TTS_LANG_DEFAULT)
    _validate_id(deck_id, f"deck.yaml 'id' в {subject_dir.name}")

    models = build_models(deck_name, subject_dir)

    top_deck = genanki.Deck(deck_id, deck_name)
    all_decks = [top_deck]
    media_map: dict[str, Path] = {}

    decks_dir = subject_dir / "decks"
    if not decks_dir.exists():
        return None  # CSV-колода или другой пайплайн — пропускаем

    # Поддерживаем оба формата:
    # 1. Файлы напрямую в decks/ (decks/01-тема.md)
    # 2. Папки с карточками (decks/01-тема/cards.md)
    md_files = sorted(decks_dir.glob("*.md"))
    subdeck_dirs = sorted(d for d in decks_dir.iterdir() if d.is_dir())

    if md_files and subdeck_dirs:
        print("  WARNING: смешанный формат (файлы и папки). Используем файлы.", file=sys.stderr)

    total_cards = 0

    if md_files:
        # Формат: файлы напрямую в decks/
        for md_file in md_files:
            print(f"  {md_file.relative_to(subject_dir)}")
            try:
                cards = parse_cards(md_file, media_map, tts_lang)
            except Exception as e:
                print(f"  ERROR in {md_file}: {e}", file=sys.stderr)
                continue

            for card in cards:
                ctype = card["type"]
                model = models.get(ctype, models["basic"])
                tags = card.get("tags", [])

                # Требуем явный id для каждой карточки
                if not card.get("id"):
                    front_preview = card.get("front", card.get("text", "???"))[:60].replace("\n", " ")
                    print(f"  WARNING: пропущена карточка без id: {front_preview}...", file=sys.stderr)
                    continue

                if ctype == "cloze":
                    note = genanki.Note(
                        model=model,
                        fields=[card["text"], card.get("extra", "")],
                        tags=tags,
                        guid=str(card["id"]),
                    )
                else:
                    note = genanki.Note(
                        model=model,
                        fields=[card["front"], card["back"]],
                        tags=tags,
                        guid=str(card["id"]),
                    )
                top_deck.add_note(note)
                total_cards += 1
    else:
        # Формат: папки с карточками (старый стиль)
        for subdeck_dir in subdeck_dirs:
            subdeck_name = f"{deck_name}::{subdeck_dir.name}"
            subdeck = genanki.Deck(make_id(subdeck_name), subdeck_name)
            all_decks.append(subdeck)

            for md_file in sorted(subdeck_dir.glob("*.md")):
                print(f"  {md_file.relative_to(subject_dir)}")
                try:
                    cards = parse_cards(md_file, media_map, tts_lang)
                except Exception as e:
                    print(f"  ERROR in {md_file}: {e}", file=sys.stderr)
                    continue

                for card in cards:
                    ctype = card["type"]
                    model = models.get(ctype, models["basic"])
                    tags = card.get("tags", [])

                    # Требуем явный id для каждой карточки
                    if not card.get("id"):
                        front_preview = card.get("front", card.get("text", "???"))[:60].replace("\n", " ")
                        print(f"  WARNING: пропущена карточка без id: {front_preview}...", file=sys.stderr)
                        continue

                    if ctype == "cloze":
                        note = genanki.Note(
                            model=model,
                            fields=[card["text"], card.get("extra", "")],
                            tags=tags,
                            guid=str(card["id"]),
                        )
                    else:
                        note = genanki.Note(
                            model=model,
                            fields=[card["front"], card["back"]],
                            tags=tags,
                            guid=str(card["id"]),
                        )
                    subdeck.add_note(note)
                    total_cards += 1

    output_dir.mkdir(parents=True, exist_ok=True)

    safe_name = slugify(deck_name)
    out_path = output_dir / f"{safe_name}.apkg"

    package = genanki.Package(all_decks)
    package.media_files = [str(p) for p in media_map.values()]
    package.write_to_file(str(out_path))

    print(f"  -> {out_path.name} ({total_cards} cards, {len(media_map)} media files)")
    return out_path


def main():
    parser = argparse.ArgumentParser(description="Build Anki decks from markdown")
    parser.add_argument("subjects", nargs="*", help="Subject directories (default: all)")
    parser.add_argument("--output", "-o", default="dist", help="Output directory")
    args = parser.parse_args()

    repo_root = Path(__file__).parent.parent
    output_dir = repo_root / args.output

    if args.subjects:
        subject_dirs = [repo_root / s for s in args.subjects]
    else:
        subject_dirs = sorted(
            p.parent for p in repo_root.rglob("deck.yaml") if p.parent != repo_root
        )

    if not subject_dirs:
        print("No subjects found (no deck.yaml files).", file=sys.stderr)
        sys.exit(1)

    for subject_dir in subject_dirs:
        print(f"\nBuilding: {subject_dir.name}")
        try:
            result = build_subject(subject_dir, output_dir)
            if result is None:
                print("  Skipped (no decks/ directory — CSV or other pipeline)")
        except Exception as e:
            print(f"FAILED: {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
