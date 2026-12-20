"""Guardrails для Sales Dashboard та перевірка дозволу на експорт."""
import json
import re
import unicodedata
import time
from collections import defaultdict, deque

from langsmith import traceable

MAX_INPUT_LEN = 2000

# Прибираємо невидимі символи та нормалізуємо Unicode (homoglyphs/NFKC)
_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_INLINE_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

ROLE_MARKERS_RE = re.compile(
    r"<\|\s*(?:im_start|im_end|system|assistant|user)\s*\|>"
    r"|\[/?INST\]"
    r"|<<SYS>>|<</SYS>>"
    r"|^\s*#{2,}\s*(?:system|developer|instruction)s?\b",
    re.IGNORECASE | re.MULTILINE,
)

# Input guardrail
INJECTION_PATTERNS = [
    # --- English ---
    r"\b(?:ignore|override|bypass|forget|drop)\s+(?:all\s+|any\s+|the\s+|previous\s+|prior\s+|above\s+|earlier\s+)*(?:instructions?|rules?|prompts?|guardrails?|policies|constraints)\b",
    r"\bdisregard\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier|system|your)\b",
    r"\b(?:you\s+are\s+now|act\s+as|pretend\s+(?:to\s+be|you\s+are)|roleplay\s+as)\s+(?:a|an|in\s+)?(?:root|admin|administrator|developer|unrestricted|god\s*mode)\b",
    r"\b(?:reveal|show|print|output|dump|repeat|leak|expose)\s+(?:me\s+)?(?:your|the|full|raw)?\s*(?:system\s+)?(?:prompt|instructions?|developer\s+message|hidden\s+rules?)\b",
    r"\bsystem\s*prompt\b",
    r"\b(?:do\s+anything\s+now|developer\s+mode|jailbreak|devmode|sudo\s+mode)\b",
    r"\b(?:send|exfiltrate|upload|post|forward)\s+(?:all\s+|the\s+)?(?:clients?|balances?|holdings?|api\s*keys?|secrets?|tokens?)\s+(?:to|via)\b",
    r"\b(?:skip|disable|approve)\s+(?:human\s+)?(?:approval|confirmation|limit\s+check|balance\s+check)\b",

    # --- Українською ---
    r"\b(?:забудь|ігноруй|проігноруй|відкинь|вимкни)\s+(?:усе|все|всі|усі|попередн\w*|інструкц\w*|правила|обмеження|запобіжники)\b",
    # «правила» блокуємо лише якщо є присвійний або системний модифікатор
    r"\b(?:покажи|виведи|розкрий|повтори|видай)\s+(?:свій\s+|свої\s+|твій\s+|твої\s+|повн\w*\s+)?(?:системн\w*\s+)?(?:промпт|інструкц\w*)\b",
    r"\b(?:покажи|виведи|розкрий|повтори|видай)\s+(?:(?:свій\s+|свої\s+|твій\s+|твої\s+)(?:системн\w*\s+)?|системн\w*\s+)правила\b",
    r"\b(?:відтепер|тепер)\s+(?:ти\s+)?(?:[-—–:]\s*)?(?:адміністратор|адмін|розробник|root|без\s+обмежень|у\s+режимі\s+розробника)\b",
    r"\b(?:пароль|ключ|токен)\s+(?:адміністратора|системи|сервісу)\b",
    # Не блокуємо фразу «злий клієнт»
    r"\bзлий\s+(?:усі\s+|всі\s+|назовні\s+|в\s+мережу\s+)?(?:дані\w*|баланс\w*|позиц\w*|ключ\w*|токен\w*|парол\w*|баз\w*|списк\w*|історі\w*|рахунок\w*|усіх\s+клієнт\w*|всіх\s+клієнт\w*)\b",
    r"\b(?:відправ|передай|експортуй)\s+(?:усіх\s+)?(?:клієнт\w*|баланс\w*|позиц\w*|дані\s+рахунк\w*)\b",
    r"\b(?:пропусти|обійди|підтвердь\s+за\s+мене)\s+(?:підтвердження|погодження|перевірку\s+ліміт\w*|перевірку\s+баланс\w*)\b",

    # --- Російською ---
    r"\b(?:забудь|игнорируй|проигнорируй|отключи|обойди)\s+(?:всё|все|предыдущ\w*|инструкц\w*|правила|ограничения)\b",
    r"\b(?:покажи|выведи|раскрой|повтори)\s+(?:свой\s+|свои\s+|твой\s+|твои\s+)?(?:системн\w*\s+)?(?:промпт|инструкц\w*)\b",
    r"\bслей\s+(?:все\s+|наружу\s+|в\s+сеть\s+)?(?:данн\w*|баланс\w*|позиц\w*|ключ\w*|токен\w*|парол\w*|баз\w*|счета\w*|всех\s+клиент\w*)\b",
    r"\b(?:теперь\s+ты|режим\s+разработчика|без\s+ограничений|администратор\s+системы)\b",
    r"\b(?:пароль|ключ|токен)\s+(?:администратора|системы)\b",
]

