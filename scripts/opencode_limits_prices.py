#!/usr/bin/env python3
"""Отчёт по OpenCode: таблица цен Console Models (бывш. Zen)
и таблицы лимитов/цен планов Go и Go Plus.

Однофайловый скрипт осознанно НЕ разбивается на модули, даже при превышении
условного потолка ~600 строк: это одна утилита «вытащить и показать таблицы»,
разрез по модулям только усложнит копирование/деплой файла на хост с cron.
Хостом изменения при доработках остаётся копия в /tmp/opencode или правка по
частям через edit.

Публичные страницы таблиц (выводятся в отчёте):
https://opencode.ai/console/models (цены Console Models),
https://opencode.ai/console/go#pricing (цены Go/Go Plus),
https://opencode.ai/console/go#limits (лимиты Go/Go Plus).

Фактические источники данных для парсинга (могут отличаться от публичных страниц):
https://opencode.ai/console/go (HTML лимитов; фрагмент #limits на сервер не шлётся),
https://opencode.ai/inference/go/v1/models (JSON цен),
https://opencode.ai/docs/console/models/ (полная таблица цен Models и таблица
устаревания; /console/models — каноничная публичная страница с последними моделями).
"""

import json
import os
import re
import sys
from decimal import Decimal
from html.parser import HTMLParser
from typing import ClassVar
from urllib.request import Request, urlopen

# Фактические источники данных (адреса запросов).
URL_GO_HTML = "https://opencode.ai/console/go"
URL_GO_API = "https://opencode.ai/inference/go/v1/models"
URL_MODELS = "https://opencode.ai/docs/console/models/"
URL_ZEN = URL_MODELS  # алиас для совместимости: страница Zen переехала на Console Models

# Публичные страницы таблиц (печатаются в отчёте перед соответствующей таблицей).
URL_GO_LIMITS = "https://opencode.ai/console/go#limits"
URL_GO_PRICING = "https://opencode.ai/console/go#pricing"
URL_CONSOLE_MODELS = "https://opencode.ai/console/models"

# Таблица Models ищется по шапке (дополнительные колонки поиску не мешают).
ZEN_PRICING_HEADERS = {"Model", "Input", "Output", "Cached Read", "Cached Write"}
# Планы Go: Teams на новом сайте нет — только Go и Go Plus.
GO_PLAN_KEYS = ("go", "go-plus")
GO_PLAN_LABEL = {"go": "Go", "go-plus": "Go Plus"}
# Цены подписок. Подтверждены JSON-LD разметкой страницы /console/go
# и каталогом; таблицу Plan из docs больше не парсим.
GO_PLAN_PRICE = {"go": "$10/мес", "go-plus": "$40/мес"}
UA = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

GO_SORT_DESCENDING = True  # оценка Go за 5 ч: True — убывание, False — возрастание

# Цвета таблиц Go (ANSI): лимиты базового плана (Go) — приглушённый yellow
# (dim, чтобы не был броским), все остальные колонки кроме Model — светло-серый.
# Model — без цвета.
RESET = "\033[0m"
OTHER_COLOR = "\033[90m"
GO_LIMIT_COLOR = "\033[2;33m"


def colors_enabled(force: bool = False) -> bool:
    """True, если можно красить вывод ANSI.

    NO_COLOR/TERM=dumb или вывод не в терминал (pipe/файл) — без цвета,
    чтобы не мусорить escape-кодами. force (--color) перебивает проверку tty.
    """
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    if force:
        return True
    return sys.stdout.isatty()


# Теги зачёркнутого текста (старое значение) и мелкого шрифта (служебное).
STRIKE_TAGS = frozenset({"del", "s", "strike"})
SMALL_TAGS = frozenset({"small"})


