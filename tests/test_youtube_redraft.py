"""``youtube-draft --redraft`` (D-035 R2): rewrite waiting, unapproved drafts.

Google is ``FakeApi`` and OpenAI is ``FakeGenerator``; the suite's socket
guard (``test_network_guard.py``) fails any real network access.
"""

import runpy
import sys

import pytest

from linkedin_automation import post_store
from linkedin_automation import youtube_engage as ye
from test_youtube_engage import (FakeApi, FakeGenerator, NOW, PROFILE, seed, store,
                                 quota_entries, usage_lines)
import test_youtube_engage as base

env = base.env

OLD = "the moment they mentioned the drawing gave me pause"
NEW = "wait, why is the drawing in the second frame"


def redraft(env, keys, text=NEW, dry_run=False, api=None):
    made = []
    api = api or FakeApi(env)
    code, summary = ye.draft(
        PROFILE, now=NOW, api=api, out=env["out"], redraft=keys, dry_run=dry_run,
        make_generator=lambda p, v: made.append(v) or FakeGenerator(p, v, text))
    return code, summary, api, made


def test_a_redraft_replaces_the_text_and_leaves_the_approval_fields_empty(env):
    seed(comment=OLD, approve=False)
    store_ = store()
    store_.posts["vidNEW1"]["reviewed_at"] = None
    code, summary, api, made = redraft(env, ["vidNEW1"])
    assert code == 0 and summary["drafted"] == ["vidNEW1"]
    rec = store().get("vidNEW1")
    assert rec["comment"] == NEW and rec["status"] == post_store.GENERATED
    assert rec["reviewed_at"] is None and rec["approved_hash"] is None
    assert not post_store.is_approved(rec)
    assert rec["comment_meta"]["promotion"] == []
    # The old text is logged: the store keeps no history.
    assert any("REDRAFT replaced: vidNEW1" in ln and OLD in ln for ln in env["lines"])
    # Same input as draft: the relevance read of the top comments.
    assert "commentThreads.list relevance" in api.calls


def test_a_redraft_runs_the_promotion_check_and_flags_like_draft(env):
    seed(comment=OLD, approve=False)
    code, summary, _api, _m = redraft(env, ["vidNEW1"], text="subscribe for more")
    rec = store().get("vidNEW1")
    assert code == 0 and summary["flagged"] == ["vidNEW1"]
    assert rec["comment_meta"]["promotion"] == ["subscribe"]
    assert ye.approve_refusal(PROFILE, rec, None) == "promotion: subscribe"


def test_a_redraft_runs_the_banned_opener_check(env):
    seed(comment=OLD, approve=False)
    _c, summary, _a, _m = redraft(env, ["vidNEW1"], text="Great video, loved it")
    assert summary["flagged"] == ["vidNEW1"]
    assert "banned opener" in store().get("vidNEW1")["comment_meta"]["promotion"][0]


def test_an_approved_key_is_refused_and_untouched(env):
    seed(comment=OLD, approve=True)
    before = dict(store().get("vidNEW1"))
    api = FakeApi(env)
    code, summary, api, made = redraft(env, ["vidNEW1"], api=api)
    assert code == ye.EXIT_REFUSED and "approved" in summary["refused"]
    assert api.calls == [] and made == []
    assert store().get("vidNEW1") == before
    assert post_store.is_approved(store().get("vidNEW1"))


@pytest.mark.parametrize("status", [post_store.NEW, post_store.COMMENTED])
def test_a_key_that_is_not_generated_is_refused(env, status):
    seed(comment=OLD, approve=False, status=status)
    code, summary, api, made = redraft(env, ["vidNEW1"])
    assert code == ye.EXIT_REFUSED and "not GENERATED" in summary["refused"]
    assert api.calls == [] and made == []
    assert store().get("vidNEW1")["comment"] == OLD


def test_an_unknown_key_is_refused(env):
    code, summary, api, made = redraft(env, ["nosuchkey"])
    assert code == ye.EXIT_REFUSED and "no such record" in summary["refused"]
    assert api.calls == [] and made == []


def test_one_bad_key_refuses_the_whole_run(env):
    seed(key="vidA", comment=OLD, approve=False)
    seed(key="vidB", comment=OLD, approve=True)
    code, _s, api, made = redraft(env, ["vidA", "vidB"])
    assert code == ye.EXIT_REFUSED and api.calls == [] and made == []
    assert store().get("vidA")["comment"] == OLD


def test_an_empty_key_list_is_refused(env):
    code, summary, _a, made = redraft(env, [])
    assert code == ye.EXIT_REFUSED and made == []


def test_the_dry_run_writes_and_calls_nothing(env):
    seed(comment=OLD, approve=False)
    before = dict(store().get("vidNEW1"))
    before_q, before_u = quota_entries(), usage_lines(env)
    code, _s, api, made = redraft(env, ["vidNEW1"], dry_run=True)
    assert code == 0 and api.calls == [] and made == []
    assert any("WOULD REDRAFT: vidNEW1" in ln for ln in env["lines"])
    assert store().get("vidNEW1") == before
    assert quota_entries() == before_q and usage_lines(env) == before_u


def test_a_redraft_without_the_comment_scope_refuses_before_any_call(env):
    seed(comment=OLD, approve=False)
    base.store_token_scopes(base.OLD_SCOPES)
    code, summary, api, made = redraft(env, ["vidNEW1"])
    assert code == ye.EXIT_REFUSED and api.calls == [] and made == []
    assert store().get("vidNEW1")["comment"] == OLD


def test_a_generator_that_returns_nothing_leaves_the_old_draft(env):
    seed(comment=OLD, approve=False)
    code, summary, _a, _m = redraft(env, ["vidNEW1"], text="")
    assert summary["failed"] and store().get("vidNEW1")["comment"] == OLD


def test_the_cli_takes_redraft_keys(monkeypatch):
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "run_scheduled_posts.py")
    seen = {}
    monkeypatch.setattr(ye, "draft", lambda profile, **kw: seen.update(kw) or (0, {}))
    monkeypatch.setattr(sys, "argv", ["x", "youtube-draft", "--profile", "p",
                                       "--redraft", "k1", "k2", "--dry-run"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(path, run_name="__main__")
    assert exc.value.code == 0
    assert seen["redraft"] == ["k1", "k2"] and seen["dry_run"] is True
