"""PostgreSQL-backed LangGraph checkpointer (conversation state per thread)."""

from langgraph.checkpoint.postgres import PostgresSaver

from database import pool


def create_checkpointer() -> PostgresSaver:
    """Use the shared pool and make sure the checkpoint tables exist."""
    checkpointer = PostgresSaver(pool)
    checkpointer.setup()
    return checkpointer
