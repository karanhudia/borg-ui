"""Universal search: one filename search across every repository the user
can view (spec 2026-09-16-pro-roadmap-search-space-source-guard, 6.4)."""

from datetime import datetime

from sqlalchemy import text

import pytest

from app.database.models import (
    Archive,
    ArchiveChange,
    LicensingState,
    Repository,
    SystemSettings,
    UserRepositoryPermission,
)


def _repo(test_db, name, **kw):
    repo = Repository(
        name=name, path=f"/tmp/{name}", encryption="none", compression="lz4", **kw
    )
    test_db.add(repo)
    if test_db.query(SystemSettings).first() is None:
        test_db.add(SystemSettings())
    test_db.commit()
    test_db.refresh(repo)
    return repo


def _archive(test_db, repo, name, day, state="indexed"):
    a = Archive(
        repository_id=repo.id,
        borg_id=f"id-{repo.id}-{name}",
        name=name,
        series="daily",
        start=datetime(2026, 9, day, 2),
        history_state=state,
    )
    test_db.add(a)
    test_db.commit()
    test_db.refresh(a)
    return a


def _change(test_db, archive, path, change="added"):
    test_db.add(ArchiveChange(archive_id=archive.id, path=path, change=change))
    test_db.commit()


def _pro(test_db):
    state = test_db.query(LicensingState).first()
    if state is None:
        test_db.add(LicensingState(instance_id="t-search", plan="pro", status="active"))
    else:
        state.plan = "pro"
        state.status = "active"
    test_db.commit()


def _grant(test_db, user, repo):
    test_db.add(
        UserRepositoryPermission(user_id=user.id, repository_id=repo.id, role="viewer")
    )
    test_db.commit()


