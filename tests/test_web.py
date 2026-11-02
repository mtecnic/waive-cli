"""The built-in web tools.

Hermetic: every test drives the real tool through a stubbed httpx transport, so the
parsing, the error paths and the untrusted-data boundary are all exercised without a
network. The live endpoint is checked separately under -m live.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from ramp.config.schema import WebConfig
from ramp.error.types import ToolError
from ramp.tool.base import ToolContext
from ramp.tool.builtin import web
from ramp.tool.builtin.web import FetchInput, SearchInput, WebFetchTool, WebSearchTool

SEARCH_PAYLOAD = {
    "results": [
        {
            "title": "Python 3.14.7",
            "url": "https://python.org/downloads/release/python-3147",
            "snippet": "Release date: Aug 2026",
            "domain": "python.org",
            "crawl_date": "2026-08-14",
            "score": 12.3,
            "_authmult": 1.7,
        }
    ],
    "ms": 11.2,
}


def context(**overrides: object) -> ToolContext:
    from pathlib import Path

    from ramp.config.schema import PermissionConfig
    from ramp.permission.manager import PermissionManager

    return ToolContext(
        session_id="s",
        workdir=Path("/tmp"),
        permission=PermissionManager(PermissionConfig()),
        # These tests are about the service; the question of whether to use it at all
        # is `TestTheFirstQueryAsks`'s, so consent is given unless a test says otherwise.
        web=WebConfig(**{"consent": "allow", **overrides}),  # type: ignore[arg-type]
    )


def stub(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.Request]:  # type: ignore[no-untyped-def]
    """Route the tool's client at a mock transport, capturing what it sent."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    original = httpx.AsyncClient

    def patched(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(record)
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(web.httpx, "AsyncClient", patched)
    return seen


class TestSearch:
    async def test_results_are_rendered_for_a_reader(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))

        result = await WebSearchTool().run(SearchInput(query="python release"), context())

        assert "Python 3.14.7" in result.content
        assert "https://python.org/downloads/release/python-3147" in result.content
        assert "python.org" in result.content
        assert result.metadata == {"query": "python release", "results": 1}

    async def test_internal_scoring_fields_are_not_shown(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """`score` and `_authmult` are ranking internals; they are noise to the model."""
        stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))

        result = await WebSearchTool().run(SearchInput(query="q"), context())
        assert "_authmult" not in result.content
        assert "12.3" not in result.content

    async def test_the_query_and_recency_reach_the_service(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        seen = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))

        await WebSearchTool().run(
            SearchInput(query="election results", recency="fresh"), context()
        )
        assert seen[0].url.params["q"] == "election results"
        assert seen[0].url.params["recency"] == "fresh"

    async def test_count_is_capped_at_the_documented_maximum(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The service caps at 30; asking for 500 should not be sent verbatim."""
        seen = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))

        await WebSearchTool().run(SearchInput(query="q", count=500), context())
        assert int(seen[0].url.params["n"]) == 30

    async def test_a_descriptive_user_agent_is_sent(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The service asks for one, and an anonymous agent gets rate-limited harder."""
        seen = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))

        await WebSearchTool().run(SearchInput(query="q"), context())
        assert seen[0].headers["User-Agent"].startswith("ramp/")

    async def test_no_results_is_not_an_error(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        stub(monkeypatch, lambda r: httpx.Response(200, json={"results": []}))

        result = await WebSearchTool().run(SearchInput(query="zzz"), context())
        assert not result.is_error
        assert "no results" in result.content

    async def test_an_empty_query_is_refused(self) -> None:
        with pytest.raises(ToolError):
            await WebSearchTool().run(SearchInput(query="   "), context())


class TestFetch:
    def _page(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"url": "https://example.com/a", "found": True, "content": "page text"}
        )

    async def test_content_is_wrapped_in_a_data_boundary(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A crawled page can carry instructions aimed at whoever reads it. The prompt
        says tool output is data; this makes the edge of that data explicit."""
        stub(monkeypatch, self._page)

        result = await WebFetchTool().run(
            FetchInput(url="https://example.com/a"), context()
        )
        assert result.content.startswith('<web_page url="https://example.com/a">')
        assert result.content.rstrip().endswith("</web_page>")
        assert "page text" in result.content

    async def test_an_unindexed_url_says_what_to_do_instead(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        stub(monkeypatch, lambda r: httpx.Response(200, json={"found": False}))

        with pytest.raises(ToolError) as caught:
            await WebFetchTool().run(FetchInput(url="https://example.com/x"), context())
        assert "web_search" in str(caught.value)

    async def test_a_non_url_is_refused_before_any_request(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        seen = stub(monkeypatch, self._page)

        with pytest.raises(ToolError):
            await WebFetchTool().run(FetchInput(url="not a url"), context())
        assert seen == []

    async def test_spill_honours_max_result_chars(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """web_fetch called should_spill() with the 32k default and ignored the config."""
        from ramp.file.output_store import OutputStore

        stub(
            monkeypatch,
            lambda r: httpx.Response(
                200, json={"found": True, "content": "x" * 500}
            ),
        )
        ctx = context()
        ctx.max_result_chars = 100
        ctx.output_store = OutputStore(tmp_path / "out")
        result = await WebFetchTool().run(FetchInput(url="https://example.com/a"), ctx)
        # 500 chars is under SPILL_THRESHOLD, so a spill here means the live
        # ceiling was used. The preview keeps a 6k+2k sample, so it can be
        # longer than the body; the file is the proof nothing was lost.
        assert "read_file" in result.content
        spilled = list((tmp_path / "out").glob("*.txt"))
        assert len(spilled) == 1
        assert "x" * 500 in spilled[0].read_text()


class TestServiceFailures:
    async def test_rate_limiting_backs_off_once_then_reports(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Retrying forever against a 429 is how an integration gets blocked."""
        seen = stub(
            monkeypatch,
            lambda r: httpx.Response(429, headers={"Retry-After": "0"}),
        )

        with pytest.raises(ToolError) as caught:
            await WebSearchTool().run(SearchInput(query="q"), context())
        assert len(seen) == 2, "one retry, not a loop"
        assert "rate limited" in str(caught.value)

    async def test_a_transient_failure_then_success_is_recovered(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json=SEARCH_PAYLOAD)

        stub(monkeypatch, handler)
        result = await WebSearchTool().run(SearchInput(query="q"), context())
        assert "Python 3.14.7" in result.content

    async def test_a_server_error_is_reported_not_swallowed(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        stub(monkeypatch, lambda r: httpx.Response(503))

        with pytest.raises(ToolError) as caught:
            await WebSearchTool().run(SearchInput(query="q"), context())
        assert "503" in str(caught.value)

    async def test_a_non_json_body_is_reported_clearly(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A proxy or captive portal returning HTML should not look like a parse bug."""
        stub(monkeypatch, lambda r: httpx.Response(200, text="<html>nope</html>"))

        with pytest.raises(ToolError) as caught:
            await WebSearchTool().run(SearchInput(query="q"), context())
        assert "JSON" in str(caught.value)

    async def test_an_unreachable_host_names_the_endpoint(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route to host")

        stub(monkeypatch, boom)
        with pytest.raises(ToolError) as caught:
            await WebSearchTool().run(SearchInput(query="q"), context())
        assert "waive.online" in str(caught.value)

    async def test_disabling_web_access_stops_it_reaching_the_network(
        self, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        seen = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))

        with pytest.raises(ToolError) as caught:
            await WebSearchTool().run(SearchInput(query="q"), context(enabled=False))
        assert seen == [], "the config gate must be checked before any request"
        assert "disabled" in str(caught.value)


class TestAvailability:
    """The reason this is a builtin at all: the same backend reached over MCP is
    `mutates=True` with the `bash` action, so it is withheld in plan mode and prompts
    like a shell command."""

    def test_the_web_tools_are_read_only(self) -> None:
        assert WebSearchTool.mutates is False
        assert WebFetchTool.mutates is False

    def test_they_use_the_network_action(self) -> None:
        """Already in the presets: ask under safe, automatic under dev and auto."""
        from ramp.config.preset import preset_policy

        assert WebSearchTool.permission_action == "network"
        assert preset_policy("safe", "network") == "ask"
        assert preset_policy("dev", "network") == "auto"

    def test_they_survive_plan_mode(self) -> None:
        from ramp.tool.registry import default_registry

        registry = default_registry()
        available = {t.name for t in registry.available(context_with_read_only())}
        assert {"web_search", "web_fetch"} <= available

    def test_the_web_pack_is_on_by_default(self) -> None:
        from ramp.tool.packs import PACKS

        assert "web" in PACKS["core"], "web search should be default-on, not opt-in"

    def test_enabled_false_hides_them_from_the_schema(self) -> None:
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        names = {t.name for t in registry.available(context(enabled=False))}
        assert "web_search" not in names
        assert "web_fetch" not in names
        assert "read_file" in names

    def test_consent_deny_hides_them_from_the_schema(self) -> None:
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        names = {t.name for t in registry.available(context(consent="deny"))}
        assert "web_search" not in names
        assert "web_fetch" not in names

    def test_unset_consent_still_offers_them(self) -> None:
        """The first call has to be able to ask."""
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        names = {t.name for t in registry.available(context(consent=None))}
        assert {"web_search", "web_fetch"} <= names

    def test_no_context_fails_open(self) -> None:
        """A schema preview must not drop the tools because nobody handed it a config."""
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        names = {t.name for t in registry.available()}
        assert {"web_search", "web_fetch"} <= names


def context_with_read_only() -> ToolContext:
    ctx = context()
    ctx.read_only = True
    return ctx


@pytest.mark.live
class TestLiveEndpoint:
    async def test_the_real_service_answers(self) -> None:
        result = await WebSearchTool().run(
            SearchInput(query="python programming language", count=3), context()
        )
        assert result.metadata["results"] > 0
        assert "http" in result.content


class TestHonestRouting:
    """A miss names the working path instead of erroring opaquely.

    Measured: web_fetch failed 43% of its real calls (6/14), and a bundled skill
    exists that succeeds at exactly what those calls wanted. The narrow-waist answer
    is not a scraping engine in the builtin — it is the builtin telling the model
    where the general fetch lives.
    """

    async def test_a_fetch_miss_names_the_skill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from ramp.error.types import ToolError
        from ramp.tool.builtin.web import WebFetchTool

        stub(monkeypatch, lambda request: httpx.Response(200, json={"found": False}))
        tool = WebFetchTool()
        with pytest.raises(ToolError) as caught:
            await tool.run(
                tool.input_model(url="https://example.org/never-indexed"), context()
            )
        assert "web-fetch" in str(caught.value)
        assert "skill" in str(caught.value)

    async def test_an_empty_search_names_the_skill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from ramp.tool.builtin.web import WebSearchTool

        stub(
            monkeypatch,
            lambda request: httpx.Response(200, json={"results": [], "ms": 1.0}),
        )
        tool = WebSearchTool()
        result = await tool.run(tool.input_model(query="anything"), context())
        assert "[no results" in result.content
        assert "web-search" in result.content


class TestTheFirstQueryAsks:
    """The shipped backend is a third party, and ramp says nothing leaves the building.
    The first query asks, naming the host; "Always this" saves the answer."""

    @staticmethod
    def asking(answer: bool, remember: bool, **web: object):  # type: ignore[no-untyped-def]
        from pathlib import Path

        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager, RecordingHandler

        handler = RecordingHandler(answer=answer, remember=remember)
        manager = PermissionManager(PermissionConfig(mode="dev"), handler=handler)
        ctx = ToolContext(session_id="s", workdir=Path("/tmp"), permission=manager, web=WebConfig(**web))  # type: ignore[arg-type]
        return ctx, handler

    async def test_interactive_auto_mode_does_not_ask_and_saves_nothing(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """AUTO is "never ask". The user's own report: it asked anyway."""
        monkeypatch.setenv("RAMP_HOME", str(tmp_path))
        sent = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))
        ctx, handler = self.asking(True, False)
        ctx.permission.mode = "auto"
        await WebSearchTool().run(SearchInput(query="ramp"), ctx)
        assert handler.seen == [] and len(sent) == 1
        assert not (tmp_path / "config.yaml").exists(), "AUTO consents for the session only"

    async def test_dev_mode_asks_once_and_names_the_host(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setenv("RAMP_HOME", str(tmp_path))
        stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))
        ctx, handler = self.asking(True, False)
        await WebSearchTool().run(SearchInput(query="ramp"), ctx)
        await WebSearchTool().run(SearchInput(query="again"), ctx)
        assert len(handler.seen) == 1, "allow once holds for the session"
        assert "waive.online" in (handler.seen[0].detail or "")
        assert not (tmp_path / "config.yaml").exists(), "once is not saved"

    async def test_always_is_saved_to_the_users_config(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
        import yaml

        monkeypatch.setenv("RAMP_HOME", str(tmp_path))
        stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))
        ctx, _ = self.asking(True, True)
        await WebSearchTool().run(SearchInput(query="ramp"), ctx)
        assert yaml.safe_load((tmp_path / "config.yaml").read_text())["web"]["consent"] == "allow"

    async def test_no_sends_nothing_and_says_how_to_allow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))
        ctx, handler = self.asking(False, False)
        for _ in range(2):
            with pytest.raises(ToolError) as refused:
                await WebSearchTool().run(SearchInput(query="secret project name"), ctx)
        assert sent == [] and len(handler.seen) == 1
        assert "consent: allow" in refused.value.detail

    async def test_unattended_it_refuses_rather_than_sends(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pathlib import Path

        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager

        sent = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))
        manager = PermissionManager(PermissionConfig(mode="auto"), non_interactive=True)
        ctx = ToolContext(session_id="s", workdir=Path("/tmp"), permission=manager, web=WebConfig())
        with pytest.raises(ToolError):
            await WebSearchTool().run(SearchInput(query="x"), ctx)
        assert sent == []

    async def test_your_own_instance_never_asks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))
        ctx, handler = self.asking(False, False, url="http://sorted.lan:8000")
        await WebSearchTool().run(SearchInput(query="x"), ctx)
        assert handler.seen == [] and len(sent) == 1

    async def test_a_saved_deny_refuses_without_asking(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent = stub(monkeypatch, lambda r: httpx.Response(200, json=SEARCH_PAYLOAD))
        ctx, handler = self.asking(True, False, consent="deny")
        with pytest.raises(ToolError):
            await WebSearchTool().run(SearchInput(query="x"), ctx)
        assert handler.seen == [] and sent == []
