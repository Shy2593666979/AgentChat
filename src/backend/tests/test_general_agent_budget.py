import asyncio
from unittest.mock import patch

from agentchat.settings import app_settings, init_app_settings
from langchain_core.messages import HumanMessage

# 导入 GeneralAgent 时无需启动实际向量库。
asyncio.run(init_app_settings())
with patch.dict(app_settings.database, url="sqlite:///:memory:"), patch("chromadb.PersistentClient"):
    from agentchat.core.agents.general_agent import AgentConfig, GeneralAgent


def make_agent(**kwargs):
    return GeneralAgent(AgentConfig(
        user_id="test", llm_id="test", mcp_ids=[], knowledge_ids=[],
        tool_ids=[], agent_skill_ids=[], system_prompt="", **kwargs,
    ))


def test_model_budget_stops_before_extra_tools_and_resets_each_turn():
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from langchain_core.tools import tool

    class ScriptedModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _stream(self, messages, stop=None, run_manager=None, **kwargs):
            message = self.responses[self.i]
            self.i += 1
            yield ChatGenerationChunk(message=message)

    calls = []

    @tool
    def double(value: int) -> int:
        """Double an integer."""
        calls.append(value)
        return value * 2

    async def run():
        agent = make_agent(max_model_calls=2)
        requests = [
            AIMessageChunk(content="", tool_calls=[
                {"id": str(i), "name": "double", "args": {"value": i}},
            ]) for i in (1, 2, 3)
        ]
        agent.chat_model = ScriptedModel(responses=[*requests, AIMessageChunk(content="done")])
        agent.tool_invocation_model = agent.chat_model
        agent.tools = [double]
        agent.middlewares = await agent.setup_agent_middleware()
        agent.react_agent = agent.setup_react_agent()

        async def turn():
            return [e async for e in agent.astream([HumanMessage(content="double")])]

        first = await turn()
        assert calls == [1]
        assert first[-1]["type"] == "error"
        assert first[-1]["data"]["code"] == "MODEL_CALL_LIMIT"
        second = await turn()
        assert calls == [1, 3]
        assert not any(e["type"] == "error" for e in second)
        assert second[-1]["data"]["accumulated"] == "done"

    asyncio.run(run())
