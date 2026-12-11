from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from decimal import Decimal

from pathlib import Path
from typing import Any

import requests
from collectors.article_types import has_official_no_abstract_exception
from collectors.issue_rights_hold import require_issue_rights_clear


GITHUB_MODELS_ENDPOINT = "https://models.github.ai/inference/chat/completions"
GITHUB_MODELS_API_VERSION = "2026-03-10"
# Optional primary provider: set DEEPSEEK_API_KEY to prefer DeepSeek over
# GitHub Models (OpenAI-compatible chat completions API).
DEEPSEEK_ENDPOINT = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-v4-flash"


def _deepseek_model() -> str:
    """Resolve the DeepSeek model, honoring the DEEPSEEK_MODEL environment
    override so operators can switch models (e.g. deepseek-reasoner) without
    code changes."""
    configured = os.environ.get("DEEPSEEK_MODEL", "").strip()
    return configured or DEEPSEEK_MODEL


GOOGLE_TRANSLATE_ENDPOINT = "https://translate.googleapis.com/translate_a/single"
GOOGLE_MIN_REQUEST_INTERVAL_SECONDS = float(
    os.getenv("GOOGLE_TRANSLATE_MIN_INTERVAL", "2.0")
)
_last_google_request_at = 0.0
DEFAULT_MODEL = "openai/gpt-4.1"
PROMPT_VERSION = "academic-door-abstract-zh-v2"
NUMBER_PATTERN = re.compile(
    # Attached alphanumeric terms are protected as complete tokens by
    # ``_protect_numbers``. Keep them outside this legacy numeric validator so
    # previously published translations remain backward-compatible.
    r"(?<![A-Za-z0-9_])"
    r"(?P<number>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?)"
    r"(?P<percent_word>\s+(?:percent|per\s+cent))?"
    r"(?:st|nd|rd|th|s)?"
    r"(?![A-Za-z0-9_])"
    ,
    re.IGNORECASE,
)
CJK_PATTERN = re.compile(r"[\u3400-\u9fff]")
# A numeric sentinel is intentionally used because the numeric-protection layer
# guarantees that the translation service cannot rewrite it.
GOOGLE_SECTION_MARKER = "9876543210123456789"
NUMBER_WORDS_ZH = {
    "zero": "零",
    "one": "一",
    "two": "二",
    "three": "三",
    "four": "四",
    "five": "五",
    "six": "六",
    "seven": "七",
    "eight": "八",
    "nine": "九",
    "ten": "十",
    "eleven": "十一",
    "twelve": "十二",
    "thirteen": "十三",
    "fourteen": "十四",
    "fifteen": "十五",
    "sixteen": "十六",
    "seventeen": "十七",
    "eighteen": "十八",
    "nineteen": "十九",
    "twenty": "二十",
    "first": "第一",
    "second": "第二",
    "third": "第三",
    "fourth": "第四",
    "fifth": "第五",
    "sixth": "第六",
    "seventh": "第七",
    "eighth": "第八",
    "ninth": "第九",
    "tenth": "第十",
    "thirty": "三十",
    "forty": "四十",
    "fifty": "五十",
    "sixty": "六十",
    "seventy": "七十",
    "eighty": "八十",
    "ninety": "九十",
    "hundred": "百",
    "thousand": "千",
    "million": "百万",
    "billion": "十亿",
}
MONTH_WORDS_ZH = {
    "January": "一月",
    "February": "二月",
    "March": "三月",
    "April": "四月",
    "May": "五月",
    "June": "六月",
    "July": "七月",
    "August": "八月",
    "September": "九月",
    "October": "十月",
    "November": "十一月",
    "December": "十二月",
}
MONTH_EN_INDEX = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
CHINESE_MONTH_PATTERN = re.compile(
    r"(?<![一二三四五六七八九十])"
    r"(一月|二月|三月|四月|五月|六月|七月|八月|九月|十月|十一月|十二月)"
    r"(?![一二三四五六七八九十])"
)


def _month_numbers(value: str) -> list[str]:
    """Month names are numeric values; ``July 2006`` equals ``7月``."""
    numbers: list[str] = []
    for name, index in MONTH_EN_INDEX.items():
        month_with_year = re.compile(
            rf"\b{name}\b(?=\s+(?:19|20)\d{{2}}\b)",
            flags=re.IGNORECASE,
        )
        month_with_day_year = re.compile(
            rf"\b(?P<month>{name})\b\s+\d{{1,2}}(?:st|nd|rd|th)?\s*,?\s+(?:19|20)\d{{2}}\b",
            flags=re.IGNORECASE,
        )
        month_after_preposition = re.compile(
            rf"\b(?:in|from|through|until|between|during|as of|to|after|before|since|by)"
            rf"\s+(?:the\s+)?(?P<month>{name})\b",
            flags=re.IGNORECASE,
        )
        seen_spans: set[tuple[int, int]] = set()
        for _match in month_with_year.finditer(value):
            span = (_match.start(), _match.end())
            if span not in seen_spans:
                seen_spans.add(span)
                numbers.append(str(index))
        for _match in month_with_day_year.finditer(value):
            span = _match.span("month")
            if span not in seen_spans:
                seen_spans.add(span)
                numbers.append(str(index))
        for _match in month_after_preposition.finditer(value):
            span = _match.span("month")
            if span not in seen_spans:
                seen_spans.add(span)
                numbers.append(str(index))
    for index, month_cn in enumerate(MONTH_WORDS_ZH.values(), start=1):
        for _match in CHINESE_MONTH_PATTERN.finditer(value):
            if _match.group(0) == month_cn:
                numbers.append(str(index))
    month_period_pattern = re.compile(
        r"\b(\d{4})M(0?[1-9]|1[0-2])\b",
        flags=re.IGNORECASE,
    )
    for _match in month_period_pattern.finditer(value):
        numbers.append(_match.group(1))
        numbers.append(str(int(_match.group(2))))
    return numbers


NUMBER_WORD_VALUES = {
    word: index
    for index, word in enumerate(
        (
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
            "twenty",
        )
    )
}
NUMBER_WORD_VALUES.update(
    {
        "thirty": 30,
        "forty": 40,
        "fifty": 50,
        "sixty": 60,
        "seventy": 70,
        "eighty": 80,
        "ninety": 90,
    }
)
NUMBER_VALUES_ZH = {
    value: NUMBER_WORDS_ZH[word]
    for word, value in NUMBER_WORD_VALUES.items()
}
CENTURY_ORDINAL_VALUES = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
    "twenty-first": 21,
}


class TranslationError(RuntimeError):
    pass


TERMINAL_PROVIDER_STATUS_CODES = {400, 401, 403, 404, 410, 422}


class ProviderUnavailableError(TranslationError):
    def __init__(self, provider: str, status_code: int) -> None:
        self.provider = provider
        self.status_code = status_code
        super().__init__(
            f"{provider} unavailable for this run (HTTP {status_code})"
        )


def _extract_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise TranslationError("Model response did not contain a JSON object")
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as error:
            raise TranslationError("Model response contained invalid JSON") from error
    if not isinstance(data, dict):
        raise TranslationError("Model response must be a JSON object")
    return data


# Numbers that label studies, figures, tables, models, etc. are identifiers,
# not reported numeric results. Translators legitimately render "Study 2" as
# "研究二" or drop the digit, so these must not trip the numeric fidelity gate.
IDENTIFIER_EN = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?:study|experiment|figure|table|model|section|appendix|equation|"
    r"hypothesis|column|row|part|step|panel|scenario|test|trial|wave|round|stage|phase|phases|studies|"
    r"cohort|group|sample|survey|task|condition|session|block|version|"
    r"chapter|bill|article|act|title|clause|provision|rule|law|regulation|"
    r"specification)\s*$"
)
IDENTIFIER_EN_LIST = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?:studies|experiments|figures|tables|models|sections|appendices|equations|"
    r"hypotheses|panels|scenarios|tests|trials|waves|rounds|stages|phases|"
    r"chapters|clauses|rules|regulations|specifications)"
    r"\s+\d{1,3}(?:(?:\s*,\s*|\s+(?:and|or)\s+)\d{1,3})*"
    r"(?:\s*,?\s*(?:and|or)\s*)$"
)
# Chinese label nouns that fuse with ordinals ("实验2" = Experiment 2,
# "第2轮" = Round 2). Longer words are matched first; single-character labels
# must not be the tail of a longer verb or noun ("进行2.1%" is a statistic,
# not a row/column label; "around" must not match "round").
IDENTIFIER_CJK_WORDS = [
    "实验",
    "研究",
    "图表",
    "模型",
    "步骤",
    "阶段",
    "测试",
    "试验",
    "版本",
    "样本",
    "调查",
    "任务",
    "条件",
    "会话",
    "章节",
    "附录",
    "方程",
    "场景",
    "轮次",
    "图",
    "表",
    "行",
    "列",
    "轮",
    "组",
    "版",
    "步",
    "项",
    "条",
    "块",
    "章",
    "节",
    "期",
    "批",
    "号",
    "层",
]
IDENTIFIER_CJK_SORTED = sorted(IDENTIFIER_CJK_WORDS, key=len, reverse=True)


def _cjk_identifier_label(prefix: str) -> str | None:
    """Return the Chinese identifier label directly preceding the number,
    allowing whitespace between the label and the ordinal ("实验 1")."""
    stripped = prefix.rstrip(' \t')
    for label in IDENTIFIER_CJK_SORTED:
        if not stripped.endswith(label):
            continue
        before = stripped[: len(stripped) - len(label)]
        if len(label) == 1 and before and CJK_PATTERN.match(before[-1]):
            # Single-char labels are often the tail of a longer word
            # ("进行2.1%"). Require a boundary before them.
            continue
        return label
    return None


def _is_identifier_number(value: str, match: re.Match[str]) -> bool:
    prefix = value[: match.start()]
    if IDENTIFIER_EN.search(prefix):
        return True
    digits = re.sub(r"[^0-9]", "", str(match.group("number")))
    if len(digits) <= 3 and IDENTIFIER_EN_LIST.search(prefix):
        return True
    if _cjk_identifier_label(prefix) is not None:
        # Chinese label nouns fuse with the ordinal ("研究2" = Study 2), but
        # the same noun is also a verb before years ("研究1959古巴革命" =
        # studying the 1959 Cuban Revolution). Labels are small ordinals;
        # 4-digit years and statistics must keep counting.
        return len(digits) <= 3
    if prefix.rstrip(' \t').endswith("第"):
        # "第2轮" / "第3阶段": the ordinal marker precedes the digit and the
        # label noun follows it. Same small-ordinal rule as above.
        rest = value[match.end() :].lstrip()
        return (
            any(rest.startswith(label) for label in IDENTIFIER_CJK_SORTED)
            and len(digits) <= 3
        )
    return False


CURRENCY_PREFIX_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:EUR|USD|GBP|CNY|JPY|CHF|CAD|AUD|HKD|SGD|NZD|SEK|NOK|DKK|PLN|RMB|NTD|TWD)"
    r"\s*(?P<amount>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
)

# Quantities written without a space between the number and a compact unit are
# common in economics abstracts.  The generic matcher intentionally excludes
# attached alphanumeric identifiers, so capture the small, explicit unit set
# here.  Only the quantity is audited: the exponent in ``1km2`` is part of the
# unit and may naturally become ``平方公里`` in Chinese.
ATTACHED_QUANTITY_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"(?P<number>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?:pp|bps?|km(?:2|3|²|³)?|m(?:2|3|²|³)|cm(?:2|3|²|³)|"
    r"mm(?:2|3|²|³)|kg|mg|ha|mph|kph|US\$)(?![A-Za-z0-9_])"
)


def _canonical_number(number: str) -> str:
    """Normalize a matched number for multiset comparison.

    Thousand separators (``5,503``) and currency-prefixed amounts
    (``EUR190``) are the same value whether the translation keeps the comma
    or writes ``5503``/``190欧元``; strip commas and the currency prefix so
    both sides compare equal.
    """
    return number.replace("\u2212", "-").lstrip("+").replace(",", "")


def _numbers(value: str) -> list[str]:
    values: list[str] = []
    protected_spans: list[tuple[int, int]] = []
    for match in CURRENCY_PREFIX_PATTERN.finditer(value):
        protected_spans.append(match.span())
        values.append(_canonical_number(match.group("amount")))
    for match in ATTACHED_QUANTITY_PATTERN.finditer(value):
        protected_spans.append(match.span())
        values.append(_canonical_number(match.group("number")))
    for match in NUMBER_PATTERN.finditer(value):
        # Currency-prefixed amounts and attached quantities were already
        # captured above; do not count their digits a second time.
        if any(start <= match.start() < end for start, end in protected_spans):
            continue
        # Unit exponents such as ``year−1`` are commonly rendered as “每年” in
        # Chinese. They describe a denominator, not a reported numeric result.
        if (
            match.start() > 1
            and value[match.start() - 1] == "−"
            and value[match.start() - 2].isalpha()
        ):
            continue
        if _is_identifier_number(value, match):
            continue
        number = _canonical_number(match.group("number"))
        if match.group("percent_word") and not number.endswith("%"):
            number += "%"
        elif (
            not number.endswith("%")
            and value[match.end() :].lstrip().startswith("%")
        ):
            number += "%"
        values.append(number)
    return values


def _identifier_numbers(value: str) -> list[str]:
    """Numbers that the numeric validator skips because they are section,
    table or figure identifiers rather than reported data values.

    The source side skips them (``Section 5503``), so a translation that
    renders the identifier with the Arabic digit (``第5503条``) must get the
    same exemption instead of being flagged as an invented number.
    """
    return [
        _canonical_number(match.group("number"))
        for match in NUMBER_PATTERN.finditer(value)
        if _is_identifier_number(value, match)
    ]


