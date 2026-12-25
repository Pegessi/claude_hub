"""Unit tests for quota-aware heterogeneous cross-reviewer routing."""

from __future__ import annotations

import pytest

from claude_hub.models import AgentType, ProviderQuota, QuotaLimit, StreamModelOption
from claude_hub.services.cross_reviewer import (
    CrossReviewCandidate,
    canonical_maso_base_model,
    is_candidate_below_reserve,
    is_candidate_quota_exhausted,
    resolve_cross_reviewer_target,
    select_cross_reviewer_candidates,
)

DEFAULT_ARGON_REVIEW_MODEL = "gemini-example_reasoning_high"
DEFAULT_ASTRA_REVIEW_MODEL = "astra-example_reasoning_high"


def _maso_option(model_id: str) -> StreamModelOption:
    return StreamModelOption(
        id=model_id,
        label=model_id,
        provider_model_id=model_id,
    )


def test_is_candidate_quota_exhausted_respects_enforcing_and_freshness() -> None:
    codex_cand = CrossReviewCandidate(provider="codex", effort="high")
    traex_cand = CrossReviewCandidate(provider="traex", effort="high")
    argon_cand = CrossReviewCandidate(
        provider="maso",
        model=DEFAULT_ARGON_REVIEW_MODEL,
    )
    astra_cand = CrossReviewCandidate(
        provider="maso",
        model=DEFAULT_ASTRA_REVIEW_MODEL,
    )

    # Codex over & fresh -> exhausted for both codex and traex
    quota_codex_over = {
        "codex": ProviderQuota(
            provider="codex",
            available=True,
            state="over",
            stale=False,
            limits=[QuotaLimit(scope="5h", label="5-hour limit", state="over", used_percent=100)],
        )
    }
    assert is_candidate_quota_exhausted(codex_cand, quota_codex_over) is True
    assert is_candidate_quota_exhausted(traex_cand, quota_codex_over) is True

    # Stale or near Codex reading -> NOT exhausted
    quota_codex_stale = {
        "codex": ProviderQuota(
            provider="codex",
            available=False,
            state="unavailable",
            stale=True,
            limits=[QuotaLimit(scope="5h", label="5-hour limit", state="over", used_percent=100)],
        )
    }
    assert is_candidate_quota_exhausted(codex_cand, quota_codex_stale) is False

    quota_codex_near = {
        "codex": ProviderQuota(
            provider="codex",
            available=True,
            state="near",
            stale=False,
            limits=[QuotaLimit(scope="5h", label="5-hour limit", state="near", used_percent=88)],
        )
    }
    assert is_candidate_quota_exhausted(codex_cand, quota_codex_near) is False

    # Windowless Enterprise Codex (ent26): within is eligible & above 10% reserve; over is ineligible
    from claude_hub.services.cross_reviewer_quota import (
        is_candidate_below_reserve,
        is_candidate_ineligible,
    )

    quota_codex_ent_within = {
        "codex": ProviderQuota(
            provider="codex",
            available=True,
            state="within",
            stale=False,
            plan="ent26",
            limits=[],
        )
    }
    assert is_candidate_quota_exhausted(codex_cand, quota_codex_ent_within) is False
    assert is_candidate_ineligible(codex_cand, quota_codex_ent_within) is False
    assert (
        is_candidate_below_reserve(codex_cand, quota_codex_ent_within, reserve_percent=10) is False
    )
    assert is_candidate_ineligible(traex_cand, quota_codex_ent_within) is False

    quota_codex_ent_over = {
        "codex": ProviderQuota(
            provider="codex",
            available=True,
            state="over",
            stale=False,
            plan="ent26",
            message="Spend control limit reached.",
            limits=[],
        )
    }
    assert is_candidate_quota_exhausted(codex_cand, quota_codex_ent_over) is True
    assert is_candidate_ineligible(codex_cand, quota_codex_ent_over) is True
    assert is_candidate_below_reserve(codex_cand, quota_codex_ent_over, reserve_percent=10) is True
    assert is_candidate_ineligible(traex_cand, quota_codex_ent_over) is True

    # MASO enforcing=True with Argon over and Astra within
    quota_maso_enforcing = {
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="over",
            stale=False,
            enforcing=True,
            limits=[
                QuotaLimit(
                    scope="example-model-975db9c77ece",
                    label="gemini-example",
                    state="over",
                    used_percent=100,
                ),
                QuotaLimit(
                    scope="example-model-f63d43301f82",
                    label="astra-example",
                    state="within",
                    used_percent=25,
                ),
            ],
        )
    }
    assert is_candidate_quota_exhausted(argon_cand, quota_maso_enforcing) is True
    assert is_candidate_quota_exhausted(astra_cand, quota_maso_enforcing) is False

    # MASO enforcing=False -> never treated as exhausted even if limit says over
    quota_maso_advisory = {
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="over",
            stale=False,
            enforcing=False,
            limits=[
                QuotaLimit(
                    scope="example-model-975db9c77ece",
                    label="gemini-example",
                    state="over",
                    used_percent=100,
                )
            ],
        )
    }
    assert is_candidate_quota_exhausted(argon_cand, quota_maso_advisory) is False


