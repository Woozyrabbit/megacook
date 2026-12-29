"""The single allowlisted paid model: caps, roles, and deny-everything-else."""
import pytest

from megacook.config import ConfigError, validate
from megacook.router import RequestError

PAID_ID = "anthropic/claude-sonnet-5.6"
IN_PER_MTOK = 2.0
OUT_PER_MTOK = 10.0


def request(model="auto", **kw):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **kw}


def add_paid(cfg, **extra):
    cfg["paid"] = {"daily_usd": 0.50, "lifetime_usd": 8.0,
                   "roles": ["planning", "review", "triage"], "max_output_tokens": 1000}
    cfg["paid"].update(extra.pop("paid", {}))
    model = {"id": PAID_ID, "paid": True, "rpm": 10, "daily": 100,
             "input_usd_per_mtok": IN_PER_MTOK, "output_usd_per_mtok": OUT_PER_MTOK,
             "max_output_tokens": 1000}
    model.update(extra)
    cfg["providers"]["openrouter"]["models"].append(model)
    cfg.setdefault("roles", {})["planning"] = {"model": "openrouter/" + PAID_ID}
    return cfg


def paid_reply(usage=True):
    body = {"id": "fake", "object": "chat.completion", "model": PAID_ID,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}]}
    if usage:
        body["usage"] = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    return {"status": 200, "body": body}


# ---- config validation -------------------------------------------------------

def test_paid_model_requires_paid_table(cfg):
    add_paid(cfg)
    del cfg["paid"]
    with pytest.raises(ConfigError, match="requires a \\[paid\\] table"):
        validate(cfg)


def test_at_most_one_paid_model(cfg):
    add_paid(cfg)
    cfg["providers"]["openrouter"]["models"].append({
        "id": "anthropic/claude-sonnet-4.6", "paid": True, "rpm": 10, "daily": 100,
        "input_usd_per_mtok": 3.0, "output_usd_per_mtok": 15.0})
    with pytest.raises(ConfigError, match="at most one paid model"):
        validate(cfg)


def test_paid_model_only_on_openrouter(cfg):
    add_paid(cfg)
    m = cfg["providers"]["openrouter"]["models"].pop()
    cfg["providers"]["gemini"]["models"].append(m)
    with pytest.raises(ConfigError, match="only allowed on openrouter"):
        validate(cfg)


def test_paid_model_requires_prices(cfg):
    add_paid(cfg)
    del cfg["providers"]["openrouter"]["models"][-1]["output_usd_per_mtok"]
    with pytest.raises(ConfigError):
        validate(cfg)


def test_paid_model_cannot_carry_a_free_id(cfg):
    add_paid(cfg, id="example/paid-model:free")
    with pytest.raises(ConfigError, match="must not carry a :free id"):
        validate(cfg)


def test_paid_model_must_not_be_marked_free(cfg):
    add_paid(cfg, free=True)
    with pytest.raises(ConfigError, match="must not be marked free"):
        validate(cfg)


def test_paid_config_validates(cfg):
    add_paid(cfg)
    out = validate(cfg)
    assert out["paid"]["daily_usd"] == 0.5


# ---- routing: allowlist of one, never auto, roles only ----------------------

def test_paid_model_is_never_listed_or_picked_by_auto(cfg, router, upstream):
    add_paid(cfg)
    router = type(router)(cfg, router.store, transport=upstream.transport,
                          env=router.env, rand=lambda: 0.5)
    assert all(mid != PAID_ID for _, mid in router.models())
    assert PAID_ID not in str(router.list_models())
    upstream.responses["openrouter"] = [paid_reply()]
    selected, _ = router.complete(request("auto"))
    assert selected != "openrouter/" + PAID_ID
    assert any(c["body"]["model"] != PAID_ID for c in upstream.calls)


def test_paid_model_requires_an_allowed_role(cfg, router, upstream):
    add_paid(cfg)
    with pytest.raises(RequestError) as e:
        router.complete(request("openrouter/" + PAID_ID))
    assert e.value.status == 403 and e.value.code == "paid_role_required"
    with pytest.raises(RequestError) as e2:
        router.complete(request("openrouter/" + PAID_ID), role="grunt")
    assert e2.value.status == 403 and e2.value.code == "paid_role_required"
    assert not upstream.calls