# ---------------------------------------------------------------------------
# Semantic numeric canonicalization for translation validation.
#
# The historical validator compared the *surface tokens* emitted by ``_numbers``
# on each side (e.g. "100" vs "100000000").  That misses the quantity semantics
# of scale words, so ``100 million`` (100,000,000) and ``100000000`` failed to
# match, while ``$1.0 million`` (1,000,000) and ``1.0万美元`` (10,000) wrongly
# matched because both surface as "1.0".  ``_semantic_numbers`` canonicalizes a
# numeric expression into its reported quantity so equivalent renderings compare
# equal and scale errors are still detected (fail closed, no allowlist).
# ---------------------------------------------------------------------------

_ENG_SCALE_WORDS = {
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
    "bn": 1_000_000_000,
    "trillion": 1_000_000_000_000,
    "mil": 1_000_000,
    "hundred": 100,
}
# 百万=1e6, 千万=1e7, 亿=1e8, 十亿=1e9.  The compound CJK scales must be tried
# before their component units so "百万" is not read as "百"+"万".
_CN_SCALE_WORDS = {
    "万亿": 1_000_000_000_000,
    "十亿": 1_000_000_000,
    "千万": 10_000_000,
    "百万": 1_000_000,
    "亿": 100_000_000,
    "千": 1_000,
    "万": 10_000,
}

_CURRENCY_CHARS = r"USD|EUR|GBP|CNY|RMB|NTD|TWD|\$|€|£|¥"
# Arabic/currency amount followed by an English scale word.
_ENG_SCALED_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:(?P<currency>" + _CURRENCY_CHARS + r")\s*)?"
    r"(?P<amount>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<scale>thousand|million|billion|bn|trillion|mil)"
    r"(?![A-Za-z0-9])"
)
# Arabic/currency amount followed by a Chinese scale unit.
_CN_SCALED_RE = re.compile(
    r"(?<![\d])"
    r"(?:(?P<currency>" + _CURRENCY_CHARS + r")\s*)?"
    r"(?P<amount>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<scale>万亿|十亿|千万|百万|亿|千|万)"
    r"(?![0-9])"
)
# A bare singular scale word directly modifying an explicit currency noun is
# still an exact quantity. This covers proper names such as "Million Baht
# Village Fund" without treating indefinite plurals such as "millions of
# people" as exactly 1,000,000.
_EN_BARE_CURRENCY_SCALE_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?P<scale>million|billion|trillion)"
    r"\s+(?:baht|dollars?|euros?|pounds?|yuan|renminbi|yen|rupees?)\b"
)

# English cardinal number words and a unified written-number phrase matcher.
_EN_CARD_VALUES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
    "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
    "ninety": 90,
}
_EN_CARD_PATTERN = (
    r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r"(?:[-\s](?:one|two|three|four|five|six|seven|eight|nine))?"
    r"|(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen)"
    r"|(?:a|an)"
)
# Written cardinal + optional English scale + optional measure/percent unit.
# This covers "thirty-five percent", "one hundred years", "two decades",
# "forty-year", "ninety-eight", and "three million" in one pass.
_EN_ORDINAL_BASE_VALUES = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14,
    "fifteenth": 15, "sixteenth": 16, "seventeenth": 17,
    "eighteenth": 18, "nineteenth": 19,
    "twentieth": 20, "thirtieth": 30, "fortieth": 40, "fiftieth": 50,
    "sixtieth": 60, "seventieth": 70, "eightieth": 80, "ninetieth": 90,
}
_EN_ORDINAL_TENS_VALUES = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_EN_ORDINAL_ONES_VALUES = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9,
}
_EN_TEMPORAL_ORDINAL_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?P<ordinal>(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|"
    r"tenth|eleventh|twelfth|thirteenth|fourteenth|fifteenth|sixteenth|"
    r"seventeenth|eighteenth|nineteenth|twentieth|thirtieth|fortieth|"
    r"fiftieth|sixtieth|seventieth|eightieth|ninetieth|"
    r"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)[- ]"
    r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)))"
    r"\s+(?:years?|months?|weeks?|days?|decades?|centuries?)\b"
)


def _english_temporal_ordinal_value(word: str) -> int | None:
    normalized = word.lower().replace("-", " ").strip()
    if normalized in _EN_ORDINAL_BASE_VALUES:
        return _EN_ORDINAL_BASE_VALUES[normalized]
    parts = normalized.split()
    if len(parts) == 2:
        tens = _EN_ORDINAL_TENS_VALUES.get(parts[0])
        ones = _EN_ORDINAL_ONES_VALUES.get(parts[1])
        if tens is not None and ones is not None:
            return tens + ones
    return None


_EN_NUMBER_UNIT_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?P<num>" + _EN_CARD_PATTERN + r")"
    r"(?P<scale>\s+(?:hundred|thousand|million|billion|trillion))?"
    r"(?:[\s-]+(?P<unit>decades?|years?|centuries?|months?|weeks?|days?|percent|per\s+cent|percentage[-\s]*points?))?"
    r"(?![A-Za-z])"
)
# A quantity written with the metric unit "kt" / "kilotonne(s)" (e.g. "3.5 kt").
_KT_UNIT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"(?P<amount>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?:kt|kilotonnes?)\b"
    r"(?![A-Za-z0-9])"
)
# Collapse a stray infix quantifier in a likely mis-typed Chinese numeral
# ("二数十年" -> "二十年") without touching genuine fuzzy quantifiers
# ("数十" has no preceding digit; "三十多年" has "多" before the unit tail).
_CN_INFIX_COLLAPSE_RE = re.compile(
    r"(?<=[零〇一二两三四五六七八九十百千万亿])[数多几余](?=[十百千万亿])"
)
_CN_UNIT_CHARS = "十百千万亿"
# True indefinite-quantifier chars.  Approximation adverbs ("近/约/超/逾/余/过")
# precede a *precise* numeral ("近一百万") and must NOT suppress it; only a
# run that does not start with a cardinal digit ("数百万", "数十") is indefinite.
_CN_INDEFINITE_PREFIXES = "数几上成多" + "若干"



# --- Stage C-P2 shared-scale / abbreviation / fraction / fold helpers ---
# Shared-scale range ("585.9 to 598.4 billion", "$0.79-$11.91 million", "2.3-3.5 kt"):
_EN_RANGE_SCALED_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:(?P<cur_a>" + _CURRENCY_CHARS + r")\s*)?"
    r"(?P<a>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?:to|[-–—])\s*"
    r"(?:(?P<cur_b>" + _CURRENCY_CHARS + r")\s*)?"
    r"(?P<b>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<scale>thousand|million|billion|bn|trillion|mil|kt|kilotonnes?|kilotonne)\b"
    r"(?![A-Za-z0-9])"
)
# In this explicit land-area unit, the final `M ha` means million hectares
# for both ends of the range. Do not generalize this to bare M/m, which can
# denote other units or symbols.
_EN_RANGE_MILLION_HECTARES_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<a>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?:to|[-–—]|(?:扩大|增长|增加|上升|下降|减少|降低)?(?:至|到))\s*"
    r"(?P<b>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*M\s+ha\b"
)
# Chinese shared-scale range ("849至867亿美元"):
_CN_RANGE_SCALED_RE = re.compile(
    r"(?<![\d])"
    r"(?:(?P<cur_a>" + _CURRENCY_CHARS + r")\s*)?"
    r"(?P<a>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?:至|到|[-–—])\s*"
    r"(?:(?P<cur_b>" + _CURRENCY_CHARS + r")\s*)?"
    r"(?P<b>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<scale>万亿|十亿|千万|百万|亿|千|万)"
    r"(?![0-9])"
)
# English "M" = million shorthand, case-sensitive ("$18.5 M"):
_EN_MILLION_ABBREV_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:(?P<currency>" + _CURRENCY_CHARS + r")\s*)?"
    r"(?P<amount>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*M\b"
    r"(?![A-Za-z0-9])"
)
# Written fraction + scale ("half a billion", "three-quarters of a million"):
_EN_FRACTION_SCALE_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?P<num>half|one\s+half|one\s+quarter|three\s*[- ]?quarters|two\s*[- ]?thirds|one\s*[- ]?third)\b"
    r"(?:\s+(?:of\s+)?(?:an?\s+)?(?P<scale>thousand|million|billion|trillion))"
)
# English fold multiplier ("a thousandfold", "tenfold"):
_EN_FOLD_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?:"
    r"(?:(?:an?\s+)?(?P<scale>hundred|thousand|million|billion|trillion|ten|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety))\s*"
    r"|(?P<cardinal>" + _EN_CARD_PATTERN + r")[-\s]*"
    r")"
    r"(?P<fold>fold)\b"
    r"(?![A-Za-z])"
)
# Bare "points" can measure a numerical *index* (e.g. AQI 0.772 points),
# not percentage-point changes. Only explicitly percent-qualified units count
# as percentages; leaving bare points as numeric scalars prevents false errors.
# English "percentage points" ("by 5.1 percentage points"):
_EN_PERCENTAGE_POINTS_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?P<amount>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"[-\s]*(?:percentage[-\s]*points?|pp|p\.p\.|pct)(?![A-Za-z0-9_])"
)
_EN_WRITTEN_PERCENTAGE_POINTS_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?P<amount>" + _EN_CARD_PATTERN + r")"
    # Written number and unit must be separated: "app" is not "a pp" (1%).
    r"(?:\s+|-)(?:percentage[-\s]*points?|pp|p\.p\.|pct)(?![A-Za-z0-9_])"
)
_EN_DECADE_AND_HALF_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:a\s+|one\s+)?decade\s+and\s+a\s+half\b"
)

# A percentage-point unit can be inherited by a following *rate/probability*
# outcome in the same sentence.  AEJPOL DOI 10.1257/pol.20240361 uses
# "... 14 percentage points (pp), the likelihood ... by 19 points".
# This bounded syntax MUST NOT turn unrelated bare index/AQI points into %.
_EN_RATE_CONTEXT_POINTS_RE = re.compile(
    r"(?i)\bpercentage\s+points?(?:\s*\(pp\))?"
    r"(?P<outcome>[^.!?\n]{0,200}?\b(?:likelihood|probability|rate|share)\b"
    r"[^.!?\n]{0,120}?\bby\s+)"
    r"(?P<amount>\d+(?:\.\d+)?)\s+points\b"
)
_EN_INDEX_POINT_CONTEXT_RE = re.compile(
    r"(?i)\b(?:AQI|index|indices|score|scores|rating|ratings|basis)\b"
)

# English "percentage points" range ("3.6-6.9 percentage points"):
_EN_PERCENTAGE_POINTS_RANGE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?P<a>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?:to|[-–—])\s*"
    r"(?P<b>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"[-\s]*(?:percentage[-\s]*points?|pp|p\.p\.|pct)(?![A-Za-z0-9_])"
)

# English written-cardinal percent range ("three to six percent"):
_EN_PERCENT_RANGE_WRITTEN_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?P<a>" + _EN_CARD_PATTERN + r")"
    r"\s*(?:to)\s*"
    r"(?P<b>" + _EN_CARD_PATTERN + r")"
    r"\s*(?:percent|per\s+cent)\b"
)
# English shared-unit percentage-point list ("8.2, 15.4, and 40 percentage points"):
_EN_PERCENTAGE_POINTS_LIST_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?P<list>[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?:\s*(?:,|,?\s*(?:and|&)\s*)\s*[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)*)"
    r"\s*percentage\s+points?\b"
)
# Chinese percent prefix ("百分之九十八" -> 98%):
_CN_PERCENT_RE = re.compile(
    r"(?<![\u4e00-\u9fff])"
    r"百分之"
    r"(?P<amount>[+\-\u2212]?(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万亿]+))"
)
# Chinese "percentage points" (三到六个百分点 / 三个百分点):
_CN_PERCENT_POINT_RE = re.compile(
    r"(?<![\d.])"
    r"(?P<value>[零〇一二两三四五六七八九十百千万亿]+|[+\-\u2212]?[\d.]+)"
    r"\s*个?\s*百分点"
)
_CN_PERCENT_RANGE_RE = re.compile(
    r"(?<![\d.])"
    r"(?P<a>[零〇一二两三四五六七八九十百千万亿]+|[+\-\u2212]?[\d.]+)"
    r"\s*(?:到|至|-|和|及|与)\s*"
    r"(?P<b>[零〇一二两三四五六七八九十百千万亿]+|[+\-\u2212]?[\d.]+)"
    r"\s*个?\s*百分点"
)

# Chinese shared-unit percentage-point list ("8.2、15.4和40个百分点"):
_CN_PERCENT_POINT_LIST_RE = re.compile(
    r"(?<![\d.])"
    r"(?P<list>(?:[零〇一二两三四五六七八九十百千万亿]+|[+\-\u2212]?[\d.]+)"
    r"(?:[、，和及与]+(?:[零〇一二两三四五六七八九十百千万亿]+|[+\-\u2212]?[\d.]+))+)"
    r"\s*个?\s*百分点"
)
# Chinese "half a <scale>" (半个百万, 半百万):
_CN_HALF_SCALE_RE = re.compile(
    r"(?P<half>半)\s*(?:个|的)?\s*(?P<scale>万亿|十亿|千万|百万|亿|千|万)"
)

