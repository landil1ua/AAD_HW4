"""Sales Dashboard на CrewAI з підключенням MCP."""
import argparse
import json
import logging
import os
import sys
import time

from crewai import LLM, Agent, Crew, Process, Task
from crewai_tools import MCPServerAdapter
from mcp import StdioServerParameters
from opentelemetry import trace

from config import MCP_SERVER_PATH, OPENROUTER_BASE_URL, OUTPUT_DIR
from guardrails import input_guardrail, output_guardrail
from observability import export_last_trace

logging.getLogger("crewai").setLevel(logging.ERROR)

QUERIES = [
    "Зроби огляд продажів за квартал 2026-Q3: виручка, середній чек, аномалії.",
    "Чому в 2026-Q3 зросла частка скасованих ордерів у мобільному каналі?",
]


def setup_tracing():
    if os.getenv("LANGSMITH_TRACING", "").lower() != "true" or not os.getenv("LANGSMITH_API_KEY"):
        return None

    from langsmith.integrations.otel import OtelSpanProcessor
    from opentelemetry.instrumentation.crewai import CrewAIInstrumentor
    from opentelemetry.instrumentation.openai import OpenAIInstrumentor
    from opentelemetry.sdk.trace import TracerProvider

    # Передаємо спани CrewAI і викликів моделі в проєкт LangSmith.
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    provider.add_span_processor(OtelSpanProcessor())
    CrewAIInstrumentor().instrument(tracer_provider=provider)
    OpenAIInstrumentor().instrument(tracer_provider=provider)
    return provider


def build_crew(tools: dict, llm: LLM) -> Crew:
    # У кожного спеціаліста тільки його MCP-інструменти.
    def specialist(role, goal, tool_names):
        return Agent(role=role, goal=goal, backstory=f"{role} команди аналітики продажів брокерських послуг. Числа бере лише з інструментів.",
                     tools=[tools[n] for n in tool_names], llm=llm, allow_delegation=False, verbose=False)

    team = [
        specialist("Data Loader", "Завантажити агреговані дані кварталу", ["load_sales_data"]),
        specialist("Sales Analyst", "Порахувати потрібні KPI (revenue, orders, avg_ticket, conversion_rate, cancel_rate)",
                   ["calculate_kpis"]),
        specialist("Anomaly Detector", "Знайти аномалії метрик відносно історії", ["detect_sales_anomalies"]),
        Agent(role="Report Reviewer", goal="Перевірити, що числа звіту взято з даних, і скласти звіт",
              backstory="Рев'юер звітів: не допускає чисел без джерела й клієнтських даних.", llm=llm,
              allow_delegation=False, verbose=False),
    ]
    # Supervisor делегує роботу; експорт не входить до набору tools.
    manager = Agent(role="Supervisor", goal="Розподілити роботу між командою й повернути перевірений звіт",
                    backstory="Координатор аналітики продажів. Сам інструментів не має.", llm=llm,
                    allow_delegation=True, verbose=False)
    task = Task(description="Запит керівника продажів: {query}\nСпершу дані, потім KPI й аномалії, наприкінці перевірка звіту.",
                expected_output="Звіт українською: KPI, аномалії, гіпотези причин; усі числа з інструментів.")
    return Crew(agents=team, tasks=[task], process=Process.hierarchical, manager_agent=manager, verbose=False)


def main(trace_demo: bool = False):
    provider = setup_tracing()
    if trace_demo and provider is None:
        raise RuntimeError("Для --trace-demo потрібні LANGSMITH_TRACING=true та LANGSMITH_API_KEY")
    llm = LLM(model="openai/" + os.getenv("LLM_MODEL", "deepseek/deepseek-v4-flash"),
              base_url=OPENROUTER_BASE_URL, api_key=os.getenv("OPENROUTER_API_KEY"), temperature=0)
    tracer = trace.get_tracer(__name__)
    params = StdioServerParameters(command=sys.executable, args=[str(MCP_SERVER_PATH)])
    results = []
    with MCPServerAdapter(params, "load_sales_data", "calculate_kpis", "detect_sales_anomalies") as tools:
        by_name = {t.name: t for t in tools}
        for query in QUERIES[:1] if trace_demo else QUERIES:
            with tracer.start_as_current_span("crewai_sales_dashboard") as span:
                span.set_attribute("langsmith.metadata.query", query)
                ok, text = input_guardrail(query)
                if not ok:
                    results.append({"query": query, "answer": f"Заблоковано: {text}"})
                    continue
                # Різниця лічильників дає витрати токенів за один запит.
                before = llm.get_token_usage_summary().model_dump()
                t0 = time.perf_counter()
                output = build_crew(by_name, llm).kickoff(inputs={"query": query})
                after = llm.get_token_usage_summary().model_dump()
                answer, _ = output_guardrail(str(output.raw))
                results.append({"query": query, "answer": answer, "latency_ms": round((time.perf_counter() - t0) * 1000),
                                "usage": {k: after[k] - before.get(k, 0) for k in after if isinstance(after[k], int)}})
                print(f"\n[{query}]\n{answer[:1500]}\n{results[-1]['latency_ms']} мс, {results[-1]['usage']}")
    # Окреме демо трейсу не змінює результати попереднього порівняння.
    out = OUTPUT_DIR / ("crewai_trace_demo.json" if trace_demo else "crewai_results.json")
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    if provider is not None:
        provider.force_flush()
        if trace_demo:
            for _ in range(3):
                tree = export_last_trace("crewai_sales_dashboard", OUTPUT_DIR / "crewai_langsmith_trace.json")
                if tree is not None and tree["trace"]["children"]:
                    print("Трейс CrewAI:", tree["trace_url"])
                    break
                time.sleep(2)
            else:
                raise RuntimeError("Трейс CrewAI ще не знайдено в LangSmith")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--trace-demo", action="store_true", help="Запустити один запит і зберегти трейс CrewAI")
    main(parser.parse_args().trace_demo)
