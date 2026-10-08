"""The staged scan: real sockets for stage 1, recorded bytes for stage 2.

Stage 1 is tested against sockets this test opens itself rather than a mock, because the
thing being asserted *is* whether a TCP handshake completes -- a fake that answers "yes,
open" would be testing the code's opinion of itself. `asyncio.start_server` on port 0
gives a genuinely listening port and a genuinely closed one, hermetically.

Stage 2 keeps the house rule: `httpx.MockTransport` injected through the `client=` kwarg,
below the parser, never above it.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import httpx
import pytest

from ramp.config.schema import DiscoveryConfig
from ramp.provider.cache import DiscoveryResult
from ramp.provider.discovery import AutoDiscovery, tcp_probe

pytestmark = pytest.mark.asyncio


def models_payload(context: int = 262144, model: str = "/app/models/big") -> dict:
    return {
        "object": "list",
        "data": [
            {
                "id": model,
                "object": "model",
                "owned_by": "vllm",
                "max_model_len": context,
            }
        ],
    }


@contextlib.asynccontextmanager
async def listening():
    """A real listening socket, and a port that is genuinely closed."""

    async def ignore(reader, writer):  # type: ignore[no-untyped-def]
        writer.close()

    server = await asyncio.start_server(ignore, "127.0.0.1", 0)
    open_port = server.sockets[0].getsockname()[1]

    # Bind and release to obtain a port nothing is listening on. Reusing an
    # ephemeral port immediately is safe here: nothing else in the test binds.
    spare = await asyncio.start_server(ignore, "127.0.0.1", 0)
    closed_port = spare.sockets[0].getsockname()[1]
    spare.close()
    await spare.wait_closed()

    try:
        yield open_port, closed_port
    finally:
        server.close()
        await server.wait_closed()


class TestTcpProbe:
    async def test_an_open_port_reports_how_long_the_handshake_took(self) -> None:
        async with listening() as (open_port, _):
            elapsed = await tcp_probe("127.0.0.1", open_port)

        assert elapsed is not None
        assert elapsed >= 0.0

    async def test_a_closed_port_is_none_not_an_exception(self) -> None:
        async with listening() as (_, closed_port):
            assert await tcp_probe("127.0.0.1", closed_port) is None

    async def test_an_unroutable_address_times_out_within_its_budget(self) -> None:
        """The bound is what keeps a 254-host sweep under a second."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        # RFC 5737 TEST-NET-1: guaranteed not to route anywhere.
        assert await tcp_probe("192.0.2.1", 8000, timeout=0.2) is None
        assert loop.time() - started < 1.0