_EN_FRACTION_FACTORS = {
    "half": 0.5, "one half": 0.5, "one quarter": 0.25,
    "three quarters": 0.75, "two thirds": 2.0/3.0, "one third": 1.0/3.0,
}
_EN_FOLD_VALUES = {
    "hundred": 100, "thousand": 1000, "million": 1000000, "billion": 1000000000,
    "trillion": 1000000000000, "ten": 10, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
# Measure/classifier chars that make a single Chinese digit a real count
# rather than an identifier ordinal ("研究三" vs "研究三种"):
_CN_MEASURE_CHARS = set(
    "个个种名年月日岁人组次篇类项位元倍家户套张台辆件条款轮期版批量层款名点斤千克"
)

def _en_cardinal_value(phrase: str) -> "int | None":
    """Parse a written English cardinal phrase into an integer.

    Supports simple ("fifteen", "one"), hyphen/space compounds ("thirty-five",
    "twenty one"), and composites ("one hundred", "five thousand").
    """
    parts = [p for p in re.split(r"[-\s]+", phrase.strip().lower()) if p]
    if not parts:
        return None
    if len(parts) == 1 and parts[0] in ("a", "an"):
        return 1
    if all(p in _EN_CARD_VALUES for p in parts):
        # No scale word: a single word or a tens+ones compound ("thirty five").
        if len(parts) == 1:
            return _EN_CARD_VALUES[parts[0]]
        tens = _EN_CARD_VALUES.get(parts[0])
        ones = _EN_CARD_VALUES.get(parts[1])
        if tens is not None and ones is not None and parts[0] in {
            "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty",
            "ninety",
        }:
            return tens + ones
        return None
    total = 0
    for part in parts:
        if part in _EN_CARD_VALUES:
            total += _EN_CARD_VALUES[part]
        elif part == "hundred":
            total = (total or 1) * 100
        elif part == "thousand":
            total = (total or 1) * 1000
        elif part == "million":
            total = (total or 1) * 1_000_000
        elif part == "billion":
            total = (total or 1) * 1_000_000_000
        elif part == "trillion":
            total = (total or 1) * 1_000_000_000_000
        else:
            return None
    return total


def _is_english_century_ordinal(value: str, match: "re.Match[str]") -> bool:
    """True when a written number is a descriptor (century/fraction/pronoun/compound).

    The ``of`` / possessive / non-count-compound exemptions apply ONLY when the
    matched phrase carries no scale and no measure unit.  This keeps genuine
    quantities such as "two decades of ...", "six decades of ..." and
    "ninety-eight percent of ..." from being silently exempted, while still
    exempting partitives ("one of the ...", "one's rival") and method/compound
    descriptors ("two-way", "one-step", "two-quantile-regression").
    """
    rest = value[match.end():].lstrip()
    if rest.startswith("century") or rest.startswith("centuries"):
        return True
    # A compound ordinal such as "twenty-first century" is a calendar-era
    # descriptor, not a reported quantity. The cardinal matcher sees only
    # "twenty"; exempt it when the remainder is the ordinal suffix + century.
    if re.match(
        r"(?:-\s*)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)"
        r"\s+centur(?:y|ies)\b",
        rest,
        re.IGNORECASE,
    ):
        return True
    if re.match(
        r"(?:[-\s])?(?:quarters?|halves?|half|thirds?|fourths?|fifths?|"
        r"sixths?|sevenths?|eighths?|ninth|tenths?|hundredths?|thousandths?)",
        rest,
        re.IGNORECASE,
    ):
        return True
    unit = (match.group("unit") or "").strip().lower()
    scale = (match.group("scale") or "").strip().lower()
    if unit or scale:
        return False
    num = match.group("num").strip().lower()
    prefix = value[: match.start()].rstrip()
    # "One-Child Policy" is a lexicalized policy name. Its standard Chinese
    # rendering ("独生子女政策") preserves the concept without a literal numeric
    # one, so treating the written cardinal as a measured quantity creates a
    # false-positive semantic-number failure. Keep the exemption deliberately
    # narrow: ordinary "one child" and other one-child compounds still count.
    if num == "one" and re.match(
        r"[-\u2011\u2013\u2014]child\s+polic(?:y|ies)\b",
        rest,
        re.IGNORECASE,
    ):
        return True
    if num == "one" and re.search(
        r"\b(?:the|best|known|best\s+known|same|other|another)\s*$",
        prefix,
        re.IGNORECASE,
    ):
        if re.match(
            r"(?:\b(?:being|that|which|who|is|was|has|had|will|would|when)\b|[.,;:!?) ]|$)",
            rest,
            re.IGNORECASE,
        ):
            return True
    # Singular partitive pronoun "one of the ..." can be omitted as prose,
    # but a quantified subset ("twenty-two of the 25 pairs") is a measured
    # count.  Never exempt its written cardinal: doing so rejects a faithful
    # Chinese "22 of 25" and would silently miss a wrong "23 of 25".
    if num == "one" and re.match(r"of\b", rest, re.IGNORECASE):
        return True
    # Possessive and non-count method descriptors (one's rival, two-way,
    # one-step, two-quantile-regression) are not numeric measurements.
    if re.match(r"(?:\'s|[-\s](?:steps?|ways?|folds?|sided|to-one|"
                r"to-two|to-three|to-four|degree|degrees|period|periods|"
                r"sample|samples|stage|stages|round|rounds|order|orders|"
                r"quantile|quantiles|regression|regressions)\b)",
                rest, re.IGNORECASE):
        return True
    return False
def _is_chinese_century(value: str, match: "re.Match[str]") -> bool:
    """True when a Chinese numeral is a century descriptor (not a data value)."""
    rest = value[match.end():].lstrip()
    return rest.startswith("世纪")
_FUZZY_CN_PREFIXES = "数几上成近约超逾余过多少"


def _quantity_token(value: "Decimal | int") -> str:
    """Render a semantic quantity as a canonical integer-or-decimal string.

    Uses ``decimal.Decimal`` (exact base-10 arithmetic) so ``1.033 billion``
    canonicalizes to ``1033000000`` without binary floating-point residue.
    """
    if isinstance(value, int):
        value = Decimal(value)
    normalized = value.normalize()
    if normalized == normalized.to_integral_value():
        return str(int(normalized))
    text = format(normalized, "f").rstrip("0").rstrip(".")
    return text or "0"


def _scaled_token(amount: str, scale: int) -> str:
    """Multiply a (already canonicalized) amount string by a scale factor.

    The multiplication is performed in exact decimal arithmetic so scale
    conversion never introduces binary-float artifacts.
    """
    try:
        value = Decimal(_canonical_number(amount)) * Decimal(scale)
    except (ValueError, ArithmeticError):
        return _canonical_number(amount)
    return _quantity_token(value)

def _is_chinese_identifier_ordinal(value: str, match: re.Match[str]) -> bool:
    """True when a Chinese-numeral run marks a small identifier ordinal."""
    prefix = value[: match.start()]
    if _cjk_identifier_label(prefix) is not None:
        digits = str(_parse_chinese_numeral(match.group(0)))
        return len(digits) <= 3
    return False


# A single Chinese digit drawn from a larger numeral run is handled by step 5;
# this targets only standalone single-digit count words ("三年", "五组").
_CN_NUM_CHARS = "零〇一二两三四五六七八九十百千万亿"
_SINGLE_CN_DIGIT_RE = re.compile(
    r"(?<![" + _CN_NUM_CHARS + r"])"
    r"(?P<digit>[零〇一二两三四五六七八九十])"
    r"(?![" + _CN_NUM_CHARS + r"])"
)


def _is_identifier_ordinal_context(value: str, match: re.Match[str]) -> bool:
    """True when a single Chinese digit marks an ordinal (研究三 / 第2)."""
    prefix = value[: match.start()]
    # A digit followed by a measure/classifier is a real count, not an ordinal
    # ("研究三种" = three types vs "研究三" = Study 3).
    if match.end() < len(value) and value[match.end()] in _CN_MEASURE_CHARS:
        return False
    if _cjk_identifier_label(prefix) is not None:
        return True
    return prefix.rstrip(" \t").endswith("第")
def _single_cn_digit_values(value: str) -> list[str]:
    """Return canonical quantity strings for standalone single Chinese digits.

    Only 一..九 / 两(2) / 十(10) / 零.〇(0) are considered; 百/千/万/亿 alone are
    too ambiguous ("百姓") and are ignored.  Ordinal contexts are excluded.
    """
    out: list[str] = []
    for match in _SINGLE_CN_DIGIT_RE.finditer(value):
        digit = match.group("digit")
        if _is_identifier_ordinal_context(value, match):
            continue
        if digit == "十":
            out.append("10")
        elif digit in ("零", "〇"):
            out.append("0")
        else:
            out.append(str(CN_DIGITS[digit]))
    return out


def _reconcile_single_cn_digits(
    translated_text: str,
    source_numbers: "Counter[str]",
    translated_numbers: "Counter[str]",
) -> None:
    """Source-aware reconciliation of single Chinese digits.

    A single Chinese digit in the translation is counted as a quantity only when
    the source reliably carries that exact value beyond what the translation
    already accounts for in Arabic.  This is fail closed: a translation cannot
    fabricate a numeric value just by containing "三".
    """
    added: list[str] = []
    for token in _single_cn_digit_values(translated_text):
        if translated_numbers[token] + added.count(token) < source_numbers[token]:
            added.append(token)
    for token in added:
        translated_numbers[token] += 1
# --- Stage C-P2: structural enumeration preservation + percentage-point unit drop ---
_CN_ENUM_ITEM_CHARS = r"[^。；、和及与]+"
_CN_ENUMERATION_RE = re.compile(
    _CN_ENUM_ITEM_CHARS + r"(?:[、和及与]+" + _CN_ENUM_ITEM_CHARS + r")+"
)


def _cn_enumeration_item_counts(value: str) -> list[int]:
    """Return item counts of CJK enumerations (2..6) found in ``value``.

    Only dedicated list separators (、 and the conjuncts 和/及/与) are treated as
    item boundaries.  The clause comma ， is not, so a clause like "考察X，并结合Y与Z"
    does not become a spurious 3-item list.  Enumerations are matched within a single
    clause (split on 。；，！？) and bounded to a short, named-entity style list so a
    long prose run with many conjuncts is not mistaken for one enumeration.
    """
    counts: list[int] = []
    for clause in re.split(r"[。；，！？\n]", value):
        if not clause.strip():
            continue
        for match in _CN_ENUMERATION_RE.finditer(clause):
            items = [x for x in re.split(r"[、和及与]+", match.group(0)) if x.strip()]
            if 2 <= len(items) <= 6 and all(len(x) <= 12 for x in items):
                counts.append(len(items))
    return counts


def _en_reference_count_values(value: str) -> set[str]:
    """Return canonical values of bare English count words used as count references.

    A bare cardinal (no scale, no unit/percent, not a century/method descriptor) that
    is followed by a plural countable noun ("three theories", "two different indices")
    or a definite determiner before it ("the two") is a count-of-entities reference,
    not a measured amount.  Such counts may be preserved structurally by the
    translation enumerating the items rather than repeating the numeral.
    """
    out: set[str] = set()
    for match in _EN_NUMBER_UNIT_RE.finditer(value):
        if match.group("scale") or match.group("unit"):
            continue
        if _is_english_century_ordinal(value, match):
            continue
        num = match.group("num").strip().lower()
        if num in ("a", "an"):
            continue
        base = _en_cardinal_value(num)
        if base is None:
            continue
        rest = value[match.end():].lstrip()
        preceded_by_determiner = re.search(
            r"\b(?:the|these|those|such)\s*$",
            value[:match.start()].rstrip(),
            re.IGNORECASE,
        ) is not None
        if re.match(r"[A-Za-z][A-Za-z\s-]*", rest, re.IGNORECASE) or preceded_by_determiner:
            out.add(_quantity_token(base))
    return out


def _reconcile_missing_enumeration_counts(
    source_text: str,
    translated_text: str,
    source_q: "Counter[str]",
    translated_q: "Counter[str]",
) -> None:
    """Derequire a source reference count that the translation preserves structurally.

    When the source carries a bare count word ("the two", "three theories") and the
    translation omits the numeral but enumerates exactly that many items ("A、B和C",
    "一个X和一个Y"), the count is preserved and no longer required.  Fail closed: it
    only fires when the count is already missing on the translation side and a matching
    enumeration of exactly the same item count is present.
    """
    reference_counts = _en_reference_count_values(source_text)
    enum_available: dict[str, int] = {}
    for c in _cn_enumeration_item_counts(translated_text):
        key = str(c)
        enum_available[key] = enum_available.get(key, 0) + 1
    for token in sorted(source_q):
        if not token.isdigit():
            continue
        if source_q[token] <= translated_q[token]:
            continue
        if token not in reference_counts:
            continue
        if enum_available.get(token, 0) <= 0:
            continue
        source_q[token] -= 1
        enum_available[token] -= 1


_EN_EVERY_CURRENCY_RE = re.compile(
    r"(?i)\bevery\s+(?P<currency>dollars?|euros?|pounds?|yuan|renminbi|yen|rupees?|baht)\b"
)
_CN_EVERY_EXPLICIT_ONE_CURRENCY_RE = re.compile(
    r"每(?:(?:持有|拥有|持仓|投资|投入)\s*)?1\s*"
    r"(?P<currency>美元|欧元|英镑|人民币|日元|卢比|泰铢|元)"
)
_EN_CURRENCY_CANONICAL = {
    "dollar": "USD", "dollars": "USD",
    "euro": "EUR", "euros": "EUR",
    "pound": "GBP", "pounds": "GBP",
    "yuan": "CNY", "renminbi": "CNY",
    "yen": "JPY",
    "rupee": "INR", "rupees": "INR",
    "baht": "THB",
}
_CN_CURRENCY_CANONICAL = {
    "美元": "USD", "欧元": "EUR", "英镑": "GBP",
    "人民币": "CNY", "元": "CNY", "日元": "JPY",
    "卢比": "INR", "泰铢": "THB",
}


_EN_EACH_PERCENTAGE_POINT_RE = re.compile(
    # WD 208: "an additional percentage point" carries one unit increment,
    # which Chinese can faithfully spell out as 每增加1个百分点. Only source-
    # explicit unit expressions qualify; translated extra ones still fail.
    r"(?i)\b(?:(?:each|every)|(?:an?\s+additional))\s+percentage[-\s]*point\b"
)
_CN_EACH_EXPLICIT_ONE_PERCENTAGE_POINT_RE = re.compile(
    r"每[^，。；;:!?]{0,24}?(?:1|一)\s*个?\s*百分点"
)


def _reconcile_explicit_one_for_every_currency(
    source_text: str,
    translated_text: str,
    source_q: "Counter[str]",
    translated_q: "Counter[str]",
) -> None:
    """Allow an explicit Chinese "1 currency" for English "every currency".

    "For every dollar" semantically denotes a unit denominator but English
    carries no surface numeral. Chinese may faithfully render it as
    "每持有1美元". Reconcile only the *extra* translated 1, only when the same
    currency is present in a bounded "每...1<currency>" phrase. Any unrelated
    added 1 remains and still fails the numeric gate.
    """

    extra_ones = translated_q["1"] - source_q["1"]
    if extra_ones <= 0:
        return
    source_units: Counter[str] = Counter()
    for match in _EN_EVERY_CURRENCY_RE.finditer(source_text):
        source_units[_EN_CURRENCY_CANONICAL[match.group("currency").lower()]] += 1
    if not source_units:
        return
    translated_units: Counter[str] = Counter()
    for match in _CN_EVERY_EXPLICIT_ONE_CURRENCY_RE.finditer(translated_text):
        translated_units[_CN_CURRENCY_CANONICAL[match.group("currency")]] += 1
    equivalents = sum(
        min(count, translated_units.get(currency, 0))
        for currency, count in source_units.items()
    )
    if equivalents:
        translated_q["1"] -= min(extra_ones, equivalents)


def _reconcile_explicit_one_for_each_percentage_point(
    source_text: str,
    translated_text: str,
    source_q: "Counter[str]",
    translated_q: "Counter[str]",
) -> None:
    """Allow explicit 1 for each/every or an additional percentage point.

    English can encode the unit denominator without a surface numeral, as in
    "for each percentage point increase" or "an additional percentage point".
    Chinese commonly renders this as "每增加一个百分点". Reconcile only the extra translated 1%
    inside that bounded structure; unrelated added percentages remain gating.
    """

    extra = translated_q["1%"] - source_q["1%"]
    if extra <= 0:
        return
    source_equivalents = len(_EN_EACH_PERCENTAGE_POINT_RE.findall(source_text))
    translated_equivalents = len(
        _CN_EACH_EXPLICIT_ONE_PERCENTAGE_POINT_RE.findall(translated_text)
    )
    equivalents = min(source_equivalents, translated_equivalents)
    if equivalents:
        translated_q["1%"] -= min(extra, equivalents)


def resolve_semantic_quantities(
    source_text: str,
    translated_text: str,
) -> "tuple[Counter[str], Counter[str]]":
    """Return (source, resolved-translation) semantic quantity counters.

    This is the canonical semantic comparison path: it canonicalizes quantities
    with ``_semantic_numbers``, applies source-aware reconciliation, and exempts
    identifier ordinals. It is shared by production ``validate_translation``
    and the non-gating corpus audit.
    """
    source_q = Counter(_semantic_numbers(source_text) + _month_numbers(source_text))
    translated_q = Counter(_semantic_numbers(translated_text) + _month_numbers(translated_text))
    _reconcile_single_cn_digits(translated_text, source_q, translated_q)
    _reconcile_missing_enumeration_counts(source_text, translated_text, source_q, translated_q)
    _reconcile_explicit_one_for_every_currency(
        source_text, translated_text, source_q, translated_q
    )
    _reconcile_explicit_one_for_each_percentage_point(
        source_text, translated_text, source_q, translated_q
    )
    for identifier_number in _identifier_numbers(source_text):
        if translated_q[identifier_number] > source_q[identifier_number]:
            translated_q[identifier_number] -= 1
    return source_q, translated_q

def _is_parallel_anaphoric_one(value: str, match: re.Match[str]) -> bool:
    """True only for a bounded parallel pro-form such as ``an environment ... nor ... one ...``.

    Bare ``one`` is normally a numeric quantity.  Exempt it only when the
    same clause contains an explicit singular antecedent in a ``neither ...
    nor ...`` parallel construction and the pro-form is followed by ``with``.
    Unit-bearing quantities such as ``one year`` never reach this exemption.
    """
    if match.group("num").strip().lower() != "one":
        return False
    if match.group("scale") or match.group("unit"):
        return False
    if re.match(r"\s+with\b", value[match.end():], re.IGNORECASE) is None:
        return False
    prefix = value[: match.start()]
    return re.search(
        r"\bneither\s+almost\s+an?\s+[A-Za-z][A-Za-z-]*\s+with\b"
        r"[^.;:!?]{0,160}\bnor\s+almost\s*$",
        prefix,
        re.IGNORECASE,
    ) is not None

_MATHEMATICAL_UNITY_RE = re.compile(
    r"(?:\b(?:equals?|equal\s+to|above|below|greater\s+than|less\s+than|relative\s+to)\s+"
    r"(?P<direct>unity)\b|"
    r"\b(?:relationship|ratio|value|coefficient|elasticity|parameter|statistic|index|measure)\b"
    r"[^.;:!?]{0,80}\b(?:with|to)\s+(?P<relational>unity)\b)",
    re.IGNORECASE,
)

# Narrow lexical forms observed in recurring numeric-gate incidents. These
# add source quantities to the strict multiset; they do not waive a mismatch.
_EN_CUBIC_FEET_DENOMINATOR_RE = re.compile(
    r"\bper\s+(?P<scale>million|billion)\s+cubic\s+feet\b",
    re.IGNORECASE,
)
_EN_BARREL_RATE_K_RE = re.compile(
    r"\bper\s+(?P<amount>\d+(?:\.\d+)?)k\s+barrels?\s*/\s*day\b",
    re.IGNORECASE,
)
_EN_FIVE_YEAR_PLAN_ORDINAL_RE = re.compile(
    r"\b(?P<ordinal>eleventh|twelfth|thirteenth|fourteenth|fifteenth)\s+Five-Year\s+Plan\b",
    re.IGNORECASE,
)
# Publisher text flattening can attach a footnote reference directly to See.
# Preserve that exact number in the audit rather than treating it as a word.
_ATTACHED_SEE_FOOTNOTE_RE = re.compile(r"(?<=\))(?P<number>[1-9]\d?)(?=See\s+[A-Z])")


def _semantic_numbers(value: str) -> list[str]:
    """Return the reported numeric *quantities* in ``value`` as canonical strings.

    Unlike ``_numbers`` (which compares surface tokens), this canonicalizes
    scale words (thousand/million/billion, 万/百万/千万/亿/十亿), English written
    numerals, and "decade -> years" so semantically equivalent renderings
    compare equal.  Percent signs and identifier exemptions are preserved.
    Approximate Chinese quantities ("数百万", "数十") are deliberately ignored
    because they are not precise reported values and would otherwise be
    mistaken for invented (or missing) quantities.
    """
    values: list[str] = []
    protected_spans: list[tuple[int, int]] = []

    def record(token: str, span: tuple[int, int]) -> None:
        values.append(token)
        protected_spans.append(span)

    def overlaps(span: tuple[int, int]) -> bool:
        start, end = span
        return any(start <= pe and ps <= end for ps, pe in protected_spans)

    # Collapse a stray infix quantifier in a likely mis-typed Chinese numeral
    # ("二数十年" -> "二十年") so the numeral run is contiguous.
    value = _CN_INFIX_COLLAPSE_RE.sub("", value)

    # Normalize Unicode hyphens (hyphen, non-breaking hyphen, en/em dash, minus)
    # so written cardinals like "ninety‐eight" and ranges like "84.9–86.7" are
    # tokenized consistently.  The minus sign U+2212 is deliberately left intact
    # so "year−1" unit-exponent handling stays correct.
    value = value.replace("\u2010", "-").replace("\u2011", "-")

    # Temporal ordinals are quantitative horizons. Canonicalize only when an
    # English ordinal directly modifies an explicit time unit, so a natural Chinese
    # rendering such as "第30年" remains numerically auditable rather than exempt.
    for match in _EN_TEMPORAL_ORDINAL_RE.finditer(value):
        span = match.span("ordinal")
        if overlaps(span):
            continue
        ordinal_value = _english_temporal_ordinal_value(match.group("ordinal"))
        if ordinal_value is not None:
            record(_quantity_token(ordinal_value), span)

    # Preserve exact denominators in rates even when English omits "one".
    for match in _EN_CUBIC_FEET_DENOMINATOR_RE.finditer(value):
        span = match.span("scale")
        if not overlaps(span):
            record(_quantity_token(_ENG_SCALE_WORDS[match.group("scale").lower()]), span)
    for match in _EN_BARREL_RATE_K_RE.finditer(value):
        span = match.span("amount")
        if not overlaps(span):
            record(_scaled_token(match.group("amount"), 1000), span)
    # Explicit named policy ordinal, distinct from the five-year duration.
    for match in _EN_FIVE_YEAR_PLAN_ORDINAL_RE.finditer(value):
        span = match.span("ordinal")
        if not overlaps(span):
            ordinal = _english_temporal_ordinal_value(match.group("ordinal"))
            if ordinal is not None:
                record(_quantity_token(ordinal), span)
    for match in _ATTACHED_SEE_FOOTNOTE_RE.finditer(value):
        span = match.span("number")
        if not overlaps(span):
            record(match.group("number"), span)

    # Mathematical "unity" denotes numeric 1 only in explicit comparator/relation contexts.
    for match in _MATHEMATICAL_UNITY_RE.finditer(value):
        group = "direct" if match.group("direct") is not None else "relational"
        span = match.span(group)
        if overlaps(span):
            continue
        record("1", span)

    # 0. Shared-scale ranges: "585.9 to 598.4 billion", "849至867亿美元",
    #    "$0.79-$11.91 million", "2.3-3.5 kt".  The trailing scale applies to BOTH.
    for match in _EN_RANGE_MILLION_HECTARES_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        record(_scaled_token(match.group("a"), 1_000_000), span)
        record(_scaled_token(match.group("b"), 1_000_000), span)
    for match in _EN_RANGE_SCALED_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        if (
            match.group("cur_b")
            and not match.group("cur_a")
            and re.fullmatch(r"(?:19|20)\d{2}", match.group("a"))
        ):
            continue
        sw=match.group("scale").lower()
        scale = 1000 if sw in ("kt","kilotonne","kilotonnes") else _ENG_SCALE_WORDS[sw]
        record(_scaled_token(match.group("a"), scale), span)
        record(_scaled_token(match.group("b"), scale), span)
    for match in _CN_RANGE_SCALED_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        scale=_CN_SCALE_WORDS[match.group("scale")]
        record(_scaled_token(match.group("a"), scale), span)
        record(_scaled_token(match.group("b"), scale), span)

    # 0b. English "M" = million shorthand ("$18.5 M" -> 18500000).
    for match in _EN_MILLION_ABBREV_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        record(_scaled_token(match.group("amount"), 1_000_000), span)

    # 0c. Written fraction + scale ("half a billion").
    for match in _EN_FRACTION_SCALE_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        frac=float(_EN_FRACTION_FACTORS[match.group("num").strip().lower().replace("-", " ")])
        scale_word=(match.group("scale") or "").strip().lower()
        scale=float(_ENG_SCALE_WORDS.get(scale_word, 1))
        record(_quantity_token(Decimal(str(frac*scale))), span)

    # 0d. English fold multipliers ("a thousandfold", "thirteen-fold").
    # Consume the complete cardinal-fold span before generic number parsing,
    # so a correctly translated "十三倍" is not falsely called an invented 13.
    for match in _EN_FOLD_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        sw = (match.group("scale") or "").strip().lower()
        number = (
            _EN_FOLD_VALUES[sw]
            if sw else _en_cardinal_value(match.group("cardinal") or "")
        )
        if number is None:
            continue
        record(_quantity_token(number), span)

    # 0e. Chinese percent prefix ("百分之九十八" -> 98%).
    for match in _CN_PERCENT_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        amt=match.group("amount")
        if amt[0].isdigit():
            num=_quantity_token(Decimal(_canonical_number(amt)))
        else:
            num=str(_parse_chinese_numeral(amt))
        record(num+"%", span)

    # 0f. Chinese "half a <scale>" ("半个百万" -> 500000).
    for match in _CN_HALF_SCALE_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        scale=float(_CN_SCALE_WORDS[match.group("scale")])
        record(_quantity_token(Decimal(str(0.5*scale))), span)

    # 0g. Chinese percentage points ("三到六个百分点" -> 3% 6%).
    for match in _CN_PERCENT_POINT_LIST_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        lst=match.group("list")
        import re as _re3
        for n in _re3.findall(r'[零〇一二两三四五六七八九十百千万亿]+|[+\-\u2212]?\d+(?:\.\d+)?', lst):
            if any(ch.isdigit() for ch in n):
                num=_quantity_token(Decimal(_canonical_number(n)))
            else:
                num=str(_parse_chinese_numeral(n))
            record(num+"%", span)
    for match in _CN_PERCENT_RANGE_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        for g in ("a","b"):
            amt=match.group(g)
            num=_quantity_token(Decimal(_canonical_number(amt))) if any(ch.isdigit() for ch in amt) else str(_parse_chinese_numeral(amt))
            record(num+"%", span)

    # 0g2. Chinese shared-unit percentage-point list ("8.2、15.4和40个百分点").
    for match in _CN_PERCENT_POINT_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        amt=match.group("value")
        num=_quantity_token(Decimal(_canonical_number(amt))) if any(ch.isdigit() for ch in amt) else str(_parse_chinese_numeral(amt))
        record(num+"%", span)

    # Context-bound implicit unit: prior explicit percentage points and a
    # subsequent rate/probability outcome in the same sentence. An explicit
    # index/score/basis-point context keeps its own units, even if it says rate.
    for match in _EN_RATE_CONTEXT_POINTS_RE.finditer(value):
        if _EN_INDEX_POINT_CONTEXT_RE.search(match.group("outcome")):
            continue
        span = match.span("amount")
        if overlaps(span):
            continue
        record(_quantity_token(Decimal(_canonical_number(match.group("amount"))))+"%", span)

    # 0h. English "percentage points" ("by 5.1 percentage points" -> 5.1%).
    for match in _EN_PERCENTAGE_POINTS_RANGE_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        for g in ("a","b"):
            record(_quantity_token(Decimal(_canonical_number(match.group(g))))+"%", span)

    # 0i. English written-cardinal percent range ("three to six percent" -> 3% 6%).
    for match in _EN_PERCENT_RANGE_WRITTEN_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        for g in ("a","b"):
            card=_en_cardinal_value(match.group(g))
            if card is None: continue
            record(_quantity_token(card)+"%", span)
    # 0j. English shared-unit percentage-point list ("8.2, 15.4, and 40 percentage points").
    for match in _EN_PERCENTAGE_POINTS_LIST_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        lst=match.group("list")
        import re as _re2
        for n in _re2.findall(r'[+\-\u2212]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?', lst):
            record(_quantity_token(Decimal(_canonical_number(n)))+"%", span)
    for match in _EN_PERCENTAGE_POINTS_RE.finditer(value):
        span=match.span()
        if overlaps(span): continue
        record(_quantity_token(Decimal(_canonical_number(match.group("amount"))))+"%", span)
    for match in _EN_WRITTEN_PERCENTAGE_POINTS_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        amount = _en_cardinal_value(match.group("amount"))
        if amount is not None:
            record(_quantity_token(amount) + "%", span)
    for match in _EN_DECADE_AND_HALF_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        record("15", span)



    # 1. Arabic/currency amount + English scale word ("$1.0 million", "100 million").
    for match in _ENG_SCALED_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        amount = match.group("amount")
        scale = _ENG_SCALE_WORDS[match.group("scale").lower()]
        record(_scaled_token(amount, scale), match.span())

    # 2. Arabic/currency amount + Chinese scale unit ("1300万", "1.0 百万美元").
    for match in _CN_SCALED_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        amount = match.group("amount")
        scale = _CN_SCALE_WORDS[match.group("scale")]
        record(_scaled_token(amount, scale), match.span())

    # 2b. Metric unit "kt"/"kilotonne" ("3.5 kt" -> 3500 tonnes).
    for match in _KT_UNIT_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        record(_scaled_token(match.group("amount"), 1000), match.span())

    # 2c. Bare singular scale + explicit currency noun
    #     ("Million Baht Village Fund" -> 1000000).
    for match in _EN_BARE_CURRENCY_SCALE_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        record(
            _quantity_token(_ENG_SCALE_WORDS[match.group("scale").lower()]),
            span,
        )

    # 3+4. English written cardinal + optional scale + optional measure/percent
    #       ("thirty-five percent", "one hundred years", "two decades",
    #        "forty-year", "ninety-eight", "three million").
    for match in _EN_NUMBER_UNIT_RE.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        if _is_english_century_ordinal(value, match):
            continue
        if _is_parallel_anaphoric_one(value, match):
            continue
        base = _en_cardinal_value(match.group("num"))
        if base is None:

            continue

        scale_word = match.group("scale")

        if match.group("num").lower() in ("a", "an") and not scale_word:

            # Indefinite article ("a paper") is not a quantity; only "a million".

            continue

        if scale_word:

            base *= _ENG_SCALE_WORDS[scale_word.strip().lower()]
        unit = (match.group("unit") or "").strip().lower()
        if unit.startswith("decade"):
            base *= 10
        # Centuries keep their own count ("两个世纪"), matching the source count.
        is_percent = "per cent" in unit or "percent" in unit
        if is_percent:
            record(_quantity_token(base) + "%", span)
        else:
            record(_quantity_token(base), span)

    # 5. Chinese-written numeral quantity (二十万, 八十, 二十) when it is a real
    #    value, not a century descriptor, not an identifier ordinal, and not an
    #    indefinite quantifier ("数百万", "数十").
    for match in CN_NUMERAL_PATTERN.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        sequence = match.group(0)
        if len(sequence) < 2:
            continue
        if _is_chinese_century(value, match):
            continue
        if match.end() < len(value) and value[match.end()] == "月":
            if 1 <= _parse_chinese_numeral(sequence) <= 12:
                continue
        # Only a run that does NOT start with a cardinal digit is an indefinite
        # quantifier ("数百万", "数十", "近百万"); a leading digit is precise
        # even under an approximation adverb ("近一百万" -> 1000000).
        if value[: match.start()] and value[match.start() - 1] in _CN_INDEFINITE_PREFIXES:
            if not (sequence[0] in CN_DIGITS and CN_DIGITS[sequence[0]] != 0):
                continue
        has_unit = any(ch in _CN_UNIT_CHARS for ch in sequence)
        if not has_unit:
            # Pure digit runs such as "三四" (three-or-four) are ambiguous and
            # must not be read as 34; only unit-bearing numerals are precise.
            continue
        if _is_chinese_identifier_ordinal(value, match):
            continue
        record(_quantity_token(_parse_chinese_numeral(sequence)), span)

    # 6. Remaining bare numbers (mirrors _numbers, honoring the spans already
    #    consumed by scale / written / Chinese-numeral detection).
    for match in CURRENCY_PREFIX_PATTERN.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        record(_canonical_number(match.group("amount")), span)
    for match in ATTACHED_QUANTITY_PATTERN.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        record(_canonical_number(match.group("number")), span)
    for match in NUMBER_PATTERN.finditer(value):
        span = match.span()
        if overlaps(span):
            continue
        if (
            match.start() > 1
            and value[match.start() - 1] == "−"
            and value[match.start() - 2].isalpha()
        ):
            continue
        if _is_identifier_number(value, match):
            continue
        number = _canonical_number(match.group("number"))
        if match.group("percent_word") and not number.endswith("%"):
            number += "%"
        elif (
            not number.endswith("%")
            and value[match.end() :].lstrip().startswith("%")
        ):
            number += "%"
        record(number, span)
    return values


def _source_hash(article: dict[str, Any]) -> str:
    source = f"{article.get('title_en', '')}\n{article.get('abstract_en', '')}"
    return sha256(source.encode("utf-8")).hexdigest()


def _alpha_index(index: int) -> str:
    value = ""
    current = index
    while True:
        current, remainder = divmod(current, 26)
        value = chr(ord("A") + remainder) + value
        if current == 0:
            return value
        current -= 1


def _protect_numbers(
    value: str, *, placeholder_prefix: str = "", opaque: bool = False
) -> tuple[str, dict[str, str]]:
    replacements: dict[str, str] = {}
    protected_ranges: dict[str, str] = {}
    protected_alphanumeric: dict[str, str] = {}

    def protected_token(number: str) -> str:
        # Google Translate may silently omit opaque alphabetic placeholders
        # when they stand where a quantity belongs in a sentence. Keep the
        # actual quantity visible to the translator and only wrap it in a
        # stable delimiter. This preserves both sentence meaning and the exact
        # source value for the numeric quality gate.
        # DeepSeek may paraphrase visible placeholders such as ``[[4]]``.
        # Use opaque tokens during the model call and restore the exact source
        # value after translation. Prefixes prevent title/abstract collisions.
        if opaque:
            token = (
                f"⟦ADNUM_{placeholder_prefix}_{_alpha_index(len(replacements))}⟧"
            )
        else:
            token = f"[[{number}]]"
        replacements[token] = number
        return token

    # Keep scientific abbreviations and currency-prefixed amounts together.
    # Splitting ``CO2`` into ``CO[[2]]`` lets machine translation move the
    # digit away from the abbreviation while still passing a numeric count.
    alphanumeric_pattern = re.compile(
        r"(?<![A-Za-z0-9_])[A-Za-z]{1,8}\d+(?:\.\d+)?(?![A-Za-z0-9_])"
    )

    def replace_alphanumeric(match: re.Match[str]) -> str:
        token = f"ATGALNUM{_alpha_index(len(protected_alphanumeric))}END"
        protected_alphanumeric[token] = match.group(0)
        return token

    value = alphanumeric_pattern.sub(replace_alphanumeric, value)

    range_pattern = re.compile(
        r"(?<![A-Za-z0-9_])"
        r"(?P<low>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
        r"\s*(?:[-–—]|每)\s*"
        r"(?P<high>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?)"
        r"(?P<percent_word>\s+(?:percent|per\s+cent))?"
        r"(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )

    def replace_range(match: re.Match[str]) -> str:
        high = match.group("high")
        if match.group("percent_word") and not high.endswith("%"):
            high += "%"
        number = f"{match.group('low')}-{high}"
        token = f"ATGRANGE{_alpha_index(len(protected_ranges))}END"
        protected_ranges[token] = number
        return token

    value = range_pattern.sub(replace_range, value)

    def replace(match: re.Match[str]) -> str:
        number = match.group("number")
        if match.group("percent_word") and not number.endswith("%"):
            number += "%"
        return protected_token(number)

    protected = NUMBER_PATTERN.sub(replace, value)
    for range_token, number in protected_ranges.items():
        protected = protected.replace(range_token, protected_token(number))
    for alphanumeric_token, source_token in protected_alphanumeric.items():
        protected = protected.replace(
            alphanumeric_token, protected_token(source_token)
        )
    # Protect written percentages as quantities too.  A provider may otherwise
    # omit the only number in "ten per cent" even though the quality gate
    # correctly expects 10%.  Ordinary written counts remain natural language.
    def is_scaled_cardinal_tail(match: re.Match[str]) -> bool:
        # Do not reinterpret the tail of "one hundred and three percent" as
        # 3%. The simple cardinal parser deliberately covers only 1–99.
        return bool(re.search(
            r"(?i)\b(?:hundred|thousand|million|billion)(?:\s+and)?[\s-]+$",
            match.string[:match.start()],
        ))

    def replace_written_percent_range(match: re.Match[str]) -> str:
        if is_scaled_cardinal_tail(match):
            return match.group(0)
        low = _en_cardinal_value(match.group("a"))
        high = _en_cardinal_value(match.group("b"))
        if low is None or high is None:
            return match.group(0)
        return f"{protected_token(f'{low}%')} to {protected_token(f'{high}%')}"

    protected = _EN_PERCENT_RANGE_WRITTEN_RE.sub(
        replace_written_percent_range, protected
    )
    written_percent = re.compile(
        r"(?i)(?<![A-Za-z0-9-])(?P<num>" + _EN_CARD_PATTERN
        + r")\s+(?:percent|per\s+cent)\b"
    )

    def replace_written_percent(match: re.Match[str]) -> str:
        if is_scaled_cardinal_tail(match):
            return match.group(0)
        amount = _en_cardinal_value(match.group("num"))
        return protected_token(f"{amount}%") if amount is not None else match.group(0)

    protected = written_percent.sub(replace_written_percent, protected)
    month_pattern = re.compile(
        r"\b(" + "|".join(MONTH_WORDS_ZH) + r")\b(?=\s+\[\[[^\]]+\]\])"
    )

    def replace_month(match: re.Match[str]) -> str:
        return protected_token(MONTH_WORDS_ZH[match.group(0)])

    protected = month_pattern.sub(replace_month, protected)
    # Let the translator handle written-out number words. Replacing ``two``
    # with bare ``[[二]]`` produced phrases such as ``二实验组`` rather than
    # the natural ``两个实验组``.
    return protected, replacements


def _restore_numbers(value: str, replacements: dict[str, str]) -> str:
    restored = value
    # Google occasionally fuses a protected placeholder with the next English
    # word (``[[2019]] MFP`` becomes ``[[2019]]MFP``). Without a separator the
    # numeric gate cannot see the restored digit. Reinsert the space only when
    # the placeholder is directly followed by an ASCII letter.
    restored = re.sub(r"\]\](?=[A-Za-z])", "]] ", restored)
    for token, number in replacements.items():
        restored = re.sub(re.escape(token), number, restored, flags=re.IGNORECASE)

    # Google occasionally preserves the brackets and digits but drops only a
    # percent sign (for example ``[[27%]]`` becomes ``[[27]]``). Recover that
    # formatting only when the remaining bracketed value has exactly one
    # source match after removing the percent sign. Ambiguous or changed
    # values remain untouched and are still rejected by the quality gate.
    def restore_relaxed(match: re.Match[str]) -> str:
        observed = match.group(1).strip()
        observed_base = re.sub(r"\s+", "", observed).rstrip("%")
        candidates = {
            number
            for number in replacements.values()
            if re.sub(r"\s+", "", number).rstrip("%") == observed_base
        }
        return next(iter(candidates)) if len(candidates) == 1 else match.group(0)

    restored = re.sub(r"\[\[([^\]]+)\]\]", restore_relaxed, restored)
    return restored


def _canonicalize_arabic_numbers(source: str, translated: str) -> str:
    source_numbers = _numbers(source)
    translated_matches = list(NUMBER_PATTERN.finditer(translated))
    if len(source_numbers) != len(translated_matches):
        return translated
    # When the translation already contains exactly the source numbers
    # (as a multiset), a positional rewrite would corrupt reordered Chinese
    # sentences such as "(5-7 years) remains about 2% lower", where the range
    # appears before the percentage. Only rewrite when values actually drifted.
    if Counter(_numbers(translated)) == Counter(source_numbers):
        return translated
    values = iter(source_numbers)
    return NUMBER_PATTERN.sub(lambda _match: next(values), translated)


def _repair_google_artifacts(source: str, translated: str) -> str:
    """Patch a few recurring Google fallback glitches using the source text.

    Google occasionally fuses percentage phrases with age ranges or drops the
    percent sign from phrases like "equal to 27 percent of family income".
    These repairs are intentionally narrow and source-driven so they only touch
    the malformed patterns we can identify with confidence.
    """

    repaired = translated

    age_range = re.search(
        r"\bat ages?\s+(\d+)\s*[–-]\s*(\d+)\b", source, flags=re.IGNORECASE
    )
    if age_range:
        low, high = age_range.groups()
        repaired = re.sub(
            r"在\s*(?:\d+%\s*-?\s*\d+|\d+\s*-\s*\d+)岁时",
            f"在{low}至{high}岁时",
            repaired,
            count=1,
        )
        repaired = re.sub(
            r"在\s*\d+岁时",
            f"在{low}至{high}岁时",
            repaired,
            count=1,
        )

    family_income = re.search(
        r"equal to\s+([0-9,]+(?:\.\d+)?)\s+percent of family income",
        source,
        flags=re.IGNORECASE,
    )
    if family_income:
        pct = family_income.group(1)
        repaired = re.sub(
            r"相当于家庭收入的\s*[0-9,]+(?:\.\d+)?",
            f"相当于家庭收入的{pct}%",
            repaired,
            count=1,
        )

    source_range = re.search(
        r"\b(\d+)\s*(?:[-–—]|每)\s*(\d+)\b", source
    )
    if source_range:
        low, high = source_range.group(1), source_range.group(2)
        # Google occasionally renders a protected range as only "-high".
        # The low bound may legitimately appear elsewhere in the translation
        # (e.g. "equivalent to 1000 scholars"), so only require the dangling
        # "-high" form; a source-backed low-high range makes that form a
        # corrupt range rendering, not a real negative number.
        if re.search(rf"(?<!\d)[-\u2212]{re.escape(high)}(?!\d)", repaired):
            repaired = re.sub(
                rf"(?<!\d)[-\u2212]{re.escape(high)}(?!\d)",
                f"{low}-{high}",
                repaired,
                count=1,
            )

    democracy_count = re.search(
        r"\bin\s+([0-9,]+)\s+democrac", source, flags=re.IGNORECASE
    )
    if democracy_count:
        count = democracy_count.group(1)
        if not re.search(rf"(?<!\d){re.escape(count)}(?!\d)", repaired):
            repaired = re.sub(
                r"(?<=\d)民主国家",
                f"的{count}个民主国家",
                repaired,
                count=1,
            )

    through_age = re.search(
        r"\bthrough age\s+(\d+)\b", source, flags=re.IGNORECASE
    )
    if through_age:
        age = through_age.group(1)
        repaired = re.sub(
            r"(?:年龄|岁期间)\s*\d+",
            f"至{age}岁",
            repaired,
            count=1,
        )
        repaired = re.sub(
            rf"，而在整个至{re.escape(age)}岁期间福利一直较少",
            f"，较小的福利持续至{age}岁",
            repaired,
            count=1,
        )
        repaired = re.sub(
            r"持续(?:through|至|到)?\s*\d+岁",
            f"持续至{age}岁",
            repaired,
            count=1,
        )

    return repaired


_ZH_DIGITS = "零一二三四五六七八九"


def _zh_integer(value: int) -> str:
    if value < 10:
        return _ZH_DIGITS[value]
    if value < 20:
        return "十" + (_ZH_DIGITS[value - 10] if value > 10 else "")
    if value < 100:
        tens, ones = divmod(value, 10)
        return _ZH_DIGITS[tens] + "十" + (_ZH_DIGITS[ones] if ones else "")
    if value < 1000:
        hundreds, rest = divmod(value, 100)
        base = _ZH_DIGITS[hundreds] + "百"
        if not rest:
            return base
        if rest < 10:
            return base + "零" + _ZH_DIGITS[rest]
        return base + _zh_integer(rest)
    thousands, rest = divmod(value, 1000)
    base = _ZH_DIGITS[thousands] + "千"
    if not rest:
        return base
    if rest < 100:
        return base + "零" + _zh_integer(rest)
    return base + _zh_integer(rest)



CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
CN_NUMERAL_PATTERN = re.compile(r"[零〇一二两三四五六七八九十百千万亿]+")


def _parse_chinese_numeral(value: str) -> int:
    """Parse a Chinese numeral sequence (up to 亿) into an integer.

    Handles standard forms such as 八十=80, 一百二十三=123, 二〇二五=2025
    and 二十万=200000.
    """
    if not any(char in CN_UNITS for char in value):
        # Pure digit sequence (e.g. 二〇二五 for 2025): concatenate digits.
        result = 0
        for char in value:
            result = result * 10 + CN_DIGITS[char]
        return result
    total = 0
    section = 0
    number = 0
    for char in value:
        if char in CN_DIGITS:
            number = CN_DIGITS[char]
        elif char in CN_UNITS:
            unit = CN_UNITS[char]
            if unit < 10000:
                section += (number or 1) * unit
                number = 0
            else:
                total += (section + number) * unit
                section = 0
                number = 0
    return total + section + number


def _canonicalize_chinese_numerals(source: str, translated: str) -> str:
    """Convert Chinese-written numerals back to Arabic when the source has the
    same value as an Arabic number.

    Chinese translations routinely render source Arabic numbers as Chinese
    numerals (e.g. ``80`` -> ``八十``). Those are the same value, not invented
    numbers; converting only the values that actually occur as Arabic numerals
    in the source lets the strict multiset validator compare numeric content
    instead of script form, without disturbing legitimate Chinese renderings
    of English number words (e.g. ``half a million`` -> ``五十万``).
    """
    source_numbers = set(_numbers(source))

    def replace_percent(match: re.Match[str]) -> str:
        value = _parse_chinese_numeral(match.group(1))
        rendered = f"{value}%"
        if rendered in source_numbers:
            return rendered
        return match.group(0)

    normalized = re.sub(
        r"百分之(" + CN_NUMERAL_PATTERN.pattern + r")",
        replace_percent,
        translated,
    )

    def replace_numeral(match: re.Match[str]) -> str:
        sequence = match.group(0)
        if len(sequence) < 2:
            # Single Chinese digits usually render English count words
            # (``two types`` -> ``两种``) and are ambiguous with data values;
            # leave them alone.
            return sequence
        value = _parse_chinese_numeral(sequence)
        if str(value) in source_numbers:
            return str(value)
        return sequence

    return CN_NUMERAL_PATTERN.sub(replace_numeral, normalized)



def _normalize_written_number_translations(source: str, translated: str) -> str:
    """Normalize valid Chinese renderings of English month/number words.

    This prevents a translated ``December`` -> ``12月`` or ``three percent`` ->
    ``3%`` from being mistaken for an invented Arabic number. Source Arabic
    numbers remain subject to exact multiset validation. Chinese-written
    numerals (``八十`` for 80) are canonicalized back to Arabic first so they
    compare equal to the source value.
    """

    normalized = _canonicalize_chinese_numerals(source, translated)
    source_numbers = Counter(_numbers(source))

    # Models commonly render ``10 percent`` as ``10个百分点`` or ``10百分比``.
    # Preserve the natural Chinese wording unless the source actually carries
    # that same percentage; then normalize only for the strict multiset audit.
    def normalize_arabic_percent_term(match: re.Match[str]) -> str:
        number = _canonical_number(match.group("number")) + "%"
        return number if source_numbers.get(number, 0) else match.group(0)

    normalized = re.sub(
        r"(?<!\d)(?P<number>\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*"
        r"(?:个百分点|百分比)",
        normalize_arabic_percent_term,
        normalized,
    )
    century_pattern = re.compile(
        r"\b(" + "|".join(
            sorted(CENTURY_ORDINAL_VALUES, key=len, reverse=True)
        ) + r")\s+century\b",
        re.IGNORECASE,
    )
    for match in century_pattern.finditer(source):
        value = CENTURY_ORDINAL_VALUES[match.group(1).lower()]
        normalized, _changed = re.subn(
            rf"(?<!\d){value}\s*世纪",
            _zh_integer(value) + "世纪",
            normalized,
            count=1,
        )
    month_abbreviations = {
        "jan": "January", "feb": "February", "mar": "March", "apr": "April",
        "may": "May", "jun": "June", "jul": "July", "aug": "August",
        "sep": "September", "sept": "September", "oct": "October",
        "nov": "November", "dec": "December",
    }
    for month_index, (month, month_cn) in enumerate(MONTH_WORDS_ZH.items(), start=1):
        source_count = len(re.findall(rf"\b{month}\b", source, flags=re.IGNORECASE))
        for alias, full in month_abbreviations.items():
            if full.casefold() == month.casefold():
                source_count += len(
                    re.findall(rf"\b{re.escape(alias)}\.?\b", source, flags=re.IGNORECASE)
                )
        for _ in range(source_count):
            normalized, changed = re.subn(
                rf"(?<!\d){month_index}\s*月",
                month_cn,
                normalized,
                count=1,
            )
            if not changed:
                break

    words = "|".join(NUMBER_WORD_VALUES)
    percent_pattern = re.compile(
        rf"\b(?P<low>{words})(?:\s+to\s+(?P<high>{words}))?"
        r"\s+(?:percent|per\s+cent)\b",
        re.IGNORECASE,
    )
    written_percent_values: list[int] = []
    for match in percent_pattern.finditer(source):
        written_percent_values.append(NUMBER_WORD_VALUES[match.group("low").lower()])
        if match.group("high"):
            written_percent_values.append(
                NUMBER_WORD_VALUES[match.group("high").lower()]
            )
    for value in written_percent_values:
        normalized, _changed = re.subn(
            rf"(?<![\d.]){value}\s*[%％](?!\d)",
            f"百分之{NUMBER_VALUES_ZH[value]}",
            normalized,
            count=1,
        )
    word_pattern = re.compile(
        r"\b(" + "|".join(sorted(NUMBER_WORD_VALUES, key=len, reverse=True)) + r")\b",
        re.IGNORECASE,
    )
    half_unit = re.search(
        r"\bhalf\s+a\s+(million|billion)\b",
        source,
        flags=re.IGNORECASE,
    )
    if half_unit:
        unit = half_unit.group(1).lower()
        if unit == "million":
            # half a million = 500,000; Google renders it as 50万.
            normalized, _changed = re.subn(
                r"(?<![\d])50\s*万",
                "五十万",
                normalized,
                count=1,
            )
        elif unit == "billion":
            # half a billion = 500,000,000; Google renders it as 5亿.
            normalized, _changed = re.subn(
                r"(?<![\d])5\s*亿",
                "五亿",
                normalized,
                count=1,
            )
    unit_word = re.search(
        r"\b(?:a|one)\s+(thousand|million|billion)\b",
        source,
        flags=re.IGNORECASE,
    )
    if unit_word:
        unit = unit_word.group(1).lower()
        unit_zh = {"thousand": "一千", "million": "一百万", "billion": "十亿"}[unit]
        unit_value = {"thousand": 1000, "million": 1000000, "billion": 1000000000}[unit]
        unit_patterns = [rf"(?<!\d){unit_value}(?!\d)"]
        if unit == "thousand":
            unit_patterns.append(r"(?<!\d)1\s*千(?!\d)")
        for unit_pattern in unit_patterns:
            normalized, _changed = re.subn(
                unit_pattern,
                unit_zh,
                normalized,
                count=1,
            )
            if _changed:
                break

    bn_amount = re.search(r"\$?(\d+)\s*bn\b", source, flags=re.IGNORECASE)
    if bn_amount:
        # $20bn = 200亿; normalize the translator's 200亿 to 二百亿 so the
        # Arabic digit does not count as an invented number.
        amount = int(bn_amount.group(1))
        target = amount * 10
        if re.search(rf"(?<!\d){target}\s*亿", normalized):
            normalized, _changed = re.subn(
                rf"(?<!\d){target}\s*亿",
                _zh_integer(target) + "亿",
                normalized,
                count=1,
            )

    quarter_match = re.search(r"\b(\d{4})\s*Q([1-4])\b", source, re.IGNORECASE)
    if quarter_match:
        year = quarter_match.group(1)
        zh_quarter = {"1": "一", "2": "二", "3": "三", "4": "四"}[quarter_match.group(2)]
        normalized, _changed = re.subn(
            rf"(?<![\d]){year}\s*年\s*第{zh_quarter}季度",
            f"{year}Q{quarter_match.group(2)}",
            normalized,
            count=1,
        )
    source_digit_counts = source_numbers
    for match in word_pattern.finditer(source):
        word = match.group(0).lower()
        value = NUMBER_WORD_VALUES[word]
        digit_pattern = re.compile(
            rf"(?<![\d×xX*.,%％(（A-Za-z]){value}(?![\d×xX*.,%％)）A-Za-z])"
        )
        if len(digit_pattern.findall(normalized)) <= source_digit_counts.get(
            str(value), 0
        ):
            # The digit already exists in the source as an Arabic numeral
            # (e.g. data value 3 in "from 3 to -1 percent"), so a written
            # "three" elsewhere must not rewrite it.
            continue
        normalized, _changed = re.subn(
            digit_pattern,
            NUMBER_WORDS_ZH[word],
            normalized,
            count=1,
        )
    return normalized


# A dotted English p.p. is a percentage-*point* change, not a percentage
# level. Semantic numeric multisets intentionally canonicalize both with %,
# so validate this explicit unit independently instead of admitting 1.1% for
# an observed 1.1 p.p. Keep the rule limited to unambiguous dotted p.p.
_ABBREVIATED_PERCENTAGE_POINTS = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?P<amount>\d+(?:\.\d+)?)\s+p\.p\.(?![A-Za-z0-9_])"
)


