from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from app.auth.tokens import validate_jwt_configuration
from app.config import get_conversation_settings
from app.api.routes.business import router as business_router
from app.api.routes.service import router as service_router
from app.api.routes.resource import router as resource_router
from app.api.routes.customer import router as customer_router
from app.api.routes.resource_availability import router as resource_availability_router
from app.api.routes.resource_leave import router as resource_leave_router
from app.api.routes.appointment import router as appointment_router
from app.api.routes.scheduling import router as scheduling_router
from app.api.routes.ticket import router as ticket_router
from app.api.routes.knowledge_base import router as knowledge_base_router
from app.api.routes.resource_service import router as resource_service_router
from app.api.routes.conversation_session import router as conversation_session_router
from app.api.routes.conversation_message import router as conversation_message_router
from app.api.routes.conversation_turn import router as conversation_turn_router
from app.api.routes.conversation_summary import router as conversation_summary_router
from app.api.routes.chat import router as chat_router
from app.api.routes.auth import router as auth_router
from app.api.routes.customer_verification import router as customer_verification_router
from app.api.routes.whatsapp_simulator import router as whatsapp_simulator_router

@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_jwt_configuration()
    yield


app = FastAPI(
    title="ReceptiAI",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(get_conversation_settings().allowed_origins),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "X-CSRF-Token",
    ],
    expose_headers=["Idempotency-Replayed", "Retry-After", "X-CSRF-Token"],
)


@app.exception_handler(RequestValidationError)
async def sanitize_widget_validation_errors(
    request: Request, exc: RequestValidationError
):
    """Avoid reflecting bearer-like widget material in validation responses."""
    is_widget_verification = request.url.path.endswith("/widget/verify")
    errors = []
    for error in exc.errors():
        item = dict(error)
        if is_widget_verification:
            item.pop("input", None)
            item.pop("ctx", None)
        else:
            context = item.get("ctx")
            if isinstance(context, dict):
                safe_context = {
                    key: value
                    for key, value in context.items()
                    if not isinstance(value, BaseException)
                }
                if safe_context:
                    item["ctx"] = safe_context
                else:
                    item.pop("ctx", None)
        errors.append(item)
    return JSONResponse(
        status_code=422,
        content=jsonable_encoder({"detail": errors}),
    )

app.include_router(customer_router)
app.include_router(service_router)
app.include_router(resource_router)
app.include_router(business_router)
app.include_router(resource_availability_router)
app.include_router(resource_leave_router)
app.include_router(appointment_router)
app.include_router(scheduling_router)
app.include_router(ticket_router)
app.include_router(knowledge_base_router)
app.include_router(resource_service_router)
app.include_router(conversation_session_router)
app.include_router(conversation_message_router)
app.include_router(conversation_turn_router)
app.include_router(conversation_summary_router)
app.include_router(chat_router)
app.include_router(auth_router)
app.include_router(customer_verification_router)
app.include_router(whatsapp_simulator_router)
@app.get("/")
def home():
    return {"message": "Welcome to ReceptiAI!"}
