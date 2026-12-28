from contextlib import asynccontextmanager
from pathlib import Path
import traceback

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from database import create_tables, pool
from routes.auth import CurrentUser, router as auth_router
from services import conversation_service
from services.auth_service import AuthError
from services.travel_service import (
    ConversationError,
    load_travel_plan,
    resume_travel_agent,
    run_travel_agent,
)

# This is kept from the original project to allow the existing synchronous
# agent functions to call async MCP helpers inside FastAPI.
import nest_asyncio

nest_asyncio.apply()

BASE_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_app: FastAPI):
    create_tables()
    yield
    pool.close()


# this is my fast api server
app = FastAPI(
    title="Voyage AI",
    description=(
        "LangGraph Multi-Agent Travel Planner with Supervisor, Guardrails, "
        "Human-in-the-Loop, and FastAPI Frontend"
    ),
    version="2.1.0",
    lifespan=lifespan,
)

app.include_router(auth_router)

app.mount(
    "/static",
    StaticFiles(directory=str(BASE_DIR / "static")),
    name="static",
)

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"success": False, "error": message},
    )


@app.exception_handler(AuthError)
@app.exception_handler(ConversationError)
async def handle_known_error(_request: Request, exc: AuthError | ConversationError):
    return _error(exc.status_code, exc.message)


@app.exception_handler(HTTPException)
async def handle_http_error(_request: Request, exc: HTTPException):
    return _error(exc.status_code, str(exc.detail))


@app.exception_handler(RequestValidationError)
async def handle_bad_request(_request: Request, _exc: RequestValidationError):
    # FastAPI's default answer repeats the input, which may hold a password.
    return _error(422, "The request is missing a field or has a wrong value.")


class TravelRequest(BaseModel):
    message: str


class ApprovalRequest(BaseModel):
    thread_id: str = Field(min_length=1)
    approved: bool
    feedback: str = ""


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    # File mtimes act as a cache-busting version for the static assets.
    static_version = max(
        int((BASE_DIR / "static" / name).stat().st_mtime)
        for name in ("style.css", "script.js")
    )
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"static_version": static_version},
    )


# These are plain "def" on purpose: FastAPI runs them in worker threads, so a
# plan that takes a minute doesn't stop other users from logging in.
@app.post("/api/travel")
def travel_planner(request_data: TravelRequest, user: CurrentUser):
    try:
        user_message = request_data.message.strip()

        if not user_message:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Message cannot be empty.",
                },
            )

        result = run_travel_agent(
            user_input=user_message,
            user_id=user["id"],
        )

        return JSONResponse(
            content={
                "success": True,
                **result,
            }
        )

    except Exception as exc:
        print("ERROR:", exc)
        traceback.print_exc()

        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": str(exc),
            },
        )


@app.post("/api/travel/approve")
def approve_travel_plan(request_data: ApprovalRequest, user: CurrentUser):
    try:
        if not request_data.approved and not request_data.feedback.strip():
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Please provide revision feedback when rejecting the draft.",
                },
            )

        result = resume_travel_agent(
            thread_id=request_data.thread_id,
            user_id=user["id"],
            approved=request_data.approved,
            feedback=request_data.feedback,
        )

        return JSONResponse(
            content={
                "success": True,
                **result,
            }
        )

    except ConversationError:
        raise

    except Exception as exc:
        print("APPROVAL ERROR:", exc)
        traceback.print_exc()

        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": str(exc),
            },
        )


@app.get("/api/conversations")
def list_conversations(user: CurrentUser):
    return {
        "success": True,
        "conversations": conversation_service.list_for_user(user["id"]),
    }


@app.get("/api/conversations/{thread_id}")
def get_conversation(thread_id: str, user: CurrentUser):
    return {"success": True, **load_travel_plan(thread_id, user["id"])}


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "message": "Voyage AI API is running",
        "features": [
            "supervisor_agent",
            "input_guardrail",
            "human_in_the_loop",
            "accounts_and_history",
        ],
    }


@app.get("/favicon.ico")
async def favicon():
    return JSONResponse(content={})


if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
    )