def _validate_abbreviated_percentage_point_units(source: str, target: str) -> None:
    for match in _ABBREVIATED_PERCENTAGE_POINTS.finditer(source):
        quantity = re.escape(match.group("amount"))
        if re.search(rf"(?<![\d.]){quantity}\s*个?\s*百分点", target) is None:
            raise TranslationError(
                f"Translation changed percentage-point unit for {match.group('amount')} p.p."
            )


def validate_translation(article: dict[str, Any], translated: dict[str, Any]) -> None:
    title_cn = str(translated.get("title_cn", "")).strip()
    abstract_cn = str(translated.get("abstract_cn", "")).strip()
    comment_without_abstract = (
        article.get("article_type") == "comment"
        and not article.get("abstract_en")
    )
    official_no_abstract = has_official_no_abstract_exception(article)
    if not title_cn or (
        not abstract_cn
        and not comment_without_abstract
        and not official_no_abstract
    ):
        raise TranslationError("Chinese title and abstract are both required")
    if not CJK_PATTERN.search(title_cn) or (
        abstract_cn and not CJK_PATTERN.search(abstract_cn)
    ):
        raise TranslationError("Translation must contain Chinese characters")
    minimum = (
        0
        if official_no_abstract
        else 10
        if article.get("article_type") == "comment"
        else min(80, max(30, int(len(article["abstract_en"]) * 0.15)))
    )
    if not comment_without_abstract and not official_no_abstract and len(abstract_cn) < minimum:
        raise TranslationError("Chinese abstract is suspiciously short")
    if "```" in title_cn or "```" in abstract_cn:
        raise TranslationError("Translation must not contain Markdown fences")
    source_text = f"{article.get('title_en', '')}\n{article.get('abstract_en', '')}"
    translated_text = f"{title_cn}\n{abstract_cn}"
    # Stage C production authority: compare semantic quantities rather than
    # legacy surface tokens. This is fail-closed and carries the same
    # identifier/source-aware reconciliation used by the audited shadow path.
    source_numbers, translated_numbers = resolve_semantic_quantities(
        source_text, translated_text
    )
    _validate_abbreviated_percentage_point_units(source_text, translated_text)
    if source_numbers != translated_numbers:
        missing_numbers = list((source_numbers - translated_numbers).elements())
        added_numbers = list((translated_numbers - source_numbers).elements())
        details = []
        if missing_numbers:
            details.append("missing " + ", ".join(missing_numbers))
        if added_numbers:
            details.append("added " + ", ".join(added_numbers))
        raise TranslationError(
            "Translation changed semantic numeric quantities: " + "; ".join(details)
        )


