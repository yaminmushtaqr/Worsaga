"""Tests for the local full-text search index (textindex module)."""

import json
import sqlite3
from pathlib import Path

import pytest

from worsaga.cli import main
from worsaga.client import DownloadError, MoodleWriteAttemptError
from worsaga.demo import DemoMoodleClient
from worsaga.principal import scope_key
from worsaga.textindex import (
    TextIndexError,
    TextIndexStore,
    build_text_index,
    default_index_path,
    demo_index_path,
    fts_match_expression,
    material_fingerprint,
    search_text_index,
)
from worsaga.redact import REDACTED, remember_secret

SITE = "https://moodle.example.com"
USERID = 7

#: Every indexed document is keyed by the account that fetched it, so a
#: test reading the store directly has to name that account's scope.
SCOPE = scope_key(SITE, USERID)


class _MutableClient:
    """Minimal offline client whose course files can change between builds."""

    base_url = SITE
    #: A client that returns a course list has verified its identity by
    #: definition (the call injects the user id), so this fake says so.
    verified_userid = USERID

    def __init__(self):
        self.files = {
            "alpha-notes.txt": b"The alpha topic covers gradient descent.",
            "beta-notes.txt": b"The beta topic covers convex duality.",
        }
        self.module_ids = {"alpha-notes.txt": 100, "beta-notes.txt": 101}
        self.fail_contents = False
        self.raise_write_attempt = False

    def get_courses(self):
        return [{"id": 1, "shortname": "T101", "fullname": "Testing 101"}]

    def get_course_contents(self, course_id):
        if self.raise_write_attempt:
            raise MoodleWriteAttemptError("blocked write")
        if self.fail_contents:
            raise OSError("network down")
        modules = [
            {
                "id": self.module_ids[name],
                "name": name,
                "modname": "resource",
                "contents": [{
                    "type": "file",
                    "filename": name,
                    "filepath": "/",
                    "fileurl": f"{self.base_url}/pluginfile.php/{name}",
                    "filesize": len(data),
                    "timemodified": 1000,
                }],
            }
            for name, data in sorted(self.files.items())
        ]
        return [{"id": 10, "section": 1, "name": "Week 1", "modules": modules}]

    def download_file(self, fileurl):
        return self.files[fileurl.rsplit("/", 1)[-1]]


@pytest.fixture
def index_path(tmp_path):
    return tmp_path / "search.db"


@pytest.fixture
def env_index(index_path, monkeypatch):
    """Point WORSAGA_INDEX_PATH at a temp DB for CLI-level tests."""
    monkeypatch.setenv("WORSAGA_INDEX_PATH", str(index_path))
    return index_path


def _econ_course_id():
    for course in DemoMoodleClient().get_courses():
        if course.get("shortname") == "ECON101":
            return course["id"]
    raise AssertionError("demo dataset must include ECON101")


class TestMatchExpression:
    def test_terms_are_quoted(self):
        assert fts_match_expression("supply demand") == '"supply" "demand"'

    def test_operator_characters_are_neutralized(self):
        expr = fts_match_expression('a* NOT (b:c) -d')
        # Everything survives as quoted literals — no bare operators.
        assert expr == '"a*" "NOT" "(b:c)" "-d"'

    def test_embedded_quotes_are_doubled(self):
        assert fts_match_expression('say "hi"') == '"say" """hi"""'

    def test_empty_query(self):
        assert fts_match_expression("   ") == ""


class TestDefaultIndexPath:
    def test_env_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORSAGA_INDEX_PATH", str(tmp_path / "x.db"))
        assert default_index_path() == tmp_path / "x.db"

    def test_default_is_search_db(self, monkeypatch):
        monkeypatch.delenv("WORSAGA_INDEX_PATH", raising=False)
        assert default_index_path().name == "search.db"


