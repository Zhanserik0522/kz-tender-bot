import re
from functools import lru_cache

from snowballstemmer import stemmer


RUSSIAN_STEMMER = stemmer("russian")
RUSSIAN_WORD = re.compile(r"[а-я]+")


@lru_cache(maxsize=2048)
def stem_phrase(normalized):
    return " ".join(
        RUSSIAN_STEMMER.stemWord(word) if RUSSIAN_WORD.fullmatch(word) else word
        for word in normalized.split()
    )


def matches(title, keyword):
    normalized = normalize(title)
    if keyword in normalized:
        return True
    return f" {stem_phrase(keyword)} " in f" {stem_phrase(normalized)} "


def normalize(text):
    return " ".join(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))
