"""Б-110: `DraftCrisis` (`POST /drafts`, «Другой вариант») — с тем же признаком проверки списка и
пометкой для пользователя, что `GET /help`; у проверенного списка пометки нет; журнал без текстов.
Помощники — из ``tests/test_drafts_api.py``."""

from __future__ import annotations

import logging

import pytest

from app import help as help_mod
from app.help import help_contacts, parse_help_contacts
from tests.contract import assert_matches
from tests.test_drafts_api import (  # noqa: F401 — фикстура `env`
    DRAFTS,
    Env,
    Model,
    couple,
    create,
    env,
    ok_draft,
)
from tests.test_help_unverified_note import INTERNAL_NOTE, NOTE, VERIFIED_JSON


@pytest.mark.parametrize("verified", [False, True])
async def test_draft_crisis_carries_note(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    verified: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    if verified:
        monkeypatch.setattr(help_mod, "HELP_CONTACTS", parse_help_contacts(VERIFIED_JSON))
    expected = (await env.client.get("/api/v1/help")).json()
    anna, _ = await couple(env)
    # POST /drafts
    env.use(Model(safety="self_harm"))
    resp = await create(env, anna)
    assert resp.status_code == 200
    out = resp.json()
    assert_matches(out, "DraftCrisis")
    assert out["contacts"] == expected["contacts"] == help_contacts()
    assert out["verified_by_operator"] is verified
    assert out["unverified_note"] == (None if verified else NOTE)
    assert "112" in [c["phone"] for c in out["contacts"]]
    # «Другой вариант» существующего черновика
    env.use(Model(env.mark("draft")))
    d = ok_draft(await create(env, anna))
    env.use(Model(safety="violence"))
    again = await env.client.post(f"{DRAFTS}/{d['id']}/regenerate", headers=anna.headers)
    assert again.status_code == 200, again.text
    regen = again.json()
    assert_matches(regen, "DraftCrisis")
    assert regen["draft_id"] == d["id"]
    assert (regen["verified_by_operator"], regen["unverified_note"]) == (
        expected["verified_by_operator"],
        expected["unverified_note"],
    )
    await env.rt.drain()
    logged = "\n".join(f"{r.getMessage()} {r.args!r}" for r in caplog.records)
    assert NOTE not in logged and INTERNAL_NOTE not in logged
    for label in env.marks:
        assert label not in logged
