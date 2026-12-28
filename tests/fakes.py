"""Pretend LLM and MCP tools, so tests cost nothing and need no keys."""

import json
import sys
import threading
import types

from langchain_core.messages import AIMessage

ALL_AGENTS = [
    "flight_agent", "hotel_agent", "weather_agent", "budget_agent", "itinerary_agent",
]


class FakeLLM:
    def __init__(self):
        self.fail_on = None  # name of a step that should raise
        self.gate = None  # threading.Event the drafting step waits for
        self.reached_gate = threading.Event()
        self.prompts = []

    def invoke(self, messages):
        text = messages if isinstance(messages, str) else "".join(m.content for m in messages)
        step = next(
            (name for name, words in (
                ("guardrail", "input guardrail"),
                ("supervisor", "supervisor of a multi-agent"),
                ("flight", "travel flight planner"),
                ("budget", "travel budget analyst"),
                ("itinerary", "expert travel planner"),
                ("final", "booking assistant"),
            ) if words in text),
            "destination",
        )
        self.prompts.append((step, text))

        if step == self.fail_on:
            raise RuntimeError("the pretend LLM is down")
        if step == "itinerary" and self.gate:
            self.reached_gate.set()
            self.gate.wait(20)

        if step == "guardrail":
            blocked = "poem" in text
            return AIMessage(json.dumps({"allowed": not blocked, "reason": "Off topic." if blocked else ""}))
        if step == "supervisor":
            return AIMessage(json.dumps({"selected_agents": ALL_AGENTS, "trip_constraints": {}, "reasoning": "Full trip."}))
        return AIMessage(f"{step} text")


def install() -> FakeLLM:
    """Replace the LLM and the MCP client. Call this before importing app."""
    import llm

    fake = llm.llm = FakeLLM()

    async def tool(*_args):
        return "tool data"

    mcp = types.ModuleType("mcp_client")
    mcp.aviation_mcp_call = mcp.tavily_mcp_search = tool
    mcp.weather_mcp_search = mcp.forecast_mcp_search = tool
    mcp.extract_destination = lambda query: "Tokyo"
    sys.modules["mcp_client"] = mcp
    return fake
