from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langgraph.errors import GraphRecursionError
from pydantic import BaseModel

from agentchat.core.callbacks import usage_metadata_callback
from agentchat.core.models.manager import ModelManager

STRUCTURED_RESPONSE_RECURSION_LIMIT = 25


class StructuredResponseAgent:
    def __init__(self, response_format, recursion_limit: int = STRUCTURED_RESPONSE_RECURSION_LIMIT):
        self.response_format = response_format
        self.recursion_limit = recursion_limit
        self.structured_agent = self._create_structured_agent()

    def _create_structured_agent(self):
        return create_agent(
            model=ModelManager.get_chat_model(),
            response_format=ToolStrategy(self.response_format)
        )

    def get_structured_response(self, messages):
        try:
            result = self.structured_agent.invoke(
                input={"messages": messages},
                config={
                    "callbacks": [usage_metadata_callback],
                    "recursion_limit": self.recursion_limit,
                }
            )
        except GraphRecursionError as err:
            raise ValueError(
                f"Structured response generation exceeded recursion limit ({self.recursion_limit})"
            ) from err
        if "structured_response" not in result:
            raise ValueError("Model failed to produce a valid structured response")
        return result["structured_response"]