def _prompt(article: dict[str, Any]) -> list[dict[str, str]]:
    source = {
        "title_en": article["title_en"],
        "abstract_en": article["abstract_en"],
    }
    return [
        {
            "role": "system",
            "content": (
                "你是经济学期刊的专业中英翻译。忠实翻译，不概括、不扩写、不评价。"
                "保留全部数字、比例、样本、方法、变量、结论方向和缩写；术语采用中文经济学文献常用表达。"
                "源摘要中的每一个阿拉伯数字必须原样保留，包括千位逗号、小数点、百分号和年份；"
                "如果源文本包含 ⟦ADNUM_...⟧ 占位符，必须逐字保留每个占位符，不得翻译、删除或改写；"
                "不得把数字改写成中文数字、万、亿或年代简称。"
                "英文拼写的数字应翻译为中文文字，不得因此新增阿拉伯数字；"
                "英文数量级词 million、billion、trillion 分别对应百万、十亿、万亿；"
                "若保留原阿拉伯系数，必须使用这些等值单位，尤其不得把 billion 直接写成 亿而保持系数不变。"
                "译文不得添加源标题和摘要中不存在的阿拉伯数字。"
                "只返回严格 JSON，字段固定为 title_cn 和 abstract_cn，不使用 Markdown。"
                '输出格式示例：{"title_cn":"中文标题","abstract_cn":"中文摘要"}。'
            ),
        },
        {
            "role": "user",
            "content": json.dumps(source, ensure_ascii=False),
        },
    ]