def test_maso_distinct_endpoints_in_same_family_do_not_false_exhaust() -> None:
    assert canonical_maso_base_model("seed-other-reasoning-high") == "seed-other"
    assert canonical_maso_base_model("seed-example-reasoning-high") == "seed-example"
    assert canonical_maso_base_model("gemini-example_reasoning_high") == "gemini-example"
    assert canonical_maso_base_model("astra-example_reasoning_xhigh") == "astra-example"

    quota_seed_nightly_over = {
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="over",
            stale=False,
            enforcing=True,
            limits=[
                QuotaLimit(
                    scope="ep-seed-example",
                    label="seed-example",
                    state="over",
                    used_percent=100,
                ),
                QuotaLimit(
                    scope="ep-seed-other",
                    label="seed-other",
                    state="within",
                    used_percent=20,
                ),
            ],
        )
    }
    seed_stable_cand = CrossReviewCandidate(
        provider="maso",
        model="seed-other-reasoning-high",
    )
    seed_nightly_cand = CrossReviewCandidate(
        provider="maso",
        model="seed-example-reasoning-high",
    )
    assert is_candidate_quota_exhausted(seed_nightly_cand, quota_seed_nightly_over) is True
    assert is_candidate_quota_exhausted(seed_stable_cand, quota_seed_nightly_over) is False


