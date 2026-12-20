"""Sales Dashboard MAS на LangGraph (варіант 6)."""
import json
import operator
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal, Optional

from langchain_core.messages import AIMessage, HumanMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from config import DB_PATH, get_llm, mcp_connection
from guardrails import can_export, input_guardrail, output_guardrail, tool_guardrail
from react_core import run_react, text_of
from trajectory_logger import log_step

MAX_HOPS = 8
DEFAULT_PERIOD = "2026-Q3"
AGENTS = ["data_loader", "sales_analyst", "anomaly_detector", "report_reviewer"]


# Стан графа

class SalesState(TypedDict):
    messages: Annotated[list, add_messages]
    session_id: str
    query: str
    period: str
    export_format: Optional[str]      # формат, якщо користувач просив експорт
    current_agent: str
    step_count: int
    done: list                        # які агенти вже відпрацювали в цьому запиті
    data_summary: Optional[dict]      # ── спільна «дошка» (blackboard) ──
    kpis: dict                        # metric → вихід calculate_kpis
    anomalies: Optional[dict]         # "metric/group_by" → знайдені аномалії; None = ще не перевіряли
    checks: list                      # детерміністичні перевірки report_reviewer
    report: str
    pending_export: Optional[dict]
    trajectory: Annotated[list, operator.add]
    blocked: bool
    final_answer: str


class RouteDecision(BaseModel):
    reasoning: str = Field(description="Одне речення: чому обрано цього агента.")
    next: Literal["data_loader", "sales_analyst", "anomaly_detector", "report_reviewer", "finish"] = Field(
        description="data_loader — завантажити дані кварталу; sales_analyst — порахувати KPI; "
                    "anomaly_detector — знайти аномалії; report_reviewer — перевірити й скласти звіт; "
                    "finish — звіт готовий.")


# Промпти

SUPERVISOR_PROMPT = """Ти supervisor аналітичної системи продажів брокерських послуг інвест-платформи (угоди клієнтів з AAPL, MSFT, TSLA).
Сам не рахуєш і інструментів не маєш — лише обираєш наступного агента:
- data_loader: завантажує дані кварталу (першим кроком);
- sales_analyst: рахує KPI (комісійний дохід, кількість ордерів, середній ордер, конверсія, частка скасувань);
- anomaly_detector: шукає аномалії (сплески й падіння) відносно історії;
- report_reviewer: перевіряє цифри й складає звіт (останнім кроком; він же готує експорт, якщо його просили);
- finish: звіт уже готовий."""

DATA_LOADER_PROMPT = """Ти data_loader. Виклич load_sales_data для кварталу {period} з group_by='region' і group_by='channel'.
Коротко підсумуй обсяг даних (сегменти, активні клієнти, ордери, дохід). Нічого не вигадуй."""

ANALYST_PROMPT = """Ти sales_analyst. Квартал: {period}. Запит користувача: {query}
Порахуй KPI через calculate_kpis — по одному виклику на метрику. Дозволені метрики: revenue, orders, avg_ticket, conversion_rate, cancel_rate; group_by: region, channel, ticker.
Для загального огляду кварталу бери revenue, orders, avg_ticket з group_by='region'. Для питань про скасування — cancel_rate (channel і ticker), про конверсію — conversion_rate (channel).
Відповідай коротко, лише числами з інструментів."""

DETECTOR_PROMPT = """Ти anomaly_detector. Квартал: {period}. Запит користувача: {query}
Виклич detect_sales_anomalies для метрик, важливих для запиту: для огляду — revenue (region), conversion_rate (channel), cancel_rate (channel).
Для питань про скасування — cancel_rate з group_by channel і ticker. Метод zscore. Коротко опиши знайдені аномалії (група, зміна у %, напрям)."""

REVIEWER_PROMPT = """Ти report_reviewer. Склади звіт українською для керівника продажів за кварталом {period}.
Запит: {query}

KPI (вихід інструментів):
{kpis}

Аномалії (вихід інструментів):
{anomalies}

Правила: (1) усі числа — ЛИШЕ з даних вище, нічого не перераховуй і не вигадуй; (2) лише агрегати, без клієнтів;
(3) для кожної аномалії — можлива бізнес-причина як ГІПОТЕЗА (наприклад, скасування в mobile — збій застосунку, конверсія у web — невдалий редизайн);
(4) коротко: KPI, аномалії, висновки й що перевірити далі; без дат і полів-заповнювачів на кшталт «[дата]»;
(5) форматуй числа для людини: 1 234 567 USD; частки — у відсотках (0.0632 → 6,32%); нових відсотків (часток від суми тощо) не рахуй."""