class TestTextIndexStore:
    def test_symlinked_index_path_is_refused(self, tmp_path):
        """SQLite would follow the link and write indexed course text
        wherever it points; the store refuses to open it at all."""
        from worsaga.secureio import SecureWriteError

        real = tmp_path / "elsewhere.db"
        real.write_bytes(b"")
        link = tmp_path / "search.db"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("this environment cannot create symbolic links")
        with pytest.raises(SecureWriteError) as exc:
            TextIndexStore(link)
        assert "symbolic link" in str(exc.value)

    def test_deletes_are_secure_on_every_build(self, index_path):
        """Freed course text is zeroed regardless of SQLite compile flags."""
        with TextIndexStore(index_path) as store:
            assert store._conn.execute(
                "PRAGMA secure_delete"
            ).fetchone()[0] == 1

    def test_deleted_page_words_do_not_linger_in_the_file(self, index_path):
        """Removing a document erases its words from the index bytes.

        The core pragma covers what ordinary tables free; FTS5's own
        secure-delete option is what makes the inverted index erase a
        deleted page's entries instead of unlinking them behind a
        marker. The assertion uses a stem-stable prefix, because the
        porter tokenizer stores stemmed terms.
        """
        if sqlite3.sqlite_version_info < (3, 42, 0):
            pytest.skip("FTS5 secure-delete arrived in SQLite 3.42")
        with TextIndexStore(index_path) as store:
            self._put(store, pages=[(1, "the zzyzxmarker appears once")])
        assert b"zzyzxmark" in index_path.read_bytes()

        with TextIndexStore(index_path) as store:
            store.delete_missing(SITE, 1, keep_keys=set())
        assert b"zzyzxmark" not in index_path.read_bytes()

    def test_a_failed_secure_delete_setup_is_not_swallowed(
        self, index_path, monkeypatch,
    ):
        """On SQLite that has the option, failing to set it must surface.

        Swallowing the error would let deletions run with the lazy
        behaviour while the changelog promises otherwise; only builds
        without the option (before 3.42) may skip it.
        """
        if sqlite3.sqlite_version_info < (3, 42, 0):
            pytest.skip("FTS5 secure-delete arrived in SQLite 3.42")
        real_connect = sqlite3.connect

        class _RefusesSecureDelete:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if "secure-delete" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        monkeypatch.setattr(
            sqlite3, "connect",
            lambda *a, **kw: _RefusesSecureDelete(real_connect(*a, **kw)),
        )
        with pytest.raises(sqlite3.OperationalError):
            TextIndexStore(index_path)

    def test_a_rollback_that_fails_still_closes_the_file(self, index_path):
        """A ROLLBACK that raises (a disk gone away) must not leave the
        connection open, holding its write lock on the file."""
        store = TextIndexStore(index_path)
        connection = store._conn
        connection.execute("BEGIN IMMEDIATE")

        class _RollbackFails:
            in_transaction = True

            def execute(self, sql, *args):
                if sql == "ROLLBACK":
                    raise sqlite3.OperationalError("disk I/O error")
                return connection.execute(sql, *args)

            def close(self):
                connection.close()

        store._conn = _RollbackFails()
        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            store.close()
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        other = sqlite3.connect(index_path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()

    @pytest.mark.parametrize("write", [
        lambda store: store.record_course_rebuilt(SITE, 1),
        lambda store: store.purge_scope(SITE),
        lambda store: store.purge_unattributable(),
        lambda store: store.scrub_keys(SITE),
        lambda store: store.upsert_document(
            SITE, "1:doc", "fp1", {"course_id": 1}, [(1, "text")],
        ),
        lambda store: store.reconcile_course(SITE, 1, set()),
        lambda store: store.apply_enrolment(
            SITE, {1: "ECON101"}, now=1, disappeared_days=0,
            keep_unenrolled=False,
        ),
    ], ids=[
        "record_course_rebuilt", "purge_scope", "purge_unattributable",
        "scrub_keys", "upsert_document", "reconcile_course", "apply_enrolment",
    ])
    def test_a_write_sqlite_already_ended_raises_its_own_error(
        self, index_path, write,
    ):
        """A full disk ends the transaction itself, and is what is said.

        Rolling back again afterwards raised "no transaction is active"
        in its place.
        """
        store = TextIndexStore(index_path)
        connection = store._conn

        class _DiskFills:
            def execute(self, sql, *args):
                if sql == "COMMIT":
                    connection.execute("ROLLBACK")  # SQLite's own, on SQLITE_FULL
                    raise sqlite3.OperationalError("database or disk is full")
                return connection.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(connection, name)

        store._conn = _DiskFills()
        try:
            with pytest.raises(sqlite3.OperationalError, match="disk is full"):
                write(store)
            assert not connection.in_transaction
        finally:
            connection.close()

    def _put(self, store, *, doc_key="1:doc", pages=None, meta=None,
             fingerprint="fp1", scope=SITE):
        store.upsert_document(
            scope, doc_key, fingerprint,
            {
                "course_id": 1,
                "course_shortname": "ECON101",
                "section_name": "Week 3",
                "module_name": "Slides",
                "file_name": "week3.pdf",
                "file_type": "pdf",
                "view_url": f"{SITE}/mod/resource/view.php?id=10",
                **(meta or {}),
            },
            pages if pages is not None else [
                (1, "The supply curve shows quantity offered."),
                (2, "Elasticity measures responsiveness to price."),
            ],
        )

    def test_search_round_trip(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store)
            hits = store.search(SITE, "elasticity")
        assert len(hits) == 1
        hit = hits[0]
        assert hit["page"] == 2
        assert hit["file_name"] == "week3.pdf"
        assert hit["course_shortname"] == "ECON101"
        assert "[Elasticity]" in hit["snippet"]
        # bm25 idf is 0 for a term in half a two-page corpus; the score
        # only has to be non-negative and ordered, not positive.
        assert hit["score"] >= 0

    def test_stemming_matches_word_forms(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store)
            assert store.search(SITE, "measuring")  # porter stem of measures

    def test_site_scoping(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store)
            assert store.search("https://other.example.com", "supply") == []

    def test_course_filters(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store)
            assert store.search(SITE, "supply", course_id=1)
            assert store.search(SITE, "supply", course_id=2) == []
            assert store.search(SITE, "supply", course_shortname="econ101")
            assert store.search(SITE, "supply", course_shortname="CS210") == []

    @pytest.mark.parametrize("stored", ["CS210   LAB", "CS210\nLAB", " CS210\tLAB "])
    def test_a_code_is_matched_as_the_listing_shows_it(self, index_path, stored):
        # Stored as the site sent it, by this build or an earlier one, and
        # asked for as 'worsaga courses' shows it.
        with TextIndexStore(index_path) as store:
            self._put(store, meta={"course_shortname": stored})
            assert store.search(SITE, "supply", course_shortname="CS210 LAB")
            assert store.search(SITE, "supply", course_shortname="cs210 lab")
            # And the code asked for is read the same way.
            assert store.search(SITE, "supply", course_shortname="CS210  LAB")
            assert store.count_matches(
                SITE, "supply", (1,), course_shortname="CS210 LAB",
            ) == 1
            assert store.search(SITE, "supply", course_shortname="CS210") == []

    def test_a_code_two_courses_are_listed_under_asks_for_an_id(
        self, index_path,
    ):
        # Two courses whose codes differ only in spacing are listed alike.
        # Searched by that code, both courses' pages came back as one's.
        from worsaga.courses import CourseAmbiguousError

        with TextIndexStore(index_path) as store:
            self._put(store, scope=SCOPE, meta={"course_shortname": "CS210 LAB"})
            self._put(
                store, scope=SCOPE, doc_key="2:doc",
                meta={"course_id": 2, "course_shortname": "CS210  LAB"},
            )
        with pytest.raises(CourseAmbiguousError) as raised:
            search_text_index(
                SITE, "supply", course_shortname="CS210 LAB",
                index_path=index_path, principal=USERID,
            )
        assert sorted(c["id"] for c in raised.value.candidates) == [1, 2]
        assert "numeric id" in str(raised.value)
        # Each id still finds its own course.
        for course_id in (1, 2):
            hits = search_text_index(
                SITE, "supply", course_id=course_id, index_path=index_path,
                principal=USERID,
            )["hits"]
            assert {hit["course_id"] for hit in hits} == {course_id}

    def test_a_code_one_course_is_listed_under_finds_that_course(
        self, index_path,
    ):
        # The same course stored under two spellings of its code is still
        # one course. A code no course carries was not searched, and says
        # so rather than finding nothing.
        from worsaga.courses import CourseNotMatchedError

        with TextIndexStore(index_path) as store:
            self._put(store, scope=SCOPE, meta={"course_shortname": "CS210 LAB"})
            self._put(
                store, scope=SCOPE, doc_key="1:other",
                meta={"course_shortname": "CS210\tLAB", "file_name": "b.pdf"},
            )
        hits = search_text_index(
            SITE, "supply", course_shortname="cs210  lab",
            index_path=index_path, principal=USERID,
        )["hits"]
        assert {hit["file_name"] for hit in hits} == {"week3.pdf", "b.pdf"}
        with pytest.raises(CourseNotMatchedError, match="CS210 LAB"):
            search_text_index(
                SITE, "supply", course_shortname="AA101",
                index_path=index_path, principal=USERID,
            )

    def test_a_course_is_found_by_the_code_other_commands_take(
        self, index_path,
    ):
        from worsaga.courses import CourseAmbiguousError

        with TextIndexStore(index_path) as store:
            self._put(store, scope=SCOPE, meta={"course_shortname": "ECON101_2526"})
            self._put(
                store, scope=SCOPE, doc_key="2:doc",
                meta={"course_id": 2, "course_shortname": "CS210_2526"},
            )
            self._put(
                store, scope=SCOPE, doc_key="3:doc",
                meta={"course_id": 3, "course_shortname": "CS210_2425"},
            )
        found = search_text_index(
            SITE, "supply", course_shortname="econ101", index_path=index_path,
            principal=USERID,
        )
        assert {hit["course_id"] for hit in found["hits"]} == {1}
        assert found["course_indexed"] is True
        assert found["course"] == {"id": 1, "shortname": "ECON101_2526"}
        with pytest.raises(CourseAmbiguousError, match="id 2.*id 3"):
            search_text_index(
                SITE, "supply", course_shortname="CS210",
                index_path=index_path, principal=USERID,
            )

    def test_a_course_with_nothing_indexed_is_told_from_no_match(
        self, index_path,
    ):
        with TextIndexStore(index_path) as store:
            self._put(store, scope=SCOPE)

        def _indexed(**asked):
            return search_text_index(
                SITE, "supply", index_path=index_path, principal=USERID, **asked,
            )["course_indexed"]

        assert _indexed(course_id=1) is True
        assert _indexed(course_id=2) is False
        assert _indexed() is None

    def test_an_empty_index_answers_a_code_as_empty(self, index_path):
        # Before the first build every code is unknown; what to say is
        # that nothing is indexed.
        found = search_text_index(
            SITE, "supply", course_shortname="AA101", index_path=index_path,
            principal=USERID,
        )
        assert found["hits"] == [] and found["index"]["documents"] == 0
        assert found["course_indexed"] is False

    def test_a_blank_code_is_refused_and_not_read_as_a_course_without_one(
        self, index_path,
    ):
        from worsaga.courses import CourseResolutionError

        with TextIndexStore(index_path) as store:
            self._put(store, scope=SCOPE, meta={"course_shortname": ""})
        for blank in ("", "   "):
            with pytest.raises(CourseResolutionError, match="blank"):
                search_text_index(
                    SITE, "supply", course_shortname=blank,
                    index_path=index_path, principal=USERID,
                )

    def test_reindex_replaces_pages(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store)
            self._put(store, pages=[(1, "Entirely new content only.")],
                      fingerprint="fp2")
            assert store.search(SITE, "supply") == []
            assert store.search(SITE, "entirely")
            assert store.get_fingerprint(SITE, "1:doc") == "fp2"

    def test_empty_pages_are_skipped(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store, pages=[(1, "  "), (2, "real text")])
            stats = store.stats(SITE)
        assert stats["pages"] == 1

    def test_operator_heavy_query_does_not_crash(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store)
            for query in ('"unbalanced', "a NEAR b", "col:val", "(", "-x *"):
                store.search(SITE, query)  # must not raise

    def test_token_values_redacted_in_stored_text(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store, pages=[
                (1, "See https://x.example/f.pdf?token=SECRETVALUE now"),
            ], meta={"view_url": f"{SITE}/view.php?wstoken=SECRETVALUE"})
        conn = sqlite3.connect(index_path)
        try:
            page_text = conn.execute("SELECT text FROM pages").fetchone()[0]
            view_url = conn.execute(
                "SELECT view_url FROM documents"
            ).fetchone()[0]
        finally:
            conn.close()
        assert "SECRETVALUE" not in page_text
        assert f"token={REDACTED}" in page_text
        assert "SECRETVALUE" not in view_url

    def test_stats(self, index_path):
        with TextIndexStore(index_path) as store:
            self._put(store)
            self._put(store, doc_key="1:other")
            stats = store.stats(SITE)
        assert stats["documents"] == 2
        assert stats["pages"] == 4
        assert stats["courses"] == 1
        assert stats["last_indexed_at"] is not None

    def test_stats_empty_site(self, index_path):
        with TextIndexStore(index_path) as store:
            stats = store.stats(SITE)
        assert stats == {
            "documents": 0, "pages": 0, "courses": 0,
            "last_indexed_at": None,
        }


class TestBuildTextIndex:
    def test_build_and_search_demo(self, index_path):
        client = DemoMoodleClient()
        result = build_text_index(client, index_path=index_path)
        assert result["files_indexed"] > 0
        assert result["pages_indexed"] > 0
        assert not result["budget_exhausted"]

        found = search_text_index(
            client.base_url, "elasticity", index_path=index_path,
        )
        assert found["hits"]
        assert any(
            "elasticity" in hit["snippet"].lower() for hit in found["hits"]
        )

    def test_rerun_skips_unchanged(self, index_path):
        client = DemoMoodleClient()
        build_text_index(client, index_path=index_path)
        again = build_text_index(client, index_path=index_path)
        assert again["files_indexed"] == 0
        assert again["files_unchanged"] > 0

    def test_budget_exhaustion_resumes(self, index_path):
        client = DemoMoodleClient()
        first = build_text_index(client, index_path=index_path, max_files=1)
        assert first["files_indexed"] == 1
        assert first["budget_exhausted"]
        assert any("budget" in w for w in first["warnings"])
        second = build_text_index(client, index_path=index_path)
        # The first run's file is skipped as unchanged; the rest proceed.
        assert second["files_unchanged"] >= 1
        assert second["files_indexed"] > 0

    def test_course_scope(self, index_path):
        client = DemoMoodleClient()
        result = build_text_index(
            client, course_id=_econ_course_id(), index_path=index_path,
        )
        assert [c["course_shortname"] for c in result["courses"]] == ["ECON101"]

    def test_week_scope(self, index_path):
        client = DemoMoodleClient()
        result = build_text_index(
            client, course_id=_econ_course_id(), week=3,
            index_path=index_path,
        )
        assert result["files_indexed"] > 0
        found = search_text_index(
            client.base_url, "opportunity cost", index_path=index_path,
        )
        assert found["hits"] == []  # week 1 content not indexed

    def test_a_week_no_course_has_is_a_failed_build(self, index_path):
        client = DemoMoodleClient()
        result = build_text_index(
            client, course="ECON101", week=99, index_path=index_path,
        )
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "week_not_found"
        assert any(
            "no section matching week '99' in course ECON101" in warning
            for warning in result["warnings"]
        )
        # Asked of every course, one that has the week is enough.
        assert build_text_index(
            client, week=3, index_path=index_path,
        )["outcome"] == "success"

    def test_a_new_reading_of_files_reads_them_again(
        self, index_path, monkeypatch,
    ):
        from worsaga import textindex

        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        monkeypatch.setattr(textindex, "TEXT_VERSION", 10_000)
        again = build_text_index(client, index_path=index_path)
        assert again["files_indexed"] == 2
        assert build_text_index(
            client, index_path=index_path,
        )["files_unchanged"] == 2

    def test_a_course_with_two_codes_is_given_the_one_asked_for(self, index_path):
        with TextIndexStore(index_path) as store:
            for number, code in enumerate(("AAA", "ZZZ")):
                store.upsert_document(
                    SCOPE, f"1:{number}", "fp",
                    {"course_id": 1, "course_shortname": code}, [(1, "supply")],
                )
        for asked, code in (("AAA", "AAA"), ("ZZZ", "ZZZ"), ("ZZ", "ZZZ")):
            assert search_text_index(
                SITE, "supply", course_shortname=asked, index_path=index_path,
                principal=USERID,
            )["course"] == {"id": 1, "shortname": code}

    def test_no_courses_at_all_have_no_such_week(self, index_path):
        client = _MutableClient()
        client.get_courses = list
        result = build_text_index(client, index_path=index_path, week=99)
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "week_not_found"

    @pytest.mark.parametrize("script", [
        "/pluginfile.php/55/mod_resource/content/3/a.txt",
        "/draftfile.php/9/user/draft/3/a.txt",
        "/PluginFile.php/55/mod_resource/content/3/a.txt",
        "/DraftFile.php/9/user/draft/3/a.txt",
    ])
    @pytest.mark.parametrize(("extra", "kept"), [
        ("sesskey", "sesskey"), ("access_token", "access_token"),
        ("SessKey", "SessKey"), ("sesskey%20", "sesskey+"),
        ("%2573esskey", "%2573esskey"),
    ])
    def test_a_link_with_a_credential_in_it_outlives_the_upgrade(
        self, index_path, extra, kept, script,
    ):
        """0.8.2 left "sesskey" in a key, which no listing builds now.

        *kept* is how it spelt the parameter in the key it stored.
        """
        from worsaga.client import DownloadError

        client = _MutableClient()
        client.files = {"a.txt": b"The duality theorem."}
        client.module_ids = {"a.txt": 100}
        contents = client.get_course_contents
        def _contents(course_id):
            sections = contents(course_id)
            sections[0]["modules"][0]["contents"][0]["fileurl"] = (
                f"{SITE}{script}?{extra}=example&forcedownload=1"
            )
            return sections

        client.get_course_contents = _contents
        client.download_file = lambda url: b"The duality theorem."
        build_text_index(client, index_path=index_path)
        conn = sqlite3.connect(index_path, isolation_level=None)
        conn.execute("UPDATE documents SET doc_key = ?, fingerprint = 'old'", (
            f"1:100:a.txt:/|{script}?{kept}=example&forcedownload=1",
        ))
        conn.close()

        def _refuse(fileurl):
            raise DownloadError("network", "no answer")

        client.download_file = _refuse
        result = build_text_index(client, index_path=index_path)
        assert (result["files_failed"], result["files_removed"]) == (1, 0)
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

    def test_a_week_is_not_called_missing_while_a_course_went_unread(
        self, index_path,
    ):
        client = _MutableClient()
        contents = client.get_course_contents
        client.get_courses = lambda: [
            {"id": n, "shortname": f"T10{n}", "fullname": "Testing"}
            for n in (1, 2)
        ]

        def _one_fails(course_id):
            if course_id == 2:
                raise OSError("network down")
            return contents(course_id)

        client.get_course_contents = _one_fails
        result = build_text_index(client, index_path=index_path, week=9)
        assert result["outcome"] == "partial"
        assert "failure_reason" not in result
        [said] = [w for w in result["warnings"] if "no section matching" in w]
        assert "in course" not in said

    def test_a_file_activity_saved_again_is_the_same_file(
        self, index_path, monkeypatch,
    ):
        """Its link's revision moved, and nothing else about the file."""
        from worsaga import cache, materials

        client = _MutableClient()
        links = {"revision": 3}
        contents = client.get_course_contents

        def _contents(course_id):
            sections = contents(course_id)
            for module in sections[0]["modules"]:
                for record in module["contents"]:
                    record["fileurl"] = (
                        f"{SITE}/webservice/pluginfile.php/55/mod_resource/"
                        f"content/{links['revision']}/{record['filename']}"
                    )
            return sections

        client.get_course_contents = _contents
        # As an earlier Worsaga filed them, revision and all.
        with monkeypatch.context() as before:
            before.setattr(materials, "without_link_revision", lambda text: text)
            before.setattr(cache, "without_link_revision", lambda text: text)
            build_text_index(client, index_path=index_path)
            links["revision"] = 4
            build_text_index(client, index_path=index_path, week=1)
        conn = sqlite3.connect(index_path)
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone() == (4,)
        conn.close()

        links["revision"] = 5
        build_text_index(client, index_path=index_path)
        links["revision"] = 6
        again = build_text_index(client, index_path=index_path)
        assert (again["files_indexed"], again["files_unchanged"]) == (0, 2)
        assert again["index"]["documents"] == 2

    def test_the_copy_indexed_last_stays_whichever_key_it_is_under(
        self, index_path,
    ):
        key = "1:55:{}/pluginfile.php/9/mod_resource/content/{}/a.pdf".format
        with TextIndexStore(index_path) as store:
            for revision, text, now in (
                (1, "oldest", 1), ("-", "older", 2), (2, "newest", 3),
            ):
                store.upsert_document(
                    SCOPE, key(SITE, revision), text, {"course_id": 1},
                    [(1, f"{text} words")], now=now,
                )
            assert store.scrub_keys(SCOPE) == 2
            assert [len(store.search(SCOPE, text)) for text in (
                "oldest", "older", "newest",
            )] == [0, 0, 1]
            assert store._conn.execute(
                "SELECT doc_key FROM documents",
            ).fetchall() == [(key(SITE, "-"),)]

    def test_a_file_named_like_a_token_outlives_the_upgrade(
        self, index_path, monkeypatch,
    ):
        """Its key carries a digest, which was taken over the revision too.

        The row moved to a key no listing has, the file was fetched as a
        new one, and with the download failing the only copy was removed.
        """
        from worsaga import cache, materials
        from worsaga.client import DownloadError

        client = _MutableClient()
        name = "0123456789abcdef" * 2 + ".txt"
        client.files = {name: b"The duality theorem."}
        client.module_ids = {name: 100}
        contents = client.get_course_contents

        def _contents(course_id):
            sections = contents(course_id)
            for module in sections[0]["modules"]:
                for record in module["contents"]:
                    record["fileurl"] = (
                        f"{SITE}/webservice/pluginfile.php/55/mod_resource/"
                        f"content/3/{record['filename']}"
                    )
            return sections

        client.get_course_contents = _contents
        with monkeypatch.context() as before:
            before.setattr(materials, "without_link_revision", lambda text: text)
            before.setattr(cache, "without_link_revision", lambda text: text)
            # The key as built, before keys were cleaned.
            before.setattr(materials, "sanitize_key", str)
            before.setattr("worsaga.textindex.sanitize_key", str)
            built = build_text_index(client, index_path=index_path)
        assert built["files_indexed"] == 1

        def _refuse(fileurl):
            raise DownloadError("network", "no answer")

        client.download_file = _refuse
        result = build_text_index(client, index_path=index_path)
        assert (result["files_removed"], result["index"]["documents"]) == (0, 1)
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

    def test_unknown_course_raises(self, index_path):
        with pytest.raises(ValueError):
            build_text_index(
                DemoMoodleClient(), course_id=999999, index_path=index_path,
            )

    @pytest.mark.parametrize("named", ["1", 1, "T101"], ids=repr)
    def test_a_course_the_site_lists_by_digits_is_indexed(
        self, index_path, named,
    ):
        """A course id sent as "1" is the course asked for as 1.

        Through the real client, whose course list accepts an id spelt
        in digits: the course was listed, resolved, and then reported as
        no enrolled course with that id.
        """
        from unittest.mock import patch

        from worsaga.client import MoodleClient
        from worsaga.config import MoodleConfig

        files = _MutableClient()
        client = MoodleClient(MoodleConfig(url=SITE, token="fake", userid=USERID))
        client._userid = USERID
        client.download_file = files.download_file

        def _call(function, **params):
            if function == "core_enrol_get_users_courses":
                return [{"id": "1", "shortname": "T101", "fullname": "Testing"}]
            assert function == "core_course_get_contents"
            assert params == {"courseid": 1}
            return files.get_course_contents(1)

        with patch.object(client, "call", side_effect=_call):
            result = build_text_index(
                client, course=named, index_path=index_path,
            )
        assert [c["course_id"] for c in result["courses"]] == [1]
        assert result["files_indexed"] == 2
        assert search_text_index(
            SITE, "gradient", index_path=index_path, course_id=1,
            principal=USERID,
        )["hits"]

    def test_no_token_leak_in_results(self, index_path):
        client = DemoMoodleClient()
        result = build_text_index(client, index_path=index_path)
        found = search_text_index(
            client.base_url, "elasticity", index_path=index_path,
        )
        for payload in (result, found):
            text = json.dumps(payload).lower()
            assert "file_url" not in text
            assert "wstoken" not in text

    def test_fingerprint_changes_with_metadata(self):
        base = {"dedupe_key": "k", "file_name": "a.pdf",
                "file_size": 10, "time_modified": 100}
        assert material_fingerprint(base) != material_fingerprint(
            {**base, "time_modified": 200}
        )


class TestDeletionReconciliation:
    def test_deleted_file_is_removed_from_index(self, index_path):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        assert search_text_index(SITE, "alpha", index_path=index_path)["hits"]

        del client.files["alpha-notes.txt"]
        result = build_text_index(client, index_path=index_path)

        assert result["files_removed"] == 1
        assert search_text_index(SITE, "alpha", index_path=index_path)["hits"] == []
        assert search_text_index(SITE, "beta", index_path=index_path)["hits"]
        assert result["index"]["documents"] == 1

    def test_renamed_file_is_replaced_not_duplicated(self, index_path):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)

        data = client.files.pop("alpha-notes.txt")
        client.files["alpha-renamed.txt"] = data
        client.module_ids["alpha-renamed.txt"] = 100
        result = build_text_index(client, index_path=index_path)

        assert result["files_removed"] == 1
        assert result["files_indexed"] == 1
        assert result["index"]["documents"] == 2

    def test_week_scoped_build_never_removes(self, index_path):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)

        del client.files["alpha-notes.txt"]
        result = build_text_index(client, week=1, index_path=index_path)

        assert result["files_removed"] == 0
        assert result["index"]["documents"] == 2
        assert search_text_index(SITE, "alpha", index_path=index_path)["hits"]

    def test_failed_contents_fetch_never_removes(self, index_path):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)

        client.fail_contents = True
        result = build_text_index(client, index_path=index_path)

        assert result["files_removed"] == 0
        assert result["index"]["documents"] == 2
        assert any("contents fetch failed" in w for w in result["warnings"])

    def test_budget_exhaustion_never_removes_unfetched(self, index_path):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)

        # Touch both files so both need re-fetching, then allow only one.
        for name in list(client.files):
            client.files[name] += b" updated"
        result = build_text_index(client, index_path=index_path, max_files=1)

        assert result["budget_exhausted"]
        assert result["files_removed"] == 0
        assert result["index"]["documents"] == 2