def test_select_cross_reviewer_candidates_filters_quota_and_keeps_same_model_clean_subagent_tail() -> (
    None
):
    # 1. Implicit MASO default model (MASO_MODEL unset in tab.env, service default is Argon):
    # Heterogeneous candidates (Astra -> Codex -> Claude) come first, with a clean-context
    # same-model Argon subagent appended at the tail as fallback.
    implicit_argon_candidates = select_cross_reviewer_candidates(
        AgentType.MASO,
        {"CLAUDE_HUB_TAB_ID": "parent-tab-do-not-leak"},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=["gemini-example", "astra-example"],
        default_maso_model="gemini-example_reasoning_high",
    )
    assert [c.provider for c in implicit_argon_candidates] == ["maso", "codex", "claude", "maso"]
    assert implicit_argon_candidates[0].model == "astra-example"
    assert all(c.model != DEFAULT_ARGON_REVIEW_MODEL for c in implicit_argon_candidates[:-1])
    assert implicit_argon_candidates[-1].model == DEFAULT_ARGON_REVIEW_MODEL
    assert "CLAUDE_HUB_TAB_ID" not in (implicit_argon_candidates[-1].env or {})

    # 2. Parent Claude when MASO Argon is over (enforcing=True) and Codex is over:
    # Must skip both Argon and Codex, preferring heterogeneous MASO Astra first and
    # retaining clean-context Claude subagent as tail fallback.
    quota_map = {
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="over",
            enforcing=True,
            limits=[
                QuotaLimit(scope="ep-1", label="gemini-example", state="over"),
                QuotaLimit(scope="ep-2", label="astra-example", state="within"),
            ],
        ),
        "codex": ProviderQuota(
            provider="codex",
            available=True,
            state="over",
            limits=[QuotaLimit(scope="5h", label="5-hour limit", state="over")],
        ),
    }
    claude_candidates = select_cross_reviewer_candidates(
        AgentType.CLAUDE,
        {"ANTHROPIC_BASE_URL": "https://custom.anthropic.local", "CLAUDE_HUB_TAB_ID": "tab-1"},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=["gemini-example", "astra-example"],
        quota_by_provider=quota_map,
    )
    assert [c.provider for c in claude_candidates] == ["maso", "claude"]
    assert claude_candidates[0].model == "astra-example"
    assert claude_candidates[1].env == {"ANTHROPIC_BASE_URL": "https://custom.anthropic.local"}

    # 3. When all heterogeneous candidates are exhausted, clean-context same-model subagent
    # remains available unless its own quota is also exhausted.
    cross_exhausted_quota = {
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="over",
            enforcing=True,
            limits=[
                QuotaLimit(scope="ep-1", label="gemini-example", state="over"),
                QuotaLimit(scope="ep-2", label="astra-example", state="over"),
            ],
        ),
        "codex": ProviderQuota(
            provider="codex",
            available=True,
            state="over",
            limits=[QuotaLimit(scope="5h", label="5-hour limit", state="over")],
        ),
    }
    same_provider_fallback = select_cross_reviewer_candidates(
        AgentType.CLAUDE,
        {},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=["gemini-example", "astra-example"],
        quota_by_provider=cross_exhausted_quota,
    )
    assert [c.provider for c in same_provider_fallback] == ["claude"]

    all_exhausted_quota = {
        **cross_exhausted_quota,
        "claude": ProviderQuota(
            provider="claude",
            available=True,
            state="over",
        ),
    }
    empty_candidates = select_cross_reviewer_candidates(
        AgentType.CLAUDE,
        {},
        maso_base_url="http://127.0.0.1:11004",
        maso_models=["gemini-example", "astra-example"],
        quota_by_provider=all_exhausted_quota,
    )
    assert empty_candidates == []

    # 4. Authoritatively not_configured provider is filtered out by select_cross_reviewer_candidates (R3).
    codex_not_configured_quota = {
        "codex": ProviderQuota(
            provider="codex",
            available=False,
            state="not_configured",
            stale=False,
        ),
    }
    no_codex_candidates = select_cross_reviewer_candidates(
        AgentType.MASO,
        {},
        maso_base_url=None,
        quota_by_provider=codex_not_configured_quota,
    )
    assert [c.provider for c in no_codex_candidates] == ["claude"]


@pytest.mark.asyncio
async def test_resolve_cross_reviewer_target_skips_exhausted_maso_family() -> None:
    async def fake_probe(_env: dict[str, str]):
        return (
            "http://127.0.0.1:11004",
            [_maso_option("gemini-example"), _maso_option("astra-example")],
            "gemini-example_reasoning_high",
        )

    # Implicit Argon MASO worker -> picks Astra
    target_for_maso = await resolve_cross_reviewer_target(
        AgentType.MASO,
        {},
        maso_probe=fake_probe,
        quota_by_provider={},
    )
    assert target_for_maso is not None
    assert target_for_maso.env["MASO_MODEL"] == "astra-example"

    # Claude worker when Argon is quota-exhausted -> picks Astra instead of Argon
    quota_argon_over = {
        "maso": ProviderQuota(
            provider="maso",
            available=True,
            state="over",
            enforcing=True,
            limits=[
                QuotaLimit(scope="ep-1", label="gemini-example", state="over"),
                QuotaLimit(scope="ep-2", label="astra-example", state="within"),
            ],
        )
    }
    target_for_claude = await resolve_cross_reviewer_target(
        AgentType.CLAUDE,
        {},
        maso_probe=fake_probe,
        quota_by_provider=quota_argon_over,
    )
    assert target_for_claude is not None
    assert target_for_claude.env["MASO_MODEL"] == "astra-example"