def _search(client, headers, q, **params):
    r = client.get("/api/search", params={"q": q, **params}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _names(body):
    return (
        [r["name"] for r in body["repositories"]]
        + [r["name"] for r in body["not_indexed"]]
        + [r["name"] for r in body["indexing"]]
    )


@pytest.mark.unit
class TestUniversalSearch:
    def test_groups_by_repository(self, test_client, test_db, admin_headers):
        _pro(test_db)
        kitchen = _repo(test_db, "kitchen")
        garage = _repo(test_db, "garage")
        k1 = _archive(test_db, kitchen, "k1", 1)
        _change(test_db, k1, "docs/invoice-2024.pdf")
        _change(test_db, k1, "docs/invoice-2023.pdf")
        _change(test_db, k1, "photo.jpg")
        g1 = _archive(test_db, garage, "g1", 1)
        _change(test_db, g1, "notes/invoice.txt")

        body = _search(test_client, admin_headers, "invoice")

        assert [r["name"] for r in body["repositories"]] == ["kitchen", "garage"]
        kitchen_row = body["repositories"][0]
        assert kitchen_row["match_count"] == 2
        assert body["total_matches"] == 3
        assert body["detail_locked"] is False
        per_repo = test_client.get(
            f"/api/repositories/{kitchen.id}/search?q=invoice", headers=admin_headers
        ).json()["results"]
        assert set(kitchen_row["results"][0]) == set(per_repo[0])

    def test_per_repo_limits_rows_not_counts(self, test_client, test_db, admin_headers):
        _pro(test_db)
        repo = _repo(test_db, "nas")
        a = _archive(test_db, repo, "a1", 1)
        for i in range(7):
            _change(test_db, a, f"docs/invoice-{i}.pdf")

        body = _search(test_client, admin_headers, "invoice", per_repo=5)

        row = body["repositories"][0]
        assert len(row["results"]) == 5
        assert row["match_count"] == 7

    def test_count_is_capped(self, test_client, test_db, admin_headers, monkeypatch):
        from app.api import search

        monkeypatch.setattr(search, "TEASER_SEARCH_COUNT_CAP", 2)
        _pro(test_db)
        repo = _repo(test_db, "nas")
        a = _archive(test_db, repo, "a1", 1)
        for i in range(3):
            _change(test_db, a, f"docs/invoice-{i}.pdf")

        body = _search(test_client, admin_headers, "invoice")

        row = body["repositories"][0]
        assert row["match_count"] == 2
        assert row["match_count_capped"] is True
        assert body["total_capped"] is True

    def test_not_indexed_listed_without_matches(
        self, test_client, test_db, admin_headers
    ):
        _pro(test_db)
        repo = _repo(test_db, "attic")
        _archive(test_db, repo, "a1", 1, state="pending")

        body = _search(test_client, admin_headers, "invoice")

        assert body["repositories"] == []
        assert body["not_indexed"] == [{"id": repo.id, "name": "attic"}]

    def test_a_removed_file_restores_from_the_last_archive_holding_it(
        self, test_client, test_db, admin_headers
    ):
        """The last change of invoice-2023 is its removal, so the newest
        archive that still holds it is the one before. Community restores
        from here, its history being locked."""
        _seed_two_repos(test_db)
        k1 = test_db.query(Archive).filter_by(name="k1").one()
        k2 = test_db.query(Archive).filter_by(name="k2").one()

        body = _search(test_client, admin_headers, "invoice-202")
        rows = {r["path"]: r for r in body["repositories"][0]["results"]}

        assert rows["docs/invoice-2023.pdf"]["restore_archive_id"] == k1.id
        assert rows["docs/invoice-2024.pdf"]["restore_archive_id"] == k2.id

    def test_rows_past_the_budget_agree_on_the_restore_archive(self, test_db):
        from app.api.search import _page_rows

        kitchen = _seed_two_repos(test_db)
        k1 = test_db.query(Archive).filter_by(name="k1").one()
        k2 = test_db.query(Archive).filter_by(name="k2").one()
        paths = ["docs/invoice-2023.pdf", "docs/invoice-2024.pdf"]

        rows = {
            r["path"]: r for r in _page_rows(test_db, {kitchen.id: paths})[kitchen.id]
        }

        assert rows["docs/invoice-2023.pdf"]["restore_archive_id"] == k1.id
        assert rows["docs/invoice-2024.pdf"]["restore_archive_id"] == k2.id

    def test_counts_indexed_repositories_for_the_empty_state(
        self, test_client, test_db, admin_headers
    ):
        """The page says "no matches in N indexed repositories", never a bare
        empty state: N counts every searched repository, matches or not."""
        for name in ("a", "b"):
            _archive(test_db, _repo(test_db, name), f"{name}1", 1)
        _archive(test_db, _repo(test_db, "c"), "c1", 1, state="pending")

        body = _search(test_client, admin_headers, "nothing-matches")

        assert body["indexed_repositories"] == 2

    def test_indexing_listed(self, test_client, test_db, admin_headers):
        _pro(test_db)
        repo = _repo(test_db, "nas")
        _archive(test_db, repo, "a1", 1)
        _archive(test_db, repo, "a2", 2, state="pending")

        body = _search(test_client, admin_headers, "invoice")

        assert body["indexing"] == [{"id": repo.id, "name": "nas"}]
        assert body["not_indexed"] == []

    def test_empty_repository_is_not_reported(
        self, test_client, test_db, admin_headers
    ):
        _pro(test_db)
        _repo(test_db, "fresh")

        body = _search(test_client, admin_headers, "invoice")

        assert "fresh" not in _names(body)

    def test_hidden_repository_never_appears(
        self, test_client, test_db, auth_headers, test_user
    ):
        _pro(test_db)
        mine = _repo(test_db, "mine")
        hidden = _repo(test_db, "hidden")
        hidden2 = _repo(test_db, "hidden2")
        _change(test_db, _archive(test_db, mine, "m1", 1), "docs/invoice.pdf")
        _change(test_db, _archive(test_db, hidden, "h1", 1), "docs/invoice.pdf")
        _archive(test_db, hidden2, "x1", 1, state="pending")
        _grant(test_db, test_user, mine)

        body = _search(test_client, auth_headers, "invoice")

        assert _names(body) == ["mine"]
        assert body["total_matches"] == 1

    def test_admin_sees_every_repository(self, test_client, test_db, admin_headers):
        _pro(test_db)
        mine = _repo(test_db, "mine")
        hidden = _repo(test_db, "hidden")
        _change(test_db, _archive(test_db, mine, "m1", 1), "docs/invoice.pdf")
        _change(test_db, _archive(test_db, hidden, "h1", 1), "docs/invoice.pdf")

        body = _search(test_client, admin_headers, "invoice")

        assert sorted(r["name"] for r in body["repositories"]) == ["hidden", "mine"]

    def test_borg2_repository_included(self, test_client, test_db, admin_headers):
        _pro(test_db)
        v1 = _repo(test_db, "v1", borg_version=1)
        v2 = _repo(test_db, "v2", borg_version=2)
        _change(test_db, _archive(test_db, v1, "a1", 1), "docs/invoice.pdf")
        _change(test_db, _archive(test_db, v2, "b1", 1), "docs/invoice.pdf")

        body = _search(test_client, admin_headers, "invoice")

        versions = {r["name"]: r["borg_version"] for r in body["repositories"]}
        assert versions == {"v1": 1, "v2": 2}

    def test_like_wildcards_match_literally(self, test_client, test_db, admin_headers):
        _pro(test_db)
        repo = _repo(test_db, "nas")
        a = _archive(test_db, repo, "a1", 1)
        for path in ("a%b.txt", "axb.txt", "a_c.txt", "abc.txt"):
            _change(test_db, a, path)

        def paths(q):
            body = _search(test_client, admin_headers, q)
            return [x["path"] for r in body["repositories"] for x in r["results"]]

        assert paths("a%b") == ["a%b.txt"]
        assert paths("a_c") == ["a_c.txt"]

    def test_community_gets_three_rows_overall(
        self, test_client, test_db, admin_headers
    ):
        for i, name in enumerate(("one", "two", "three")):
            repo = _repo(test_db, name)
            a = _archive(test_db, repo, f"{name}-a", 1 + i * 2)
            b = _archive(test_db, repo, f"{name}-b", 2 + i * 2)
            _change(test_db, a, f"{name}/invoice-old.pdf")
            _change(test_db, b, f"{name}/invoice-new.pdf")

        body = _search(test_client, admin_headers, "invoice")

        assert body["detail_locked"] is True
        rows = [x for r in body["repositories"] for x in r["results"]]
        assert sorted(x["path"] for x in rows) == [
            "three/invoice-new.pdf",
            "three/invoice-old.pdf",
            "two/invoice-new.pdf",
        ]
        assert all(r["match_count"] == 2 for r in body["repositories"])

    def test_community_rows_are_the_newest_not_the_first_alphabetically(
        self, test_client, test_db, admin_headers
    ):
        repo = _repo(test_db, "one")
        old = _archive(test_db, repo, "old", 1)
        for name in ("a", "b", "c", "d"):
            _change(test_db, old, f"{name}-invoice.pdf")
        _change(test_db, _archive(test_db, repo, "new", 2), "z-invoice.pdf")

        body = _search(test_client, admin_headers, "invoice")

        paths = [x["path"] for r in body["repositories"] for x in r["results"]]
        assert paths[0] == "z-invoice.pdf" and len(paths) == 3

    def test_query_required(self, test_client, admin_headers):
        r = test_client.get("/api/search?q=", headers=admin_headers)
        assert r.status_code == 422


def _index_ready(test_db):
    """The FTS objects and state the migration and background build leave
    behind on SQLite (test_db is built with create_all)."""
    from app.database.models import PathSearchIndex
    from app.services import path_search_index

    target = test_db.execute(text("SELECT MAX(id) FROM archive_changes")).scalar() or 0
    state = test_db.get(PathSearchIndex, 1)
    if state is None:
        test_db.add(
            PathSearchIndex(
                id=1, engine="fts5", backfill_to=0, target_id=target, ready=False
            )
        )
        test_db.commit()
        path_search_index.create_sqlite_objects(test_db.connection())
        test_db.commit()
    while not path_search_index.build_step(test_db, batch=1000):
        pass


def _fts_statements(test_client, test_db, url):
    from sqlalchemy import event

    seen = []
    params = []

    def spy(conn, cursor, statement, parameters, *args):
        if "archive_changes_path_fts" in statement:
            seen.append(statement)
            params.append(parameters)

    engine = test_db.get_bind()
    event.listen(engine, "before_cursor_execute", spy)
    try:
        body = test_client.get(url[0], params=url[1], headers=url[2]).json()
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    _fts_statements.params = params
    return seen, body


def _seed_two_repos(test_db):
    _pro(test_db)
    kitchen = _repo(test_db, "kitchen")
    garage = _repo(test_db, "garage")
    k1 = _archive(test_db, kitchen, "k1", 1)
    k2 = _archive(test_db, kitchen, "k2", 2)
    _change(test_db, k1, "docs/invoice-2024.pdf")
    _change(test_db, k2, "docs/invoice-2024.pdf", "modified")
    _change(test_db, k1, "docs/invoice-2023.pdf")
    _change(test_db, k2, "docs/invoice-2023.pdf", "removed")
    _change(test_db, k1, "photo.jpg")
    _change(test_db, _archive(test_db, garage, "g1", 1), "notes/invoice.txt")
    return kitchen


@pytest.mark.unit
class TestIndexedSearch:
    def test_index_unused_until_ready(self, test_client, test_db, admin_headers):
        from app.database.models import PathSearchIndex

        _seed_two_repos(test_db)
        test_db.add(
            PathSearchIndex(
                id=1, engine="fts5", backfill_to=0, target_id=99, ready=False
            )
        )
        test_db.commit()

        seen, body = _fts_statements(
            test_client, test_db, ("/api/search", {"q": "invoice"}, admin_headers)
        )

        assert seen == []
        assert body["total_matches"] == 3

    def test_results_identical_with_index(self, test_client, test_db, admin_headers):
        _seed_two_repos(test_db)
        before = _search(test_client, admin_headers, "invoice")
        _index_ready(test_db)

        seen, after = _fts_statements(
            test_client, test_db, ("/api/search", {"q": "invoice"}, admin_headers)
        )

        assert seen, "the ready index was not used"
        assert after == before

    def test_short_terms_bypass_index(self, test_client, test_db, admin_headers):
        _seed_two_repos(test_db)
        before = _search(test_client, admin_headers, "pd")
        _index_ready(test_db)

        seen, after = _fts_statements(
            test_client, test_db, ("/api/search", {"q": "pd"}, admin_headers)
        )

        assert seen == []
        assert after == before

    def test_escape_terms_bypass_index(self, test_client, test_db, admin_headers):
        _pro(test_db)
        repo = _repo(test_db, "nas")
        a = _archive(test_db, repo, "a1", 1)
        for path in ("a%b.txt", "axb.txt"):
            _change(test_db, a, path)
        _index_ready(test_db)

        seen, body = _fts_statements(
            test_client, test_db, ("/api/search", {"q": "a%b"}, admin_headers)
        )

        assert seen == []
        assert [x["path"] for r in body["repositories"] for x in r["results"]] == [
            "a%b.txt"
        ]

    def test_read_budget_makes_counts_floors(
        self, test_client, test_db, admin_headers, monkeypatch
    ):
        """A term that matches more rows than the budget stops reading: the
        counts it has are floors, and the rows shown are still exact."""
        from app.api import search

        monkeypatch.setattr(search, "READ_BUDGET", 3)
        kitchen = _seed_two_repos(test_db)

        body = _search(test_client, admin_headers, "invoice")

        assert body["total_capped"] is True
        assert all(r["match_count_capped"] for r in body["repositories"])
        exact = test_client.get(
            f"/api/repositories/{kitchen.id}/search?q=invoice", headers=admin_headers
        ).json()["results"]
        shown = {
            x["path"]: x
            for r in body["repositories"]
            if r["id"] == kitchen.id
            for x in r["results"]
        }
        for row in exact:
            if row["path"] in shown:
                assert shown[row["path"]] == row

    def test_rows_past_the_budget_match_the_exact_history(
        self, test_client, test_db, admin_headers, monkeypatch
    ):
        """Past the budget the shown paths' rows are summed in the database:
        counts, first and last seen, series and presence stay exact."""
        from app.api import search

        _pro(test_db)
        repo = _repo(test_db, "kitchen")
        days = [_archive(test_db, repo, f"k{d}", d) for d in range(1, 6)]
        for i, a in enumerate(days):
            _change(test_db, a, "logs/app.log", "added" if i == 0 else "modified")
        _change(test_db, days[0], "logs/old.log")
        _change(test_db, days[2], "logs/old.log", "removed")
        monkeypatch.setattr(search, "READ_BUDGET", 2)

        body = _search(test_client, admin_headers, "log")
        exact = test_client.get(
            f"/api/repositories/{repo.id}/search",
            params={"q": "log"},
            headers=admin_headers,
        ).json()["results"]

        shown = body["repositories"][0]["results"]
        assert body["total_capped"] is True
        assert shown and shown == [
            x for x in exact if x["path"] in {r["path"] for r in shown}
        ]

    def test_per_repo_search_reads_the_index_without_collecting_every_match(
        self, test_client, test_db, admin_headers
    ):
        """The per-repository route streams matches out of the FTS table
        joined to its repository, rather than collecting every repository's
        matching ids into an IN list first."""
        kitchen = _seed_two_repos(test_db)
        _index_ready(test_db)

        seen, _ = _fts_statements(
            test_client,
            test_db,
            (f"/api/repositories/{kitchen.id}/search", {"q": "invoice"}, admin_headers),
        )

        assert seen
        assert not [s for s in seen if "IN (SELECT archive_changes_path_fts.rowid" in s]

    @pytest.mark.parametrize("route", ["universal", "per_repo"])
    def test_the_index_drives_the_plan(
        self, test_client, test_db, admin_headers, route
    ):
        """SQLite must read the FTS matches first. Planned from the
        repository's archives instead, it probes the FTS table once per
        change row: 23 s for a rare name in 100k rows on SQLite 3.46."""
        kitchen = _seed_two_repos(test_db)
        _index_ready(test_db)
        url = (
            ("/api/search", {"q": "invoice"}, admin_headers)
            if route == "universal"
            else (
                f"/api/repositories/{kitchen.id}/search",
                {"q": "invoice"},
                admin_headers,
            )
        )

        seen, _ = _fts_statements(test_client, test_db, url)

        assert seen
        for statement, args in zip(seen, _fts_statements.params):
            plan = (
                test_db.connection()
                .exec_driver_sql("EXPLAIN QUERY PLAN " + statement, args)
                .fetchall()
            )
            assert plan[0][-1].startswith("SCAN archive_changes_path_fts"), plan
            assert "ix_archive_changes_archive_id" not in str(plan), plan

    def test_rows_past_the_budget_pick_ends_by_time_then_archive(
        self, test_client, test_db, admin_headers, monkeypatch
    ):
        """Archives can share a start time: first and last seen break the tie
        by archive id, as the per-repository route does."""
        from app.api import search

        _pro(test_db)
        repo = _repo(test_db, "kitchen")
        same = [_archive(test_db, repo, f"k{i}", 3) for i in range(3)]
        for i, a in enumerate(same):
            _change(test_db, a, "logs/app.log", "added" if i == 0 else "modified")
        _change(test_db, same[-1], "logs/zz.log")
        monkeypatch.setattr(search, "READ_BUDGET", 3)

        body = _search(test_client, admin_headers, "log")
        exact = test_client.get(
            f"/api/repositories/{repo.id}/search",
            params={"q": "log"},
            headers=admin_headers,
        ).json()["results"]

        shown = body["repositories"][0]["results"]
        assert body["total_capped"] is True
        assert shown[0]["first_seen_archive_id"] == same[0].id
        assert shown[0]["last_seen_archive_id"] == same[-1].id
        assert shown == [x for x in exact if x["path"] in {r["path"] for r in shown}]

    def test_budget_lists_repositories_it_never_reached(
        self, test_client, test_db, admin_headers, monkeypatch
    ):
        """Past the budget, a repository the read never reached is not a
        zero: it is listed as not searched, never silently left out."""
        from app.api import search

        monkeypatch.setattr(search, "READ_BUDGET", 3)
        photos = _repo(test_db, "Photos")
        old = _archive(test_db, photos, "p1", 1)
        for i in range(5):
            _change(test_db, old, f"pics/img-{i}.jpg")
        docs = _repo(test_db, "Docs")
        _change(test_db, _archive(test_db, docs, "d1", 2), "scan.jpg")
        _pro(test_db)

        body = _search(test_client, admin_headers, "jpg")

        assert [r["name"] for r in body["repositories"]] == ["Photos"]
        assert [r["name"] for r in body["not_searched"]] == ["Docs"]

    def test_nothing_unsearched_within_budget(
        self, test_client, test_db, admin_headers
    ):
        _seed_two_repos(test_db)
        assert _search(test_client, admin_headers, "invoice")["not_searched"] == []

    def test_non_ascii_capitals_match_through_the_index(
        self, test_client, test_db, admin_headers
    ):
        """FTS5 folds only ASCII case: the term is lowercased as the plain
        path lowercases it, so "Ärg" still finds "ärger.txt"."""
        _pro(test_db)
        repo = _repo(test_db, "kitchen")
        _change(test_db, _archive(test_db, repo, "k1", 1), "docs/ärger.txt")
        _index_ready(test_db)

        body = _search(test_client, admin_headers, "Ärg")
        per_repo = test_client.get(
            f"/api/repositories/{repo.id}/search",
            params={"q": "Ärg"},
            headers=admin_headers,
        ).json()

        assert [x["path"] for r in body["repositories"] for x in r["results"]] == [
            "docs/ärger.txt"
        ]
        assert [x["path"] for x in per_repo["results"]] == ["docs/ärger.txt"]

    def test_per_repo_route_uses_index_when_ready(
        self, test_client, test_db, admin_headers
    ):
        kitchen = _seed_two_repos(test_db)
        url = f"/api/repositories/{kitchen.id}/search"
        before = test_client.get(
            url, params={"q": "invoice"}, headers=admin_headers
        ).json()
        _index_ready(test_db)

        seen, after = _fts_statements(
            test_client, test_db, (url, {"q": "invoice"}, admin_headers)
        )

        assert seen
        assert after == before


@pytest.mark.unit
def test_versions_follow_archive_time_not_id(test_client, test_db, admin_headers):
    """An archive indexed later can be older (a re-sync): first and last seen
    follow the archive's start, as the per-repository search does."""
    _pro(test_db)
    repo = _repo(test_db, "nas")
    newer = _archive(test_db, repo, "newer", 9)
    older = _archive(test_db, repo, "older", 2)
    _change(test_db, newer, "docs/invoice.pdf", "modified")
    _change(test_db, older, "docs/invoice.pdf")

    row = _search(test_client, admin_headers, "invoice")["repositories"][0]["results"][
        0
    ]
    exact = test_client.get(
        f"/api/repositories/{repo.id}/search?q=invoice", headers=admin_headers
    ).json()["results"][0]

    assert row == exact
    assert row["first_seen_archive_id"] == older.id