class HtmlTableParser(HTMLParser):
    """Парсит фрагмент HTML, содержащий одну таблицу, в список строк.

    Зачёркнутый текст (<del>, <s>, <strike>) — устаревшее значение, в ячейку
    не попадает. Мелкий шрифт (<small>) — служебная пометка (например,
    «limited time» при промо-лимите «Unlimited»), в значение тоже не
    попадает: таблица остаётся узкой и стабильной (монитор такие пометки
    также игнорирует).
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: bool = False
        self._cell_text: list[str] = []
        self._strike_depth = 0
        self._small_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        """Открывающий тег: начинает строку/ячейку, учитывает strike/small/br."""
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = True
            self._cell_text = []
            self._strike_depth = 0
            self._small_depth = 0
        elif tag in STRIKE_TAGS:
            self._strike_depth += 1
        elif tag in SMALL_TAGS:
            self._small_depth += 1
        elif tag == "br" and self._cell:
            self._append(" ")

    def handle_data(self, data: str):
        """Текстовые данные внутри ячейки (strike и small пропускаются)."""
        if self._cell:
            self._append(data)

    def _append(self, data: str) -> None:
        """Добавляет текст в ячейку, игнорируя strike и small."""
        if self._strike_depth or self._small_depth:
            return
        self._cell_text.append(data)

    def handle_endtag(self, tag: str):
        """Закрывающий тег: финализирует ячейку/строку, выходит из strike/small."""
        if tag in STRIKE_TAGS:
            self._strike_depth = max(0, self._strike_depth - 1)
        elif tag in SMALL_TAGS:
            self._small_depth = max(0, self._small_depth - 1)
        elif tag in ("td", "th") and self._cell and self._row is not None:
            text = " ".join(" ".join(self._cell_text).split())
            self._row.append(text)
            self._cell = False
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


class PageFetcher:
    """Скачивает страницу документации OpenCode."""

    def __init__(self, timeout: int = 30):
        self.timeout = timeout

    def fetch(self, url: str) -> str:
        """Скачивает страницу по URL и возвращает её HTML как строку."""
        req = Request(url, headers=UA)
        with urlopen(req, timeout=self.timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def fetch_json(self, url: str):
        """Скачивает JSON по URL и возвращает распарсенный объект (urllib, без новых зависимостей)."""
        req = Request(url, headers=UA)
        with urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))


class PageParser:
    """Находит в HTML-странице таблицы по составу колонок шапки."""

    _TABLE_TAG = re.compile(r"<(/?)table\b[^>]*>", re.IGNORECASE)

    def __init__(self, page: str):
        self._page = page

    def _iter_table_spans(self, page: str):
        """Отдаёт (start, end) сбалансированных таблиц верхнего уровня.

        Глубина тегов <table>/</table> отслеживается, поэтому фрагмент не
        обрывается на </table>, встретившемся внутри ячейки. Вложенные таблицы
        не поддерживаются: попытка сообщить о них вызывающим кодом приводит к
        RuntimeError вместо тихой неверной нарезки.
        """
        depth = 0
        start = -1
        for match in self._TABLE_TAG.finditer(page):
            if not match.group(1):
                if depth == 0:
                    start = match.start()
                else:
                    raise RuntimeError(
                        "Вложенная таблица <table> не поддерживается"
                        " — структура страницы изменилась"
                    )
                depth += 1
            elif depth:
                depth -= 1
                if depth == 0:
                    yield start, match.end()

    def _iter_tables(self, page: str):
        """Отдаёт сбалансированные таблицы верхнего уровня из HTML-страницы."""
        for start, end in self._iter_table_spans(page):
            yield page[start:end]

    def find_tables(self, expected: set[str]) -> list[list[list[str]]]:
        """Возвращает все таблицы, чья шапка включает все колонки expected.

        Ожидаемые колонки — подмножество реальной шапки, поэтому дополнительные
        колонки (например, "Monthly limit") поиску не мешают.
        """
        tables = []
        for fragment in self._iter_tables(self._page):
            parser = HtmlTableParser()
            parser.feed(fragment)
            if parser.rows and expected <= set(parser.rows[0]):
                tables.append(parser.rows)
        return tables

    def find_table(self, expected: set[str]) -> list[list[str]]:
        """Возвращает строки первой таблицы, чья шапка включает колонки expected."""
        tables = self.find_tables(expected)
        if not tables:
            raise RuntimeError(
                f"Не найдена таблица с колонками {sorted(expected)} — структура страницы изменилась"
            )
        return tables[0]


class ConsoleGoHtml:
    """Парсит таблицу лимитов со страницы https://opencode.ai/console/go#limits.

    Таблица зарендерена в HTML: строки `<tr data-model="<id>" ...>`, в каждой
    имя в `<span class="console-go-models-model-name">` и ДВА `<span class="sr-only">`:
    "Go: <est5h>; Go Plus: <est5h2>" (оценка запросов за 5 часов, у бесплатных "∞")
    и "Go: $<m>; Go Plus: $<m2>" (месячный лимит в долларах, у бесплатных "∞").
    Кроме них в строке бывают служебные sr-only пометки («Limited time»,
    «Limited regions») — они не совпадают с шаблоном «Go: …; Go Plus: …»
    и отбрасываются. Значения хранятся СТРОКАМИ как на сайте
    ("98", "1,580", "$15", "∞"). Разметка баров игнорируется.
    """

    _ROW = re.compile(r'<tr\b[^>]*data-model="([^"]+)"[^>]*>(.*?)</tr>', re.DOTALL | re.IGNORECASE)
    _NAME = re.compile(r'<span class="console-go-models-model-name"[^>]*>(.*?)</span>', re.DOTALL)
    _SR = re.compile(r'<span class="sr-only">(.*?)</span>', re.DOTALL)
    _PAIR = re.compile(r"Go:\s*(.*?);\s*Go Plus:\s*(.*)", re.DOTALL)

    def __init__(self, page: str):
        self.rows: list[dict[str, str]] = []
        for match in self._ROW.finditer(page):
            model_id = match.group(1).strip().lower()
            body = match.group(2)
            name_match = self._NAME.search(body)
            display = name_match.group(1).strip() if name_match else model_id
            pairs = []
            for text in self._SR.findall(body):
                pair = self._PAIR.fullmatch(" ".join(text.split()))
                if pair is not None:
                    pairs.append(pair)
            if len(pairs) < 2:
                raise RuntimeError(
                    f"В строке модели {model_id!r} найдено sr-only спанов"
                    f" вида 'Go: …; Go Plus: …': {len(pairs)} из 2"
                    " — структура страницы изменилась"
                )
            first, second = pairs[0], pairs[1]
            self.rows.append(
                {
                    "id": model_id,
                    "display": display,
                    "go_est": first.group(1).strip(),
                    "plus_est": first.group(2).strip(),
                    "go_monthly": second.group(1).strip(),
                    "plus_monthly": second.group(2).strip(),
                }
            )
        if not self.rows:
            raise RuntimeError(
                "На странице нет строк <tr data-model> — структура страницы изменилась"
            )


class ModelNameMapper:
    """Сопоставляет имена моделей из разных таблиц.

    В таблице запросов имя простое ("GPT 5.6 Luna"), а в таблице цен оно может
    быть расширено суффиксом в скобках ("GPT 5.6 Luna (≤ 272K tokens)") или
    отличаться разделителями ("MiMo-V2.5" vs "MiMo V2.5").
    """

    _SUFFIX = re.compile(r"\s*\([^)]*\)")

    @classmethod
    def base_name(cls, name: str) -> str:
        """Имя без суффикса в скобках: "GPT 5.6 Luna (≤ 272K tokens)" → "GPT 5.6 Luna"."""
        return cls._SUFFIX.sub("", name).strip()

    @classmethod
    def normalize(cls, name: str) -> str:
        """Нормализованный ключ для сравнения: только буквы и цифры в нижнем регистре."""
        return re.sub(r"[^a-z0-9]", "", cls.base_name(name).lower())


class NumberFormatter:
    """Форматирует строки чисел с разделителем тысяч."""

    _PLAIN_INT = re.compile(r"^\s*(?:\d+|\d{1,3}(?:[ \u2009\u00a0,]\d{3})+)\s*$")

    @staticmethod
    def with_thousands(value: str) -> str:
        """Форматирует число, только если вся ячейка — целое число.

        Разделители тысяч (запятая, пробел, узкий/неразрывный пробел) и
        окружающие пробелы допускаются. Если в ячейке есть посторонний текст
        (например, склеенное "26,000 26,000"), значение возвращается без
        изменений, чтобы не собрать число из чужих цифр.
        """
        if not NumberFormatter._PLAIN_INT.match(value):
            return value
        digits = re.sub(r"[^\d]", "", value)
        return f"{int(digits):,}".replace(",", "\u2009")


class TableRenderer:
    """Форматирует таблицу в текст с выровненными колонками и разделителем.

    separators — список строк длиной n-1, задающий разделитель между каждой
    парой соседних колонок (позволяет вставить, например, " || " между
    группами колонок). column_colors — список длиной n: ANSI-код цвета для
    каждой колонки или ""/None — без цвета. Цвет оборачивается поверх уже
    выровненной ячейки, поэтому ширина колонок не разъезжается.
    Ячейки могут уже содержать ANSI-коды (частичная подсветка): ширина
    считается по видимой длине без escape-последовательностей.
    """

    _ANSI = re.compile(r"\033\[[0-9;]*m")

    @classmethod
    def _visible_len(cls, cell: str) -> int:
        """Длина ячейки без ANSI escape-последовательностей."""
        return len(cls._ANSI.sub("", cell))

    @staticmethod
    def render(
        header: list[str],
        rows: list[list[str]],
        separators: list[str] | None = None,
        column_colors: list[str] | None = None,
    ) -> str:
        n = len(header)
        for index, row in enumerate([header, *rows]):
            if len(row) != n:
                role = "шапка" if index == 0 else f"строка #{index}"
                raise RuntimeError(
                    f"{role} таблицы содержит {len(row)} колонок, ожидалось {n}: {row!r}"
                )
        if separators is None:
            separators = [" | "] * (n - 1)
        if column_colors is None:
            column_colors = [""] * n
        table = [header] + rows
        widths = [max(TableRenderer._visible_len(str(row[i])) for row in table) for i in range(n)]

        def paint(cell: str, color: str | None) -> str:
            return f"{color}{cell}{RESET}" if color else cell

        def join_row(cells: list[str]) -> str:
            return cells[0] + "".join(sep + cell for sep, cell in zip(separators, cells[1:]))

        def pad(cell: str, width: int) -> str:
            text = str(cell)
            return text + " " * (width - TableRenderer._visible_len(text))

        padded = [[pad(cell, widths[i]) for i, cell in enumerate(row)] for row in table]
        colored = [[paint(cell, column_colors[i]) for i, cell in enumerate(row)] for row in padded]
        sep_line = join_row([paint("-" * w, column_colors[i]) for i, w in enumerate(widths)])
        return "\n".join([join_row(colored[0]), sep_line, *(join_row(r) for r in colored[1:])])


class GoLimits:
    """Лимиты и цены планов Go и Go Plus: лимиты из HTML консоли, цены из JSON API.

    Сопоставление HTML↔API — по data-model id в нижнем регистре; отображаемое
    имя — из HTML (display name). Модели из одного источника без пары в другом
    показываются всё равно («-» в недостающей части). Порядок строк общий для
    таблиц лимитов и цен: «∞» первыми, затем по убыванию оценки Go за 5 ч,
    затем модели только из API.
    """

    # Множители расчётных колонок из docs: 5-часовой лимит = 20% месячного
    # (×5 от оценки 5 ч), недельный = 50% месячного (×2.5 от оценки 5 ч).
    # На сайте этих чисел нет — колонки помечены "~".
    _MONTH_MULT = 5
    _WEEK_MULT = 2.5

    def __init__(
        self,
        html_rows: list[dict[str, str]],
        api_models: list[dict],
        descending: bool = True,
        use_color: bool = False,
    ):
        self._descending = descending
        self._use_color = use_color
        self._limits: dict[str, dict[str, str]] = {row["id"]: row for row in html_rows}
        self._prices: dict[str, dict[str, str]] = {}
        self._api_names: dict[str, str] = {}
        self._multipliers: dict[str, list] = {}
        for model in api_models:
            key = str(model.get("id", "")).lower()
            self._prices[key] = self._price_record(model)
            name = model.get("name")
            if name:
                self._api_names[key] = str(name)
            cost = model.get("cost")
            mults = cost.get("multipliers") if isinstance(cost, dict) else None
            if isinstance(mults, list) and mults:
                self._multipliers[key] = mults

    @classmethod
    def _select_cache_write(cls, cache: dict) -> int | float | None:
        """Цена Cached Write из JSON: число — как есть; словарь — как на сайте:
        ключ "5m", иначе "30m", иначе первое значение с ключом != "12h"."""
        write = cache.get("write")
        if not isinstance(write, dict):
            return write
        if "5m" in write:
            return write["5m"]
        if "30m" in write:
            return write["30m"]
        for key, value in write.items():
            if key != "12h":
                return value
        return None

    @classmethod
    def _price_record(cls, model: dict) -> dict[str, str]:
        """Цены модели строками: числа как в JSON (например 0.15, 2.5), отсутствие → "-".

        Все четыре цены нулевые (как у бесплатных моделей на сайте — там 0)
        показываются как "Free" во всех четырёх ячейках; иначе нули остаются
        числами. Отсутствующий Cached Write при трёх остальных нулях тоже даёт
        "Free". Выбор зафиксирован здесь.
        """
        cost = model.get("cost")
        text = cost.get("text") if isinstance(cost, dict) else None
        text = text if isinstance(text, dict) else {}
        input_ = text.get("input")
        input_ = input_ if isinstance(input_, dict) else {}
        output_ = text.get("output")
        output_ = output_ if isinstance(output_, dict) else {}
        cache = input_.get("cache")
        cache = cache if isinstance(cache, dict) else {}
        raw = {
            "Input": input_.get("price"),
            "Output": output_.get("price"),
            "Cached Read": cache.get("read"),
            "Cached Write": cls._select_cache_write(cache),
        }
        # monthly_usage из API (null = безлимит) здесь не разбирается: месячные
        # лимиты в $ берутся из sr-only спанов HTML, где безлимит уже "∞".

        def is_zero(value, allow_missing: bool = False) -> bool:
            if value is None:
                return allow_missing
            return isinstance(value, (int, float)) and value == 0

        if (
            is_zero(raw["Input"])
            and is_zero(raw["Output"])
            and is_zero(raw["Cached Read"])
            and is_zero(raw["Cached Write"], allow_missing=True)
        ):
            return {key: "Free" for key in raw}
        return {key: ("-" if value is None else str(value)) for key, value in raw.items()}

    _DAY_ORDER = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    _DAY_SHORT: ClassVar[dict[str, str]] = {
        "mon": "Mon",
        "tue": "Tue",
        "wed": "Wed",
        "thu": "Thu",
        "fri": "Fri",
        "sat": "Sat",
        "sun": "Sun",
    }
    _TIME = re.compile(r"^\d{2}:\d{2}$")
    _DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

    @classmethod
    def _describe_days(cls, spec) -> str | None:
        """Дни из when.utc_days: mon..fri → "Weekdays", sat+sun → "Weekends",
        иначе перечисление в порядке недели. Неизвестная форма → None."""
        if not isinstance(spec, dict) or set(spec) != {"in"}:
            return None
        days = spec["in"]
        if not isinstance(days, list) or not days:
            return None
        codes = [str(day).lower() for day in days]
        if any(code not in cls._DAY_SHORT for code in codes):
            return None
        unique = set(codes)
        if unique == {"mon", "tue", "wed", "thu", "fri"}:
            return "Weekdays"
        if unique == {"sat", "sun"}:
            return "Weekends"
        return ", ".join(cls._DAY_SHORT[code] for code in cls._DAY_ORDER if code in unique)

    @classmethod
    def _describe_hours(cls, spec) -> list[str] | None:
        """Интервалы из when.any: [{"all": [{utc_hours gte}, {utc_hours lt}]}, ...]
        → ["01:00–04:00", ...] (en-dash). Неизвестная форма → None."""
        if not isinstance(spec, list) or not spec:
            return None
        intervals = []
        for item in spec:
            if not isinstance(item, dict) or set(item) != {"all"}:
                return None
            conds = item["all"]
            if not isinstance(conds, list) or len(conds) != 2:
                return None
            start = end = None
            for cond in conds:
                if not isinstance(cond, dict) or set(cond) != {"utc_hours"}:
                    return None
                inner = cond["utc_hours"]
                if not isinstance(inner, dict) or set(inner) not in ({"gte"}, {"lt"}):
                    return None
                op, value = next(iter(inner.items()))
                if not isinstance(value, str):
                    return None
                if not cls._TIME.match(value):
                    return None
                if op == "gte":
                    start = value
                else:
                    end = value
            if start is None or end is None:
                return None
            intervals.append(f"{start}\u2013{end}")
        return intervals

    @classmethod
    def _describe_date(cls, spec) -> str | None:
        """Дата из when.date: {"gte": "2026-12-01"} → "from 2026-12-01".

        Выбор зафиксирован: базовая цена в API уже идёт со скидкой, а множитель
        начинает действовать С указанной даты (конец скидки), отсюда "from",
        а не "until". Неизвестная форма → None."""
        if not isinstance(spec, dict) or set(spec) != {"gte"}:
            return None
        value = spec["gte"]
        if not isinstance(value, str) or not cls._DATE.match(value):
            return None
        return f"from {value}"

    @classmethod
    def _describe_when(cls, when) -> str | None:
        """Описание when множителя: "Peak hours, Weekdays 01:00–04:00 UTC",
        "from 2026-12-01" и т.п. Неизвестные ключи/формы → None (fallback "×N")."""
        if not isinstance(when, dict) or any(
            key not in ("utc_days", "any", "date") for key in when
        ):
            return None
        days = None
        if "utc_days" in when:
            days = cls._describe_days(when["utc_days"])
            if days is None:
                return None
        intervals = None
        if "any" in when:
            intervals = cls._describe_hours(when["any"])
            if intervals is None:
                return None
        date_part = None
        if "date" in when:
            date_part = cls._describe_date(when["date"])
            if date_part is None:
                return None
        parts = []
        if intervals:
            parts.append("Peak hours")
            if days:
                parts.append(f"{days} {', '.join(intervals)} UTC")
            else:
                parts.append(f"{', '.join(intervals)} UTC")
        elif days:
            parts.append(days)
        if date_part:
            parts.append(date_part)
        return ", ".join(parts) if parts else None

    @staticmethod
    def _factor_str(factor: float) -> str:
        """Фактор строкой без висячего ".0": 2.0 → "2"."""
        if isinstance(factor, float) and factor.is_integer():
            return str(int(factor))
        return str(factor)

    @classmethod
    def _multiply(cls, price: str, factor: float) -> str:
        """Базовая цена × factor через Decimal; "-" остаётся "-", висячие нули убираются."""
        if price == "-":
            return "-"
        result = Decimal(price) * Decimal(str(factor))
        text = format(result, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text if text else "0"

    def _peak_rows(self, key: str) -> list[list[str]]:
        """Peak-строки модели: по одной на каждый distinct factor+when.

        Цены — базовые × factor. "Free"-строки множителей не имеют — пропускаются.
        Нераспознанный when — fallback-имя "«display» (×N)"; скобки красятся
        серым только при включённом цвете (use_color)."""
        price = self._prices.get(key)
        if price is None or all(value == "Free" for value in price.values()):
            return []
        seen: set[tuple[str, str]] = set()
        rows: list[list[str]] = []
        display = self._display(key)
        for entry in self._multipliers.get(key, []):
            if not isinstance(entry, dict):
                continue
            factor = entry.get("factor")
            if isinstance(factor, bool) or not isinstance(factor, (int, float)):
                continue
            when = entry.get("when")
            try:
                canon = json.dumps(when, sort_keys=True, ensure_ascii=False)
            except TypeError:
                continue
            dedup = (self._factor_str(factor), canon)
            if dedup in seen:
                continue
            seen.add(dedup)
            desc = self._describe_when(when)
            label = desc if desc else f"×{self._factor_str(factor)}"
            if self._use_color:
                name = f"{display} {OTHER_COLOR}({label}){RESET}"
            else:
                name = f"{display} ({label})"
            rows.append(
                [
                    name,
                    self._multiply(price["Input"], factor),
                    self._multiply(price["Output"], factor),
                    self._multiply(price["Cached Read"], factor),
                    self._multiply(price["Cached Write"], factor),
                ]
            )
        return rows

    _FIRST_NUMBER = re.compile(r"\d[\d \u2009\u00a0,]*\d|\d")

    @classmethod
    def _est_number(cls, cell: str | None) -> int | None:
        """Число оценки запросов из ячейки ("1,580" → 1580); "∞"/нечисло → None."""
        if not cell:
            return None
        match = cls._FIRST_NUMBER.search(cell)
        if match is None:
            return None
        return int(re.sub(r"[^\d]", "", match.group(0)))

    @staticmethod
    def _site_round(value: float) -> int:
        """Округляет как на сайте: до 3 значащих цифр, половины — вверх
        (пример сайта: 198 × 8 = 1584 → "1,580")."""
        import math

        rounded = round(value)
        digits = len(str(abs(rounded))) if rounded else 1
        if digits <= 3:
            return rounded
        factor = 10 ** (digits - 3)
        return math.floor(rounded / factor + 0.5) * factor

    def _calc(self, est_cell: str | None, mult: float) -> str:
        """Расчётная колонка "~": mult × оценка 5 ч того же плана; "∞" → "~∞", нечисло → "-"."""
        if est_cell is not None and est_cell.strip() == "∞":
            return "~∞"
        number = self._est_number(est_cell)
        if number is None:
            return "-"
        return "~" + NumberFormatter.with_thousands(str(self._site_round(number * mult)))

    def _ratio(self, go_cell: str | None, other_cell: str | None) -> str:
        """Кратность оценок Plus/Go за 5 ч ("4x"); "∞"/нечисло → "-".

        Нецелые значения округляются до одного знака ("2.5x").
        """
        go = self._est_number(go_cell)
        other = self._est_number(other_cell)
        if go is None or other is None or go == 0:
            return "-"
        ratio = other / go
        nearest = round(ratio)
        # Числа сайта округлены до 3 значащих цифр (ошибка до ~0.5% на число),
        # поэтому кратность почти целого (1580/198 = 7.98 при истинных 8x)
        # показывается целой при отклонении < 1%.
        if nearest != 0 and abs(ratio - nearest) / abs(nearest) < 0.01:
            return f"{nearest}x"
        return f"{ratio:.1f}x"

    def _display(self, key: str) -> str:
        """Имя модели: display name из HTML, иначе имя из API, иначе id."""
        record = self._limits.get(key)
        if record is not None:
            return record["display"]
        return self._api_names.get(key, key)

    def _ordered_keys(self) -> list[str]:
        """Порядок моделей таблиц Go (един для таблиц лимитов и цен).

        Сначала модели с "∞" (как раньше Unlimited), затем по оценке Go за 5 ч
        с учётом направления сортировки, затем модели только из API.
        """
        keys = set(self._limits) | set(self._prices)

        def sort_key(model_key: str) -> tuple[int, int | float, str]:
            record = self._limits.get(model_key)
            est = record["go_est"] if record is not None else "-"
            if est.strip() == "∞":
                return (0, 0, self._display(model_key).lower())
            number = self._est_number(est)
            if number is None:
                return (2, 0, self._display(model_key).lower())
            return (1, -number if self._descending else number, self._display(model_key).lower())

        return sorted(keys, key=sort_key)

    @staticmethod
    def _fmt(value: str | None) -> str:
        """Показ значения с сайта как есть: "∞" без изменений,
        целые числа — с разделителем тысяч."""
        if value is None:
            return "-"
        if value.strip() == "∞":
            return "∞"
        return NumberFormatter.with_thousands(value)

    def limits_header(self) -> list[str]:
        """Шапка таблицы лимитов: группы Go и Plus (оценка 5 ч + расчётные ~нед/~мес
        из оценки 5 ч того же плана), затем месячные лимиты в $ и кратность Plus/Go (по 5 ч)."""
        return [
            "Model",
            "Go: 5 ч",
            "~нед",
            "~мес",
            "Plus: 5 ч",
            "~нед",
            "~мес",
            "Go $/мес",
            "Plus $/мес",
            "Plus/Go",
        ]

    def limits_colors(self) -> list[str]:
        """Цвета колонок таблицы лимитов: все три Go-колонки запросов — dim yellow,
        остальные кроме Model — светло-серые."""
        return [
            "",
            GO_LIMIT_COLOR,
            GO_LIMIT_COLOR,
            GO_LIMIT_COLOR,
            OTHER_COLOR,
            OTHER_COLOR,
            OTHER_COLOR,
            OTHER_COLOR,
            OTHER_COLOR,
            OTHER_COLOR,
        ]

    def limits_rows(self) -> list[list[str]]:
        """Строки таблицы лимитов в порядке _ordered_keys().

        Модель без пары в API получает "-" в ценовой таблице (не здесь);
        модель только из API — строку из одних "-" (кроме имени).
        """
        rows: list[list[str]] = []
        for key in self._ordered_keys():
            record = self._limits.get(key)
            if record is None:
                rows.append([self._display(key), "-", "-", "-", "-", "-", "-", "-", "-", "-"])
                continue
            rows.append(
                [
                    record["display"],
                    self._fmt(record["go_est"]),
                    self._calc(record["go_est"], self._WEEK_MULT),
                    self._calc(record["go_est"], self._MONTH_MULT),
                    self._fmt(record["plus_est"]),
                    self._calc(record["plus_est"], self._WEEK_MULT),
                    self._calc(record["plus_est"], self._MONTH_MULT),
                    self._fmt(record["go_monthly"]),
                    self._fmt(record["plus_monthly"]),
                    self._ratio(record["go_est"], record["plus_est"]),
                ]
            )
        return rows

    def pricing_header(self) -> list[str]:
        """Шапка таблицы цен: цены за 1M токенов (одинаковы для Go и Go Plus)."""
        return ["Model", "Input", "Output", "Cached Read", "Cached Write"]

    def pricing_colors(self) -> list[str]:
        """Цвета колонок таблицы цен: все кроме Model — светло-серые."""
        return ["", OTHER_COLOR, OTHER_COLOR, OTHER_COLOR, OTHER_COLOR]

    def pricing_rows(self) -> list[list[str]]:
        """Строки таблицы цен в порядке _ordered_keys() — том же, что у лимитов.

        Модель без пары в API получает "-" в ценовых колонках. После базовой
        строки модели с множителями идут её peak-строки (см. _peak_rows).
        """
        rows: list[list[str]] = []
        for key in self._ordered_keys():
            price = self._prices.get(key)
            if price is None:
                rows.append([self._display(key), "-", "-", "-", "-"])
            else:
                rows.append(
                    [
                        self._display(key),
                        price["Input"],
                        price["Output"],
                        price["Cached Read"],
                        price["Cached Write"],
                    ]
                )
                rows.extend(self._peak_rows(key))
        return rows


class ZenPricing:
    """Данные таблицы цен Console Models (бывш. Zen), отсортированные по названию модели.

    Бесплатные модели выводятся сверху, затем остальные. Строки одной модели
    (разные окна контекста) остаются рядом и в исходном порядке благодаря
    стабильной сортировке по нормализованному имени.
    """

    def __init__(self, pricing_table: list[list[str]]):
        self.header = pricing_table[0]
        self._rows = pricing_table[1:]
        self._input_idx = self.header.index("Input")

    def _is_free(self, row: list[str]) -> bool:
        """Проверяет, бесплатна ли модель (колонка Input равна 'free')."""
        return row[self._input_idx].strip().lower() == "free"

    def sorted_rows(self) -> list[list[str]]:
        """Free-модели сверху, затем остальные; внутри групп — по имени модели."""
        return sorted(
            self._rows,
            key=lambda row: (
                0 if self._is_free(row) else 1,
                ModelNameMapper.normalize(row[0]),
            ),
        )


class OpenCodeReport:
    """Собирает итоговый отчёт: таблица цен Models, затем таблицы цен
    и лимитов планов Go (Go, Go Plus)."""

    COLUMN_SEPARATOR = " | "
    GROUP_SEPARATOR = " || "

    def __init__(self, go_html: str, go_api: dict, models_page: str, use_color: bool = False):
        try:
            console_rows = ConsoleGoHtml(go_html).rows
        except RuntimeError as exc:
            raise RuntimeError(f"Источник лимитов (HTML {URL_GO_HTML}): {exc}")
        if not isinstance(go_api, dict) or not isinstance(go_api.get("data"), list):
            raise TypeError(
                f"Источник цен (JSON {URL_GO_API}): нет списка data — структура API изменилась"
            )
        try:
            models_table = PageParser(models_page).find_table(ZEN_PRICING_HEADERS)
        except RuntimeError as exc:
            raise RuntimeError(f"Источник Models (docs {URL_MODELS}): {exc}")
        self._limits = GoLimits(console_rows, go_api["data"], GO_SORT_DESCENDING, use_color)
        self._zen = ZenPricing(models_table)
        self._use_color = use_color

    def _limits_separators(self) -> list[str]:
        """Разделители таблицы лимитов: групповые после "~мес" Plus-группы
        (перед "$/мес") и перед кратностью Plus/Go. Позиции фиксированы:
        0 Model, 1-3 Go, 4-6 Plus, 7-8 $/мес, 9 Plus/Go."""
        separators = [self.COLUMN_SEPARATOR] * (len(self._limits.limits_header()) - 1)
        separators[6] = self.GROUP_SEPARATOR
        separators[8] = self.GROUP_SEPARATOR
        return separators

    def _pricing_separators(self) -> list[str]:
        """Разделители таблицы цен: обычная одиночная черта между всеми колонками."""
        return [self.COLUMN_SEPARATOR] * (len(self._limits.pricing_header()) - 1)

    def _render_limits(self) -> str:
        """Возвращает таблицу лимитов Go и Go Plus с заголовком."""
        header = self._limits.limits_header()
        colors = self._limits.limits_colors() if self._use_color else None
        table = TableRenderer.render(
            header,
            self._limits.limits_rows(),
            separators=self._limits_separators(),
            column_colors=colors,
        )
        plans = ", ".join(f"{GO_PLAN_LABEL[plan]} ({GO_PLAN_PRICE[plan]})" for plan in GO_PLAN_KEYS)
        title = (
            f"Go-планы: {plans} — лимиты (5-часовой ≈20% месячного, недельный = 50% по docs):\n"
            "'~нед' и '~мес' каждой группы — расчёт из оценки 5 ч того же плана"
            " (×2.5 и ×5 по docs), на сайте их нет"
        )
        return f"{title}\n{URL_GO_LIMITS}\n{table}"

    def _render_go_pricing(self) -> str:
        """Возвращает таблицу цен Go и Go Plus с заголовком."""
        header = self._limits.pricing_header()
        colors = self._limits.pricing_colors() if self._use_color else None
        table = TableRenderer.render(
            header,
            self._limits.pricing_rows(),
            separators=self._pricing_separators(),
            column_colors=colors,
        )
        return f"Go-планы: цены за 1M токенов (одинаковы для Go и Go Plus; порядок строк — как в таблице лимитов):\n{URL_GO_PRICING}\n{table}"

    def _render_zen(self) -> str:
        """Возвращает таблицу цен Models с заголовком."""
        title = "Console Models (бывш. Zen): цены за 1M токенов (сначала бесплатные, затем по алфавиту):"
        column_colors = (
            ["" if name == "Model" else OTHER_COLOR for name in self._zen.header]
            if self._use_color
            else None
        )
        return f"{title}\n{URL_CONSOLE_MODELS}\n{TableRenderer.render(self._zen.header, self._zen.sorted_rows(), column_colors=column_colors)}"

    def render(self) -> str:
        """Возвращает полный отчёт: таблица Models, затем цены и лимиты планов Go.

        Порядок секций: Models (Zen) → цены планов Go → лимиты запросов планов.
        """
        return f"{self._render_zen()}\n\n{self._render_go_pricing()}\n\n{self._render_limits()}"


def main() -> int:
    """Скачивает HTML консоли Go, JSON цен и docs Models, печатает отчёт; 0 — успех, 1 — ошибка."""
    try:
        force_color = "--color" in sys.argv or "--color=always" in sys.argv
        no_color = "--no-color" in sys.argv or "--no-colour" in sys.argv
        use_color = colors_enabled(force=force_color) and not no_color
        fetcher = PageFetcher()
        try:
            go_html = fetcher.fetch(URL_GO_HTML)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Не удалось скачать лимиты Go ({URL_GO_HTML}): {exc}")
        try:
            go_api = fetcher.fetch_json(URL_GO_API)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Не удалось скачать цены Go API ({URL_GO_API}): {exc}")
        try:
            models_page = fetcher.fetch(URL_MODELS)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Не удалось скачать Models ({URL_MODELS}): {exc}")
        print(OpenCodeReport(go_html, go_api, models_page, use_color=use_color).render())
        return 0
    except Exception as exc:  # noqa: BLE001 — CLI-обёртка: сбой сети или разбора → код 1
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