def test_cursor_reserve_prefers_personal_limit_unless_team_pool_is_over() -> None:
    cursor_cand = CrossReviewCandidate(provider="cursor", model="gpt-5.4-high")
    # Personal spend limit has 41% left (above 10% and 15% reserve); even if team_pool is at 12%,
    # personal allowance governs reserve until team_pool is actually exhausted ('over').
    quota_healthy_personal = {
        "cursor": ProviderQuota(
            provider="cursor",
            available=True,
            state="within",
            enforcing=True,
            plan="Enterprise",
            credit_balance="$2,055.20 / $5,000",
            limits=[
                QuotaLimit(
                    scope="spend_limit",
                    label="Spend limit · $2,055.20 / $5,000",
                    state="within",
                    used_percent=59,
                    remaining_percent=41,
                ),
                QuotaLimit(
                    scope="team_pool",
                    label="Team pool · $1,200,000 / $10,000,000",
                    state="near",
                    used_percent=88,
                    remaining_percent=12,
                ),
            ],
        )
    }
    assert is_candidate_below_reserve(cursor_cand, quota_healthy_personal, 15) is False
    assert is_candidate_below_reserve(cursor_cand, quota_healthy_personal, 10) is False
    assert is_candidate_quota_exhausted(cursor_cand, quota_healthy_personal) is False

    # Personal spend limit drops to 8% (<10% and <15% reserve) -> below reserve
    quota_low_personal = {
        "cursor": ProviderQuota(
            provider="cursor",
            available=True,
            state="near",
            enforcing=True,
            limits=[
                QuotaLimit(
                    scope="spend_limit",
                    label="Spend limit · $400 / $5,000",
                    state="near",
                    used_percent=92,
                    remaining_percent=8,
                ),
                QuotaLimit(
                    scope="team_pool",
                    label="Team pool · $7,887,557.86 / $10,285,650",
                    state="within",
                    used_percent=23,
                    remaining_percent=77,
                ),
            ],
        )
    }
    assert is_candidate_below_reserve(cursor_cand, quota_low_personal, 10) is True
    assert is_candidate_below_reserve(cursor_cand, quota_low_personal, 15) is True

    # Team pool exhausted ('over') blocks even when personal spend limit has remaining balance
    quota_pool_over = {
        "cursor": ProviderQuota(
            provider="cursor",
            available=True,
            state="over",
            enforcing=True,
            limits=[
                QuotaLimit(
                    scope="spend_limit",
                    label="Spend limit · $2,055.20 / $5,000",
                    state="within",
                    used_percent=59,
                    remaining_percent=41,
                ),
                QuotaLimit(
                    scope="team_pool",
                    label="Team pool · $0 / $10,285,650",
                    state="over",
                    used_percent=100,
                    remaining_percent=0,
                ),
            ],
        )
    }
    assert is_candidate_quota_exhausted(cursor_cand, quota_pool_over) is True
    assert is_candidate_below_reserve(cursor_cand, quota_pool_over, 10) is True

    # Included allowance low (5%) or exhausted (0%) while on_demand has headroom (100% / 75%)
    # must neither mark Cursor exhausted nor trigger below-reserve skip.
    for inc_state, inc_rem in (("near", 5), ("over", 0)):
        quota_with_on_demand = {
            "cursor": ProviderQuota(
                provider="cursor",
                available=True,
                state="within",
                enforcing=True,
                limits=[
                    QuotaLimit(
                        scope="included",
                        label="Included usage · $1 / $20",
                        state=inc_state,
                        used_percent=100 - inc_rem,
                        remaining_percent=inc_rem,
                    ),
                    QuotaLimit(
                        scope="on_demand",
                        label="On-demand limit · $75 / $100",
                        state="within",
                        used_percent=25,
                        remaining_percent=75,
                    ),
                ],
            )
        }
        assert is_candidate_quota_exhausted(cursor_cand, quota_with_on_demand) is False
        assert is_candidate_below_reserve(cursor_cand, quota_with_on_demand, 15) is False
