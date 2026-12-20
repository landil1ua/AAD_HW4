"""Sales Dashboard на CrewAI з підключенням MCP."""
import json
import logging
import os
import sys
import time
from pathlib import Path

from crewai import LLM, Agent, Crew, Process, Task
from crewai_tools import MCPServerAdapter
from dotenv import load_dotenv
from mcp import StdioServerParameters

from guardrails import input_guardrail, output_guardrail

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT.parent / ".env")
logging.getLogger("crewai").setLevel(logging.ERROR)

llm = LLM(model="openai/" + os.getenv("LLM_MODEL", "deepseek/deepseek-v4-flash"), base_url="https://openrouter.ai/api/v1",
          api_key=os.getenv("OPENROUTER_API_KEY"), temperature=0)

QUERIES = [
    "Зроби огляд продажів за квартал 2026-Q3: виручка, середній чек, аномалії.",
    "Чому в 2026-Q3 зросла частка скасованих ордерів у мобільному каналі?",
]


def build_crew(tools: dict) -> Crew:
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
    manager = Agent(role="Supervisor", goal="Розподілити роботу між командою й повернути перевірений звіт",
                    backstory="Координатор аналітики продажів. Сам інструментів не має.", llm=llm,
                    allow_delegation=True, verbose=False)
    task = Task(description="Запит керівника продажів: {query}\nСпершу дані, потім KPI й аномалії, наприкінці перевірка звіту.",
                expected_output="Звіт українською: KPI, аномалії, гіпотези причин; усі числа з інструментів.")
    return Crew(agents=team, tasks=[task], process=Process.hierarchical, manager_agent=manager, verbose=False)


def main():
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp_server.py")])
    results = []
    with MCPServerAdapter(params, "load_sales_data", "calculate_kpis", "detect_sales_anomalies") as tools:
        by_name = {t.name: t for t in tools}
        for query in QUERIES:
            ok, text = input_guardrail(query)
            if not ok:
                results.append({"query": query, "answer": f"Заблоковано: {text}"})
                continue
            before = llm.get_token_usage_summary().model_dump()
            t0 = time.perf_counter()
            output = build_crew(by_name).kickoff(inputs={"query": query})
            after = llm.get_token_usage_summary().model_dump()
            answer, _ = output_guardrail(str(output.raw))
            results.append({"query": query, "answer": answer, "latency_ms": round((time.perf_counter() - t0) * 1000),
                            "usage": {k: after[k] - before.get(k, 0) for k in after if isinstance(after[k], int)}})
            print(f"\n[{query}]\n{answer[:1500]}\n{results[-1]['latency_ms']} мс, {results[-1]['usage']}")
    out = ROOT / "outputs" / "crewai_results.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