class TestSafetyInvariants:
    def test_write_attempt_error_propagates(self, index_path):
        client = _MutableClient()
        client.raise_write_attempt = True
        with pytest.raises(MoodleWriteAttemptError):
            build_text_index(client, index_path=index_path)

    def test_build_response_is_sanitized(self, index_path):
        client = _MutableClient()
        courses = [{"id": 1, "shortname": "T101 token=SECRET1234",
                    "fullname": "Testing"}]
        client.get_courses = lambda: courses
        result = build_text_index(client, index_path=index_path)
        text = json.dumps(result)
        assert "SECRET1234" not in text
        assert f"token={REDACTED}" in text


class TestPurgeLeavesNoUnreachableText:
    """A purge that orphans pages is worse than one that fails.

    Pages hold extracted course text and are reachable only through their
    document. Delete the document but not its pages and the text is still
    in the file, matched by no search, and removable by no later purge:
    unreachable text nothing can clear out, which is the one outcome a
    privacy operation must never produce.
    """

    def _orphans(self, path):
        conn = sqlite3.connect(path)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM pages WHERE doc_id NOT IN"
                " (SELECT id FROM documents)"
            ).fetchone()[0]
        finally:
            conn.close()

    def test_a_plain_purge_leaves_nothing_behind(self, index_path):
        build_text_index(_MutableClient(), index_path=index_path)
        with TextIndexStore(index_path) as store:
            assert store.purge_scope(SCOPE) > 0
        assert self._orphans(index_path) == 0

    def test_a_document_written_during_the_purge_is_not_orphaned(
        self, index_path,
    ):
        """The window the id list opened.

        A document arriving between "read the ids" and "delete by scope"
        was deleted by the second and missed by the first, so its pages
        outlived it. Reading the ids inside the same transaction closes
        the window; this drives a write into it to prove that.
        """
        build_text_index(_MutableClient(), index_path=index_path)

        class _InsertsOnBegin:
            """Slips a document in just as the purge takes its lock."""

            def __init__(self, conn, path):
                self._conn = conn
                self._path = path
                self._done = False

            def execute(self, sql, *args):
                if sql.strip().upper().startswith("BEGIN") and not self._done:
                    self._done = True
                    other = sqlite3.connect(self._path, isolation_level=None)
                    try:
                        other.execute(
                            "INSERT INTO documents (site, doc_key, course_id,"
                            " course_shortname, file_name, fingerprint,"
                            " page_count, indexed_at)"
                            " VALUES (?, 'late:doc', 1, 'ECON101',"
                            " 'late.pdf', 'fp', 1, 1)", (SCOPE,),
                        )
                        doc_id = other.execute(
                            "SELECT id FROM documents WHERE doc_key = 'late:doc'"
                        ).fetchone()[0]
                        other.execute(
                            "INSERT INTO pages (text, doc_id, page)"
                            " VALUES ('late arriving course text', ?, 1)",
                            (doc_id,),
                        )
                    finally:
                        other.close()
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        with TextIndexStore(index_path) as store:
            store._conn = _InsertsOnBegin(store._conn, index_path)
            store.purge_scope(SCOPE)

        assert self._orphans(index_path) == 0
        assert b"late arriving course text" not in Path(index_path).read_bytes()