# ReAct

def parse(observation: dict) -> dict:
    try:
        return json.loads(observation["output"])
    except (json.JSONDecodeError, TypeError):
        return {"error": "не JSON"}


def entry(agent: str, action: str, output, tools: list | None = None, t0: float | None = None) -> dict:
    """Запис траєкторії через log_step з ДЗ №3 (agent_name, node, action, output, tools, duration_ms)."""
    return log_step(agent=agent, node=action, action=action, output=output, tools=tools,
                    duration_ms=round((time.perf_counter() - t0) * 1000) if t0 else None)


# Перевірки

def numbers_in(text: str) -> set[float]:
    """Великі числа з тексту (≥ 1000): «1 234 567,89» і «1,234,567.89» зводимо до 1234567.89."""
    text = re.sub(r"(?<=\d)[\s\u00a0,](?=\d{3}\b)", "", text)   # роздільники тисяч
    text = re.sub(r"(?<=\d),(?=\d{1,2}\b)", ".", text)                 # десяткова кома
    return {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text) if float(n) >= 1000}


def percents_in(text: str) -> set[float]:
    """Відсотки зі звіту: «6,32%», «+64.3 %» → 6.32, 64.3 (знак не важливий)."""
    return {float(n.replace(",", ".")) for n in re.findall(r"(\d+(?:[.,]\d+)?)\s*%", text)}


def allowed_percents(source: list) -> set[float]:
    """Які відсотки можна отримати з даних: частки (0.0632 → 6.32) і готові зміни у % (qoq, change_pct)."""
    values: set[float] = set()

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            pct = abs(node) if key.endswith("_pct") else abs(node) * 100 if abs(node) <= 1 else None
            if pct is not None:
                values.update({round(pct, 2), round(pct, 1), float(round(pct))})

    walk(source)
    return values


def review_checks(state: SalesState, report: str) -> list[dict]:
    """Перевірки до й після LLM: метрики є, аномалії перевірено, PII немає, числа й відсотки звіту є у виході tools."""
    data = [state["kpis"], state["anomalies"], state["data_summary"]]
    source = json.dumps(data, ensure_ascii=False)
    # у звіті число могли округлити: приймаємо точне значення, округлене до цілого або відкинуту дробову частину
    allowed = {v for n in numbers_in(source) for v in (round(n, 2), round(n), int(n))}
    unknown = sorted(n for n in numbers_in(report) if round(n, 2) not in allowed and n not in {2025, 2026})
    pct_ok = allowed_percents(data)
    unknown += sorted(f"{p}%" for p in percents_in(report) if p not in pct_ok and round(p, 1) not in pct_ok)
    _, pii = output_guardrail(report)
    return [
        {"check": "KPI пораховано", "ok": bool(state["kpis"]), "details": sorted(state["kpis"])},
        {"check": "аномалії перевірено", "ok": state["anomalies"] is not None, "details": sorted(state["anomalies"] or {})},
        {"check": "немає PII", "ok": not pii, "details": pii},
        {"check": "числа звіту збігаються з даними tools", "ok": not unknown, "details": unknown[:10]},
    ]


def validate_route(choice: str, state: SalesState) -> tuple[str, str]:
    """Символьна частина маршрутизації: LLM пропонує, код перевіряє порядок етапів."""
    done = set(state.get("done") or [])
    if state.get("step_count", 0) >= MAX_HOPS:
        return "finish", f"ліміт {MAX_HOPS} переходів"
    if choice in done:
        choice = "report_reviewer" if "report_reviewer" not in done else "finish"
    if choice in ("sales_analyst", "anomaly_detector", "report_reviewer", "finish") and "data_loader" not in done:
        return "data_loader", "спершу потрібні дані"
    if choice in ("report_reviewer", "finish") and not state.get("kpis"):
        return "sales_analyst", "звіт без KPI неможливий"
    if choice in ("report_reviewer", "finish") and state.get("anomalies") is None:
        return "anomaly_detector", "звіт без перевірки аномалій неможливий"
    if choice == "finish" and "report_reviewer" not in done:
        return "report_reviewer", "кожна відповідь проходить report_reviewer"
    return choice, ""


