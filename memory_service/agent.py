"""Local LangGraph agent using the authenticated memory REST API."""

import re
from dataclasses import dataclass

import httpx
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.runtime import Runtime


# Only a complete command from the latest human turn authorizes a mutation.
ADDRESS = r"([a-zA-Z0-9_-]{1,80})/([a-zA-Z0-9_-]{1,80})"
REMEMBER = re.compile(r"remember " + ADDRESS + r" = (.{1,2000})")
CORRECT = re.compile(r"correct " + ADDRESS + r" version ([1-9][0-9]{0,17}) = (.{1,2000})")
FORGET = re.compile(r"forget " + ADDRESS)


@dataclass(frozen=True)
class TurnContext:
    api_key: str

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}


class DeterministicModel:
    """A predictable response generator with no network or AI credentials."""

    def respond(self, messages: list, memories: list[dict]) -> str:
        if memories:
            return "Recalled: " + "; ".join(memory["value"] for memory in memories)
        turns = sum(isinstance(message, HumanMessage) for message in messages)
        return f"No matching saved memories. This is user turn {turns} in this thread."


def latest_text(state: MessagesState) -> str:
    return state["messages"][-1].content


def route(state: MessagesState) -> str:
    message = latest_text(state)
    for pattern, node in ((REMEMBER, "remember"), (CORRECT, "correct"), (FORGET, "forget")):
        if pattern.fullmatch(message):
            return node
    return "recall_and_respond"


class MemoryAgent:
    """Invoke with a bearer key and a caller-selected conversation thread ID."""

    def __init__(self, client: httpx.Client, model: DeterministicModel | None = None):
        self.client = client
        self.model = model or DeterministicModel()
        builder = StateGraph(MessagesState, context_schema=TurnContext)
        builder.add_node("remember", self.remember)
        builder.add_node("correct", self.correct)
        builder.add_node("forget", self.forget)
        builder.add_node("recall_and_respond", self.recall_and_respond)
        builder.add_conditional_edges(START, route, {
            name: name for name in ("remember", "correct", "forget", "recall_and_respond")
        })
        for node in ("remember", "correct", "forget", "recall_and_respond"):
            builder.add_edge(node, END)
        self.graph = builder.compile(checkpointer=InMemorySaver())

    def _config(self, api_key: str, thread_id: str) -> dict:
        if not thread_id or len(thread_id) > 200:
            raise ValueError("Thread ID must contain 1 to 200 characters")
        response = self.client.get("/v1/users/me", headers=TurnContext(api_key).headers)
        if response.status_code == 401:
            raise PermissionError("Invalid or missing bearer key")
        response.raise_for_status()
        user_id = response.json()["user_id"]
        return {"configurable": {"thread_id": f"{user_id}:{thread_id}"}}

    def chat(self, api_key: str, thread_id: str, message: str) -> str:
        result = self.graph.invoke(
            {"messages": [HumanMessage(content=message)]},
            config=self._config(api_key, thread_id),
            context=TurnContext(api_key),
        )
        return result["messages"][-1].content

    def history(self, api_key: str, thread_id: str) -> list:
        snapshot = self.graph.get_state(self._config(api_key, thread_id))
        return snapshot.values.get("messages", [])

    def remember(self, state: MessagesState, runtime: Runtime[TurnContext]) -> dict:
        scope, key, value = REMEMBER.fullmatch(latest_text(state)).groups()
        response = self.client.put("/v1/memories", headers=runtime.context.headers,
                                   json={"scope": scope, "key": key, "value": value})
        return self._mutation_reply(response, "Saved memory")

    def correct(self, state: MessagesState, runtime: Runtime[TurnContext]) -> dict:
        scope, key, version, value = CORRECT.fullmatch(latest_text(state)).groups()
        response = self.client.patch(f"/v1/memories/{scope}/{key}",
                                     headers={**runtime.context.headers, "If-Match": version},
                                     json={"value": value})
        return self._mutation_reply(response, "Corrected memory")

    def forget(self, state: MessagesState, runtime: Runtime[TurnContext]) -> dict:
        scope, key = FORGET.fullmatch(latest_text(state)).groups()
        response = self.client.delete(f"/v1/memories/{scope}/{key}", headers=runtime.context.headers)
        return self._mutation_reply(response, "Deleted memory")

    @staticmethod
    def _mutation_reply(response: httpx.Response, success: str) -> dict:
        if response.is_success:
            reply = success
            if response.status_code != 204:
                reply += f" (version {response.json()['version']})"
        elif response.status_code in (400, 404, 409, 422):
            reply = f"Memory operation failed ({response.status_code}): {response.json()['detail']}"
        else:
            response.raise_for_status()
        return {"messages": [AIMessage(content=reply)]}

    def recall_and_respond(self, state: MessagesState, runtime: Runtime[TurnContext]) -> dict:
        # Recall on every turn, so a change or expiry cannot leave a stale cache.
        response = self.client.get("/v1/recall", headers=runtime.context.headers,
                                   params={"query": latest_text(state)[:500], "limit": 5})
        response.raise_for_status()
        reply = self.model.respond(state["messages"], response.json()["memories"])
        return {"messages": [AIMessage(content=reply)]}
