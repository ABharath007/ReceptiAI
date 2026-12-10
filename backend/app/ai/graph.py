import json

from langgraph.graph import StateGraph, END
from langgraph.prebuilt import ToolNode, tools_condition

from langchain_groq import ChatGroq
from dotenv import load_dotenv

from langchain_core.messages import SystemMessage

from app.ai.state import ReceptionState
from app.ai.prompts import SYSTEM_PROMPT
from app.ai.context_manager import get_context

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
)

load_dotenv()

llm = ChatGroq(
    model="openai/gpt-oss-120b",
    temperature=0
)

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
    list_my_appointments,
    cancel_my_appointment,
    reschedule_my_appointment,
]

llm_with_tools = llm.bind_tools(tools)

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

    response = llm_with_tools.invoke([*runtime_messages, *state["messages"]])

    return {
        "messages": [response]
    }
    
tool_node = ToolNode(tools)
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