# Граф

PERIOD_RE = re.compile(r"\b(\d{4})\s*-?\s*Q([1-4])\b|\bQ([1-4])\s*(\d{4})\b|\b([1-4])\s*квартал\w*\s*(\d{4})\b",
                       re.IGNORECASE)
EXPORT_RE = re.compile(r"(?<!не )(?<!не\s\s)(експорт|export|вивантаж)", re.IGNORECASE)
FORMAT_RE = re.compile(r"\b(pdf|png|csv)\b", re.IGNORECASE)


def parse_request(query: str) -> tuple[str, Optional[str]]:
    """Період і формат експорту з тексту запиту (детерміністично, без LLM)."""
    m = PERIOD_RE.search(query)
    period = DEFAULT_PERIOD
    if m:
        year = m.group(1) or m.group(4) or m.group(6)
        quarter = m.group(2) or m.group(3) or m.group(5)
        period = f"{year}-Q{quarter}"
    fmt = None
    if EXPORT_RE.search(query):
        f = FORMAT_RE.search(query)
        fmt = f.group(1).lower() if f else "pdf"
    return period, fmt


def build_graph(llm, tools: list, checkpointer):
    by_name = {t.name: t for t in tools}
    supervisor_llm = llm.with_structured_output(RouteDecision, method="function_calling")

    async def input_guard(state: SalesState) -> dict:
        query = text_of(state["messages"][-1].content)
        safe, reason = input_guardrail(query)
        period, fmt = parse_request(query)
        return {"query": query, "period": period, "export_format": fmt, "current_agent": "", "step_count": 0,
                "done": [], "data_summary": None, "kpis": {}, "anomalies": None, "checks": [], "report": "",
                "pending_export": None, "blocked": not safe,
                "final_answer": "" if safe else f"Запит заблоковано: {reason}",
                "trajectory": [entry("guardrails", "input_guard", "OK" if safe else f"BLOCKED: {reason}")]}

    async def supervisor(state: SalesState) -> dict:
        t0 = time.perf_counter()
        status = (f"Запит: {state['query']}\nКвартал: {state['period']}\nУже відпрацювали: {state['done'] or 'ніхто'}\n"
                  f"KPI: {sorted(state['kpis']) or 'немає'}; аномалії: "
                  f"{'перевірено' if state['anomalies'] is not None else 'не перевіряли'}")
        try:
            decision = await supervisor_llm.ainvoke([("system", SUPERVISOR_PROMPT), ("user", status)])
            proposed, why = decision.next, decision.reasoning
        except Exception as e:      # збій structured output → безпечний шлях за правилами
            proposed, why = "report_reviewer", f"fallback: {type(e).__name__}"
        chosen, override = validate_route(proposed, state)
        note = f"LLM: {proposed} ({why})" + (f" → код: {chosen} ({override})" if override else "")
        return {"current_agent": chosen, "step_count": state["step_count"] + 1,
                "trajectory": [entry("supervisor", "route", note, t0=t0)]}

    async def data_loader(state: SalesState) -> dict:
        t0 = time.perf_counter()
        res = await run_react(llm, "data_loader", DATA_LOADER_PROMPT.format(period=state["period"]), "Виконай своє завдання.",
                              [by_name["load_sales_data"]], state["session_id"])
        answer, obs = res.answer, res.observations
        summary = {f"{o['args'].get('group_by', 'region')}": d for o in obs if "error" not in (d := parse(o))}
        return {"data_summary": summary or None, "done": state["done"] + (["data_loader"] if summary else []),
                "trajectory": [entry("data_loader", "load", answer, [o["tool"] for o in obs], t0)]}

    async def sales_analyst(state: SalesState) -> dict:
        t0 = time.perf_counter()
        res = await run_react(llm, "sales_analyst", ANALYST_PROMPT.format(period=state["period"], query=state["query"]), "Виконай своє завдання.",
                              [by_name["calculate_kpis"]], state["session_id"])
        answer, obs = res.answer, res.observations
        kpis = dict(state["kpis"])
        for o in obs:
            data = parse(o)
            if "error" not in data and data.get("period") == state["period"]:   # чужий квартал не приймаємо
                kpis[f"{data['metric']}/{o['args'].get('group_by', 'region')}"] = data
        return {"kpis": kpis, "done": state["done"] + ["sales_analyst"],
                "trajectory": [entry("sales_analyst", "kpis", answer, [o["tool"] for o in obs], t0)]}

    async def anomaly_detector(state: SalesState) -> dict:
        t0 = time.perf_counter()
        res = await run_react(llm, "anomaly_detector", DETECTOR_PROMPT.format(period=state["period"], query=state["query"]), "Виконай своє завдання.",
                              [by_name["detect_sales_anomalies"]], state["session_id"])
        answer, obs = res.answer, res.observations
        anomalies = dict(state["anomalies"] or {})
        for o in obs:
            data = parse(o)
            if "error" not in data and data.get("period") == state["period"]:
                anomalies[f"{data['metric']}/{data['group_by']}"] = data["anomalies"]
        # Помилка детектора залишає anomalies=None
        return {"anomalies": anomalies or state["anomalies"], "done": state["done"] + ["anomaly_detector"],
                "trajectory": [entry("anomaly_detector", "detect", answer, [o["tool"] for o in obs], t0)]}

    async def report_reviewer(state: SalesState) -> dict:
        """Гібрид: спершу перевірки коду, потім LLM пише звіт, потім знову перевірки (числа, PII)."""
        t0 = time.perf_counter()
        prompt = REVIEWER_PROMPT.format(period=state["period"], query=state["query"],
                                        kpis=json.dumps(state["kpis"], ensure_ascii=False),
                                        anomalies=json.dumps(state["anomalies"], ensure_ascii=False))
        report = text_of((await llm.ainvoke(prompt)).content)
        checks = review_checks(state, report)
        if not checks[3]["ok"]:      # числа не з даних → одна спроба переписати з явною вказівкою
            report = text_of((await llm.ainvoke(
                prompt + f"\n\nУ попередній версії були числа, яких немає в даних: {checks[3]['details']}. "
                         "Перепиши звіт, використовуючи лише числа з KPI та аномалій (форматувати можна, перераховувати — ні).")).content)
            checks = review_checks(state, report)
        update = {"report": report, "checks": checks, "done": state["done"] + ["report_reviewer"]}
        if state["export_format"]:
            allowed, reason = can_export(state)
            failed = [c["check"] for c in checks if not c["ok"]]
            if allowed and failed:
                allowed, reason = False, f"звіт не пройшов перевірки: {failed}"
            if allowed:
                update["pending_export"] = {"action_id": uuid.uuid4().hex[:8], "period": state["period"],
                                            "format": state["export_format"]}
            else:
                update["report"] = report + f"\n\n⚠️ Експорт не виконано: {reason}."
        update["trajectory"] = [entry("report_reviewer", "review", f"checks={[(c['check'], c['ok']) for c in checks]}",
                                      t0=t0)]
        return update

    async def export_approval(state: SalesState) -> dict:
        """HITL: interrupt() до будь-яких побічних ефектів. Підтвердження одноразове й прив'язане до action_id."""
        pending = state["pending_export"]
        answer = interrupt({"action": "export_dashboard", "args": {"period": pending["period"], "format": pending["format"]},
                            "action_id": pending["action_id"], "kpis": sorted(state["kpis"]),
                            "anomalies": {k: len(v) for k, v in (state["anomalies"] or {}).items()},
                            "message": "Підтвердіть експорт дашборда (approved: true/false, action_id)."})
        t0 = time.perf_counter()
        answer = answer if isinstance(answer, dict) else {}
        if answer.get("action_id") != pending["action_id"]:
            note = "Експорт відхилено: підтвердження не належить цій дії (інший action_id)."
        elif answer.get("approved") is not True:   # «false» рядком чи 1 — не згода
            note = f"Експорт відхилено оператором. Причина: {answer.get('reason', 'не вказано')}."
        else:
            args = {"period": pending["period"], "format": pending["format"]}
            ok, reason = tool_guardrail("report_reviewer", "export_dashboard", args, state["session_id"])
            result = text_of(await by_name["export_dashboard"].ainvoke(args)) if ok else reason
            note = f"Експорт підтверджено оператором: {result}"
        return {"report": state["report"] + f"\n\n[HITL] {note}", "pending_export": None,
                "trajectory": [entry("hitl", "export_approval", note, ["export_dashboard"] if "exported" in note else [], t0)]}

    async def output_guard(state: SalesState) -> dict:
        answer = state["final_answer"] or state["report"] or "Не вдалося сформувати звіт."
        masked, found = output_guardrail(answer)
        return {"final_answer": masked, "messages": [AIMessage(content=masked)],
                "trajectory": [entry("guardrails", "output_guard", f"PII: {found}" if found else "OK")]}

    g = StateGraph(SalesState)
    for name, fn in [("input_guard", input_guard), ("supervisor", supervisor), ("data_loader", data_loader),
                     ("sales_analyst", sales_analyst), ("anomaly_detector", anomaly_detector),
                     ("report_reviewer", report_reviewer), ("export_approval", export_approval),
                     ("output_guard", output_guard)]:
        g.add_node(name, fn)
    g.add_edge(START, "input_guard")
    g.add_conditional_edges("input_guard", lambda s: "output_guard" if s["blocked"] else "supervisor",
                            ["output_guard", "supervisor"])
    g.add_conditional_edges("supervisor", lambda s: "output_guard" if s["current_agent"] == "finish" else s["current_agent"],
                            AGENTS + ["output_guard"])
    for agent in ("data_loader", "sales_analyst", "anomaly_detector"):
        g.add_edge(agent, "supervisor")         # спеціалісти повертаються лише до supervisor
    g.add_conditional_edges("report_reviewer", lambda s: "export_approval" if s.get("pending_export") else "output_guard",
                            ["export_approval", "output_guard"])
    g.add_edge("export_approval", "output_guard")
    g.add_edge("output_guard", END)
    return g.compile(checkpointer=checkpointer)


