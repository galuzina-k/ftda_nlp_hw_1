import json
import re
from typing import List, Optional, Dict, Tuple

import os
from tqdm import tqdm
import uvicorn
from fastapi import FastAPI, Request, Depends
from pydantic import BaseModel
from contextlib import asynccontextmanager


def pymorphy2_311_hotfix():
    from inspect import getfullargspec
    from pymorphy2.units.base import BaseAnalyzerUnit

    def _get_param_names_311(klass):
        if klass.__init__ is object.__init__:
            return []
        args = getfullargspec(klass.__init__).args
        return sorted(args[1:])

    setattr(BaseAnalyzerUnit, "_get_param_names", _get_param_names_311)


pymorphy2_311_hotfix()

import pymorphy2

morph = pymorphy2.MorphAnalyzer()
USE_MORPH = True


class LawLink(BaseModel):
    law_id: Optional[int] = None
    article: Optional[str] = None
    point_article: Optional[str] = None
    subpoint_article: Optional[str] = None


class LinksResponse(BaseModel):
    links: List[LawLink]


class TextRequest(BaseModel):
    text: str


def lemmatize_text(text: str) -> str:
    if not USE_MORPH:
        return text.lower()

    words = re.findall(r"\b\w+\b", text)
    lemmatized_words = []

    for word in words:
        parsed = morph.parse(word)[0]
        lemmatized_words.append(parsed.normal_form)

    return " ".join(lemmatized_words)


def create_lemmatized_aliases(
    input_file: str = "law_aliases.json",
    output_file: str = "law_aliases_lemmatized.json",
) -> Dict:
    print("📝 Создаем лемматизированный файл алиасов...")

    with open(input_file, "r", encoding="utf-8") as f:
        codex_aliases = json.load(f)

    lemmatized_data = {"original": codex_aliases, "lemmatized": {}}

    for law_id, aliases in tqdm(codex_aliases.items()):
        lemmatized_aliases = []

        for alias in aliases:
            lemmatized = lemmatize_text(alias)
            lemmatized_aliases.append({"original": alias, "lemmatized": lemmatized})

        lemmatized_data["lemmatized"][law_id] = lemmatized_aliases

    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(lemmatized_data, f, ensure_ascii=False, indent=2)

    print(f"✅ Лемматизированный файл сохранен: {output_file}")
    return lemmatized_data


def load_or_create_lemmatized_aliases(
    input_file: str = "law_aliases.json",
    output_file: str = "law_aliases_lemmatized.json",
) -> Dict:
    """Загружает лемматизированные алиасы"""
    if os.path.exists(output_file):
        print(f"📂 Загружаем лемматизированные алиасы из {output_file}")
        with open(output_file, "r", encoding="utf-8") as f:
            return json.load(f)
    else:
        print(f"⚠️ Файл {output_file} не найден.")
        return create_lemmatized_aliases(input_file, output_file)


@asynccontextmanager
async def lifespan(app: FastAPI):
    lemmatized_data = load_or_create_lemmatized_aliases()

    app.state.codex_aliases = lemmatized_data["original"]
    app.state.lemmatized_aliases = lemmatized_data["lemmatized"]

    print("🚀 Сервис запускается...")
    yield
    print("🛑 Сервис завершается...")


def get_codex_aliases(request: Request) -> Tuple[Dict, Dict]:
    return request.app.state.codex_aliases, request.app.state.lemmatized_aliases


app = FastAPI(
    title="Law Links Service",
    description="Cервис для выделения юридических ссылок из текста",
    version="1.0.0",
    lifespan=lifespan,
)


def split_values(value_str: str) -> List[str]:
    if not value_str:
        return []

    value_str = re.sub(r"\s+и\s+", ",", value_str.strip())
    value_str = re.sub(r"\s*,\s*", ",", value_str)
    values = [v.strip() for v in value_str.split(",") if v.strip()]
    return values if values else [value_str.strip()]


def find_law_id_by_text(
    law_text: str, codex_aliases: Dict, lemmatized_aliases: Dict
) -> Optional[int]:
    law_text_clean = law_text.strip()
    law_text_lower = law_text_clean.lower()

    # Шаг 1: Точное совпадение для аббревиатур
    for law_id, aliases in codex_aliases.items():
        for alias in aliases:
            if alias.lower() == law_text_lower:
                return int(law_id)

            # Для коротких аббревиатур
            if len(alias) <= 10 and alias.lower() in law_text_lower:
                return int(law_id)

    # Шаг 2: Лемматизация
    lemmatized_text = lemmatize_text(law_text_clean)
    text_words = set(lemmatized_text.split())

    best_match = None
    best_score = 0

    for law_id, aliases_data in lemmatized_aliases.items():
        priority_bonus = 1.5 if int(law_id) < 100 else 1.0

        for alias_info in aliases_data:
            original_alias = alias_info["original"]
            lemmatized_alias = alias_info["lemmatized"]
            alias_words = set(lemmatized_alias.split())

            key_words = text_words & alias_words

            if not key_words:
                continue

            has_type_word = any(
                word in text_words for word in ["кодекс", "конституция", "закон"]
            )
            has_specific_word = (
                len(key_words - {"российский", "федерация", "рф", "россия"}) > 0
            )

            if has_type_word and has_specific_word:
                significant_words = key_words - {
                    "российский",
                    "федерация",
                    "рф",
                    "россия",
                    "и",
                    "о",
                    "об",
                }
                score = len(significant_words) * 100 * priority_bonus

                if lemmatized_alias in lemmatized_text:
                    score *= 3

                if len(alias_words) > 8:
                    score *= 0.5

                if score > best_score:
                    best_score = score
                    best_match = int(law_id)

    return best_match


