import asyncio
from unittest.mock import patch

from agentchat.settings import app_settings, init_app_settings
from langchain_core.messages import AIMessageChunk, HumanMessage

# 导入 GeneralAgent 时无需启动实际向量库。
asyncio.run(init_app_settings())
with patch.dict(app_settings.database, url="sqlite:///:memory:"), patch("chromadb.PersistentClient"):
    from agentchat.core.agents.general_agent import AgentConfig, GeneralAgent


def make_agent(**kwargs):
    return GeneralAgent(AgentConfig(
        user_id="test", llm_id="test", mcp_ids=[], knowledge_ids=[],
        tool_ids=[], agent_skill_ids=[], system_prompt="", **kwargs,
    ))


def test_empty_final_reply_is_an_ag_ui_error():
    import json

    from agentchat.protocols.ag_ui.conversation import ConversationAdapter
    from agentchat.protocols.ag_ui.streaming import encode_stream

    async def run(*chunks):
        class Graph:
            async def astream(self, **kwargs):
                for chunk in chunks:
                    if isinstance(chunk, dict):
                        yield "custom", chunk
                    else:
                        yield "messages", (AIMessageChunk(content=chunk), {})

        agent = make_agent()
        agent.react_agent = Graph()
        stream = agent.astream([HumanMessage(content="hello")])
        return [json.loads(frame.removeprefix("data:"))["type"]
                async for frame in encode_stream(stream, ConversationAdapter("test"))]

    for chunks in [(), ("",), ("  ",), ("checking", {"status": "START"}, "")]:
        events = asyncio.run(run(*chunks))
        assert events[-1] == "RUN_ERROR"
        assert "RUN_FINISHED" not in events

    events = asyncio.run(run("", "hello", ""))
    assert "TEXT_MESSAGE_CONTENT" in events
    assert events[-1] == "RUN_FINISHED"