def test_paid_model_routes_for_planning_role_and_records_usage_cost(cfg, router, upstream):
    add_paid(cfg)
    upstream.responses["openrouter"] = [paid_reply()]
    selected, obj = router.complete(request("auto"), role="planning")
    assert selected == "openrouter/" + PAID_ID
    assert obj["choices"][0]["message"]["content"] == "ok"
    spent = router.store.paid_spent_total()
    assert spent == pytest.approx((100 * IN_PER_MTOK + 50 * OUT_PER_MTOK) / 1_000_000)


def test_explicit_paid_model_allowed_for_review_role(cfg, router, upstream):
    add_paid(cfg)
    upstream.responses["openrouter"] = [paid_reply()]
    selected, _ = router.complete(request("openrouter/" + PAID_ID), role="review")
    assert selected == "openrouter/" + PAID_ID


# ---- caps: fail closed ------------------------------------------------------

def test_daily_cap_refuses_once_hit(cfg, router, upstream):
    add_paid(cfg)
    router.store.add_paid_spend("openrouter", PAID_ID, 0.50)
    with pytest.raises(RequestError) as e:
        router.complete(request("auto"), role="planning")
    assert e.value.status == 402 and e.value.code == "paid_cap_reached"
    assert not upstream.calls


def test_lifetime_cap_refuses_even_on_a_fresh_day(cfg, router, upstream, clock):
    add_paid(cfg)
    router.store.add_paid_spend("openrouter", PAID_ID, 8.0)
    clock.advance(3 * 86400)
    with pytest.raises(RequestError) as e:
        router.complete(request("auto"), role="planning")
    assert e.value.code == "paid_cap_reached"
    assert "lifetime" in str(e.value)


def test_cap_refuses_when_worst_case_call_would_cross_it(cfg, router, upstream):
    add_paid(cfg, paid={"daily_usd": 0.005})
    with pytest.raises(RequestError) as e:
        router.complete(request("auto"), role="planning")
    assert e.value.status == 402 and "would be exceeded" in str(e.value)
    assert not upstream.calls


def test_daily_cap_resets_at_utc_midnight(cfg, router, upstream, clock):
    add_paid(cfg)
    clock.now -= 60  # 23:59 UTC of the previous day
    router.store.add_paid_spend("openrouter", PAID_ID, 0.50)
    with pytest.raises(RequestError):
        router.complete(request("auto"), role="planning")
    clock.advance(120)  # 00:01 UTC the next day
    upstream.responses["openrouter"] = [paid_reply()]
    selected, _ = router.complete(request("auto"), role="planning")
    assert selected == "openrouter/" + PAID_ID
    assert router.store.paid_spent_total() > 0.50


def test_missing_usage_charges_the_worst_case_reservation(cfg, router, upstream):
    add_paid(cfg, paid={"daily_usd": 1.0})
    upstream.responses["openrouter"] = [paid_reply(usage=False)]
    router.complete(request("auto"), role="planning")
    spent = router.store.paid_spent_total()
    # reservation = payload bytes * input price + max_tokens(1000) * output price
    assert spent >= (1000 * OUT_PER_MTOK) / 1_000_000
    assert spent < (1000 * OUT_PER_MTOK + 1000 * IN_PER_MTOK) / 1_000_000


def test_failed_paid_call_charges_nothing(cfg, router, upstream):
    add_paid(cfg)
    # leave only the paid candidate so a 500 is not answered by a free fallback
    for name, p in cfg["providers"].items():
        p["enabled"] = name == "openrouter"
    for m in cfg["providers"]["openrouter"]["models"]:
        m["enabled"] = m["id"] == PAID_ID
    upstream.responses["openrouter"] = [{"status": 500}]
    with pytest.raises(RequestError):
        router.complete(request("auto"), role="planning")
    assert router.store.paid_spent_total() == 0.0


def test_stats_reports_paid_spend(cfg, router, upstream):
    add_paid(cfg)
    upstream.responses["openrouter"] = [paid_reply()]
    router.complete(request("auto"), role="planning")
    st = router.stats()
    assert st["paid"]["model"] == "openrouter/" + PAID_ID
    assert st["paid"]["daily_usd"] == 0.50
    assert st["paid"]["lifetime_usd"] == 8.0
    assert st["paid"]["spent_today_usd"] == pytest.approx(0.0007)
    assert st["paid"]["spent_lifetime_usd"] == pytest.approx(0.0007)
