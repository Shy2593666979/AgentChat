import asyncio
import json

import httpx
import pytest
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

from tests.test_general_agent_budget import make_agent


def stream_reply(deltas, finish_reason):
    """按 OpenAI 的流式格式返回一次模型回复。"""
    choices = [{"index": 0, "delta": d, "finish_reason": None} for d in deltas]
    choices.append({"index": 0, "delta": {}, "finish_reason": finish_reason})
    chunks = [
        {"id": "r", "object": "chat.completion.chunk", "created": 0, "model": "test", "choices": [c]}
        for c in choices
    ]
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


def call(index, arguments):
    return {"index": index, "id": f"call_{index}", "type": "function",
            "function": {"name": "double", "arguments": arguments}}


def run_turn(first_reply):
    """运行一轮对话，返回执行过的工具参数、模型请求次数和事件。"""
    ran = []
    replies = [first_reply, stream_reply([{"content": "done"}], "stop")]
    requests = []

    @tool
    def double(value: int) -> int:
        """Double an integer."""
        ran.append(value)
        return value * 2

    def respond(request):
        requests.append(request)
        return replies[len(requests) - 1]

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            agent = make_agent()
            agent.chat_model = agent.tool_invocation_model = ChatOpenAI(
                model="test", api_key="test", base_url="https://mock.invalid/v1",
                max_retries=0, stream_usage=True, http_async_client=client,
            )
            agent.tools = [double]
            agent.middlewares = await agent.setup_agent_middleware()
            agent.react_agent = agent.setup_react_agent()
            return [e async for e in agent.astream([HumanMessage(content="double 125")])]

    return ran, requests, asyncio.run(run())


@pytest.mark.parametrize("deltas", [
    # 完整参数是 {"value": 125}，截断后仍会被解析为 12。
    [{"tool_calls": [call(0, '{"value": 12')]}],
    [{"tool_calls": [call(0, '{"value": 1}')]}, {"tool_calls": [call(1, '{"value": 12')]}],
    # 参数无法解析，且前面已有说明文字。
    [{"content": "Let me check."}, {"tool_calls": [call(0, "")]}, {"tool_calls": [call(1, "nul")]}],
], ids=["shortened-argument", "second-call-cut-off", "unreadable-after-text"])
def test_cut_off_tool_call_is_not_run(deltas):
    ran, requests, events = run_turn(stream_reply(deltas, "length"))
    assert ran == []
    assert len(requests) == 1
    assert not any(e["data"].get("status") == "START" for e in events)
    assert events[-1]["type"] == "error"
    assert events[-1]["data"]["code"] == "TOOL_CALL_TRUNCATED"


def test_complete_tool_call_still_runs():
    ran, requests, events = run_turn(stream_reply([{"tool_calls": [call(0, '{"value": 125}')]}], "tool_calls"))
    assert ran == [125]
    assert len(requests) == 2
    assert events[-1]["data"]["accumulated"] == "done"


def test_cut_off_text_reply_is_still_shown():
    _, _, events = run_turn(stream_reply([{"content": "partial"}], "length"))
    assert not any(e["type"] == "error" for e in events)
    assert events[-1]["data"]["accumulated"] == "partial"
