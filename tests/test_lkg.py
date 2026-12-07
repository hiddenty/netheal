from __future__ import annotations

import copy
import json

import pytest
from git import Repo

from netheal.lkg import LKGError, bless, lkg_commit, lkg_config, open_repo
from tests.test_srl_driver import RUNNING


def test_bless_commits_tags_and_reads_back(netdrift):
    r = bless("srl1", RUNNING)
    assert (r.committed, r.tagged) == (True, True)
    repo = Repo(netdrift)
    assert repo.head.commit.message == "bless: srl1"
    assert lkg_commit("srl1") == r.commit == repo.tags["lkg/srl1"].commit.hexsha
    assert lkg_config("srl1") == RUNNING
    on_disk = json.loads((netdrift / "backups" / "srl1.json").read_text(encoding="utf-8"))
    assert on_disk == RUNNING


def test_bless_unchanged_config_moves_tag_without_commit(netdrift):
    first = bless("srl1", RUNNING)
    bless("srl2", {"x": 1})  # HEAD moves past srl1's commit
    again = bless("srl1", RUNNING)
    assert again.committed is False
    assert again.commit != first.commit
    assert lkg_config("srl1") == RUNNING


def test_lkg_reads_the_tagged_commit_not_the_working_tree(netdrift):
    bless("srl1", RUNNING)
    (netdrift / "backups" / "srl1.json").write_text('{"rogue": true}\n', encoding="utf-8")
    assert lkg_config("srl1") == RUNNING


def test_rebless_moves_tag_to_new_config(netdrift):
    old = bless("srl1", RUNNING).commit
    changed = copy.deepcopy(RUNNING)
    changed["srl_nokia-system:system"]["name"]["host-name"] = "srl1-new"
    new = bless("srl1", changed)
    assert new.committed and new.commit != old
    assert lkg_config("srl1") == changed
    assert len(list(Repo(netdrift).iter_commits())) == 2


def test_keep_existing_leaves_tag(netdrift):
    first = bless("srl1", RUNNING)
    kept = bless("srl1", {"different": True}, keep_existing=True)
    assert (kept.tagged, kept.committed, kept.commit) == (False, False, first.commit)
    assert lkg_config("srl1") == RUNNING


def test_missing_tag_raises(netdrift):
    bless("srl1", RUNNING)
    with pytest.raises(LKGError, match="no tag lkg/srl2"):
        lkg_config("srl2")


def test_not_a_repo_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("NETDRIFT_REPO", str(tmp_path / "nope"))
    with pytest.raises(LKGError, match="not a git repo"):
        open_repo()


def test_commit_identity_is_netheal_by_default(netdrift):
    bless("srl1", RUNNING)
    commit = Repo(netdrift).head.commit
    assert (commit.author.name, commit.author.email) == ("netheal", "netheal@localhost")