def request_translation(
    article: dict[str, Any],
    *,
    token: str,
    model: str = DEFAULT_MODEL,
    endpoint: str = GITHUB_MODELS_ENDPOINT,
    session: requests.Session | None = None,
    retries: int = 3,
    timeout: int = 90,
    provider_name: str = "github-models",
    protect_numbers: bool = False,
    max_tokens: int | None = None,
    json_output: bool = False,
    disable_thinking: bool = False,
) -> dict[str, str]:
    if not token:
        raise TranslationError(f"{provider_name} token is required")
    client = session or requests.Session()
    # Models usually preserve meaningful source numbers better than opaque
    # placeholders, but some models (e.g. DeepSeek) paraphrase or merge digits.
    # When protect_numbers is on, numbers are sent as [[...]] placeholders and
    # restored after translation, exactly like the Google fallback path.
    number_replacements: dict[str, str] = {}
    prompt_article = article
    if protect_numbers:
        prompt_article = dict(article)
        protected_title, title_replacements = _protect_numbers(
            str(article.get("title_en", "")), placeholder_prefix="T", opaque=protect_numbers
        )
        protected_abstract, abstract_replacements = _protect_numbers(
            str(article.get("abstract_en", "")), placeholder_prefix="A", opaque=protect_numbers
        )
        prompt_article["title_en"] = protected_title
        prompt_article["abstract_en"] = protected_abstract
        number_replacements = {**title_replacements, **abstract_replacements}
    payload = {
        "model": model,
        "temperature": 0,
        "messages": _prompt(prompt_article),
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if json_output:
        payload["response_format"] = {"type": "json_object"}
    if disable_thinking:
        payload["thinking"] = {"type": "disabled"}
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "Academic-Door-Journals/1.0",
    }
    if provider_name == "github-models":
        headers["X-GitHub-Api-Version"] = GITHUB_MODELS_API_VERSION
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            response = client.post(
                endpoint,
                headers=headers,
                json=payload,
                timeout=timeout,
            )
            response.raise_for_status()
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            translated = _extract_json(content)
            title_cn = str(translated.get("title_cn", ""))
            abstract_cn = str(translated.get("abstract_cn", ""))
            if protect_numbers:
                title_cn = _restore_numbers(title_cn, number_replacements)
                abstract_cn = _restore_numbers(abstract_cn, number_replacements)
                if re.search(r"(?:\[\[[^\]]+\]\]|⟦ADNUM_[^⟧]+⟧)", title_cn + abstract_cn):
                    raise TranslationError(
                        f"{provider_name} did not preserve numeric placeholders"
                    )
            translated = {
                "title_cn": _canonicalize_arabic_numbers(
                    article["title_en"],
                    _normalize_written_number_translations(
                        article["title_en"], title_cn
                    ),
                ),
                "abstract_cn": _canonicalize_arabic_numbers(
                    article["abstract_en"],
                    _normalize_written_number_translations(
                        article["abstract_en"], abstract_cn
                    ),
                ),
            }
            validate_translation(article, translated)
            return {
                "title_cn": translated["title_cn"].strip(),
                "abstract_cn": translated["abstract_cn"].strip(),
            }
        except (requests.RequestException, KeyError, IndexError, TranslationError) as error:
            last_error = error
            if isinstance(error, TranslationError) and attempt + 1 < retries:
                # Temperature=0 makes an unmodified retry repeat the same
                # deterministic numeric drift. Feed the exact audit failure
                # back to the model while keeping validate_translation as the
                # unchanged final authority.
                if protect_numbers:
                    correction = (
                        "上一次输出未通过数字审计。请重新输出严格 JSON；"
                        "逐字保留所有 ⟦ADNUM_...⟧ 占位符，不得删除、翻译或改写；"
                        "除占位符恢复出的原始数字外，不得新增任何阿拉伯数字。"
                    )
                else:
                    correction = (
                        "上一次输出未通过数字语义审计。请重新翻译并输出严格 JSON；"
                        "逐项核对源文中的数量、年份、比例、百分比和金额。"
                        "所有源文阿拉伯数字必须原样保留；英文拼写数字只能译为中文文字，"
                        "不得新增阿拉伯数字；不得改变数量级、单位含义或重复次数。"
                    )
                payload["messages"] = _prompt(prompt_article) + [
                    {
                        "role": "user",
                        "content": correction + f"审计错误：{error}",
                    }
                ]
            status_code = (
                error.response.status_code
                if isinstance(error, requests.HTTPError) and error.response is not None
                else 0
            )
            if status_code in TERMINAL_PROVIDER_STATUS_CODES:
                raise ProviderUnavailableError(provider_name, status_code) from error
            if attempt + 1 < retries:
                retry_after = 0
                if isinstance(error, requests.HTTPError) and error.response is not None:
                    try:
                        retry_after = int(getattr(error.response, "headers", {}).get("Retry-After", "0"))
                    except (TypeError, ValueError):
                        retry_after = 0
                if status_code == 429:
                    # DeepSeek rate limits are bursty; wait progressively
                    # longer so a throttled key can clear within one article.
                    time.sleep(max(retry_after, 10 * (attempt + 1)))
                else:
                    time.sleep(2**attempt)
    raise TranslationError(
        f"Translation failed after {retries} attempts: {last_error}"
    )


