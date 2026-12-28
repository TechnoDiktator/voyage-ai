"""Start and resume travel-planning runs and shape results for the API."""

import uuid
from typing import Any

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from config import MAX_REVISIONS
from services import conversation_service as conversations
from state import empty_constraints
from utils import as_text
from workflow.graph import compile_graph

travel_graph = compile_graph()


def _interrupt_payload(result: dict[str, Any]) -> dict[str, Any] | None:
    interrupts = result.get("__interrupt__", [])
    if not interrupts:
        return None

    first_interrupt = interrupts[0]
    payload = getattr(first_interrupt, "value", first_interrupt)
    return payload if isinstance(payload, dict) else {"value": payload}


class ConversationError(Exception):
    """A problem with a saved trip that the user may see."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


def _status_of(response: dict[str, Any]) -> str:
    if response["guardrail_allowed"] is False:
        return "blocked"
    return "awaiting_approval" if response["requires_approval"] else "completed"


def serialize_result(result: dict[str, Any], thread_id: str) -> dict[str, Any]:
    """Convert graph output into the JSON shape the frontend expects."""
    messages = result.get("messages", [])
    last_message = messages[-1].content if messages else ""
    answer = result.get("final_response") or last_message
    interrupt_payload = _interrupt_payload(result)

    if interrupt_payload:
        answer = interrupt_payload.get("draft_itinerary") or result.get(
            "itinerary", ""
        )

    return {
        "thread_id": thread_id,
        "answer": answer,
        "requires_approval": interrupt_payload is not None,
        "approval_request": (
            interrupt_payload.get("approval_request", "")
            if interrupt_payload
            else result.get("approval_request", "")
        ),
        "flight_results": as_text(result.get("flight_results", "")),
        "hotel_results": as_text(result.get("hotel_results", "")),
        "weather_results": as_text(result.get("weather_results", "")),
        "budget_results": as_text(result.get("budget_results", "")),
        "itinerary": (
            interrupt_payload.get("draft_itinerary", "")
            if interrupt_payload
            else result.get("itinerary", "")
        ),
        "selected_agents": result.get("selected_agents", []),
        "trip_constraints": result.get("trip_constraints", {}),
        "supervisor_reasoning": result.get("supervisor_reasoning", ""),
        "guardrail_allowed": result.get("guardrail_allowed", True),
        "guardrail_reason": result.get("guardrail_reason", ""),
        "approved": result.get("approved"),
        "human_feedback": result.get("human_feedback", ""),
        "revision_count": result.get("revision_count", 0),
        "max_revisions": MAX_REVISIONS,
        "llm_calls": result.get("llm_calls", 0),
    }


def run_travel_agent(user_input: str, user_id: str):
    """Start a new trip for this user and pause at human approval."""
    # The server always picks the ID, so nobody can write into another thread.
    thread_id = f"trip_{uuid.uuid4().hex}"
    conversations.create(thread_id, user_id, user_input)

    try:
        response = serialize_result(_start(user_input, thread_id), thread_id)
    except Exception:
        conversations.set_status(thread_id, "failed")
        raise

    conversations.set_status(thread_id, _status_of(response))
    return response


def _start(user_input: str, thread_id: str) -> dict[str, Any]:
    return travel_graph.invoke(
        {
            "messages": [HumanMessage(content=user_input)],
            "user_query": user_input,
            "guardrail_allowed": True,
            "guardrail_reason": "",
            "selected_agents": [],
            "trip_constraints": empty_constraints(),
            "supervisor_reasoning": "",
            "flight_results": "",
            "hotel_results": "",
            "weather_results": "",
            "budget_results": "",
            "itinerary": "",
            "approval_request": "",
            "approved": False,
            "human_feedback": "",
            "revision_count": 0,
            "llm_calls": 0,
        },
        config=_config(thread_id),
    )


def resume_travel_agent(
    thread_id: str, user_id: str, approved: bool, feedback: str = ""
):
    """Resume this user's paused trip after human review."""
    if conversations.get(thread_id, user_id) is None:
        raise ConversationError(404, "This trip doesn't exist.")
    if not conversations.claim_for_review(thread_id, user_id):
        raise ConversationError(409, "This trip isn't waiting for your approval.")

    try:
        response = serialize_result(
            _resume(thread_id, approved, feedback.strip()), thread_id
        )
    except Exception:
        # The checkpoint is still there, so the user can press the button again.
        conversations.set_status(thread_id, "awaiting_approval")
        raise

    conversations.set_status(thread_id, _status_of(response))
    return response


def _resume(thread_id: str, approved: bool, feedback: str) -> dict[str, Any]:
    config = _config(thread_id)
    snapshot = travel_graph.get_state(config)

    if snapshot.interrupts:
        return travel_graph.invoke(
            Command(resume={"approved": approved, "feedback": feedback}),
            config=config,
        )

    # The last review was saved, but the step after it failed. The pause is used
    # up, so store the new decision in its place and run the missing steps.
    saved = snapshot.values
    rounds = saved.get("revision_count", 0) - (0 if saved.get("approved") else 1)
    travel_graph.update_state(
        config,
        {
            "approved": approved,
            "human_feedback": feedback,
            "revision_count": rounds if approved else rounds + 1,
        },
        as_node="human_approval",
    )
    return travel_graph.invoke(None, config=config)


def load_travel_plan(thread_id: str, user_id: str) -> dict[str, Any]:
    """Rebuild the last response of a saved trip from its checkpoint."""
    conversation = conversations.get(thread_id, user_id)
    if conversation is None:
        raise ConversationError(404, "This trip doesn't exist.")
    if conversation["status"] == "running":
        raise ConversationError(409, "This trip is still being planned. Try again soon.")

    values = travel_graph.get_state(_config(thread_id)).values
    status = conversation["status"]

    if status == "failed":
        if not values.get("itinerary"):
            raise ConversationError(
                409, "This trip didn't finish. Please start it again."
            )
        # The server stopped during a review, but the draft is safe.
        status = "awaiting_approval"
        conversations.set_status(thread_id, status)

    if status == "awaiting_approval":
        pause = {
            "draft_itinerary": values.get("itinerary", ""),
            "approval_request": values.get("approval_request", ""),
        }
        values = {**values, "__interrupt__": [pause]}

    return serialize_result(values, thread_id)