class TestStagedScan:
    async def test_only_ports_that_completed_a_handshake_are_asked_for_models(
        self, tmp_path: Path
    ) -> None:
        """The whole point of staging: a dead port never costs an HTTP round-trip."""
        asked: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":  # the capacity read after it is not a probe
                asked.append(request.url.port or 0)
            return httpx.Response(200, json=models_payload())

        async with listening() as (open_port, closed_port):
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
            report = await discovery.scan(
                hosts=["127.0.0.1"], ports=[open_port, closed_port], prescan=True
            )
            await client.aclose()

        assert asked == [open_port]
        assert len(report) == 1
        assert report.endpoints[0].address == f"http://127.0.0.1:{open_port}"

    async def test_the_connect_time_survives_into_the_result(self, tmp_path: Path) -> None:
        """`latency_ms` times a model-list transfer; only `connect_ms` is about the host."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=models_payload())

        async with listening() as (open_port, _):
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
            report = await discovery.scan(hosts=["127.0.0.1"], ports=[open_port], prescan=True)
            await client.aclose()

        assert report.endpoints[0].connect_ms is not None

    async def test_an_endpoint_that_wants_credentials_is_reported_not_discarded(
        self, tmp_path: Path
    ) -> None:
        """Requiring a 200 turns a running vLLM with --api-key into "nothing there"."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "unauthorized"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        report = await discovery.scan(
            hosts=["10.0.0.1"], ports=[8000], prescan=False, healthy_only=False
        )
        await client.aclose()

        assert len(report) == 1
        assert report.endpoints[0].auth_required is True
        assert report.healthy == []

    async def test_a_server_with_no_models_is_not_an_endpoint(self, tmp_path: Path) -> None:
        """`{"data": []}` is truthy. A dashboard answering JSON on every path is not vLLM."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"object": "list", "data": []})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        report = await discovery.scan(hosts=["10.0.0.1"], ports=[8000], prescan=False)
        await client.aclose()

        assert report.healthy == []

    async def test_a_200_that_is_not_json_does_not_take_the_scan_down(
        self, tmp_path: Path
    ) -> None:
        """Found by scanning a real network: a host answers 200 with HTML.

        `response.json()` raises JSONDecodeError, which is a ValueError -- so it passed
        through every httpx.HTTPError and LLMError handler between the parser and the
        top of the scan and killed the whole run.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html><body>router admin</body></html>")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        report = await discovery.scan(
            hosts=["10.0.0.1"], ports=[8000], prescan=False, healthy_only=False
        )
        await client.aclose()

        assert report.healthy == []

    async def test_the_report_says_how_much_was_looked_at(self, tmp_path: Path) -> None:
        """"Nothing found" over one host and over 254 print the same empty result."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=models_payload())

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        report = await discovery.scan(
            hosts=["10.0.0.1", "10.0.0.2"], ports=[8000, 8001], prescan=False
        )
        await client.aclose()

        assert report.hosts_probed == 2
        assert report.ports_probed == 2
        assert len(report) == 4

    async def test_progress_is_reported_per_stage(self, tmp_path: Path) -> None:
        """Stages are counted separately because their per-item costs differ by 20x."""
        seen: list[tuple[str, int, int]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=models_payload())

        async with listening() as (open_port, closed_port):
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
            await discovery.scan(
                hosts=["127.0.0.1"],
                ports=[open_port, closed_port],
                prescan=True,
                progress=lambda stage, done, total: seen.append((stage, done, total)),
            )
            await client.aclose()

        stages = {stage for stage, _, _ in seen}
        assert stages == {"tcp", "http"}
        assert ("tcp", 2, 2) in seen
        assert ("http", 1, 1) in seen


class TestBench:
    async def test_a_timed_completion_becomes_tokens_per_second(self, tmp_path: Path) -> None:
        """Context is advertised; decode speed is not. Ranking needs the second one."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "one two"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 16, "total_tokens": 28},
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        result = DiscoveryResult(
            address="http://10.0.0.1:8000",
            healthy=True,
            models=list(await _one_model()),
        )
        await discovery.bench([result])
        await client.aclose()

        assert result.tokens_per_sec["/app/models/big"] > 0

    async def test_thinking_is_disabled_for_the_bench(self, tmp_path: Path) -> None:
        """A reasoning model asked for 16 tokens spends all 16 reasoning and returns
        nothing -- which would time the wrong thing entirely. Same trap that made
        compaction return empty summaries."""
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            bodies.append(json.loads(request.content))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "x"}}], "usage": {}}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        result = DiscoveryResult(
            address="http://10.0.0.1:8000", healthy=True, models=list(await _one_model())
        )
        await discovery.bench([result])
        await client.aclose()

        assert bodies[0]["chat_template_kwargs"] == {"enable_thinking": False}

    async def test_a_model_that_refuses_to_bench_is_simply_unranked(
        self, tmp_path: Path
    ) -> None:
        """A scan must not fail because one endpoint will not answer a completion."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="model is loading")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        result = DiscoveryResult(
            address="http://10.0.0.1:8000", healthy=True, models=list(await _one_model())
        )
        await discovery.bench([result])
        await client.aclose()

        assert result.tokens_per_sec == {}

    async def test_prefill_speed_is_recorded_separately(self, tmp_path: Path) -> None:
        """Decode speed cannot predict prefill: measured, the AWQ box decodes in-band
        and prefills 3-4x slower. The bench asks a second, prompt-heavy question."""
        import json as jsonlib

        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(jsonlib.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3000, "completion_tokens": 8},
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        result = DiscoveryResult(
            address="http://10.0.0.1:8000", healthy=True, models=list(await _one_model())
        )
        await discovery.bench([result])
        await client.aclose()

        from ramp.provider.discovery import PREFILL_MAX_TOKENS

        assert result.prefill_tok_per_sec["/app/models/big"] > 0
        assert len(bodies) == 2, "decode bench and prefill bench"
        assert bodies[1]["max_tokens"] == PREFILL_MAX_TOKENS
        assert bodies[1]["chat_template_kwargs"] == {"enable_thinking": False}

    async def test_absent_usage_records_no_prefill_figure(self, tmp_path: Path) -> None:
        """The prompt token count comes from the server or not at all -- a guessed
        count would grade endpoints against different rulers."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "OK"}}], "usage": {}}
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        discovery = AutoDiscovery(tmp_path, DiscoveryConfig(), client=client)
        result = DiscoveryResult(
            address="http://10.0.0.1:8000", healthy=True, models=list(await _one_model())
        )
        await discovery.bench([result])
        await client.aclose()

        assert result.prefill_tok_per_sec == {}


class TestCacheVersioning:
    async def test_a_current_entry_roundtrips_with_prefill(self) -> None:
        from ramp.provider.cache import DiscoveryResult

        result = DiscoveryResult(
            address="http://10.0.0.1:8000",
            healthy=True,
            tokens_per_sec={"m": 80.0},
            prefill_tok_per_sec={"m": 5000.0},
        )
        restored = DiscoveryResult.from_dict(result.to_dict())
        assert restored is not None
        assert restored.prefill_tok_per_sec == {"m": 5000.0}

    async def test_an_old_version_is_discarded_not_migrated(self) -> None:
        """The file's stated policy: a version bump discards; re-probing costs 20ms."""
        from ramp.provider.cache import DiscoveryResult

        payload = DiscoveryResult(address="http://10.0.0.1:8000", healthy=True).to_dict()
        payload["version"] = 2
        assert DiscoveryResult.from_dict(payload) is None


async def _one_model():
    from ramp.provider.endpoint import parse_models_payload

    return parse_models_payload(models_payload())



class TestLocalAddresses:
    @pytest.mark.parametrize(
        ("url", "local"),
        [
            ("http://192.0.2.24:8000", True),
            ("http://10.0.0.5:8080", True),
            ("http://127.0.0.1:8000", True),
            ("http://[::1]:8000", True),
            ("http://[fe80::1]:8000", True),
            ("http://gpu-box:8000", True),
            ("http://gpu-box.local:8000", True),
            ("http://gpu-box.lan", True),
            ("https://openrouter.ai/api", False),
            ("https://api.openai.com", False),
            ("http://8.8.8.8:8000", False),
            ("192.168.1.2:8000", True),
            ("", False),
        ],
    )
    def test_table(self, url: str, local: bool) -> None:
        from ramp.provider.hosts import is_local_address

        assert is_local_address(url) is local