def _wait_for_google_translate_rate_limit() -> None:
    global _last_google_request_at
    now = time.monotonic()
    remaining = GOOGLE_MIN_REQUEST_INTERVAL_SECONDS - (now - _last_google_request_at)
    if remaining > 0:
        time.sleep(remaining)
    _last_google_request_at = time.monotonic()


def _google_translate_text(
    value: str,
    *,
    session: requests.Session | None = None,
    timeout: int = 90,
) -> str:
    client = session or requests.Session()
    protected_value, number_replacements = _protect_numbers(value)
    _wait_for_google_translate_rate_limit()
    response = client.post(
        GOOGLE_TRANSLATE_ENDPOINT,
        params={"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t"},
        data={"q": protected_value},
        headers={"User-Agent": "Academic-Door-Journals/1.0"},
        timeout=timeout,
    )
    response.raise_for_status()
    body = response.json()
    try:
        translated = "".join(
            str(segment[0]) for segment in body[0] if segment and segment[0]
        ).strip()
    except (IndexError, TypeError) as error:
        raise TranslationError("Google Translate returned an invalid response") from error
    if not translated:
        raise TranslationError("Google Translate returned an empty response")
    restored = _restore_numbers(translated, number_replacements)
    if re.search(r"(?:\[\[[^\]]+\]\]|⟦ADNUM_[^⟧]+⟧)", restored):
        raise TranslationError("Google Translate did not preserve numeric placeholders")
    return restored


def request_google_translation(
    article: dict[str, Any],
    *,
    session: requests.Session | None = None,
    retries: int = 3,
    timeout: int = 90,
) -> dict[str, str]:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            combined = (
                f"{article['title_en']}\n{GOOGLE_SECTION_MARKER}\n"
                f"{article['abstract_en']}"
            )
            combined_cn = _google_translate_text(
                combined, session=session, timeout=timeout
            )
            parts = re.split(
                GOOGLE_SECTION_MARKER, combined_cn, maxsplit=1, flags=re.IGNORECASE
            )
            if len(parts) != 2:
                raise TranslationError("Google Translate did not preserve section marker")
            translated = {
                "title_cn": _canonicalize_arabic_numbers(
                    article["title_en"], parts[0].strip()
                ),
                "abstract_cn": _canonicalize_arabic_numbers(
                    article["abstract_en"], parts[1].strip()
                ),
            }
            translated = {
                "title_cn": _normalize_written_number_translations(
                    article["title_en"], translated["title_cn"]
                ),
                "abstract_cn": _normalize_written_number_translations(
                    article["abstract_en"], translated["abstract_cn"]
                ),
            }
            translated = {
                "title_cn": _repair_google_artifacts(
                    article["title_en"], translated["title_cn"]
                ),
                "abstract_cn": _repair_google_artifacts(
                    article["abstract_en"], translated["abstract_cn"]
                ),
            }
            validate_translation(article, translated)
            return translated
        except (requests.RequestException, TranslationError) as error:
            last_error = error
            status_code = (
                error.response.status_code
                if isinstance(error, requests.HTTPError) and error.response is not None
                else 0
            )
            if status_code in TERMINAL_PROVIDER_STATUS_CODES:
                raise ProviderUnavailableError("google-translate", status_code) from error
            if attempt + 1 < retries:
                retry_after = 0
                if isinstance(error, requests.HTTPError) and error.response is not None:
                    try:
                        retry_after = int(getattr(error.response, "headers", {}).get("Retry-After", "0"))
                    except (TypeError, ValueError):
                        retry_after = 0
                delay = retry_after or (
                    15 * (attempt + 1) if status_code == 429 else 2**attempt
                )
                time.sleep(delay)
    raise TranslationError(
        f"Google fallback failed after {retries} attempts: {last_error}"
    )