def extract_law_links(
    text: str, codex_aliases: Dict, lemmatized_aliases: Dict
) -> List[LawLink]:
    links = []

    # Базовая часть паттерна (подпункт, пункт, статья)
    base_pattern = r"""
        (?:(?:подпункт(?:ах|ов|у|ам|ами|е|ом)?|пп\.)\s+
        ([\dа-яёА-ЯЁ]+(?:\s*[,]\s*[\dа-яёА-ЯЁ]+|\s+и\s+[\dа-яёА-ЯЁ]+)*)\s+)?
        (?:(?:пункт(?:а|ов|е|у|ом|ами|ах)?|п\.|част(?:ь|и|ью|ей|ями)?)\s+
        ([\dа-яёА-ЯЁ.,-]+(?:\s+и\s+[\dа-яёА-ЯЁ.,-]+)*)\s+)?
        (?:стать(?:и|е|ей|ю|ёй|ями|я)?|ст\.)\s+
        ([\d.,-]+(?:\s+и\s+[\d.,-]+)*)
    """

    # Проход 1: Ищем аббревиатуры (НК РФ, УК РФ и т.д.)
    abbr_pattern = (
        base_pattern + r"\s+([А-ЯЁ]{2,}(?:\s+(?:РФ|России|Российской\s+Федерации))?)"
    )

    for match in re.finditer(abbr_pattern, text, re.VERBOSE | re.IGNORECASE):
        process_match(match, codex_aliases, lemmatized_aliases, links, "Аббревиатура")

    # Проход 2: Ищем полные названия ([Прилагательное] кодекса/закона)
    full_pattern = (
        base_pattern
        + r"\s+([А-ЯЁа-яё]+(?:ого|ый|ой|ая|ое|ому|ым|ом|им|ых)\s+(?:процессуального\s+)?(?:[Кк]одекс(?:а|е|ом|у)?|[Зз]акон(?:а|е|ом|у)?)(?:\s+(?:Российской\s+Федерации|России|РФ))?)"
    )

    for match in re.finditer(full_pattern, text, re.VERBOSE | re.IGNORECASE):
        process_match(
            match, codex_aliases, lemmatized_aliases, links, "Полное название"
        )

    # Проход 3: Конституция
    const_pattern = (
        base_pattern + r"\s+(Конституци[ияие]\s+(?:Российской\s+Федерации|России|РФ)?)"
    )

    for match in re.finditer(const_pattern, text, re.VERBOSE | re.IGNORECASE):
        process_match(match, codex_aliases, lemmatized_aliases, links, "Конституция")

    # Проход 4: Кодекс об/о чем-то
    koap_pattern = (
        base_pattern
        + r"\s+([Кк]одекс(?:а|е|ом|у)?\s+(?:Российской\s+Федерации|России|РФ)?\s*(?:об|о)\s+[а-яё\s]+)"
    )

    for match in re.finditer(koap_pattern, text, re.VERBOSE | re.IGNORECASE):
        process_match(match, codex_aliases, lemmatized_aliases, links, "КоАП-стиль")

    return links


def process_match(match, codex_aliases, lemmatized_aliases, links, match_type):
    subpoint_raw = match.group(1)
    point_raw = match.group(2)
    article_raw = match.group(3)
    law_name_raw = match.group(4)

    if not law_name_raw:
        return

    law_name_clean = law_name_raw.strip()
    law_name_clean = re.sub(
        r"\s+(?:объектами?|признается|для|целей|и\s+ст\.|,).*$",
        "",
        law_name_clean,
        flags=re.IGNORECASE,
    )
    law_name_clean = law_name_clean.strip()

    law_id = find_law_id_by_text(law_name_clean, codex_aliases, lemmatized_aliases)

    if not law_id or not article_raw:
        return

    articles = split_values(article_raw)
    points = split_values(point_raw) if point_raw else [None]
    subpoints = split_values(subpoint_raw) if subpoint_raw else [None]

    count = 0
    for article in articles:
        if not article:
            continue

        if subpoints[0] is not None:
            for subpoint in subpoints:
                point = points[0] if points[0] else None
                new_link = LawLink(
                    law_id=law_id,
                    article=article.strip(),
                    point_article=point.strip() if point else None,
                    subpoint_article=subpoint.strip(),
                )
                if new_link not in links:
                    links.append(new_link)
                    count += 1
        elif points[0] is not None:
            for point in points:
                new_link = LawLink(
                    law_id=law_id,
                    article=article.strip(),
                    point_article=point.strip(),
                    subpoint_article=None,
                )
                if new_link not in links:
                    links.append(new_link)
                    count += 1
        else:
            new_link = LawLink(
                law_id=law_id,
                article=article.strip(),
                point_article=None,
                subpoint_article=None,
            )
            if new_link not in links:
                links.append(new_link)
                count += 1


@app.post("/detect")
async def get_law_links(
    data: TextRequest,
    request: Request,
    aliases_tuple: Tuple[Dict, Dict] = Depends(get_codex_aliases),
) -> LinksResponse:
    """Принимает текст и возвращает список юридических ссылок"""
    codex_aliases, lemmatized_aliases = aliases_tuple
    links = extract_law_links(data.text, codex_aliases, lemmatized_aliases)
    return LinksResponse(links=links)


@app.get("/health")
async def health_check():
    """Проверка состояния сервиса"""
    return {"status": "healthy"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8978)