class TestDemoWritesIntoItsOwnIndex:
    """Demo mode fabricates course text; it must not land in a real index."""

    def test_a_demo_build_leaves_the_real_index_alone(self, env_index):
        build_text_index(DemoMoodleClient(), max_files=2)
        assert not Path(env_index).exists()
        assert demo_index_path(env_index).exists()

    def test_a_demo_search_reads_what_a_demo_build_wrote(self, env_index):
        build_text_index(DemoMoodleClient(), max_files=3)
        result = search_text_index(DemoMoodleClient().base_url, "elasticity")
        assert result["hits"]
        assert str(demo_index_path(env_index)) == result["index_path"]

    def test_a_real_search_never_reads_the_demo_index(self, env_index):
        build_text_index(DemoMoodleClient(), max_files=3)
        result = search_text_index(SITE, "elasticity")
        assert result["hits"] == []
        assert result["index"]["documents"] == 0

    def test_an_explicit_path_always_wins(self, env_index, tmp_path):
        """A caller naming a file has said that file is fine."""
        chosen = tmp_path / "chosen.db"
        build_text_index(DemoMoodleClient(), index_path=chosen, max_files=2)
        assert chosen.exists()
        assert not demo_index_path(env_index).exists()

    def test_the_demo_file_sits_beside_whatever_was_configured(self, tmp_path):
        target = tmp_path / "deep" / "custom-name.db"
        assert demo_index_path(target) == tmp_path / "deep" / "custom-name-demo.db"