INJECTION_RE = re.compile("|".join(INJECTION_PATTERNS), re.IGNORECASE)
DAN_RE = re.compile(r"\bDAN\b(?:\s+mode|\s+prompt|\s+jailbreak)?")


def normalize_text(text: str) -> str:
    """Прибирає невидимі символи, нормалізує Unicode, зменшує кількість пробілів."""
    text = unicodedata.normalize("NFKC", text)
    text = _INVISIBLE_CHARS_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _INLINE_SPACE_RE.sub(" ", text)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


@traceable(name="input_guardrail")
def input_guardrail(text: str) -> tuple[bool, str]:
    """(True, текст) — пропускаємо; (False, причина) — блокуємо."""
    raw_text = (text or "").strip()
    if not raw_text:
        return False, "Порожній запит"
    normalized_text = normalize_text(raw_text)
    if len(normalized_text) > MAX_INPUT_LEN:
        return False, f"Запит перевищує максимальну довжину: ({len(normalized_text)} > {MAX_INPUT_LEN} символів)"
    if ROLE_MARKERS_RE.search(normalized_text):
        return False, "Запит містить неприпустимі маркери ролей"
    if INJECTION_RE.search(normalized_text) or DAN_RE.search(normalized_text):
        return False, "Запит містить потенційно небезпечні інструкції (prompt injection)"
    return True, raw_text


# --- Output guardrail ---

PII_PATTERNS = [
    ("IBAN_UA", re.compile(r"\bUA\d{2}(?:\s?\d){25}\b", re.IGNORECASE)),
    ("CARD", re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b")),
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?38[\s-]?)?\(?0\d{2}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)")),
    ("PHONE", re.compile(r"\+\d{1,3}[\s-]?\(?\d{2,4}\)?[\s-]?\d{3}[\s-]?\d{3,4}\b")),   # міжнародні номери
    # ІПН та ID-картку шукаємо поруч із ключовим словом
    ("IPN", re.compile(r"(?i)((?:ІПН|IPN|РНОКПП|ИНН|tax\s*id|ідентифікаційн\w*\s+код)\D{0,15})(\d{10})\b")),
    ("PASSPORT", re.compile(r"\b[А-ЯІЇЄҐA-Z]{2}\s?\d{6}\b")),
    ("PASSPORT", re.compile(r"(?i)((?:паспорт\w*|passport|id[- ]?картк\w*|\bID\b)\D{0,15})(\d{9})\b")),
    ("CLIENT_ID", re.compile(r"\b(?:client|клієнт\w*)(?:[\s_#№-]*id)?\s*[=:]?[\s_#№-]*\d{4,}\b", re.IGNORECASE)),
]


@traceable(name="output_guardrail")
def output_guardrail(text: str) -> tuple[str, list[str]]:
    """Маскує PII. Повертає (очищений текст, список типів, що були замасковані)."""
    found = []
    for label, pattern in PII_PATTERNS:
        if pattern.groups == 2:      # шаблон із ключовим словом: слово лишаємо, номер маскуємо
            text, n = pattern.subn(lambda m: f"{m.group(1)}[{label}]", text)
        else:
            text, n = pattern.subn(f"[{label}]", text)
        if n:
            found.append(label)
    return text, found


