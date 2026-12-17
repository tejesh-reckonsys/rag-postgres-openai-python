import json
from collections.abc import AsyncGenerator
from typing import Optional, Union

from agents import (
    Agent,
    ItemHelpers,
    ModelSettings,
    OpenAIResponsesModel,
    RawResponsesStreamEvent,
    Runner,
    ToolCallOutputItem,
    function_tool,
    set_tracing_disabled,
)
from openai import AsyncOpenAI
from openai.types.responses import EasyInputMessageParam, ResponseInputItemParam, ResponseTextDeltaEvent

from fastapi_app import observability
from fastapi_app.api_models import (
    BrandFilter,
    ChatRequestOverrides,
    Filter,
    ItemPublic,
    PriceFilter,
    RAGContext,
    RetrievalResponse,
    RetrievalResponseDelta,
    SearchResults,
    ThoughtStep,
)
from fastapi_app.postgres_searcher import PostgresSearcher
from fastapi_app.rag_base import RAGChatBase

set_tracing_disabled(disabled=True)


class AdvancedRAGChat(RAGChatBase):
    query_prompt_template = open(RAGChatBase.prompts_dir / "query.txt").read()
    query_fewshots = open(RAGChatBase.prompts_dir / "query_fewshots.json").read()

    def __init__(
        self,
        *,
        messages: list[ResponseInputItemParam],
        overrides: ChatRequestOverrides,
        searcher: PostgresSearcher,
        openai_chat_client: AsyncOpenAI,
        chat_model: str,
        chat_deployment: Optional[str],  # Not needed for non-Azure OpenAI
    ):
        self.searcher = searcher
        self.chat_params = self.get_chat_params(messages, overrides)
        self.model_for_thoughts = (
            {"model": chat_model, "deployment": chat_deployment} if chat_deployment else {"model": chat_model}
        )
        openai_agents_model = OpenAIResponsesModel(
            model=chat_model if chat_deployment is None else chat_deployment, openai_client=openai_chat_client
        )
        self.search_agent = Agent(
            name="Searcher",
            instructions=self.query_prompt_template,
            tools=[function_tool(self.search_database)],
            tool_use_behavior="stop_on_first_tool",
            model=openai_agents_model,
        )
        self.answer_agent = Agent(
            name="Answerer",
            instructions=self.answer_prompt_template,
            model=openai_agents_model,
            model_settings=ModelSettings(
                temperature=self.chat_params.temperature,
                max_tokens=self.chat_params.response_token_limit,
            ),
        )

    async def search_database(
        self,
        search_query: str,
        price_filter: Optional[Union[PriceFilter, str]] = None,
        brand_filter: Optional[Union[BrandFilter, str]] = None,
    ) -> SearchResults:
        """
        Search PostgreSQL database for relevant products based on user query

        Args:
            search_query: English query string to use for full text search, e.g. 'red shoes'.
            price_filter: Filter search results based on price of the product
            brand_filter: Filter search results based on brand of the product

        Returns:
            List of formatted items that match the search query and filters
        """
        # Only send non-None filters
        filters: list[Filter] = []
        # Some local models (e.g. gemma4 via Ollama) send a placeholder string such as "" or "any" for unused
        # optional object arguments instead of omitting them. Accept str in the schema and treat it as "no filter".
        placeholders = {
            name: value
            for name, value in (("price_filter", price_filter), ("brand_filter", brand_filter))
            if isinstance(value, str)
        }
        if isinstance(price_filter, str):
            price_filter = None
        if isinstance(brand_filter, str):
            brand_filter = None
        if price_filter:
            filters.append(price_filter)
        if brand_filter:
            filters.append(brand_filter)
        # The tool call is a step of its own: it is where the model's arguments meet the database, so a bad
        # argument (validation, filter) or a slow query shows up here and not on the model call.
        async with observability.step("tool", "search_database") as tool_step:
            for name, value in placeholders.items():
                # Handled model quirk: the call is corrected, the span stays OK, the event makes it visible.
                # (the library wants an error category as reason: the model sent a malformed tool argument)
                observability.record_fallback(f"{name}={value!r}", f"{name}=none", "tool_schema_error")
            tool_step.set_tool(
                "search_database",
                arguments={
                    "search_query": search_query,
                    "price_filter": price_filter.model_dump() if price_filter else None,
                    "brand_filter": brand_filter.model_dump() if brand_filter else None,
                },
            )
            results = await self.searcher.search_and_embed(
                search_query,
                top=self.chat_params.top,
                enable_vector_search=self.chat_params.enable_vector_search,
                enable_text_search=self.chat_params.enable_text_search,
                filters=filters,
            )
            items = [ItemPublic.model_validate(item.to_dict()) for item in results]
            tool_step.set_tool(result=[{"id": item.id, "name": item.name, "price": item.price} for item in items])
        return SearchResults(query=search_query, items=items, filters=filters)

    async def prepare_context(self) -> tuple[list[ItemPublic], list[ThoughtStep]]:
        few_shots: list[ResponseInputItemParam] = json.loads(self.query_fewshots)
        user_query = f"Find search results for user query: {self.chat_params.original_user_query}"
        new_user_message = EasyInputMessageParam(role="user", content=user_query)
        all_messages = few_shots + self.chat_params.past_messages + [new_user_message]

        # Query rewrite: one model call that turns the chat into search arguments by calling search_database.
        # The LLM span (from the OpenAI instrumentor) and the tool step are children of this agent step.
        async with observability.step(
            "agent", self.search_agent.name, attributes={"app.rag.stage": "query_rewrite"}
        ) as agent_step:
            agent_step.set_input(self.chat_params.original_user_query)
            run_results = await Runner.run(self.search_agent, input=all_messages)
            most_recent_response = run_results.new_items[-1]
            if isinstance(most_recent_response, ToolCallOutputItem):
                search_results = most_recent_response.output
            else:
                error = ValueError("Error retrieving search results, model did not call tool properly")
                agent_step.record_error("tool_schema_error", error)
                raise error
            agent_step.set_output(search_results.query)

        thoughts = [
            ThoughtStep(
                title="Prompt to generate search arguments",
                description=[{"role": "system", "content": self.query_prompt_template}]
                + ItemHelpers.input_to_new_input_list(run_results.input),
                props=self.model_for_thoughts,
            ),
            ThoughtStep(
                title="Search using generated search arguments",
                description=search_results.query,
                props={
                    "top": self.chat_params.top,
                    "vector_search": self.chat_params.enable_vector_search,
                    "text_search": self.chat_params.enable_text_search,
                    "filters": search_results.filters,
                },
            ),
            ThoughtStep(
                title="Search results",
                description=search_results.items,
            ),
        ]
        return search_results.items, thoughts

    async def answer(
        self,
        items: list[ItemPublic],
        earlier_thoughts: list[ThoughtStep],
    ) -> RetrievalResponse:
        async with observability.step(
            "agent", self.answer_agent.name, attributes={"app.rag.stage": "answer_generation"}
        ) as agent_step:
            agent_step.set_input(self.chat_params.original_user_query)
            run_results = await Runner.run(
                self.answer_agent,
                input=self.chat_params.past_messages
                + [{"content": self.prepare_rag_request(self.chat_params.original_user_query, items), "role": "user"}],
            )
            agent_step.set_output(str(run_results.final_output))

        return RetrievalResponse(
            output_text=str(run_results.final_output),
            context=RAGContext(
                data_points={item.id: item for item in items},
                thoughts=earlier_thoughts
                + [
                    ThoughtStep(
                        title="Prompt to generate answer",
                        description=[{"role": "system", "content": self.answer_prompt_template}]
                        + ItemHelpers.input_to_new_input_list(run_results.input),
                        props=self.model_for_thoughts,
                    ),
                ],
            ),
        )

    @observability.step("agent", "Answerer", attributes={"app.rag.stage": "answer_generation"})
    async def answer_stream(
        self,
        items: list[ItemPublic],
        earlier_thoughts: list[ThoughtStep],
    ) -> AsyncGenerator[RetrievalResponseDelta, None]:
        observability.current_step().set_input(self.chat_params.original_user_query)
        run_results = Runner.run_streamed(
            self.answer_agent,
            input=self.chat_params.past_messages
            + [{"content": self.prepare_rag_request(self.chat_params.original_user_query, items), "role": "user"}],  # noqa
        )

        yield RetrievalResponseDelta(
            type="response.context",
            context=RAGContext(
                data_points={item.id: item for item in items},
                thoughts=earlier_thoughts
                + [
                    ThoughtStep(
                        title="Prompt to generate answer",
                        description=[{"role": "system", "content": self.answer_prompt_template}]
                        + ItemHelpers.input_to_new_input_list(run_results.input),
                        props=self.model_for_thoughts,
                    ),
                ],
            ),
        )

        answer: list[str] = []
        async for event in run_results.stream_events():
            if isinstance(event, RawResponsesStreamEvent) and isinstance(event.data, ResponseTextDeltaEvent):
                answer.append(str(event.data.delta))
                yield RetrievalResponseDelta(type="response.output_text.delta", delta=str(event.data.delta))
        observability.current_step().set_output("".join(answer))
        return
