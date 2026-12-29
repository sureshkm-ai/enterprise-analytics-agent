"""Exercise the actual offline workbench dispatch and streaming result envelopes."""

import json
import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import boto3
import pytest
from conftest import write_snapshot

from enterprise_analytics_agent.data import DataRow
from enterprise_analytics_agent.metric_cache import MetricCacheSettings, MetricResultCache
from enterprise_analytics_agent.ui import __main__ as ui_main
from enterprise_analytics_agent.ui import local
from enterprise_analytics_agent.ui.server import Workbench


@pytest.fixture
def cached_workbench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot_rows: dict[str, list[DataRow]]
) -> Workbench:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("The offline cache demonstration must not create an AWS session")

    monkeypatch.setattr(boto3, "Session", forbidden)
    rows = {
        table: [("retail_demo", *row[1:]) if row[0] == "t1" else row for row in values]
        for table, values in snapshot_rows.items()
    }

    def generate(directory: Path, *, seed: int) -> None:
        write_snapshot(directory, rows)

    monkeypatch.setattr(local, "generate_retail_data", generate)
    return Workbench(
        tmp_path / "sample",
        metric_cache=MetricResultCache(MetricCacheSettings(enabled=True)),
    )


def test_repeated_offline_question_reuses_validated_values(cached_workbench: Workbench) -> None:
    question = "Show net_revenue for January 2025 by region."
    first = cached_workbench.ask({"request_id": str(uuid4()), "question": question})
    second = cached_workbench.ask({"request_id": str(uuid4()), "question": question})
    assert [(row.dimensions, row.value) for row in second.response.results[0].rows] == [
        ({"region": "North"}, Decimal("19.50")),
        ({"region": "South"}, Decimal("13.00")),
    ]
    assert first.response.results == second.response.results
    assert first.response.diagnostics.metric_cache[0]["status"] == "miss"
    hit = second.response.diagnostics.metric_cache[0]
    assert hit["status"] == "hit" and hit["age_seconds"] is not None
    assert hit["data_version"] == local.LOCAL_DATASET
    assert hit["source_provenance"] == ()
    assert second.response.diagnostics.model_calls == 0
    assert second.response.diagnostics.athena == ()
    second.response.results[0].rows[0].dimensions["region"] = "changed"
    third = cached_workbench.local.ask(question)
    assert third.response.results[0].rows[0].dimensions == {"region": "North"}


@pytest.mark.parametrize("group_by", ["", " by region"])
def test_empty_and_nullable_results_survive_ui_serialization(
    cached_workbench: Workbench, group_by: str
) -> None:
    question = f"Show average_order_value for January 2024{group_by}."
    first = cached_workbench.local.ask(question)
    second = cached_workbench.local.ask(question)
    assert first.response.status == second.response.status == "answer"
    assert second.response.diagnostics.metric_cache[0]["status"] == "hit"
    result = second.response.results[0].model_dump(mode="json")
    assert result["rows"] == (
        [] if group_by else [{"api_version": "v2", "dimensions": {}, "value": None}]
    )


def test_yesterday_is_resolved_before_offline_cache_lookup(
    cached_workbench: Workbench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local, "REFERENCE_DATE", date(2025, 1, 2))
    first = cached_workbench.local.ask("Show net_revenue for yesterday.")
    monkeypatch.setattr(local, "REFERENCE_DATE", date(2025, 1, 3))
    second = cached_workbench.local.ask("Show net_revenue for yesterday.")
    assert first.response.results[0].rows[0].value == Decimal("19.50")
    assert second.response.results[0].rows[0].value == Decimal("13.00")
    assert first.response.results[0].time_range != second.response.results[0].time_range
    assert second.response.diagnostics.metric_cache[0]["status"] == "miss"


def test_clarification_and_discovery_never_use_metric_cache(cached_workbench: Workbench) -> None:
    for question in ("Show revenue.", "List available metrics.", "Describe net_revenue."):
        result = cached_workbench.local.ask(question)
        assert result.response.diagnostics.metric_cache == ()


