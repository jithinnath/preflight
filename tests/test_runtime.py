import asyncio

import pytest

from preflight.llm import LLMRequestError
from preflight.models import AnalysisFailure, Requirement
from preflight.runtime import analyze_requirement
from preflight.tools.repository import RepositoryTools


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancellation"])
async def test_analysis_capacity_is_process_wide_and_released(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("LLM_MAX_CONCURRENT_ANALYSES", "2")
    requirement = Requirement(description="Synthetic requirement")
    repository = RepositoryTools(tmp_path)
    entered = asyncio.Queue()
    release = asyncio.Event()
    result = object()

    async def analyze(*args, **kwargs):
        entered.put_nowait(None)
        await release.wait()
        if outcome == "failure":
            raise RuntimeError("Synthetic failure")
        return result

    monkeypatch.setattr("preflight.runtime._analyze", analyze)
    async with asyncio.timeout(5):
        first = asyncio.create_task(analyze_requirement(requirement, repository, 3))
        second = asyncio.create_task(analyze_requirement(requirement, repository, 3))
        try:
            await entered.get()
            await entered.get()
            with pytest.raises(LLMRequestError) as error:
                await analyze_requirement(requirement, repository, 3)
            assert error.value.category is AnalysisFailure.ANALYSIS_BUSY
            assert entered.empty()
            if outcome == "cancellation":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                replacement = asyncio.create_task(analyze_requirement(requirement, repository, 3))
                await entered.get()
                release.set()
                assert await replacement is result
                assert await second is result
            else:
                release.set()
                outcomes = await asyncio.gather(first, second, return_exceptions=True)
                if outcome == "success":
                    assert outcomes == [result, result]
                else:
                    assert all(isinstance(value, RuntimeError) for value in outcomes)
        finally:
            release.set()
            await asyncio.gather(first, second, return_exceptions=True)

        if outcome == "failure":
            with pytest.raises(RuntimeError, match="Synthetic failure"):
                await analyze_requirement(requirement, repository, 3)
        else:
            assert await analyze_requirement(requirement, repository, 3) is result
