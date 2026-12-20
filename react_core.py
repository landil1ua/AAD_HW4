"""ReAct з лімітами, LoopDetector та guardrails."""
import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from guardrails import RISKY_TOOLS, sanitize_tool_output, tool_guardrail

REACT_MAX_STEPS = 6   # з ДЗ №1: max_steps
REACT_TIMEOUT = 90    # з ДЗ №1: timeout, секунди


class LoopDetector:
    """Той самий tool з тими самими аргументами max_repeats разів поспіль = зациклення."""

    def __init__(self, max_repeats: int = 3) -> None:
        self.max_repeats = max_repeats

    def check(self, history: List[Tuple[str, str]], tool_calls: List[dict]) -> Tuple[bool, List[Tuple[str, str]]]:
        """Додає виклики до історії; повертає (чи_зациклення, нова_історія)."""
        history = list(history)
        for call in tool_calls:
            signature = (call.get("name", ""), json.dumps(call.get("args", {}), sort_keys=True, ensure_ascii=False))
            history.append(signature)
            recent = history[-self.max_repeats:]
            if len(recent) == self.max_repeats and all(s == signature for s in recent):
                return True, history
        return False, history


def text_of(content) -> str:
    """Текст з відповіді моделі або MCP-tool (рядок чи список блоків)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return str(content)


@dataclass
class ReactResult:
    answer: str
    tools: list = field(default_factory=list)          # назви успішно викликаних tools
    observations: list = field(default_factory=list)   # {"tool", "args", "output"} — для executor
    pending: Optional[dict] = None                     # перехоплений ризиковий виклик (HITL)
    blocked: list = field(default_factory=list)        # що зупинив tool guardrail
    stop_reason: Optional[str] = None


async def run_react(llm, agent_name: str, system_prompt: str, user_content: str, tools: list,
                    session_id: str, history: list | None = None) -> ReactResult:
    """ReAct-цикл з ДЗ №1 (max_steps, timeout, LoopDetector) + tool guardrail перед кожним викликом."""
    bound = llm.bind_tools(tools) if tools else llm
    tools_by_name = {t.name: t for t in tools}
    messages = [SystemMessage(system_prompt), * (history or []), HumanMessage(user_content)]
    result = ReactResult(answer="")

    start = time.monotonic()
    detector, tool_history = LoopDetector(max_repeats=3), []

    for _ in range(REACT_MAX_STEPS):
        remaining = REACT_TIMEOUT - (time.monotonic() - start)
        if remaining <= 0:
            result.stop_reason = "timeout"
            break
        try:
            response = await asyncio.wait_for(bound.ainvoke(messages), timeout=remaining)
        except asyncio.TimeoutError:
            result.stop_reason = "timeout"
            break
        messages.append(response)
        if not response.tool_calls:
            result.answer = text_of(response.content)
            return result

        is_loop, tool_history = detector.check(tool_history, response.tool_calls)
        if is_loop:
            result.stop_reason = "loop_detected"
            break

        for tc in response.tool_calls:
            name, args = tc["name"], tc.get("args", {})
            allowed, reason = tool_guardrail(agent_name, name, args, session_id)
            if not allowed:
                result.blocked.append({"tool": name, "args": args, "reason": reason})
                content = json.dumps({"error": f"Виклик {name} заблоковано: {reason}"}, ensure_ascii=False)
            elif name in RISKY_TOOLS:              # ризиковий tool виконує лише вузол HITL, не ReAct
                content = json.dumps({"error": f"{name} виконується лише через підтвердження людини (HITL)."},
                                     ensure_ascii=False)
            elif name not in tools_by_name:
                content = json.dumps({"error": f"Інструмент {name} недоступний."}, ensure_ascii=False)
            else:
                try:
                    remaining = REACT_TIMEOUT - (time.monotonic() - start)
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    raw = await asyncio.wait_for(tools_by_name[name].ainvoke(args), timeout=remaining)
                    content = sanitize_tool_output(text_of(raw))
                    result.tools.append(name)
                except asyncio.TimeoutError:
                    result.stop_reason = "timeout"
                    break
                except Exception as e:
                    content = json.dumps({"error": f"{type(e).__name__}: {str(e)[:200]}"}, ensure_ascii=False)
                result.observations.append({"tool": name, "args": args, "output": content})
            messages.append(ToolMessage(content=content, tool_call_id=tc['id'], name=name))
        if result.stop_reason == "timeout":
            break
    else:
        result.stop_reason = "max_steps"
    answer = f"Агент {agent_name} зупинився захистом ({result.stop_reason})."
    if result.observations:
        last_obs = result.observations[-1]
        if last_obs.get("output"):
            snippet = str(last_obs.get("output", ""))[:300]
            answer += f" Останній виклик: {last_obs.get('tool')}({last_obs.get('args')}) → {snippet}"
    result.answer = answer
    return result