def test_cache_hit_keeps_streamed_result_and_single_dispatch(cached_workbench: Workbench) -> None:
    question = "Show net_revenue for January 2025 by region."
    cached_workbench.local.ask(question)
    events = list(cached_workbench.ask_stream({"request_id": str(uuid4()), "question": question}))
    assert events[0]["type"] == "status"
    results = [event["result"] for event in events if event["type"] == "result"]
    assert len(results) == 1
    result = results[0]
    assert isinstance(result, dict)
    assert "19.50" in str(result["display_answer"])
    response = result["response"]
    assert isinstance(response, dict)
    diagnostics = response["diagnostics"]
    assert isinstance(diagnostics, dict)
    assert diagnostics["model_calls"] == 0 and diagnostics["athena"] == []
    assert isinstance(diagnostics["metric_cache"], list)
    assert diagnostics["metric_cache"][0]["status"] == "hit"


def test_cache_disabled_is_default(cached_workbench: Workbench) -> None:
    cached_workbench.local.metric_cache = MetricResultCache(MetricCacheSettings())
    first = cached_workbench.local.ask("Show net_revenue for January 2025.")
    second = cached_workbench.local.ask("Show net_revenue for January 2025.")
    assert first.response.results == second.response.results
    assert first.response.diagnostics.metric_cache[0]["status"] == "disabled"
    assert second.response.diagnostics.metric_cache[0]["status"] == "disabled"
    state = cached_workbench.state()["local"]
    assert isinstance(state, dict)
    assert state["metric_cache_enabled"] is False


def test_cli_explicit_cache_configuration(
    cached_workbench: Workbench, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed: list[MetricCacheSettings] = []

    class Server:
        server_address = ("127.0.0.1", 8517)

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            pass

    def make_server(app: Workbench, port: int) -> Server:
        assert app.local.metric_cache is not None
        observed.append(app.local.metric_cache.settings)
        assert app.live is None and app.local_agent is None
        assert port == 8517
        return Server()

    monkeypatch.setattr(ui_main, "make_server", make_server)
    monkeypatch.setattr(
        "sys.argv",
        [
            "analytics-ui",
            "--port",
            "8517",
            "--metric-cache",
            "--metric-cache-ttl",
            "120",
            "--metric-cache-capacity",
            "7",
        ],
    )
    assert ui_main.main() == 0
    assert observed == [MetricCacheSettings(enabled=True, ttl_seconds=120, capacity=7)]


@pytest.mark.parametrize(
    "flag,value", [("--metric-cache-ttl", "nan"), ("--metric-cache-capacity", "0")]
)
def test_cli_rejects_invalid_cache_settings(
    monkeypatch: pytest.MonkeyPatch, flag: str, value: str
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Invalid configuration must fail before starting a server")

    monkeypatch.setattr(ui_main, "make_server", forbidden)
    monkeypatch.setattr("sys.argv", ["analytics-ui", "--metric-cache", flag, value])
    assert ui_main.main() == 1


def test_browser_renders_cache_indicator_without_altering_values(
    cached_workbench: Workbench,
) -> None:
    question = "Show net_revenue for January 2025 by region."
    cached_workbench.local.ask(question)
    result = cached_workbench.ask({"request_id": str(uuid4()), "question": question})
    node = shutil.which("node")
    assert node is not None, "Node.js is required for offline browser-script verification."
    harness = r"""
const fs = require("fs"), vm = require("vm"), nodes = new Map(), calls = [];
class Node {
  constructor() { this.textContent=""; this.children=[]; this.classList={toggle(){}, add(){}}; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children=items; }
  addEventListener() {}
  setAttribute() {}
}
const get = id => { if (!nodes.has(id)) nodes.set(id, new Node()); return nodes.get(id); };
const context = vm.createContext({
  document:{getElementById:get, querySelectorAll:()=>[], createElement:()=>new Node()},
  fetch:(...args)=>{ calls.push(args[0]); return new Promise(()=>{}); },
  location:{search:""}, URLSearchParams, console
});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
context.result=JSON.parse(process.argv[2]);
context.output=new Node();
vm.runInContext(`
  state={metrics:[],model_options:[]}; renderResult(output,result,"Repeated question");
`, context);
const text = node => [node.textContent, ...node.children.map(text)].join(" ");
console.log(JSON.stringify({text:text(context.output),calls}));
"""
    script = Path(__file__).parents[1] / "src/enterprise_analytics_agent/ui/assets/app.js"
    completed = subprocess.run(
        [node, "-e", harness, str(script), result.model_dump_json()],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    rendered = json.loads(completed.stdout)
    assert "cache hit" in rendered["text"] and "s old" in rendered["text"]
    assert "19.50" in rendered["text"] and "13.00" in rendered["text"]
    assert rendered["calls"] == ["/api/state"]
