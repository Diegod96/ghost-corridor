"""Hour-one smokes: DuckDB, pydantic-ai fallbacks, and the health route. Fully offline."""

import duckdb
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry, models
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.main import app

models.ALLOW_MODEL_REQUESTS = False


def _connect() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(
        ":memory:",
        config={
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
            "memory_limit": "384MB",
            "threads": "1",
            "async_threads": "2",
        },
    )


def test_duckdb_offline_parquet_and_gtfs_csv(tmp_path):
    con = _connect()
    assert duckdb.__version__ == "2.0.1"
    settings = "current_setting('autoload_known_extensions'), current_setting('async_threads')"
    assert con.execute(f"SELECT {settings}").fetchone() == (False, 2)

    parquet = tmp_path / "pings.parquet"
    con.execute(
        f"COPY (SELECT range AS i, 'trip_' || range AS trip_id FROM range(1000)) "
        f"TO '{parquet}' (FORMAT parquet, COMPRESSION zstd)"
    )
    assert con.execute(f"SELECT count(*), max(i) FROM '{parquet}'").fetchone() == (1000, 999)

    stops = tmp_path / "stops.txt"
    stops.write_text("stop_id,stop_name,stop_lat,stop_lon\n0042,Broad & Erie,40.009,-75.151\n")
    row = con.execute(
        f"SELECT stop_id, stop_name FROM read_csv('{stops}', header = true, "
        f"types = {{'stop_id': 'VARCHAR'}})"
    ).fetchone()
    assert row == ("0042", "Broad & Erie")


class SmokeBrief(BaseModel):
    summary: str
    citation: str


def _brief_model(citations: list[str]) -> FunctionModel:
    """Each model call returns the next citation from the list via the output tool."""
    calls = iter(citations)

    def respond(_: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        args = {"summary": "Route 23 gap", "citation": next(calls)}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

    return FunctionModel(respond)


def _brief_agent(citations: list[str]) -> Agent[None, SmokeBrief]:
    agent = Agent(_brief_model(citations), output_type=SmokeBrief, retries={"output": 1})

    @agent.output_validator
    def require_stop_citation(brief: SmokeBrief) -> SmokeBrief:
        if not brief.citation.startswith("stop:"):
            raise ModelRetry("invalid citation")
        return brief

    return agent


def test_pydantic_ai_retry_and_error_fallbacks():
    assert models.ALLOW_MODEL_REQUESTS is False

    # (a) invalid first attempt, valid retry
    result = _brief_agent(["bogus", "stop:0042"]).run_sync("brief")
    assert result.output.citation == "stop:0042"

    # (b) twice invalid exhausts output retries
    with pytest.raises(UnexpectedModelBehavior):
        _brief_agent(["bogus", "bogus"]).run_sync("brief")

    # (c) provider 503 surfaces as ModelAPIError
    def outage(_: list[ModelMessage], __: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(503, "smoke-model", body="overloaded")

    with pytest.raises(ModelAPIError) as excinfo:
        Agent(FunctionModel(outage), output_type=SmokeBrief).run_sync("brief")
    assert isinstance(excinfo.value, ModelHTTPError)
    assert excinfo.value.status_code == 503


def test_health_endpoint():
    response = TestClient(app).get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["duckdb_version"] == "2.0.1"
