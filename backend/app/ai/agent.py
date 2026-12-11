from dataclasses import dataclass

from langchain_core.messages import BaseMessage

from app.ai.graph import reception_graph
from app.ai.state import ReceptionState


@dataclass(frozen=True)
class AgentExecutionResult:
    response: str
    messages: tuple[BaseMessage, ...]


def invoke_agent(state: ReceptionState) -> AgentExecutionResult:
    result = reception_graph.invoke(state, config={"max_concurrency": 1})
    messages = result.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RuntimeError("The conversation graph returned no messages.")

    response = messages[-1].content
    if not isinstance(response, str):
        raise TypeError("The conversation graph returned a non-text response.")

    return AgentExecutionResult(response=response, messages=tuple(messages))
