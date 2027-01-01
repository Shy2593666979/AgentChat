"""可选离线回归测试。通过 python -m tests.manual.agentprobe_sweep 在独立进程中运行。"""
import asyncio
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def block_network(event, args):
    if event == "socket.getaddrinfo" or (
        event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6)
    ):
        raise RuntimeError("AgentProbe sweep must stay offline")


sys.addaudithook(block_network)

from agentprobe.sweep import sweep
from agentchat.settings import init_app_settings
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

with TemporaryDirectory() as directory, patch("chromadb.PersistentClient"):
    config = Path(directory) / "offline.yaml"
    config.write_text("model:\n  api_key: offline\ndatabase:\n  url: 'sqlite:///:memory:'\n")
    asyncio.run(init_app_settings(config))
    from agentchat.core.agents.general_agent import AgentConfig, GeneralAgent


@tool
def double(value: int) -> int:
    """Double an integer."""
    return 2 * value


@tool
def triple(value: int) -> int:
    """Triple an integer."""
    return 3 * value


async def chat(question):
    agent = GeneralAgent(AgentConfig(
        user_id="test", llm_id="test", mcp_ids=[], knowledge_ids=[],
        tool_ids=[], agent_skill_ids=[], system_prompt="",
    ))
    model = ChatOpenAI(model="gpt-4o", api_key="offline", base_url="https://mock.invalid/v1",
                       max_retries=0, streaming=True)
    agent.chat_model = agent.tool_invocation_model = model
    agent.tools = [double, triple]
    agent.middlewares = await agent.setup_agent_middleware()
    agent.react_agent = agent.setup_react_agent()
    text = ""
    async for event in agent.astream([HumanMessage(content=question)]):
        data = event["data"]
        if event["type"] == "response_chunk":
            text += data["chunk"]
        elif event["type"] == "error":
            if not data.get("code") or not data["message"].strip():
                raise AssertionError("Unexpected or empty error response")
            return f'error:{data["code"]}'
    return text


if __name__ == "__main__":
    report = sweep(chat, "Double 21 using double.", followup=False, timeout=15,
                   max_model_calls=25, over_budget="fail")
    print(report.table())
    report.assert_ok()
    # 每次提问都是独立会话，第二个问题的场景不适用。
    results = [result for result in report.results if result.kind != "stale_answer"]
    assert len(results) == 18
    expected = {
        "stuck": "error:MODEL_CALL_LIMIT",
        "empty_reply": "error:EMPTY_MODEL_REPLY",
        "narration": "error:EMPTY_MODEL_REPLY",
        "cut_off_reply": "error:TOOL_CALL_TRUNCATED",
    }
    for result in results:
        assert result.status == "pass", result.name
        if result.kind in expected:
            assert result.answer == expected[result.kind], result.name
        else:
            assert not str(result.answer).startswith("error:"), result.name