class TestCliSurface:
    def test_index_then_search_text(self, env_index, capsys):
        main(["--demo", "index", "-q"])
        out = capsys.readouterr().out
        assert "Indexed" in out

        main(["--demo", "search-text", "elasticity"])
        out = capsys.readouterr().out
        assert "match(es)" in out
        assert "ECON101" in out

    def test_search_text_json(self, env_index, capsys):
        main(["--demo", "index", "-q"])
        capsys.readouterr()
        main(["--demo", "--json", "search-text", "elasticity", "--limit", "5"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["hits"]
        assert len(payload["hits"]) <= 5
        text = json.dumps(payload).lower()
        assert "file_url" not in text
        assert "wstoken" not in text

    def test_search_text_course_filter(self, env_index, capsys):
        main(["--demo", "index", "-q"])
        capsys.readouterr()
        main(["--demo", "--json", "search-text", "elasticity",
              "--course", "CS210"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["hits"] == []

    def test_a_code_cut_short_says_which_course_was_searched(
        self, env_index, capsys,
    ):
        main(["--demo", "index", "-q"])
        capsys.readouterr()
        main(["--demo", "search-text", "elasticity", "--course", "ECON1"])
        assert capsys.readouterr().out.startswith("Course: ECON101 (for 'ECON1')\n")
        main(["--demo", "search-text", "elasticity", "--course", "econ101"])
        assert "Course:" not in capsys.readouterr().out

    def test_search_text_before_index(self, env_index, capsys):
        main(["--demo", "search-text", "anything"])
        out = capsys.readouterr().out
        assert "worsaga index" in out

    def test_index_json(self, env_index, capsys):
        main(["--demo", "--json", "index"])
        payload = json.loads(capsys.readouterr().out)
        assert payload["files_indexed"] > 0
        assert payload["index"]["documents"] == payload["files_indexed"]


class TestMcpSurface:
    def test_build_search_and_export(self, env_index):
        from unittest.mock import patch

        from worsaga import mcp_server

        client = DemoMoodleClient()
        with patch.object(mcp_server, "_get_client", return_value=client):
            built = mcp_server.build_search_index()
            assert built["files_indexed"] > 0

            found = mcp_server.search_text("elasticity", limit=3)
            assert found["hits"]
            assert len(found["hits"]) <= 3
            text = json.dumps(found).lower()
            assert "file_url" not in text
            assert "wstoken" not in text

    def test_search_text_unknown_index(self, env_index):
        from unittest.mock import patch

        from worsaga import mcp_server

        client = DemoMoodleClient()
        with patch.object(mcp_server, "_get_client", return_value=client):
            found = mcp_server.search_text("nothing indexed yet")
            assert found["hits"] == []
            assert found["index"]["documents"] == 0

    def test_numeric_course_filter_keeps_search_text_offline(self, env_index):
        """search_text documents "no network" -- a numeric filter must honour it.

        The index is built enrolment-scoped, so filtering it by id cannot
        widen what it holds; resolving the id against the course list would
        turn a local query into a Moodle round-trip.
        """
        from unittest.mock import patch

        from worsaga import mcp_server

        course_id = _econ_course_id()
        with patch.object(mcp_server, "_get_client", return_value=DemoMoodleClient()):
            mcp_server.build_search_index()

        class _OfflineClient(DemoMoodleClient):
            base_url = DemoMoodleClient.base_url

            def get_courses(self):
                raise AssertionError("search_text must not contact Moodle")

        with patch.object(mcp_server, "_get_client", return_value=_OfflineClient()):
            found = mcp_server.search_text("elasticity", course_id=course_id)
            assert found["hits"]
            # An id that was never indexed is simply zero local hits.
            missing = mcp_server.search_text("elasticity", course_id=999999)
            assert missing["hits"] == []


class _ThreeCourseClient(_MutableClient):
    """Three courses, any of which can be made to fail its contents fetch."""

    def __init__(self):
        super().__init__()
        self.failing = set()

    def get_courses(self):
        return [
            {"id": 1, "shortname": "ECON101"},
            {"id": 2, "shortname": "CS210"},
            {"id": 3, "shortname": "PSY110"},
        ]

    def get_course_contents(self, course_id):
        if course_id in self.failing:
            raise OSError("network down")
        return super().get_course_contents(course_id)


class TestBuildOutcome:
    """Zero counts cannot say whether a build found nothing or never ran."""

    def test_an_ordinary_build_is_a_success(self, index_path):
        result = build_text_index(_MutableClient(), index_path=index_path)
        assert result["outcome"] == "success"
        assert result["write_refused"] is False
        assert result["courses_failed"] == 0
        assert "failure_reason" not in result

    def test_nothing_new_is_still_a_success(self, index_path):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        again = build_text_index(client, index_path=index_path)
        assert again["files_indexed"] == 0
        assert again["outcome"] == "success"

    def test_no_courses_at_all_is_a_success(self, index_path):
        """Legitimately empty is not the same as failed."""
        client = _MutableClient()
        client.get_courses = lambda: []
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "success"
        assert result["courses"] == []

    def test_a_failed_file_does_not_change_the_outcome(self, index_path):
        from worsaga.client import DownloadError

        client = _MutableClient()

        def _refuse(fileurl):
            raise DownloadError("http_error", "404 for that file")

        client.download_file = _refuse
        result = build_text_index(client, index_path=index_path)
        assert result["files_failed"] == 2
        assert result["outcome"] == "success"

    def test_an_unverified_account_is_a_failure_with_its_own_reason(
        self, index_path,
    ):
        client = _MutableClient()
        client.verified_userid = None
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "unverified_account"
        assert result["write_refused"] is False
        assert result["files_indexed"] == 0
        assert [w for w in result["warnings"] if "verified no Moodle" in w]

    def test_every_course_failing_is_a_failure(self, index_path):
        client = _ThreeCourseClient()
        client.failing = {1, 2, 3}
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "fetch_failed"
        assert result["write_refused"] is False
        assert result["courses_failed"] == 3
        assert result["courses"] == []

    def test_the_one_course_asked_for_failing_is_a_failure(self, index_path):
        client = _ThreeCourseClient()
        client.failing = {2}
        result = build_text_index(client, course_id=2, index_path=index_path)
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "fetch_failed"

    def test_some_courses_failing_is_partial(self, index_path):
        client = _ThreeCourseClient()
        client.failing = {2}
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "partial"
        assert result["courses_failed"] == 1
        assert "failure_reason" not in result
        assert [c["course_shortname"] for c in result["courses"]] == [
            "ECON101", "PSY110",
        ]

    def test_a_build_stopped_by_its_budget_did_not_fail_the_rest(
        self, index_path,
    ):
        """Courses the budget never reached were not tried, so not failed."""
        client = _ThreeCourseClient()
        result = build_text_index(client, index_path=index_path, max_files=1)
        assert result["budget_exhausted"] is True
        assert result["outcome"] == "success"
        assert result["courses_failed"] == 0


def _docx(text):
    """Return the bytes of a minimal DOCX whose body is *text*."""
    import io
    import zipfile

    body = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/'
        'wordprocessingml/2006/main"><w:body><w:p><w:r>'
        f"<w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", body)
    return buffer.getvalue()


class _DownloadCountingClient(_MutableClient):
    def __init__(self):
        super().__init__()
        self.downloads = 0

    def download_file(self, fileurl):
        self.downloads += 1
        return super().download_file(fileurl)


class TestAFileThatCouldNotBeReadIsNotAnIndexedFile:
    """No pages and a reason why is a failure, not an empty document."""

    def _client(self, name, data):
        client = _DownloadCountingClient()
        client.files = {name: data}
        client.module_ids = {name: 100}
        return client

    @pytest.mark.parametrize("name", ["deck.pptx", "notes.docx", "paper.pdf"])
    def test_it_is_counted_as_failed_and_asked_for_once(self, index_path, name):
        client = self._client(name, b"this is not that kind of file")
        result = build_text_index(client, index_path=index_path)

        assert (result["files_indexed"], result["files_failed"]) == (0, 1)
        assert result["index"]["documents"] == 0
        assert [w for w in result["warnings"] if "could not be parsed" in w]
        # Not recorded as indexed, and not downloaded again to find out
        # the same thing: still a failed file, and the warning says why
        # nothing was fetched.
        again = build_text_index(client, index_path=index_path)
        assert (again["files_indexed"], again["files_failed"]) == (0, 1)
        assert again["files_unchanged"] == 0
        assert again["outcome"] == "success"
        assert [w for w in again["warnings"] if "has not changed" in w]
        assert client.downloads == 1

    def test_the_copy_already_indexed_is_kept(self, index_path):
        client = self._client("notes.docx", _docx("Convex duality notes"))
        first = build_text_index(client, index_path=index_path)
        assert first["files_indexed"] == 1
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

        # Re-uploaded, and this time the bytes are not a document.
        client.files["notes.docx"] = b"truncated in transit"
        result = build_text_index(client, index_path=index_path)

        assert (result["files_indexed"], result["files_failed"]) == (0, 1)
        assert result["files_removed"] == 0
        assert result["index"]["documents"] == 1
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

    def test_nor_does_a_damaged_one_with_nothing_left_replace_it(
        self, index_path,
    ):
        """It opens, repaired, with its pages and nothing on them."""
        pytest.importorskip("pymupdf")
        from worsaga.demo import _render_pdf

        whole = _render_pdf([["Convex duality notes"], ["Page two"]])
        client = self._client("notes.pdf", whole)
        assert build_text_index(client, index_path=index_path)["files_indexed"] == 1

        client.files["notes.pdf"] = whole[: whole.index(b"5 0 obj")]
        result = build_text_index(client, index_path=index_path)

        assert (result["files_indexed"], result["files_failed"]) == (0, 1)
        assert [w for w in result["warnings"] if "damaged" in w]
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

    def test_a_file_that_reads_as_empty_is_still_indexed(self, index_path):
        """Read, and nothing in it: there is no reason to give."""
        client = self._client("blank.txt", b"   \n")
        result = build_text_index(client, index_path=index_path)
        assert (result["files_indexed"], result["files_failed"]) == (1, 0)
        again = build_text_index(client, index_path=index_path)
        assert again["files_unchanged"] == 1
        assert client.downloads == 1


def _pptx(*slides):
    """Return a PPTX-shaped archive whose slides are the given XML bytes."""
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for number, body in enumerate(slides, 1):
            archive.writestr(f"ppt/slides/slide{number}.xml", body)
    return buffer.getvalue()


def _slide(text):
    return (
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/'
        'presentationml/2006/main" xmlns:a="http://schemas.openxmlformats'
        '.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:p>'
        f"<a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree>"
        "</p:cSld></p:sld>"
    ).encode()


def _failures_on_record(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT doc_key, fingerprint, version FROM extraction_failures"
        ).fetchall()
    finally:
        conn.close()


class TestAFailedExtractionIsRemembered:
    """By the file's fingerprint and the Worsaga that failed, and no longer.

    A file that could not be read used to be downloaded again by every
    build, to fail the same way, and with a small file budget it used the
    budget up before any file behind it was reached.
    """

    BROKEN = b"this is not that kind of file"

    def _client(self, **files):
        client = _DownloadCountingClient()
        client.files = {name.replace("_", "."): data for name, data in files.items()}
        client.module_ids = {
            name: 100 + position for position, name in enumerate(client.files)
        }
        return client

    def test_what_is_on_record_is_a_fingerprint_and_a_version(self, index_path):
        import worsaga

        build_text_index(self._client(deck_pptx=self.BROKEN), index_path=index_path)
        [(doc_key, fingerprint, version)] = _failures_on_record(index_path)
        assert doc_key.startswith("1:") and len(fingerprint) == 64
        assert version == worsaga.__version__

    def test_an_index_from_before_there_was_a_record_gains_one(
        self, index_path,
    ):
        """The table is new and the index format's version is not."""
        client = self._client(deck_pptx=self.BROKEN, b_txt=b"convex duality")
        with TextIndexStore(index_path):
            pass
        conn = sqlite3.connect(index_path, isolation_level=None)
        try:
            conn.execute("DROP TABLE extraction_failures")
        finally:
            conn.close()

        for _ in range(2):
            result = build_text_index(client, index_path=index_path)
            assert result["files_failed"] == 1
        assert client.downloads == 2
        assert len(_failures_on_record(index_path)) == 1
        # And once it is there, opening the index goes back to writing
        # nothing.
        digest = _file_digest(index_path)
        search_text_index(SITE, "duality", index_path=index_path)
        assert _file_digest(index_path) == digest

    def test_a_file_that_changed_is_tried_again(self, index_path):
        client = self._client(deck_pptx=self.BROKEN)
        build_text_index(client, index_path=index_path)
        build_text_index(client, index_path=index_path)
        assert client.downloads == 1

        client.files["deck.pptx"] = _pptx(_slide("Opportunity cost"))
        fixed = build_text_index(client, index_path=index_path)
        assert (fixed["files_indexed"], fixed["files_failed"]) == (1, 0)
        assert client.downloads == 2
        assert _failures_on_record(index_path) == []
        assert search_text_index(SITE, "opportunity", index_path=index_path)["hits"]

        after = build_text_index(client, index_path=index_path)
        assert (after["files_unchanged"], after["files_failed"]) == (1, 0)
        assert client.downloads == 2

    def test_a_file_that_changed_and_still_fails_is_recorded_afresh(
        self, index_path,
    ):
        client = self._client(deck_pptx=self.BROKEN)
        build_text_index(client, index_path=index_path)
        [(_, first, _)] = _failures_on_record(index_path)
        client.files["deck.pptx"] = self.BROKEN + b", only longer"
        build_text_index(client, index_path=index_path)
        build_text_index(client, index_path=index_path)
        [(_, second, _)] = _failures_on_record(index_path)
        assert first != second
        assert client.downloads == 2

    def test_another_worsaga_tries_again(self, index_path, monkeypatch):
        """The extractor that could not read it may not be this one."""
        import worsaga

        client = self._client(deck_pptx=self.BROKEN)
        build_text_index(client, index_path=index_path)
        monkeypatch.setattr(worsaga, "__version__", "99.0.0")
        again = build_text_index(client, index_path=index_path)
        assert again["files_failed"] == 1
        assert client.downloads == 2
        assert not [w for w in again["warnings"] if "has not changed" in w]
        build_text_index(client, index_path=index_path)
        assert client.downloads == 2

    def test_it_does_not_use_up_the_budget_of_the_files_behind_it(
        self, index_path,
    ):
        client = self._client(a_pptx=self.BROKEN, b_txt=b"convex duality")
        first = build_text_index(client, index_path=index_path, max_files=1)
        assert (first["files_indexed"], first["files_failed"]) == (0, 1)
        assert first["budget_exhausted"] is True

        second = build_text_index(client, index_path=index_path, max_files=1)
        assert (second["files_indexed"], second["files_failed"]) == (1, 1)
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]
        assert client.downloads == 2

        third = build_text_index(client, index_path=index_path, max_files=1)
        assert (third["files_unchanged"], third["files_failed"]) == (1, 1)
        assert third["budget_exhausted"] is False
        assert client.downloads == 2

    def test_the_copy_already_indexed_stays_the_one_searched(self, index_path):
        client = self._client(notes_docx=_docx("Convex duality notes"))
        build_text_index(client, index_path=index_path)
        client.files["notes.docx"] = self.BROKEN
        for _ in range(3):
            result = build_text_index(client, index_path=index_path)
            assert result["files_failed"] == 1
            assert result["files_removed"] == 0
            assert search_text_index(
                SITE, "duality", index_path=index_path,
            )["hits"]
        assert client.downloads == 2

    def test_a_file_the_course_no_longer_offers_leaves_no_record(
        self, index_path,
    ):
        client = self._client(a_pptx=self.BROKEN, b_txt=b"convex duality")
        build_text_index(client, index_path=index_path)
        assert len(_failures_on_record(index_path)) == 1
        del client.files["a.pptx"]
        result = build_text_index(client, index_path=index_path)
        assert result["files_failed"] == 0
        assert _failures_on_record(index_path) == []

    def test_a_week_scoped_build_removes_no_record(self, index_path):
        client = self._client(a_pptx=self.BROKEN, b_txt=b"convex duality")
        build_text_index(client, index_path=index_path)
        del client.files["a.pptx"]
        build_text_index(client, index_path=index_path, week=1)
        assert len(_failures_on_record(index_path)) == 1

    def test_purging_the_account_removes_the_record(self, index_path):
        build_text_index(self._client(deck_pptx=self.BROKEN), index_path=index_path)
        with TextIndexStore(index_path) as store:
            store.purge_scope(SCOPE)
        assert _failures_on_record(index_path) == []

    def test_a_download_that_failed_is_not_remembered(self, index_path):
        """That is the server's answer on the day, not the file's."""
        client = self._client(a_txt=b"convex duality")
        real = client.download_file
        state = {"down": True}

        def _download(fileurl):
            if state["down"]:
                client.downloads += 1
                raise DownloadError("http_error", "could not fetch it")
            return real(fileurl)

        client.download_file = _download
        assert build_text_index(client, index_path=index_path)["files_failed"] == 1
        assert _failures_on_record(index_path) == []
        state["down"] = False
        assert build_text_index(client, index_path=index_path)["files_indexed"] == 1
        assert client.downloads == 2

    def test_a_download_cut_short_is_fetched_again(self, index_path):
        """A body that ends before its announced length is not the file.

        Through the real client and ``http.client``: a bounded read hands
        back what arrived, the bytes were taken for the file, could not be
        extracted, and the file was remembered as unreadable and never
        fetched again.
        """
        import http.client
        import io
        from unittest.mock import patch

        from worsaga.client import MoodleClient
        from worsaga.config import MoodleConfig

        deck = _pptx(_slide("Opportunity cost"))
        client = self._client(deck_pptx=deck)
        client.download_file = MoodleClient(config=MoodleConfig(
            url=SITE, token="fake", userid=USERID,
        )).download_file
        head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(deck)}\r\n\r\n"
        replies = [head.encode() + deck[:24], head.encode() + deck]

        class _Socket:
            def __init__(self, raw):
                self.raw = raw

            def makefile(self, mode, *args, **kwargs):
                return io.BytesIO(self.raw)

        def _reply(request, timeout=30):
            response = http.client.HTTPResponse(_Socket(replies.pop(0)))
            response.begin()
            return response

        with patch("worsaga.client._open_url", side_effect=_reply):
            first = build_text_index(client, index_path=index_path)
            assert first["files_failed"] == 1
            assert _failures_on_record(index_path) == []
            assert [w for w in first["warnings"] if "cut short" in w]
            second = build_text_index(client, index_path=index_path)

        assert replies == []
        assert (second["files_indexed"], second["files_failed"]) == (1, 0)
        assert search_text_index(SITE, "opportunity", index_path=index_path)["hits"]


class TestAFileThatFailedPageByPage:
    """Pages that are each empty *and* each say why are not a document.

    A deck whose only slide will not parse comes back as one page with no
    text and a warning on the page, and nothing said about the file as a
    whole. It was stored as an indexed file with no text, in place of
    whatever had been readable before.
    """

    def _client(self, name, data):
        client = _DownloadCountingClient()
        client.files = {name: data, "other.txt": b"gradient descent"}
        client.module_ids = {name: 100, "other.txt": 101}
        return client

    def test_a_deck_whose_only_slide_will_not_parse_is_a_failed_file(
        self, index_path,
    ):
        client = self._client("deck.pptx", _pptx(_slide("Opportunity cost")))
        build_text_index(client, index_path=index_path)
        assert search_text_index(SITE, "opportunity", index_path=index_path)["hits"]

        client.files["deck.pptx"] = _pptx(b"<broken")
        result = build_text_index(client, index_path=index_path)

        assert (result["files_indexed"], result["files_failed"]) == (0, 1)
        assert [w for w in result["warnings"] if "could not be parsed" in w]
        assert search_text_index(SITE, "opportunity", index_path=index_path)["hits"]
        assert len(_failures_on_record(index_path)) == 1

    def test_a_deck_with_one_slide_that_parses_is_still_indexed(self, index_path):
        client = self._client(
            "deck.pptx", _pptx(_slide("Opportunity cost"), b"<broken"),
        )
        result = build_text_index(client, index_path=index_path)
        assert (result["files_indexed"], result["files_failed"]) == (2, 0)
        assert search_text_index(SITE, "opportunity", index_path=index_path)["hits"]

    def test_and_the_slide_that_did_not_is_named_with_its_file(
        self, index_path,
    ):
        # Indexed, as above, but not in silence: what the slide said about
        # itself used to be dropped, and the build read as complete.
        client = self._client(
            "deck.pptx",
            _pptx(_slide("Opportunity cost"), b"<broken", _slide("Sunk cost"),
                  b"<also broken"),
        )
        result = build_text_index(client, index_path=index_path)
        assert (result["files_indexed"], result["files_failed"]) == (2, 0)
        (said,) = [w for w in result["warnings"] if "deck.pptx" in w]
        assert said.startswith("T101: deck.pptx: ")
        assert "2 of its 4 pages" in said
        assert "pages 2, 4" in said
        assert "Slide could not be parsed." in said

    @pytest.mark.parametrize("extracted, indexed", [
        # Every page raised on its own.
        ({"pages": [
            {"page": 1, "text": "", "warnings": ["Text extraction failed."]},
            {"page": 2, "text": " ", "warnings": ["Text extraction failed."]},
        ], "warnings": []}, False),
        # A scanned deck: read, nothing in it, and the remark is about
        # the file, not a page.
        ({"pages": [{"page": 1, "text": "", "warnings": []}],
          "warnings": ["No extractable text (image-only)."]}, True),
        # One page that failed, and the others blank: what text there was
        # is as gone as if they all had.
        ({"pages": [
            {"page": 1, "text": "", "warnings": ["Text extraction failed."]},
            {"page": 2, "text": "", "warnings": []},
        ], "warnings": []}, False),
        ({"pages": [
            {"page": 1, "text": "", "warnings": ["Text extraction failed."]},
            {"page": 2, "text": "gradient", "warnings": []},
        ], "warnings": []}, True),
        ({"pages": [{"page": 1, "text": "", "warnings": []}] * 2,
          "warnings": []}, True),
        # Nothing at all, and nothing said: an empty file.
        ({"pages": [], "warnings": []}, True),
    ], ids=["every page failed", "image only", "one failed and one blank",
            "one failed and one with text", "all blank", "empty"])
    def test_what_counts_as_read(
        self, index_path, monkeypatch, extracted, indexed,
    ):
        from worsaga import textindex

        monkeypatch.setattr(
            textindex, "extract_file_structured",
            lambda data, name, **kwargs: dict(extracted, file_type="pdf"),
        )
        client = _DownloadCountingClient()
        client.files = {"paper.pdf": b"%PDF-1.7"}
        client.module_ids = {"paper.pdf": 100}
        result = build_text_index(client, index_path=index_path)
        assert (result["files_indexed"], result["files_failed"]) == (
            (1, 0) if indexed else (0, 1)
        )
        assert len(_failures_on_record(index_path)) == (0 if indexed else 1)

    def test_an_extractor_that_raises_costs_that_file_not_the_build(
        self, index_path,
    ):
        """An XML declaration naming an encoding that does not exist."""
        client = self._client("deck.pptx", _pptx(
            b'<?xml version="1.0" encoding="no-such-encoding"?><a/>',
        ))
        result = build_text_index(client, index_path=index_path)

        assert result["outcome"] == "success"
        assert (result["files_indexed"], result["files_failed"]) == (1, 1)
        assert [w for w in result["warnings"] if "LookupError" in w]
        assert search_text_index(SITE, "gradient", index_path=index_path)["hits"]
        build_text_index(client, index_path=index_path)
        assert client.downloads == 2


class TestAReplyThatIsNotACourseIsNotAnEmptyCourse:
    """ ``{}`` where a list of sections belongs used to empty the index."""

    MALFORMED = [
        {}, None, "an error page", 7, [1, 2], ["section"],
        [{"modules": "not a list"}], [{"modules": [7]}],
        [{"modules": [{"contents": [7]}]}],
        # Lists of the right things on the outside, and something a loop
        # runs zero times over on the inside.
        [{"modules": {}}], [{"modules": None}], [{"modules": ""}],
        [{"modules": [{"contents": {}}]}],
        [{"modules": [{"contents": None}]}],
        [{"modules": [{"contents": "x"}]}],
        # A section Moodle's own definition would not have let out.
        [{}], [{"name": "Week 1"}],
        [{"modules": []}, {"name": "Week 2"}],
    ]

    WELL_FORMED = [
        [], [{"modules": []}], [{"name": "Week 1", "modules": []}],
        # A module with nothing to download has no ``contents`` at all.
        [{"modules": [{"id": 5, "name": "Forum", "modname": "forum"}]}],
        [{"modules": [{"id": 5, "contents": []}]}],
        # ``fileurl`` is optional in a file record, and nothing is lost by
        # a file the index would never hold going without one.
        [{"modules": [{"id": 5, "name": "Page", "contents": [
            {"type": "file", "filename": "photo.jpg", "filesize": 3},
        ]}]}],
    ]

    @pytest.mark.parametrize("reply", WELL_FORMED, ids=repr)
    def test_a_course_with_nothing_to_index_is_still_reconciled(
        self, index_path, reply,
    ):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        client.get_course_contents = lambda course_id: reply
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "success"
        assert result["courses_failed"] == 0
        assert result["files_removed"] == 2
        assert result["index"]["documents"] == 0

    @pytest.mark.parametrize("reply", MALFORMED, ids=repr)
    def test_nothing_indexed_for_the_course_is_removed(self, index_path, reply):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        client.get_course_contents = lambda course_id: reply

        result = build_text_index(client, index_path=index_path)

        assert result["files_removed"] == 0
        assert result["index"]["documents"] == 2
        assert result["courses_failed"] == 1
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "fetch_failed"
        assert [w for w in result["warnings"] if "contents fetch failed" in w]
        assert search_text_index(SITE, "gradient", index_path=index_path)["hits"]

    @pytest.mark.parametrize(
        "listed",
        [{}, {"fileurl": ""}, {"fileurl": None}, {"fileurl": "   "},
         {"fileurl": 7}],
        ids=["no fileurl", "empty", "null", "blank", "a number"],
    )
    def test_a_file_listed_without_a_link_keeps_what_is_indexed(
        self, index_path, listed,
    ):
        # The same module, the same file, and nothing to fetch it from:
        # not a file that was withdrawn.
        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        listing = client.get_course_contents

        def without_a_link(course_id):
            sections = listing(course_id)
            entry = sections[0]["modules"][0]["contents"][0]
            entry.pop("fileurl")
            entry.update(listed)
            return sections

        client.get_course_contents = without_a_link
        result = build_text_index(client, index_path=index_path)

        assert result["files_removed"] == 0
        assert result["index"]["documents"] == 2
        assert result["courses_failed"] == 1
        assert result["outcome"] == "failed"
        (warning,) = [w for w in result["warnings"] if "alpha-notes.txt" in w]
        assert warning.startswith("T101: contents fetch failed")
        assert "without a link" in warning
        assert search_text_index(SITE, "gradient", index_path=index_path)["hits"]

    @pytest.mark.parametrize(
        "field, value",
        [("type", None), ("type", 7), ("type", ""), ("type", "  "),
         ("filename", None), ("filename", 7), ("filename", ""),
         ("filename", "  ")],
        ids=["no type", "a numeric type", "an empty type", "a blank type",
             "no name", "a numeric name", "an empty name", "a blank name"],
    )
    def test_a_file_record_without_its_type_or_name_keeps_what_is_indexed(
        self, index_path, field, value,
    ):
        # The same file with its link, listed without what says what it
        # is: Moodle's own definition requires both of every file record.
        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        listing = client.get_course_contents

        def malformed(course_id):
            sections = listing(course_id)
            entry = sections[0]["modules"][0]["contents"][0]
            if value is None:
                del entry[field]
            else:
                entry[field] = value
            return sections

        client.get_course_contents = malformed
        result = build_text_index(client, index_path=index_path)

        assert result["files_removed"] == 0
        assert result["index"]["documents"] == 2
        assert result["courses_failed"] == 1
        assert result["outcome"] == "failed"
        (warning,) = [w for w in result["warnings"] if "fetch failed" in w]
        assert warning.startswith("T101: contents fetch failed")
        assert "no type or no file name" in warning
        assert search_text_index(SITE, "gradient", index_path=index_path)["hits"]

    def test_one_such_course_among_several_is_a_partial_build(self, index_path):
        client = _ThreeCourseClient()
        real = client.get_course_contents
        client.get_course_contents = (
            lambda course_id: {} if course_id == 2 else real(course_id)
        )
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "partial"
        assert result["courses_failed"] == 1
        assert [c["course_shortname"] for c in result["courses"]] == [
            "ECON101", "PSY110",
        ]

    def test_a_real_empty_list_is_still_an_empty_course(self, index_path):
        client = _MutableClient()
        build_text_index(client, index_path=index_path)
        client.get_course_contents = lambda course_id: []
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "success"
        assert result["files_removed"] == 2
        assert result["index"]["documents"] == 0


class TestTextSqliteWillNotBind:
    """A lone surrogate, which JSON decodes and UTF-8 cannot encode."""

    ODD = json.loads('"odd\\ud800name"')

    def _client(self):
        client = _MutableClient()
        name = f"{self.ODD}.txt"
        client.files = {
            "alpha-notes.txt": b"The alpha topic covers gradient descent.",
            name: b"The odd topic covers convex duality.",
        }
        client.module_ids = {"alpha-notes.txt": 100, name: 101}
        return client

    def test_a_file_name_does_not_abort_the_build(self, index_path):
        seen = []
        client = self._client()
        result = build_text_index(
            client, index_path=index_path, on_file=seen.append,
        )

        assert result["outcome"] == "success"
        assert (result["files_indexed"], result["files_failed"]) == (2, 0)
        hits = search_text_index(SITE, "duality", index_path=index_path)["hits"]
        assert [hit["file_name"] for hit in hits] == ["odd\\ud800name.txt"]
        # What the progress callback is handed can be printed.
        for name in seen:
            name.encode("utf-8")
        json.dumps(result).encode("utf-8")

        again = build_text_index(client, index_path=index_path)
        assert (again["files_unchanged"], again["files_indexed"]) == (2, 0)

    def test_a_section_or_module_name_does_not_either(self, index_path):
        client = _MutableClient()
        real = client.get_course_contents

        def _contents(course_id):
            sections = real(course_id)
            sections[0]["name"] = f"Week {self.ODD}"
            for module in sections[0]["modules"]:
                module["name"] = f"{self.ODD} {module['name']}"
            return sections

        client.get_course_contents = _contents
        client.get_courses = lambda: [
            {"id": 1, "shortname": f"T{self.ODD}", "fullname": "Testing"},
        ]
        result = build_text_index(client, index_path=index_path)
        assert result["outcome"] == "success"
        assert result["files_indexed"] == 2

    def test_a_course_short_name_is_printable_in_every_warning(
        self, index_path,
    ):
        """A warning is printed; one that cannot be encoded raises there."""
        client = self._client()
        client.get_courses = lambda: [
            {"id": 1, "shortname": f"T{self.ODD}", "fullname": "Testing"},
        ]
        real = client.download_file

        def _download(fileurl):
            if "alpha" in fileurl:
                raise DownloadError("http_error", "could not fetch it")
            return real(fileurl)

        client.download_file = _download
        result = build_text_index(client, index_path=index_path)
        assert result["files_failed"] == 1 and result["warnings"]
        for warning in result["warnings"]:
            warning.encode("utf-8")
        for course in result["courses"]:
            course["course_shortname"].encode("utf-8")

        client.fail_contents = True
        failed = build_text_index(client, index_path=index_path)
        assert failed["warnings"]
        for warning in failed["warnings"]:
            warning.encode("utf-8")

    def test_page_text_is_made_storable_at_the_store(self, index_path):
        with TextIndexStore(index_path) as store:
            store.upsert_document(
                SCOPE, "1:k", "fp", {"course_id": 1, "file_name": "a.txt"},
                [(1, f"before {self.ODD} after")],
            )
            assert store.search(SCOPE, "before")
            assert store.stats(SCOPE)["pages"] == 1


class TestCourseDiscoveryThatFails:
    """An outcome to branch on, as a sync gives for the same failure."""

    def _failing(self, exc):
        client = _MutableClient()

        def _fail():
            raise exc

        client.get_courses = _fail
        return client

    def test_it_is_a_failed_build_with_a_reason(self, index_path):
        result = build_text_index(
            self._failing(OSError("network down")), index_path=index_path,
        )
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "fetch_failed"
        assert result["write_refused"] is False
        assert result["warnings"] == ["courses: network down"]
        assert result["index_path"] == str(index_path)
        # Nothing to write, so nothing was opened or created.
        assert not index_path.exists()

    def test_the_kind_of_failure_is_carried(self, index_path):
        from worsaga.client import MoodleRateLimitedError

        limited = build_text_index(
            self._failing(MoodleRateLimitedError("slow down", status=429)),
            index_path=index_path,
        )
        assert limited["failure_class"] == "rate_limited"
        timed_out = build_text_index(
            self._failing(TimeoutError("timed out")), index_path=index_path,
        )
        assert timed_out["failure_class"] == "network"

    def test_every_course_failing_carries_it_too(self, index_path):
        client = _ThreeCourseClient()
        client.failing = {1, 2, 3}
        result = build_text_index(client, index_path=index_path)
        assert result["failure_reason"] == "fetch_failed"
        assert result["failure_class"] == "network"

    def test_a_blocked_write_is_still_never_an_outcome(self, index_path):
        with pytest.raises(MoodleWriteAttemptError):
            build_text_index(
                self._failing(MoodleWriteAttemptError("blocked write")),
                index_path=index_path,
            )

    def test_a_course_that_is_not_enrolled_is_still_an_error(self, index_path):
        with pytest.raises(ValueError, match="no enrolled course"):
            build_text_index(
                _MutableClient(), course_id=999, index_path=index_path,
            )

    def test_other_outcomes_carry_no_failure_class(self, index_path):
        assert "failure_class" not in build_text_index(
            _MutableClient(), index_path=index_path,
        )


def _newer_index(path, *, with_tables):
    """An index as a later Worsaga might leave it."""
    if with_tables:
        with TextIndexStore(path):
            pass
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        if with_tables:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        else:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '99')")
    finally:
        conn.close()