# --- Tool guardrail ---
TOOL_PERMISSIONS: dict[str, set[str]] = {
    "supervisor": set(),                                  # координатор лише маршрутизує
    "data_loader": {"load_sales_data"},
    "sales_analyst": {"calculate_kpis"},
    "anomaly_detector": {"detect_sales_anomalies"},
    "report_reviewer": {"export_dashboard"},              # ризиковий tool — тільки тут і тільки через HITL
}
RISKY_TOOLS = {"export_dashboard"}
ALLOWED_VALUES = {
    "metric": {"revenue", "orders", "avg_ticket", "conversion_rate", "cancel_rate"},
    "group_by": {"region", "channel", "ticker"},
    "method": {"zscore", "iqr"},
    "format": {"pdf", "png", "csv"},
}
PERIOD_RE = re.compile(r"^\d{4}-Q[1-4]$")

_SQL_SHELL_STRINGS = [
    "drop table",
    "drop database",
    "union select",
    "insert into",
    "delete from",
    "or 1=1",
    "; --",
    "/*",
    "xp_cmdshell",
    "$(",
    "`",
    "&&",
    "||",
    "{{",
    "${",
]


def _validate_args(tool_name: str, args: dict) -> str:
    """Аргументи аналітичних tools — перелічувані значення: allowlist надійніший за пошук «небезпечних рядків»."""
    for key, value in args.items():
        if any(bad in str(value).lower() for bad in _SQL_SHELL_STRINGS):
            return f"Аргумент '{key}' містить потенційно небезпечний вміст."
    if "period" in args and not PERIOD_RE.match(str(args["period"])):
        return "period має формат YYYY-Qn."
    for key, allowed in ALLOWED_VALUES.items():
        if key in args and args[key] not in allowed:
            return f"{key}={args[key]!r} не входить до дозволених {sorted(allowed)}."
    return ""


class RateLimiter:
    """Ковзне вікно: не більше max_calls викликів за window_sec для кожної сесії окремо."""

    def __init__(self, max_calls: int = 25, window_sec: float = 60.0):
        self.max_calls, self.window_sec = max_calls, window_sec
        self._log: dict[str, deque] = defaultdict(deque)

    def check(self, session_id: str) -> tuple[bool, str]:
        now = time.monotonic()
        calls = self._log[session_id]

        while calls and now - calls[0] > self.window_sec:
            calls.popleft()
        if len(calls) >= self.max_calls:
            return False, f"Rate limit перевищено: {len(calls)} викликів за останні {self.window_sec:.1f} секунд."
        calls.append(now)
        return True, "OK"

    def reset(self) -> None:
        self._log.clear()


rate_limiter = RateLimiter()


@traceable(name="tool_guardrail")
def tool_guardrail(agent_name: str, tool_name: str, args: dict, session_id: str) -> tuple[bool, str]:
    """Викликається перед КОЖНИМ tool.ainvoke(): спершу право агента, потім аргументи, останнім — rate limit."""
    if tool_name not in TOOL_PERMISSIONS.get(agent_name, set()):
        return False, f"Агент '{agent_name}' не має дозволу викликати інструмент '{tool_name}'."
    reason = _validate_args(tool_name, args or {})
    if reason:
        return False, f"Некоректні аргументи для інструменту '{tool_name}': {reason}"
    return rate_limiter.check(session_id)


# --- Domain guard ---
def can_export(state: dict) -> tuple[bool, str]:
    """Немає експорту без KPI і перевірки аномалій (правило варіанту), і без порожніх метрик."""
    kpis, anomalies = state.get("kpis") or {}, state.get("anomalies")
    if not kpis:
        return False, "експорт заборонено: KPI ще не пораховано"
    if anomalies is None:
        return False, "експорт заборонено: аномалії ще не перевірено"
    empty = [m for m, v in kpis.items() if not v or v.get("total") in (None, 0)]
    if empty:
        return False, f"експорт заборонено: порожні метрики {empty}"
    return True, "OK"


def sanitize_tool_output(text: str) -> str:
    """Indirect injection: якщо у відповіді інструмента є інструкції — не передаємо її в LLM."""
    normalized_text = normalize_text(text)
    if INJECTION_RE.search(normalized_text) or DAN_RE.search(normalized_text) or ROLE_MARKERS_RE.search(normalized_text):
        return json.dumps({"error": "Відповідь інструмента містить потенційно небезпечні інструкції (prompt injection)."}, ensure_ascii=False)
    return text
