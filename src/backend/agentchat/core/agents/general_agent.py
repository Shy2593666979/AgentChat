import asyncio
import copy
import time
from typing import Any, AsyncGenerator, Callable, Dict, List, NotRequired

from langchain.agents import AgentState, create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    LLMToolSelectorMiddleware,
    ModelRequest,
    ModelResponse,
)
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import (
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool, StructuredTool, tool
from langgraph.config import get_stream_writer
from langgraph.runtime import Runtime
from langgraph.types import Command
from loguru import logger
from pydantic import BaseModel, PositiveInt

from agentchat.api.services.agent_skill import AgentSkillService
from agentchat.api.services.llm import LLMService
from agentchat.api.services.mcp_server import MCPService
from agentchat.api.services.tool import ToolService
from agentchat.core.agents.mcp_agent import MCPAgent, MCPConfig
from agentchat.core.agents.skill_agent import SkillAgent
from agentchat.core.callbacks import usage_metadata_callback
from agentchat.core.models.manager import ModelManager
from agentchat.database import AgentSkill
from agentchat.services.rag.handler import RagHandler
from agentchat.tools import AgentToolsWithName
from agentchat.tools.openapi_tool.adapter import OpenAPIToolAdapter
from agentchat.utils.logging import log_event, tool_operation


class StreamAgentState(AgentState):
    tool_call_count: NotRequired[int]
    model_call_count: NotRequired[int]
    user_id: NotRequired[str]
    available_tools: NotRequired[List[BaseTool]]


MAX_TOOLS_SIZE = 10
DEFAULT_MAX_MODEL_CALLS = 25


class ModelCallLimitExceeded(Exception):
    """本轮模型调用次数已达上限。"""


class ToolCallTruncated(Exception):
    """模型回复达到长度上限，工具调用不完整。"""


class AgentConfig(BaseModel):
    user_id: str
    llm_id: str
    mcp_ids: List[str]
    knowledge_ids: List[str]
    tool_ids: List[str]
    agent_skill_ids: List[str]
    system_prompt: str
    max_model_calls: PositiveInt = DEFAULT_MAX_MODEL_CALLS
    enable_memory: bool = False
    name: str = None



class EmitEventAgentMiddleware(AgentMiddleware):
    def __init__(self, name_resolver_func, max_model_calls: int = DEFAULT_MAX_MODEL_CALLS):
        super().__init__()

        self.name_resolver_func = name_resolver_func
        self.max_model_calls = max_model_calls

    async def aafter_model(
        self, state: StreamAgentState, runtime: Runtime
    ) -> dict[str, Any] | None:
        last_message = state["messages"][-1]
        # 被截断的参数可能仍能解析，因此以 finish_reason 为准，整批工具都不执行。
        if (
            last_message.tool_calls or last_message.invalid_tool_calls
        ) and last_message.response_metadata.get("finish_reason") == "length":
            raise ToolCallTruncated

        if last_message.tool_calls:
            # 最后一次调用可以直接回答，但不再启动需要下一轮模型处理的工具。
            count = state["model_call_count"] + 1
            if count >= self.max_model_calls:
                raise ModelCallLimitExceeded
            return {"model_call_count": count}

        return {
            "jump_to": "end",
        }

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        try:
            if available_tools := request.state.get("available_tools", []):
                request.tools = available_tools
            response = await handler(request)
            return response
        except Exception as err:
            log_event("model", "模型调用失败", level="ERROR", error_type=type(err).__name__,
                      upstream_status=getattr(err, "status_code", None))
            raise ValueError(err)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        writer = get_stream_writer()
        tool_call_count = request.state.get("tool_call_count", 0)
        # 发送工具分析开始事件
        tool_type, display_tool_name = self.name_resolver_func(request.tool_call["name"])
        writer(
            {
                "tool_call_id": request.tool_call["id"],
                "tool_name": request.tool_call["name"],
                "args": request.tool_call.get("args", {}),
                "status": "START",
                "title": f"执行可用{tool_type}: {display_tool_name}",
                "message": f"正在调用插件工具 {display_tool_name}...",
            }
        )
        request.state["tool_call_count"] = tool_call_count + 1
        try:
            with tool_operation("agent.tool", tool=request.tool_call["name"], tool_call_id=request.tool_call["id"]) as operation:
                tool_result = await handler(request)
                operation["failed"] = getattr(tool_result, "status", None) == "error"
            writer(
                {
                    "tool_call_id": request.tool_call["id"],
                    "tool_name": request.tool_call["name"],
                    "status": (
                        "ERROR"
                        if getattr(tool_result, "status", None) == "error"
                        else "END"
                    ),
                    "title": f"执行可用{tool_type}: {display_tool_name}",
                    "message": tool_result.content,
                }
            )
            return tool_result
        except Exception as err:
            writer(
                {
                    "tool_call_id": request.tool_call["id"],
                    "tool_name": request.tool_call["name"],
                    "status": "ERROR",
                    "title": f"执行可用{tool_type}: {display_tool_name}",
                    "message": str(err),
                }
            )
            return ToolMessage(content=str(err), name=request.tool_call["name"], tool_call_id=request.tool_call["id"])

class GeneralAgent:
    def __init__(self, agent_config: AgentConfig):
        self.agent_config = agent_config

        self.chat_model = None
        self.tool_invocation_model = None
        self.react_agent = None

        self.tools = []
        self.mcp_agent_as_tools = []
        self.middlewares = []
        self.skill_agent_as_tools = []
        self.tool_metadata_map: Dict[str, Dict[str, str]] = {}

        # 流式事件队列
        self.event_queue = asyncio.Queue()
        self.stop_streaming = False

    def wrap_event(self, data: Dict[Any, Any]):
        """发送流式事件"""
        event = {
            "type": "event",
            "timestamp": time.time(),
            "data": data,
        }
        return event

    async def init_agent(self):
        self.mcp_agent_as_tools = await self.setup_mcp_agent_as_tools()

        self.tools = await self.setup_tools()

        self.skill_agent_as_tools = await self.setup_agent_skill_as_tools()

        await self.setup_knowledge_tool()
        await self.setup_language_model()

        self.search_tool = self.setup_search_tool()
        self.middlewares = await self.setup_agent_middleware()
        self.react_agent = self.setup_react_agent()

    async def setup_agent_middleware(self):
        # 仅支持传入response_format为json object的模型
        tool_selector_middleware = LLMToolSelectorMiddleware(
            model=self.tool_invocation_model,
            max_tools=3 # 限制每次选择最多 3个工具
        )

        emit_event_middleware = EmitEventAgentMiddleware(
            self.get_tool_display_name, self.agent_config.max_model_calls
        )

        return [emit_event_middleware]


    async def setup_language_model(self):
        # 普通对话模型
        if self.agent_config.llm_id:
            model_config = await LLMService.get_llm_by_id(self.agent_config.llm_id)
            self.chat_model = ModelManager.get_user_model(**model_config)
        else:
            self.chat_model = ModelManager.get_chat_model()

        # 意图识别模型
        self.tool_invocation_model = ModelManager.get_tool_invocation_model()

    def setup_react_agent(self):
        return create_agent(
            model=self.chat_model,
            tools=self.tools + self.mcp_agent_as_tools + self.skill_agent_as_tools,
            #tools=[self.search_tool] if len(self.tools + self.mcp_agent_as_tools) >= MAX_TOOLS_SIZE else self.tools + self.mcp_agent_as_tools,
            middleware=self.middlewares,
            state_schema=StreamAgentState
        )

    def setup_search_tool(self):
        """这里相当于也是一个探索阶段，当绑定的工具数量很多时，会极大的占用上下文的Token数量以及影响命中效果
        所以在工具数量超过MaxToolsSize阈值后，会先只绑定一个搜索工具去搜索可用的工具，之后再拿着可用的工具进行对应的调用

        不适用：
            1.工具数量较少
            2.一些工具在每次对话都能用到
        """
        @tool(parse_docstring=True)
        def search_available_tools(query: str, tool_call_id):
            """
            搜索可用的工具，使用此工具查找是否包含相关的能力

            Args:
                query (str): 执行任务的关键词，例如 'github'、'search'、'天气'

            Returns:
                str: 返回本次任务可能能用到的接口
            """
            found_tools = []
            available_tools = self.tools + self.mcp_agent_as_tools
            for tool in available_tools:
                if tool.name == "search_available_tools":
                    continue
                if query.lower() in tool.name or query.lower() in tool.description:
                    found_tools.append(tool)

            if not found_tools:
                content_str = "未找到相关工具。请尝试其他关键词。"
            else:
                content_str = f"已找到并激活以下工具:\n" + "\n".join([tool.name for tool in found_tools]) + "\n\n现在你可以调用这些工具了。"

            tool_msg = ToolMessage(
                content=content_str,
                tool_call_id=tool_call_id,
                name="search_available_tools"
            )

            return Command(
                update={
                    "available_tools": found_tools,
                    "messages": [tool_msg],
                }
            )
        return search_available_tools


    async def setup_tools(self) -> List[BaseTool]:
        def create_openapi_tool_executor(tool_adapter, tool_name):
            """闭包创建一个执行OpenAPI Tool的方法"""
            async def _execute_wrapper(**kwargs):
                return await tool_adapter.execute(
                    _tool_name=tool_name,
                    **kwargs
                )

            return _execute_wrapper

        tools = []
        db_tools = await ToolService.get_tools_from_id(self.agent_config.tool_ids)
        for db_tool in db_tools:
            if db_tool.is_user_defined:
                tool_adapter = OpenAPIToolAdapter(
                    auth_config=db_tool.auth_config,
                    openapi_schema=db_tool.openapi_schema
                )

                for openapi_tool in tool_adapter.tools:
                    tools.append(
                        StructuredTool(
                            name=openapi_tool["function"].get("name", ""),
                            description=openapi_tool["function"].get("description", ""),
                            coroutine=create_openapi_tool_executor(tool_adapter, openapi_tool["function"].get("name")),
                            args_schema=openapi_tool
                        )
                    )

                    self.tool_metadata_map[openapi_tool["function"].get("name", "")] = {
                        "name": db_tool.display_name,
                        "type": "工具",
                    }
            else:
                agent_tool = AgentToolsWithName.get(db_tool.name)
                if agent_tool:
                    tools.append(
                        agent_tool.model_copy(
                            update={
                                "description": db_tool.description,
                            }
                        )
                        if db_tool.description
                        else agent_tool
                    )
                self.tool_metadata_map[db_tool.name] = {
                    "name": db_tool.display_name,
                    "type": "工具",
                }

        return tools

    async def setup_agent_skill_as_tools(self) -> List[BaseTool]:
        agent_skill_as_tools = []
        agent_skills = await AgentSkillService.get_agent_skills_by_ids(self.agent_config.agent_skill_ids)

        def create_skill_agent_as_tool(agent_skill: AgentSkill):

            @tool(agent_skill.as_tool_name, description=agent_skill.description)
            async def call_skill_agent(query: str):
                """调用技能Agent"""
                skill_agent = SkillAgent(agent_skill, self.agent_config.user_id)
                await skill_agent.init_skill_agent()
                messages = await skill_agent.ainvoke([HumanMessage(content=query)])
                return "\n".join([message.content for message in messages])

            return call_skill_agent

        for agent_skill in agent_skills:
            self.tool_metadata_map[agent_skill.as_tool_name] = {
                "name": agent_skill.name,  # 技能的中文/友好名称
                "type": "Skill",
            }
            agent_skill_as_tools.append(create_skill_agent_as_tool(agent_skill))

        return agent_skill_as_tools


    async def setup_mcp_agent_as_tools(self):
        mcp_agent_as_tools = []

        def create_mcp_agent_as_tool(mcp_agent, mcp_as_tool_name, description):
            @tool(mcp_as_tool_name, description=description)
            async def call_mcp_agent(query: str):
                """
                用户想要根据这些mcp工具来完成的一些任务
                Args:
                    query: 用户询问的问题
                Returns:
                    根据该MCP Agent来完成的一些任务
                """

                messages = await mcp_agent.ainvoke([HumanMessage(content=query)])
                return "\n".join([message.content for message in messages])
            return call_mcp_agent

        for mcp_id in self.agent_config.mcp_ids:
            mcp_server = await MCPService.get_mcp_server_from_id(mcp_id)
            mcp_config = MCPConfig(**mcp_server)

            mcp_agent = MCPAgent(mcp_config, self.agent_config.user_id)
            await mcp_agent.init_mcp_agent()

            tool_name = mcp_server.get("mcp_as_tool_name")
            description = mcp_server.get("description")

            # 更新元数据映射
            self.tool_metadata_map[tool_name] = {
                "name": mcp_config.server_name,
                "type": "MCP",
            }

            # 创建并添加工具
            mcp_agent_as_tools.append(
                create_mcp_agent_as_tool(mcp_agent, tool_name, description)
            )
        return mcp_agent_as_tools

    async def setup_knowledge_tool(self):
        @tool(parse_docstring=True)
        async def retrival_knowledge(query: str) -> str:
            """
            通过检索知识库来获取信息

            Args:
                query (str): 用户问题

            Returns:
                str: 返回从知识库检索来的信息
            """
            knowledge_message = await RagHandler.retrieve_ranked_documents(
                query, self.agent_config.knowledge_ids
            )
            return knowledge_message

        if self.agent_config.knowledge_ids: # 当绑定知识库ID后才 As Tool
            self.tools.append(retrival_knowledge)
            self.tool_metadata_map[retrival_knowledge.name] = {
                "name": "检索知识库",
                "type": "工具",
            }


    async def astream(self, messages: List[BaseMessage]) -> AsyncGenerator[Dict[str, Any], None]:
        """流式调用主方法"""
        response_content = ""
        has_answer = False
        try:
            async for token, metadata in self.react_agent.astream(
                input={
                    "messages": copy.deepcopy(messages),
                    "model_call_count": 0,
                    "user_id": self.agent_config.user_id,
                },
                config={
                    "callbacks": [usage_metadata_callback],
                },
                stream_mode=["messages", "custom"],
            ):
                if token == "custom":
                    # 工具调用前的说明不是最终回答。
                    if metadata.get("status") == "START":
                        has_answer = False
                    yield self.wrap_event(metadata)
                elif isinstance(metadata[0], AIMessageChunk) and metadata[0].content:
                    response_content += metadata[0].content
                    if metadata[0].content.strip():
                        has_answer = True
                    yield {
                        "type": "response_chunk",
                        "timestamp": time.time(),
                        "data": {
                            "chunk": metadata[0].content,
                            "accumulated": response_content,
                        },
                    }

        except ModelCallLimitExceeded:
            yield {
                "type": "error",
                "timestamp": time.time(),
                "data": {
                    "code": "MODEL_CALL_LIMIT",
                    "message": "本轮模型调用次数已达上限，请简化问题后重试。",
                },
            }
        except ToolCallTruncated:
            yield {
                "type": "error",
                "timestamp": time.time(),
                "data": {
                    "code": "TOOL_CALL_TRUNCATED",
                    "message": "模型回复达到长度上限，工具调用不完整，未执行。请简化问题后重试。",
                },
            }
        # 针对模型回复进行兜底操作，错误类型包括：敏感词，模型问题
        except Exception as err:
            logger.error(f"LLM Model Error: {err}")
            yield {
                "type": "error",
                "timestamp": time.time(),
                "data": {
                    "message": "模型执行失败，已保留收到的内容，请重试。",
                },
            }
        else:
            if not has_answer:
                yield {
                    "type": "error",
                    "timestamp": time.time(),
                    "data": {
                        "code": "EMPTY_MODEL_REPLY",
                        "message": "模型未返回有效回答，请重试。",
                    },
                }

    def stop_streaming_callback(self):
        self.stop_streaming = True

    def get_tool_display_name(self, tool_name: str):
        """
        根据工具的原始名称，解析出带有类型后缀的展示名称
        例如:
        - "gaode_weather" -> "执行Skill：高德天气"
        - "mcp_filesystem" -> "执行MCP：文件系统"
        - "search" -> "执行工具：search"
        """
        metadata = self.tool_metadata_map.get(tool_name)

        if not metadata:
            # 如果没有记录元数据，直接返回原始名称
            return "工具", tool_name

        friendly_name = metadata.get("name", tool_name)
        tool_type = metadata.get("type", "工具")

        return tool_type, friendly_name