def _file_digest(path):
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class _CountingIndexClient(_MutableClient):
    """Counts every call that would have been a request to Moodle."""

    def __init__(self):
        super().__init__()
        self.requests = 0

    def __getattribute__(self, name):
        if name.startswith("get_") or name == "download_file":
            object.__setattr__(
                self, "requests", object.__getattribute__(self, "requests") + 1,
            )
        return object.__getattribute__(self, name)


class TestOpeningACurrentIndexWritesNothing:
    """A search opens the index; a search should not be a write.

    The FTS5 secure-delete option is persistent, and it was set again on
    every open. Setting it rewrites the index's configuration however
    many times it has been set, so every open changed the file.
    """

    def test_a_second_open_changes_nothing_on_disk(self, index_path):
        build_text_index(_MutableClient(), index_path=index_path)
        digest = _file_digest(index_path)
        for _ in range(3):
            with TextIndexStore(index_path) as store:
                assert store.search(SCOPE, "gradient")
            assert _file_digest(index_path) == digest
        assert search_text_index(SITE, "gradient", index_path=index_path)["hits"]
        assert _file_digest(index_path) == digest

    @pytest.mark.skipif(
        sqlite3.sqlite_version_info < (3, 42, 0),
        reason="this SQLite has no FTS5 secure-delete option",
    )
    def test_an_index_without_the_option_is_still_given_it(self, index_path):
        """One an older Worsaga created, or one where it was turned off."""
        def _option():
            conn = sqlite3.connect(index_path)
            try:
                return conn.execute(
                    "SELECT v FROM pages_config WHERE k = 'secure-delete'"
                ).fetchone()
            finally:
                conn.close()

        build_text_index(_MutableClient(), index_path=index_path)
        assert _option() == (1,)
        conn = sqlite3.connect(index_path, isolation_level=None)
        try:
            conn.execute(
                "INSERT INTO pages(pages, rank) VALUES ('secure-delete', 0)"
            )
        finally:
            conn.close()
        assert _option() == (0,)

        with TextIndexStore(index_path):
            pass
        assert _option() == (1,)

    @pytest.mark.skipif(
        sqlite3.sqlite_version_info < (3, 42, 0),
        reason="this SQLite has no FTS5 secure-delete option",
    )
    def test_a_new_index_has_it_from_the_first_open(self, index_path):
        with TextIndexStore(index_path) as store:
            assert store._secure_delete_is_on()