def _normalize_cached_translation_artifacts(entry: dict[str, Any]) -> bool:
    """Repair deterministic duplicate-percent artifacts before cache validation.

    Only repeated percent markers in cached Chinese text are normalized.
    The unchanged strict translation validator still decides acceptance,
    so any other numeric mismatch continues to fail closed.
    """

    changed = False
    for field in ("title_cn", "abstract_cn"):
        value = entry.get(field)
        if not isinstance(value, str) or "%%" not in value:
            continue
        normalized = value
        while "%%" in normalized:
            normalized = normalized.replace("%%", "%")
        if normalized != value:
            entry[field] = normalized
            changed = True
    return changed

def _write_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_path.with_suffix(cache_path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, cache_path)


def request_deepseek_translation(
    article: dict[str, Any],
    *,
    token: str,
    session: requests.Session | None = None,
    retries: int = 3,
) -> dict[str, str]:
    """Translate with DeepSeek while adapting to numeric-placeholder loss.

    Opaque placeholders are the safest first attempt, but some otherwise valid
    responses omit a repeated placeholder.  Retrying the same deterministic
    prompt cannot repair that.  Fall back to visible source numbers and keep
    the unchanged strict numeric validator as the final acceptance gate.
    """

    try:
        return request_translation(
            article,
            token=token,
            model=_deepseek_model(),
            endpoint=DEEPSEEK_ENDPOINT,
            session=session,
            provider_name="deepseek",
            protect_numbers=True,
            max_tokens=8192,
            retries=1,
            json_output=True,
            disable_thinking=True,
        )
    except ProviderUnavailableError:
        raise
    except TranslationError as protected_error:
        try:
            return request_translation(
                article,
                token=token,
                model=_deepseek_model(),
                endpoint=DEEPSEEK_ENDPOINT,
                session=session,
                provider_name="deepseek",
                protect_numbers=False,
                max_tokens=8192,
                retries=max(1, retries),
                json_output=True,
                disable_thinking=True,
            )
        except (ProviderUnavailableError, TranslationError) as visible_error:
            raise TranslationError(
                "DeepSeek protected-number attempt failed: "
                f"{protected_error}; visible-number retry failed: {visible_error}"
            ) from visible_error


def _translate_one_parallel(
    article: dict[str, Any],
    *,
    token: str,
    model: str,
    endpoint: str,
    google_timeout: int,
) -> dict[str, Any]:
    """Translate one article with an isolated HTTP session.

    The caller merges results into the journal cache on the main thread. This
    keeps cache writes deterministic while allowing the network-bound model
    calls to overlap in a small, explicitly configured pool.
    """

    session = requests.Session()
    translation_retries = max(
        1, min(5, int(os.environ.get("TRANSLATION_RETRIES", "5")))
    )
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    translated: dict[str, str] | None = None
    provider = "deepseek"
    primary_error: TranslationError | None = None
    if deepseek_key:
        try:
            translated = request_deepseek_translation(
                article,
                token=deepseek_key,
                session=session,
                retries=translation_retries,
            )
        except (ProviderUnavailableError, TranslationError) as error:
            primary_error = error
            print(
                f"[translate] deepseek translation failed for {article.get('doi', '')}: {error}",
                flush=True,
            )
    else:
        primary_error = TranslationError("deepseek key not configured")

    if primary_error is not None:
        # GitHub Models inference was fully retired on 2026-07-30. Do not
        # spend a network round trip on a permanently unavailable fallback.
        provider = "google-translate"
        try:
            translated = request_google_translation(
                article, session=session, timeout=google_timeout
            )
        except (ProviderUnavailableError, TranslationError) as error:
            raise TranslationError(
                f"Primary provider failed: {primary_error}; {error}"
            ) from error

    if not translated:
        raise TranslationError("translation provider returned no content")
    return {
        "translated": translated,
        "provider": provider,
        "model": (
            model
            if provider == "github-models"
            else _deepseek_model()
            if provider == "deepseek"
            else "gtx-en-zh-CN"
        ),
        "fallback": int(provider != "deepseek"),
    }


def _translate_missing_parallel(
    issue: dict[str, Any],
    cache_path: Path,
    *,
    token: str,
    model: str,
    endpoint: str,
    max_translations: int | None,
    google_timeout: int,
    workers: int,
) -> dict[str, Any]:
    cache = (
        json.loads(cache_path.read_text(encoding="utf-8"))
        if cache_path.exists()
        else {}
    )
    pending: list[tuple[dict[str, Any], dict[str, Any], str, bool]] = []
    invalid_cache_count = 0
    upgraded_cache_count = 0
    for article in issue["articles"]:
        if max_translations is not None and len(pending) >= max_translations:
            break
        doi = article.get("doi", "")
        comment_without_abstract = (
            article.get("article_type") == "comment"
            and not article.get("abstract_en")
        )
        official_no_abstract = has_official_no_abstract_exception(article)
        if not doi or (
            not article.get("abstract_en")
            and not comment_without_abstract
            and not official_no_abstract
        ):
            continue
        if official_no_abstract:
            # The approved exception carries a manually verified Chinese
            # title and deliberately has no abstract to send to a provider.
            continue
        existing = cache.get(doi, {})
        source_hash = _source_hash(article)
        cache_artifact_normalized = _normalize_cached_translation_artifacts(existing)
        if existing.get("title_cn") and (
            existing.get("abstract_cn")
            or comment_without_abstract
            or official_no_abstract
        ):
            try:
                validate_translation(article, existing)
                if existing.get("source_hash") and existing.get("source_hash") != source_hash:
                    raise TranslationError("Source title or abstract changed")
                if not existing.get("source_hash"):
                    existing["source_hash"] = source_hash
                    upgraded_cache_count += 1
                if cache_artifact_normalized:
                    upgraded_cache_count += 1
                continue
            except TranslationError:
                invalid_cache_count += 1
        pending.append((article, existing, source_hash, comment_without_abstract))

    failures: list[dict[str, str]] = []
    translated_count = 0
    fallback_count = 0
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="translate") as pool:
        futures = {
            pool.submit(
                _translate_one_parallel,
                article,
                token=token,
                model=model,
                endpoint=endpoint,
                google_timeout=google_timeout,
            ): (article, existing, source_hash)
            for article, existing, source_hash, _comment_without_abstract in pending
        }
        for future in as_completed(futures):
            article, existing, source_hash = futures[future]
            doi = article.get("doi", "")
            try:
                result = future.result()
            except TranslationError as error:
                failures.append(
                    {"doi": doi, "title_en": article.get("title_en", ""), "error": str(error)}
                )
                continue
            cache[doi] = {
                **existing,
                **result["translated"],
                "source_hash": source_hash,
                "translation": {
                    "provider": result["provider"],
                    "model": result["model"],
                    "prompt_version": PROMPT_VERSION,
                    "translated_at": datetime.now(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat(),
                },
            }
            translated_count += 1
            fallback_count += int(result["fallback"])
            _write_cache(cache_path, cache)
    _write_cache(cache_path, cache)
    return {
        "journal_id": issue["journal_id"],
        "translated": translated_count,
        "invalid_cache_entries": invalid_cache_count,
        "upgraded_cache_entries": upgraded_cache_count,
        "failed": failures,
        "provider_state": {},
        "fallback_translated": fallback_count,
        "model": model,
        "prompt_version": PROMPT_VERSION,
        "workers": workers,
    }


def translate_missing(
    issue: dict[str, Any],
    cache_path: Path,
    *,
    token: str | None = None,
    model: str | None = None,
    endpoint: str = GITHUB_MODELS_ENDPOINT,
    session: requests.Session | None = None,
    max_translations: int | None = None,
    provider_state: dict[str, str] | None = None,
    google_timeout: int = 90,
) -> dict[str, Any]:
    require_issue_rights_clear(issue)
    try:
        translation_workers = max(
            1, min(8, int(os.environ.get("TRANSLATION_WORKERS", "1")))
        )
    except ValueError:
        translation_workers = 1
    if translation_workers > 1:
        return _translate_missing_parallel(
            issue,
            cache_path,
            token=token or os.environ.get("GITHUB_TOKEN", ""),
            model=model or os.environ.get("TRANSLATION_MODEL", DEFAULT_MODEL),
            endpoint=endpoint,
            max_translations=max_translations,
            google_timeout=google_timeout,
            workers=translation_workers,
        )
    cache = (
        json.loads(cache_path.read_text(encoding="utf-8"))
        if cache_path.exists()
        else {}
    )
    auth_token = token or os.environ.get("GITHUB_TOKEN", "")
    selected_model = model or os.environ.get("TRANSLATION_MODEL", DEFAULT_MODEL)
    try:
        translation_retries = max(
            1, min(5, int(os.environ.get("TRANSLATION_RETRIES", "5")))
        )
    except ValueError:
        translation_retries = 5
    translated_count = 0
    invalid_cache_count = 0
    upgraded_cache_count = 0
    failures: list[dict[str, str]] = []
    fallback_count = 0
    provider_availability = provider_state if provider_state is not None else {}

    for article in issue["articles"]:
        if max_translations is not None and translated_count >= max_translations:
            break
        doi = article.get("doi", "")
        comment_without_abstract = (
            article.get("article_type") == "comment"
            and not article.get("abstract_en")
        )
        official_no_abstract = has_official_no_abstract_exception(article)
        if not doi or (
            not article.get("abstract_en")
            and not comment_without_abstract
            and not official_no_abstract
        ):
            continue
        if official_no_abstract:
            continue
        existing = cache.get(doi, {})
        source_hash = _source_hash(article)
        cache_artifact_normalized = _normalize_cached_translation_artifacts(existing)
        if existing.get("title_cn") and (
            existing.get("abstract_cn")
            or comment_without_abstract
            or official_no_abstract
        ):
            try:
                validate_translation(article, existing)
                if (
                    existing.get("source_hash")
                    and existing.get("source_hash") != source_hash
                ):
                    raise TranslationError("Source title or abstract changed")
                if not existing.get("source_hash"):
                    existing["source_hash"] = source_hash
                    upgraded_cache_count += 1
                if cache_artifact_normalized:
                    upgraded_cache_count += 1
                continue
            except TranslationError:
                invalid_cache_count += 1
        try:
            provider = "deepseek"
            deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
            primary_error: TranslationError | None = None
            if deepseek_key and not provider_availability.get("deepseek"):
                try:
                    translated = request_deepseek_translation(
                        article,
                        token=deepseek_key,
                        session=session,
                        retries=translation_retries,
                    )
                except ProviderUnavailableError as error:
                    provider_availability["deepseek"] = str(error)
                    primary_error = error
                except TranslationError as error:
                    # A numeric-validation failure is often a transient model
                    # slip; retry DeepSeek on the next article instead of
                    # condemning the whole provider for the run.
                    print(
                        f"[translate] deepseek translation failed for {doi}: {error}",
                        flush=True,
                    )
                    primary_error = error
            else:
                primary_error = TranslationError(
                    provider_availability.get("deepseek")
                    or "deepseek key not configured"
                )
            if primary_error is not None:
                # GitHub Models inference was fully retired on 2026-07-30.
                # DeepSeek remains primary; Google is the bounded fallback.
                if provider_availability.get("google-translate"):
                    raise TranslationError(
                        f"Primary provider failed: {primary_error}; "
                        f"{provider_availability['google-translate']}"
                    )
                try:
                    translated = request_google_translation(
                        article,
                        session=session,
                        timeout=google_timeout,
                    )
                except ProviderUnavailableError as error:
                    provider_availability["google-translate"] = str(error)
                    raise TranslationError(
                        f"Primary provider failed: {primary_error}; {error}"
                    ) from error
                except TranslationError as fallback_error:
                    raise TranslationError(
                        f"Primary provider failed: {primary_error}; {fallback_error}"
                    ) from fallback_error
                provider = "google-translate"
                fallback_count += 1
            cache[doi] = {
                **existing,
                **translated,
                "source_hash": source_hash,
                "translation": {
                    "provider": provider,
                    "model": (
                        selected_model
                        if provider == "github-models"
                        else _deepseek_model()
                        if provider == "deepseek"
                        else "gtx-en-zh-CN"
                    ),
                    "prompt_version": PROMPT_VERSION,
                    "translated_at": datetime.now(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat(),
                },
            }
            translated_count += 1
            _write_cache(cache_path, cache)
        except TranslationError as error:
            failures.append(
                {
                    "doi": doi,
                    "title_en": article.get("title_en", ""),
                    "error": str(error),
                }
            )

    _write_cache(cache_path, cache)
    return {
        "journal_id": issue["journal_id"],
        "translated": translated_count,
        "invalid_cache_entries": invalid_cache_count,
        "upgraded_cache_entries": upgraded_cache_count,
        "failed": failures,
        "provider_state": dict(provider_availability),
        "fallback_translated": fallback_count,
        "model": selected_model,
        "prompt_version": PROMPT_VERSION,
    }

