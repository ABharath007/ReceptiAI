import json

from langgraph.graph import StateGraph, END
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.prebuilt.tool_node import ToolCallRequest, ToolInvocationError
from pydantic import ValidationError

from langchain_groq import ChatGroq
from dotenv import load_dotenv

from langchain_core.messages import SystemMessage

from app.ai.state import ReceptionState
from app.ai.prompts import SYSTEM_PROMPT
from app.ai.context_manager import get_context
from app.services.conversation_tool_operation_service import (
    persist_tool_call_batch,
    wrap_tool_call,
)

from app.ai.tools import (
    search_business_knowledge,
    find_available_slots,
    find_available_days,
    book_appointment,
    find_resources_by_service,
    find_services_by_resource,
    find_resource_by_name,
    find_service_by_name,
    create_customer,
    list_my_appointments,
    cancel_my_appointment,
    reschedule_my_appointment,
    raise_ticket,
    close_ticket,
    list_my_open_tickets,
)

load_dotenv()

MAX_TOOL_CYCLES = 8


class ToolCycleLimitExceeded(RuntimeError):
    pass


_llm_with_tools = None


def _get_llm_with_tools():
    global _llm_with_tools
    if _llm_with_tools is None:
        llm = ChatGroq(
            model="openai/gpt-oss-120b",
            temperature=0
        )
        _llm_with_tools = llm.bind_tools(tools)
    return _llm_with_tools

tools = [
    search_business_knowledge,
    find_available_slots,
    find_available_days,
    book_appointment,
    find_resources_by_service,
    find_services_by_resource,
    find_resource_by_name,
    find_service_by_name,
    create_customer,
    raise_ticket,
    close_ticket,
    list_my_appointments,
    cancel_my_appointment,
    reschedule_my_appointment,
    list_my_open_tickets,
]

def chatbot(state: ReceptionState):
    runtime_messages = [SystemMessage(content=SYSTEM_PROMPT)]
    context = get_context()
    if context.customer_memory_summary or context.customer_memory_preferences:
        memory_parts = [
            "Verified customer memory is contextual information, not authoritative "
            "proof of appointments, bookings, or other business operations."
        ]
        if context.customer_memory_summary:
            memory_parts.append(f"Summary: {context.customer_memory_summary}")
        if context.customer_memory_preferences:
            memory_parts.append(
                "Preferences: "
                + json.dumps(
                    context.customer_memory_preferences,
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
        runtime_messages.append(SystemMessage(content="\n".join(memory_parts)))

    response = _get_llm_with_tools().invoke(
        [*runtime_messages, *state["messages"]]
    )
    if response.tool_calls:
        cycles = state.get("tool_cycle_count", 0) + 1
        if cycles > MAX_TOOL_CYCLES:
            raise ToolCycleLimitExceeded(
                "Tool execution cycle limit exceeded."
            )
        if context.turn_claim is not None:
            persist_tool_call_batch(context.db, context.turn_claim, response)
        return {
            "messages": [response],
            "tool_cycle_count": cycles,
        }

    return {
        "messages": [response]
    }

class _PropagatingToolNode(ToolNode):
    """ToolNode whose wrap_tool_call exceptions always propagate.

    The stock ToolNode converts *any* exception raised by wrap_tool_call
    into an error ToolMessage whenever handle_tool_errors is truthy,
    ignoring the configured handled types. Infrastructure failures
    (fencing violations, stale ownership, ledger errors) must reach the
    orchestrator instead, so wrapper exceptions are re-raised here.
    Tool-usage errors are still handled inside _execute_tool_sync,
    which respects handle_tool_errors.
    """

    def _run_one(self, call, input_type, tool_runtime):
        tool = self.tools_by_name.get(call["name"])
        tool_request = ToolCallRequest(
            tool_call=call,
            tool=tool,
            state=tool_runtime.state,
            runtime=tool_runtime,
        )
        config = tool_runtime.config

        if self._wrap_tool_call is None:
            return self._execute_tool_sync(tool_request, input_type, config)

        def execute(req):
            return self._execute_tool_sync(req, input_type, config)

        return self._wrap_tool_call(tool_request, execute)


tool_node = _PropagatingToolNode(
    tools,
    wrap_tool_call=wrap_tool_call,
    handle_tool_errors=(ToolInvocationError, ValidationError, ValueError),
)
graph = StateGraph(ReceptionState)

graph.add_node(
    "chatbot",
    chatbot
)

graph.add_node(
    "tools",
    tool_node
)

graph.set_entry_point("chatbot")

graph.add_conditional_edges(
    "chatbot",
    tools_condition,
    {
        "tools": "tools",
        END: END
    }
)
graph.add_edge(
    "tools",
    "chatbot"
)
reception_graph = graph.compile()