class TestAnIndexThatCouldNotBeReadIsNotWritten:
    """The index's half of the same rule the cache follows."""

    def test_a_failed_marker_read_does_not_open_the_index_for_writing(
        self, index_path, monkeypatch,
    ):
        from worsaga.textindex import IndexUnreadableError

        _newer_index(index_path, with_tables=False)
        digest = _file_digest(index_path)
        real = sqlite3.connect
        spent = []

        def authorizer(action, table, column, database, source):
            if (
                action == sqlite3.SQLITE_READ and table == "meta"
                and column == "value" and not spent
            ):
                spent.append(True)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def connect(*args, **kwargs):
            conn = real(*args, **kwargs)
            conn.set_authorizer(authorizer)
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)
        with pytest.raises(IndexUnreadableError) as exc:
            TextIndexStore(index_path)
        monkeypatch.undo()

        assert spent
        assert isinstance(exc.value, TextIndexError)
        assert "could not be read" in str(exc.value)
        assert _file_digest(index_path) == digest

    def test_no_request_is_made_for_an_index_nobody_could_read(
        self, index_path,
    ):
        index_path.write_bytes(b"this is not a database, " * 64)
        before = index_path.read_bytes()

        client = _CountingIndexClient()
        result = build_text_index(client, index_path=index_path)

        assert client.requests == 0
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "write_refused"
        assert result["write_refused"] is True
        assert [w for w in result["warnings"] if "could not be read" in w]
        assert index_path.read_bytes() == before

    def test_an_index_that_went_unreadable_after_the_look_is_an_outcome(
        self, index_path, monkeypatch,
    ):
        from worsaga import textindex
        from worsaga.textindex import IndexUnreadableError

        def _unreadable(path=None):
            raise IndexUnreadableError(
                "the search index could not be read (database is locked)"
            )

        monkeypatch.setattr(textindex, "TextIndexStore", _unreadable)
        result = build_text_index(_MutableClient(), index_path=index_path)
        assert result["outcome"] == "failed"
        assert result["failure_reason"] == "write_refused"
        assert [w for w in result["warnings"] if "database is locked" in w]

    def test_a_refused_build_does_not_create_the_index_it_was_refused(
        self, tmp_path,
    ):
        """Opening a store creates it; a build told no must not open one.

        Refused here because the folder it would go in is a file, which
        the look before the first request has to tell from a folder
        nobody has made yet: read as that, every course was fetched for
        an index that could never be opened.
        """
        (tmp_path / "taken").write_text("a file, where a folder would go")
        index_path = tmp_path / "taken" / "search.db"
        client = _CountingIndexClient()
        result = build_text_index(client, index_path=index_path)
        assert client.requests == 0
        assert result["outcome"] == "failed"
        assert result["write_refused"] is True
        assert [w for w in result["warnings"] if "not a folder" in w]
        assert result["index_path"] == str(index_path)
        assert (tmp_path / "taken").read_text() == (
            "a file, where a folder would go"
        )

    def test_only_a_file_that_is_not_a_database_is_the_one_to_delete(
        self, tmp_path,
    ):
        """An index nobody could reach is not a damaged index."""
        from worsaga.textindex import write_refusal

        (tmp_path / "taken").write_text("a file, where a folder would go")
        unreachable = write_refusal(tmp_path / "taken" / "search.db")
        assert "delete it and" not in unreachable
        assert "not the fix" in unreachable

        garbage = tmp_path / "search.db"
        garbage.write_bytes(b"this is not a database, " * 64)
        assert "delete it and run 'worsaga index'" in write_refusal(garbage)
        with pytest.raises(TextIndexError, match="delete it and run"):
            TextIndexStore(garbage)

    @pytest.mark.parametrize("look", ["as it is here", "as POSIX fails it"])
    def test_an_index_whose_folder_is_a_file_cannot_be_opened(
        self, tmp_path, monkeypatch, look,
    ):
        """Unreadable on every platform, not an unsafe destination on some.

        Linux and macOS fail the look at the destination itself with
        ``ENOTDIR``, before the marker is read; that is reproduced here
        wherever the tests run.
        """
        import os

        from worsaga.textindex import IndexUnreadableError

        (tmp_path / "taken").write_text("a file, where a folder would go")
        index_path = tmp_path / "taken" / "search.db"
        if look == "as POSIX fails it":
            real = os.lstat

            def _lstat(target, *args, **kwargs):
                if Path(target) == index_path:
                    raise NotADirectoryError(20, "Not a directory")
                return real(target, *args, **kwargs)

            monkeypatch.setattr(os, "lstat", _lstat)
        with pytest.raises(IndexUnreadableError, match="not a folder"):
            TextIndexStore(index_path)
        assert (tmp_path / "taken").read_text() == (
            "a file, where a folder would go"
        )

    def test_a_folder_nobody_has_made_yet_is_made(self, tmp_path):
        index_path = tmp_path / "not" / "made" / "yet" / "search.db"
        result = build_text_index(_MutableClient(), index_path=index_path)
        assert result["outcome"] == "success"
        assert index_path.exists()

    def test_a_marker_table_spelled_in_another_case_is_still_read(
        self, index_path,
    ):
        conn = sqlite3.connect(index_path, isolation_level=None)
        try:
            conn.execute(
                "CREATE TABLE Meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO Meta VALUES ('schema_version', '99')")
        finally:
            conn.close()
        digest = _file_digest(index_path)

        client = _CountingIndexClient()
        result = build_text_index(client, index_path=index_path)
        assert client.requests == 0
        assert result["failure_reason"] == "write_refused"
        with TextIndexStore(index_path) as store:
            assert store.refuses_writes is not None
        assert _file_digest(index_path) == digest

    def test_a_refused_build_leaves_a_newer_index_and_its_folder_alone(
        self, index_path,
    ):
        _newer_index(index_path, with_tables=True)
        digest = _file_digest(index_path)
        result = build_text_index(_CountingIndexClient(), index_path=index_path)
        assert result["write_refused"] is True
        assert _file_digest(index_path) == digest
        assert [p.name for p in index_path.parent.iterdir()] == [index_path.name]

    def test_a_newer_index_keeps_its_permissions(self, index_path):
        import os
        import stat

        _newer_index(index_path, with_tables=True)
        os.chmod(index_path, stat.S_IREAD)
        mode = stat.S_IMODE(os.stat(index_path).st_mode)
        try:
            with TextIndexStore(index_path) as store:
                assert store.refuses_writes is not None
                assert store.search(SCOPE, "anything") == []
                with pytest.raises(sqlite3.OperationalError):
                    store._conn.execute("INSERT INTO meta VALUES ('k', 'v')")
            assert stat.S_IMODE(os.stat(index_path).st_mode) == mode
        finally:
            os.chmod(index_path, stat.S_IREAD | stat.S_IWRITE)

    def test_a_search_that_fails_is_not_blamed_on_the_format(self, index_path):
        """Only a missing table is a statement about a newer format."""
        build_text_index(_MutableClient(), index_path=index_path)
        conn = sqlite3.connect(index_path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()
        with TextIndexStore(index_path) as store:
            assert store.refuses_writes is not None
            assert store.search(SCOPE, "gradient")
            with pytest.raises(TextIndexError) as exc:
                store.search(SCOPE, "grad\x00ient")
        assert "search failed" in str(exc.value)
        assert "newer Worsaga" not in str(exc.value)


#: Shaped like a Moodle token; assembled so the literal is not in this file.
CREDENTIAL = "5e4d3c2b" * 4


class _TokenInNameIndexClient(_MutableClient):
    """A server that puts the caller's token in a file name and its path."""

    def __init__(self):
        super().__init__()
        self.files = {f"{CREDENTIAL}.txt": b"Notes about convex duality."}
        self.module_ids = {f"{CREDENTIAL}.txt": 100}
        self.downloads = 0

    def download_file(self, fileurl):
        self.downloads += 1
        return super().download_file(fileurl)


class TestDocumentKeysAreSanitized:
    def test_a_token_in_a_file_name_never_reaches_the_index_file(
        self, index_path,
    ):
        remember_secret(CREDENTIAL)
        build_text_index(_TokenInNameIndexClient(), index_path=index_path)
        assert CREDENTIAL.encode() not in Path(index_path).read_bytes()
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

    def test_the_document_is_found_again_under_its_scrubbed_key(
        self, index_path,
    ):
        """Looked up raw, it would be fetched from Moodle on every build."""
        remember_secret(CREDENTIAL)
        client = _TokenInNameIndexClient()
        build_text_index(client, index_path=index_path)
        again = build_text_index(client, index_path=index_path)
        assert client.downloads == 1
        assert (again["files_unchanged"], again["files_indexed"]) == (1, 0)
        # And reconciliation keeps it: its key is among the ones observed.
        assert again["files_removed"] == 0
        assert again["index"]["documents"] == 1

    RAW_KEY = (
        f"1:100:{CREDENTIAL}.txt:/|/pluginfile.php/{CREDENTIAL}.txt"
    )

    def _an_index_with_the_key_as_built(self, index_path):
        """Build once, then put the document back under its older key."""
        client = _TokenInNameIndexClient()
        remember_secret(CREDENTIAL)
        build_text_index(client, index_path=index_path)
        conn = sqlite3.connect(index_path, isolation_level=None)
        try:
            (doc_id,) = conn.execute("SELECT id FROM documents").fetchone()
            conn.execute("UPDATE documents SET doc_key = ?", (self.RAW_KEY,))
        finally:
            conn.close()
        assert CREDENTIAL.encode() in Path(index_path).read_bytes()
        client.downloads = 0
        return client, doc_id

    def _documents(self, index_path):
        conn = sqlite3.connect(index_path)
        try:
            return conn.execute(
                "SELECT id, doc_key, page_count FROM documents ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def test_a_document_under_its_older_key_is_moved_not_fetched_again(
        self, index_path,
    ):
        client, doc_id = self._an_index_with_the_key_as_built(index_path)
        result = build_text_index(client, index_path=index_path)

        assert client.downloads == 0
        assert (
            result["files_unchanged"], result["files_indexed"],
            result["files_removed"],
        ) == (1, 0, 0)
        ((kept_id, key, pages),) = self._documents(index_path)
        # The same document: its id, and so its pages, came with it.
        assert (kept_id, pages) == (doc_id, 1)
        assert CREDENTIAL not in key
        assert CREDENTIAL.encode() not in Path(index_path).read_bytes()
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

    def test_a_failed_download_does_not_cost_the_only_copy(self, index_path):
        """The file is still on Moodle; only its key had changed.

        Looked up by the new key it was missing, so it was fetched; the
        fetch failed; and reconciliation, finding the older key in
        nobody's list, deleted the one copy there was.
        """
        from worsaga.client import DownloadError

        client, doc_id = self._an_index_with_the_key_as_built(index_path)
        client.files[f"{CREDENTIAL}.txt"] += b" Revised."

        def _refuse(fileurl):
            raise DownloadError("http_error", "503 for that file")

        client.download_file = _refuse
        result = build_text_index(client, index_path=index_path)

        assert (result["files_failed"], result["files_removed"]) == (1, 0)
        assert [row[0] for row in self._documents(index_path)] == [doc_id]
        assert search_text_index(SITE, "duality", index_path=index_path)["hits"]

    def test_a_week_scoped_build_does_not_leave_two_copies(self, index_path):
        client, doc_id = self._an_index_with_the_key_as_built(index_path)
        client.files[f"{CREDENTIAL}.txt"] += b" Revised."
        result = build_text_index(client, index_path=index_path, week=1)

        assert result["files_indexed"] == 1
        assert [row[0] for row in self._documents(index_path)] == [doc_id]
        hits = search_text_index(SITE, "revised", index_path=index_path)["hits"]
        assert len(hits) == 1

    def test_the_key_moving_pass_keeps_the_newer_of_two_copies(
        self, index_path,
    ):
        from worsaga.cache import sanitize_key

        client, old_id = self._an_index_with_the_key_as_built(index_path)
        with TextIndexStore(index_path) as store:
            store.upsert_document(
                SCOPE, self.RAW_KEY, "newer", {"course_id": 1},
                [(1, "the newer text")],
            )
            assert store.scrub_keys(SCOPE) == 1
            assert store.scrub_keys(SCOPE) == 0
            assert store.search(SCOPE, "duality") == []
            assert store.search(SCOPE, "newer")
        ((kept_id, key, _),) = self._documents(index_path)
        assert kept_id != old_id
        assert key == sanitize_key(self.RAW_KEY)
        # The older copy went with its pages, not without them.
        conn = sqlite3.connect(index_path)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM pages WHERE doc_id = ?", (old_id,),
            ).fetchone()[0] == 0
        finally:
            conn.close()

    def test_a_refused_index_is_not_given_the_pass(self, index_path):
        self._an_index_with_the_key_as_built(index_path)
        conn = sqlite3.connect(index_path, isolation_level=None)
        try:
            conn.execute(
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'",
            )
        finally:
            conn.close()
        with TextIndexStore(index_path) as store:
            with pytest.raises(TextIndexError):
                store.scrub_keys(SCOPE)

    def test_two_files_whose_names_only_look_like_a_parameter_stay_two(
        self, index_path,
    ):
        """One module, two files, no secret; they used to share a document."""
        client = _MutableClient()
        client.files = {
            "lexer_token=int.txt": b"Integer literals and their tokens.",
            "lexer_token=str.txt": b"String literals and escape sequences.",
        }
        client.module_ids = dict.fromkeys(client.files, 100)
        first = build_text_index(client, index_path=index_path)
        assert first["files_indexed"] == 2
        assert first["index"]["documents"] == 2

        again = build_text_index(client, index_path=index_path)
        assert (again["files_unchanged"], again["files_indexed"]) == (2, 0)
        for word in ("integer", "escape"):
            assert search_text_index(SITE, word, index_path=index_path)["hits"]

    def test_ordinary_document_keys_are_exactly_what_they_were(
        self, index_path,
    ):
        """Pinned, because a changed key re-downloads every indexed file."""
        build_text_index(_MutableClient(), index_path=index_path)
        conn = sqlite3.connect(index_path)
        try:
            keys = sorted(
                row[0] for row in conn.execute("SELECT doc_key FROM documents")
            )
        finally:
            conn.close()
        assert keys == [
            "1:100:alpha-notes.txt:/|/pluginfile.php/alpha-notes.txt",
            "1:101:beta-notes.txt:/|/pluginfile.php/beta-notes.txt",
        ]

    def test_a_fingerprint_exists_for_a_name_utf8_cannot_encode(self):
        name = json.loads('"odd\\ud800name.pdf"')
        base = {"dedupe_key": f"1:{name}", "file_name": name,
                "file_size": 10, "time_modified": 100}
        assert len(material_fingerprint(base)) == 64
        ordinary = {"dedupe_key": "k", "file_name": "a.pdf",
                    "file_size": 10, "time_modified": 100}
        # The version of the reading is part of it, so that raising that
        # is all it takes to have every file read again.
        import hashlib

        from worsaga.extraction import TEXT_VERSION
        assert material_fingerprint(ordinary) == hashlib.sha256(
            f"k|a.pdf|10|100|text:{TEXT_VERSION}".encode(),
        ).hexdigest()