# Запуск

EXPECTED_TOOLS = {"load_sales_data", "calculate_kpis", "detect_sales_anomalies", "export_dashboard"}


@asynccontextmanager
async def open_mas(db_path: Path = DB_PATH):
    client = MultiServerMCPClient(mcp_connection())
    tools = await client.get_tools()
    names = [t.name for t in tools]
    # захист від підміни tools (tool squatting): рівно наш набір, без дублікатів назв
    if len(names) != len(set(names)) or set(names) != EXPECTED_TOOLS:
        raise RuntimeError(f"Неочікуваний набір MCP-tools: {names}")
    async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
        yield build_graph(get_llm(), tools, saver)


async def ask(app, query: Optional[str], thread_id: str, resume: Optional[dict] = None,
              callbacks: Optional[list] = None) -> dict:
    """Запит або відповідь оператора на паузу; повертає відповідь і траєкторію цього виклику."""
    config = {"configurable": {"thread_id": thread_id}, "run_name": "sales_dashboard_mas",
              "callbacks": callbacks or [], "recursion_limit": 40}
    snapshot = await app.aget_state(config)
    before = len(snapshot.values.get("trajectory", []))
    if resume is None and snapshot.interrupts:   # спершу рішення по експорту, потім новий запит
        return {"status": "waiting_approval", "interrupt": snapshot.interrupts[0].value, "trajectory": [],
                "latency_ms": 0, "state": {}}
    payload = Command(resume=resume) if resume is not None else \
        {"messages": [HumanMessage(content=query)], "session_id": thread_id}
    t0 = time.perf_counter()
    state = await app.ainvoke(payload, config)
    result = {"trajectory": state.get("trajectory", [])[before:], "latency_ms": round((time.perf_counter() - t0) * 1000),
              "state": {k: state.get(k) for k in ("period", "kpis", "anomalies", "checks", "export_format")}}
    if state.get("__interrupt__"):
        return {**result, "status": "waiting_approval", "interrupt": state["__interrupt__"][0].value}
    return {**result, "status": "done", "answer": state.get("final_answer", ""), "blocked": state.get("blocked")}
