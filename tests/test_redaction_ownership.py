"""Redaction state belongs to what armed it, and ends with it.

The registry of secrets and the logging hooks are process-wide, but the
process is not always one command: the MCP server lives for a session, and
a host can import Worsaga beside logging of its own. These tests pin who
holds what:

- a secret registered while an owner is open is given back when the last
  owner holding it is released, and never earlier;
- installing the logging hooks returns a handle, and removing it takes off
  what that installation put on and nothing a host had there before;
- a named logger that does not propagate, with a handler of its own, is
  redacted while a command runs.

Each is driven through the CLI's and the MCP server's own entry points as
well as through the module.
"""

import asyncio
import contextvars
import io
import logging
import sys

import pytest

from worsaga import redact
from worsaga.redact import (
    REDACTED,
    LogRedaction,
    RedactingLogFilter,
    hold_apart,
    install_log_redaction,
    known_secrets,
    own_secrets,
    redact_text,
    remember_secret,
    remove_log_redaction,
)

#: Shaped like a Moodle token, thirty-two lowercase hex characters, and
#: assembled from pieces: the release audit fails on any such literal in a
#: tracked file. Obviously made up.
TOKEN = "feed" + "c0de" * 6 + "f00d"

#: A second secret, for a host that has one of its own.
HOST_SECRET = "host-own-secret-value-77"


@pytest.fixture(autouse=True)
def _logging_put_back():
    """Leave the logging setup as each test found it.

    Every test here takes its own handlers and filters off again; this is
    the backstop for the hooks a failing assertion would otherwise leave
    behind for the next test.
    """
    root = logging.getLogger()
    factory = logging.getLogRecordFactory()
    root_filters = list(root.filters)
    last_resort = logging.lastResort
    last_resort_filters = list(getattr(last_resort, "filters", []))
    yield
    remove_log_redaction()
    logging.setLogRecordFactory(factory)
    root.filters[:] = root_filters
    if last_resort is not None:
        last_resort.filters[:] = last_resort_filters


def _quiet_logger(name: str):
    """A host's logger: does not propagate, writes to a handler of its own."""
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    return logger, handler, sink


def _drop(logger, handler):
    logger.removeHandler(handler)
    logger.propagate = True
    logger.setLevel(logging.NOTSET)


def _root_handler():
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    logging.getLogger().addHandler(handler)
    return handler, sink


def _redacting_filters(target):
    return [f for f in target.filters if isinstance(f, RedactingLogFilter)]


# ── Owners of secrets ─────────────────────────────────────────────


class TestSecretOwners:
    def test_a_secret_registered_inside_an_owner_leaves_with_it(self):
        with own_secrets():
            assert remember_secret(TOKEN) is True
            assert TOKEN in known_secrets()
            assert redact_text(f"saw {TOKEN}") == f"saw {REDACTED}"
        assert known_secrets() == ()
        assert redact_text(f"saw {TOKEN}") == f"saw {TOKEN}"

    def test_a_secret_two_owners_armed_stays_until_both_release(self):
        first = own_secrets()
        remember_secret(TOKEN)
        second = own_secrets()
        remember_secret(TOKEN)
        first.release()
        assert TOKEN in known_secrets()
        second.release()
        assert known_secrets() == ()

    def test_owners_that_overlap_rather_than_nest_each_hold_their_own(self):
        """Two sessions side by side, ending in the order they did not start."""
        first_context = contextvars.copy_context()
        second_context = contextvars.copy_context()
        first = first_context.run(own_secrets)
        second = second_context.run(own_secrets)
        first_context.run(remember_secret, TOKEN)
        second_context.run(remember_secret, TOKEN)
        second_context.run(remember_secret, HOST_SECRET)
        first.release()
        assert set(known_secrets()) == {TOKEN, HOST_SECRET}
        second.release()
        assert known_secrets() == ()

    def test_an_inner_owner_never_takes_a_secret_from_the_one_around_it(self):
        with own_secrets():
            with own_secrets():
                remember_secret(TOKEN)
            # The inner one has ended; the outer one is still running.
            assert TOKEN in known_secrets()
        assert known_secrets() == ()

    def test_an_owner_released_before_the_one_inside_it_takes_nothing_from_it(self):
        """Out of order: what is registered between the two is the inner one's."""
        outer = own_secrets()
        inner = own_secrets()
        outer.release()
        remember_secret(TOKEN)
        assert TOKEN in known_secrets()
        inner.release()
        assert known_secrets() == ()
        # Nothing is open any more, so what comes now is kept, as ever.
        remember_secret(HOST_SECRET)
        assert known_secrets() == (HOST_SECRET,)

    def test_a_secret_registered_outside_every_owner_is_kept(self):
        """Nothing can say when its user is done with it, so it stays."""
        remember_secret(HOST_SECRET)
        with own_secrets():
            remember_secret(HOST_SECRET)
            remember_secret(TOKEN)
        assert known_secrets() == (HOST_SECRET,)

    def test_a_registration_that_cannot_see_an_owner_is_kept(self):
        """A thread that did not inherit the context sees no owner.

        Run in an empty context rather than a bare thread, because whether
        a new thread inherits its starter's context depends on the
        interpreter build; what matters is what happens when it does not.
        """
        with own_secrets():
            contextvars.Context().run(remember_secret, TOKEN)
        assert TOKEN in known_secrets()

    def test_a_task_or_worker_thread_registers_for_the_owner_around_it(self):
        async def _arm():
            await asyncio.to_thread(remember_secret, TOKEN)
            await asyncio.create_task(asyncio.to_thread(remember_secret, HOST_SECRET))

        with own_secrets():
            asyncio.run(_arm())
            assert set(known_secrets()) == {TOKEN, HOST_SECRET}
        assert known_secrets() == ()

    def test_releasing_twice_or_from_another_context_is_harmless(self):
        owner = own_secrets()
        remember_secret(TOKEN)
        contextvars.copy_context().run(owner.release)
        owner.release()
        assert known_secrets() == ()
        # This context still names the released owner, which is passed
        # over: what is registered now is kept, not lost.
        remember_secret(HOST_SECRET)
        assert HOST_SECRET in known_secrets()

    def test_an_owner_steps_down_in_the_context_that_asks_and_no_other(self):
        """What is registered there next is for the owner around it."""
        around = own_secrets()
        inside = own_secrets()
        elsewhere = contextvars.copy_context()

        def after_it_stepped_down():
            inside.step_down()
            remember_secret(HOST_SECRET)

        elsewhere.run(after_it_stepped_down)
        remember_secret(TOKEN)
        around.release()
        assert TOKEN in known_secrets() and HOST_SECRET not in known_secrets()
        inside.step_down()
        # It still holds what it held, until it is released: here or there.
        assert TOKEN in known_secrets()
        elsewhere.run(inside.release)
        assert TOKEN not in known_secrets()

    def test_a_reset_does_not_let_an_old_owner_take_a_new_holders_secret(self):
        elsewhere = contextvars.copy_context()
        old = elsewhere.run(own_secrets)
        elsewhere.run(remember_secret, TOKEN)
        redact.forget_secrets()
        with own_secrets():
            remember_secret(TOKEN)
            old.release()
            assert TOKEN in known_secrets()
        assert known_secrets() == ()


class TestHeldApart:
    """A guess held for a stretch of a command, not for all of it."""

    def test_what_is_held_apart_leaves_before_the_owner_around_it(self):
        with own_secrets():
            guesses = hold_apart([TOKEN])
            assert TOKEN in known_secrets()
            guesses.release()
            # The command is still running, and no longer holds the guess.
            assert known_secrets() == ()

    def test_a_value_the_command_registers_as_well_stays(self):
        with own_secrets():
            guesses = hold_apart([TOKEN])
            remember_secret(TOKEN)
            guesses.release()
            assert TOKEN in known_secrets()
        assert known_secrets() == ()

    def test_what_comes_after_is_credited_as_if_it_had_not_been_called(self):
        with own_secrets():
            hold_apart([HOST_SECRET])
            remember_secret(TOKEN)
        # Had the apart owner been left current, the command's own token
        # would have outlived the command.
        assert TOKEN not in known_secrets()

    def test_a_host_secret_it_happens_to_name_is_not_taken(self):
        remember_secret(HOST_SECRET)
        with own_secrets():
            hold_apart([HOST_SECRET]).release()
        assert known_secrets() == (HOST_SECRET,)


# ── The logging hooks ─────────────────────────────────────────────


class TestLogHooks:
    def test_a_logger_that_does_not_propagate_is_redacted(self):
        remember_secret(TOKEN)
        logger, handler, sink = _quiet_logger("host.quiet")
        try:
            with install_log_redaction():
                logger.warning("host saw %s", TOKEN)
            logger.warning("after %s", "removal")
        finally:
            _drop(logger, handler)
        assert TOKEN not in sink.getvalue()
        assert f"host saw {REDACTED}" in sink.getvalue()
        assert "after removal" in sink.getvalue()

    def test_a_record_is_cleaned_as_the_filter_cleans_it(self):
        remember_secret(TOKEN)
        logger, handler, sink = _quiet_logger("host.quiet")
        records = []
        handler.addFilter(lambda record: records.append(record) or True)
        try:
            with install_log_redaction():
                try:
                    raise RuntimeError(f"failed with \x1b[2J{TOKEN}")
                except RuntimeError:
                    logger.exception("fetch \x1b]0;owned\x07failed", stack_info=True)
        finally:
            _drop(logger, handler)
        (record,) = records
        assert record.exc_info is None
        assert TOKEN not in record.exc_text
        assert "\x1b" not in record.exc_text + record.getMessage()
        assert "fetch failed" in record.getMessage()
        assert "Stack (most recent call last)" in record.stack_info
        assert TOKEN not in sink.getvalue()

    @pytest.mark.parametrize(
        "call",
        [
            lambda log: log.warning("%.24s", TOKEN),
            lambda log: log.warning("%.24r", TOKEN),
            lambda log: log.warning("%(t).24s", {"t": TOKEN}),
            lambda log: log.warning("%.24s", RuntimeError(TOKEN)),
        ],
        ids=["text", "repr", "mapping", "object"],
    )
    def test_a_format_that_shows_part_of_a_secret_shows_none_of_it(self, call):
        """A secret is recognised whole, and a precision cuts it first."""
        remember_secret(TOKEN)
        logger, handler, sink = _quiet_logger("host.quiet")
        try:
            with install_log_redaction():
                call(logger)
        finally:
            _drop(logger, handler)
        assert TOKEN[:12] not in sink.getvalue()
        assert REDACTED in sink.getvalue()

    def test_a_field_given_in_extra_is_cleaned_on_any_logger(self):
        """Added after the record is made, so the factory never saw it."""
        remember_secret(TOKEN)
        shows_detail = logging.Formatter("%(message)s %(detail)s")
        logger, handler, sink = _quiet_logger("host.quiet")
        handler.setFormatter(shows_detail)
        root_handler, root_sink = _root_handler()
        root_handler.setFormatter(shows_detail)
        try:
            with install_log_redaction():
                logger.warning("request", extra={"detail": TOKEN})
                logging.getLogger("host.loud").warning(
                    "request", extra={"detail": {"sent": TOKEN}},
                )
        finally:
            _drop(logger, handler)
            logging.getLogger().removeHandler(root_handler)
        assert TOKEN not in sink.getvalue() + root_sink.getvalue()
        assert f"request {REDACTED}" in sink.getvalue()
        assert REDACTED in root_sink.getvalue()

    @pytest.mark.parametrize("given_as", ["extra", "argument", "message"])
    def test_an_object_whose_repr_holds_a_secret_is_not_kept(self, given_as):
        """Its text was looked at and its representation was not.

        A decode error says what it could not decode only in its
        representation, and a format can ask for that (``%r``): the
        object was kept whole because its text was clean. So it was when
        it was the message itself, which a format shows with
        ``%(msg)r``.
        """
        remember_secret(TOKEN)
        problem = UnicodeDecodeError(
            "utf-8", f"head {TOKEN} tail".encode() + b"\xff", 0, 1, "invalid",
        )
        assert TOKEN not in str(problem) and TOKEN in repr(problem)
        logger, handler, sink = _quiet_logger("host.quiet")
        handler.setFormatter(logging.Formatter("%(message)s %(detail)r %(msg)r"))
        try:
            with install_log_redaction():
                if given_as == "extra":
                    logger.warning("decode", extra={"detail": problem})
                elif given_as == "argument":
                    logger.warning("decode %r", problem, extra={"detail": ""})
                else:
                    logger.error(problem, extra={"detail": ""})
        finally:
            _drop(logger, handler)
        assert TOKEN not in sink.getvalue()
        assert TOKEN[:12] not in sink.getvalue()
        if given_as == "message":
            # Still said, as the text it gives.
            assert str(problem) in sink.getvalue()

    def test_a_record_whose_arguments_do_not_fit_is_withheld(self, capsys):
        """Not left to the handler, which reports it with its arguments."""
        remember_secret(TOKEN)
        logger, handler, sink = _quiet_logger("host.quiet")
        try:
            with install_log_redaction():
                logger.warning("%d of %s", "many", TOKEN)
        finally:
            _drop(logger, handler)
        assert "withheld" in sink.getvalue()
        assert TOKEN not in sink.getvalue() + capsys.readouterr().err

    def test_a_record_that_cannot_be_cleaned_is_withheld_not_raised(self):
        logger, handler, sink = _quiet_logger("host.quiet")
        try:
            with install_log_redaction():
                logger.error("bad exception info", exc_info=(1, 2, 3))
        finally:
            _drop(logger, handler)
        assert "withheld" in sink.getvalue()

    def test_removing_takes_off_only_what_the_handle_put_on(self):
        handler, _sink = _root_handler()
        root = logging.getLogger()
        hosts = RedactingLogFilter()
        root.addFilter(hosts)
        original = logging.getLogRecordFactory()
        try:
            handle = install_log_redaction()
            # The root logger already had one; the handler gets this one's.
            assert _redacting_filters(root) == [hosts]
            assert len(_redacting_filters(handler)) == 1
            assert logging.getLogRecordFactory() is not original
            handle.remove()
            assert _redacting_filters(root) == [hosts]
            assert _redacting_filters(handler) == []
            assert logging.getLogRecordFactory() is original
            # The reset for tests is no rougher with somebody else's filter.
            install_log_redaction()
            remove_log_redaction()
            assert _redacting_filters(root) == [hosts]
        finally:
            root.removeFilter(hosts)
            root.removeHandler(handler)

    def test_overlapping_installations_share_and_keep_their_cover(self):
        remember_secret(TOKEN)
        handler, sink = _root_handler()
        original = logging.getLogRecordFactory()
        logger, quiet, quiet_sink = _quiet_logger("host.quiet")
        try:
            first = install_log_redaction()
            second = install_log_redaction()
            assert len(_redacting_filters(handler)) == 1
            first.remove()
            # The second still needs all of it.
            assert len(_redacting_filters(handler)) == 1
            logging.getLogger("worsaga.probe").warning("one %s", TOKEN)
            logger.warning("two %s", TOKEN)
            second.remove()
            assert _redacting_filters(handler) == []
            assert logging.getLogRecordFactory() is original
            second.remove()  # twice is harmless
        finally:
            logging.getLogger().removeHandler(handler)
            _drop(logger, quiet)
        assert TOKEN not in sink.getvalue() + quiet_sink.getvalue()
        assert "one ***" in sink.getvalue()

    def test_a_factory_installed_over_ours_is_left_in_place(self, caplog):
        remember_secret(TOKEN)
        original = logging.getLogRecordFactory()
        handle = install_log_redaction()
        ours = logging.getLogRecordFactory()

        def hosts(*args, **kwargs):
            return ours(*args, **kwargs)

        logging.setLogRecordFactory(hosts)
        logger, handler, sink = _quiet_logger("host.quiet")
        try:
            with caplog.at_level(logging.DEBUG, logger="worsaga.redact"):
                handle.remove()
            assert logging.getLogRecordFactory() is hosts
            assert "left in place" in caplog.text
            # Left in the chain, it passes records through as they are.
            logger.warning("raw %s", "value")
            record = ours("n", logging.WARNING, "f", 1, "x %s", (TOKEN,), None)
            assert record.args == (TOKEN,)
            # When the host puts back what it found, the next installation
            # steps over ours rather than stacking on top of it.
            logging.setLogRecordFactory(ours)
            again = install_log_redaction()
            assert logging.getLogRecordFactory().previous is original
            again.remove()
            assert logging.getLogRecordFactory() is original
        finally:
            _drop(logger, handler)
            logging.setLogRecordFactory(original)
        assert "raw value" in sink.getvalue()

    def test_a_handle_is_what_installing_returns(self):
        handle = install_log_redaction()
        assert isinstance(handle, LogRedaction)
        handle.remove()


# ── Through the CLI's entry point ─────────────────────────────────


@pytest.fixture
def cli(monkeypatch):
    from worsaga import cli as cli_module

    monkeypatch.setenv("WORSAGA_TOKEN", TOKEN)
    return cli_module


class TestACommandOwnsWhatItArmed:
    def test_a_command_gives_back_the_secrets_it_registered(
        self, cli, capsys, monkeypatch,
    ):
        seen = []

        def _command(args):
            seen.append(TOKEN in known_secrets())
            print(f"printed {TOKEN}")

        monkeypatch.setattr(cli, "cmd_courses", _command)
        cli.main(["--demo", "courses"])
        assert seen == [True]
        assert TOKEN not in capsys.readouterr().out
        assert known_secrets() == ()

    def test_a_token_given_on_the_command_line_is_given_back_too(
        self, cli, capsys, monkeypatch,
    ):
        monkeypatch.delenv("WORSAGA_TOKEN")
        monkeypatch.setattr(cli, "cmd_courses", lambda args: print(args.token))
        cli.main(["--demo", "--token", TOKEN, "courses"])
        captured = capsys.readouterr()
        assert TOKEN not in captured.out + captured.err
        assert REDACTED in captured.out
        assert known_secrets() == ()

    def test_a_command_leaves_the_hosts_secrets_registered(
        self, cli, monkeypatch,
    ):
        monkeypatch.setattr(cli, "cmd_courses", lambda args: None)
        remember_secret(HOST_SECRET)
        with own_secrets():
            cli.main(["--demo", "courses"])
            # Armed inside the host's owner, so the host holds it too.
            assert TOKEN in known_secrets()
            assert HOST_SECRET in known_secrets()
        assert known_secrets() == (HOST_SECRET,)

    def test_a_named_logger_that_does_not_propagate_is_redacted(
        self, cli, capsys, monkeypatch,
    ):
        logger, handler, sink = _quiet_logger("host.library")

        def _command(args):
            logger.warning("library saw %s", TOKEN)

        monkeypatch.setattr(cli, "cmd_courses", _command)
        try:
            cli.main(["--demo", "courses"])
        finally:
            _drop(logger, handler)
        assert TOKEN not in sink.getvalue()
        assert f"library saw {REDACTED}" in sink.getvalue()

    def test_a_hosts_own_filter_survives_a_command(self, cli, monkeypatch):
        monkeypatch.setattr(cli, "cmd_courses", lambda args: None)
        handler, _sink = _root_handler()
        root = logging.getLogger()
        hosts_on_handler, hosts_on_root = RedactingLogFilter(), RedactingLogFilter()
        handler.addFilter(hosts_on_handler)
        root.addFilter(hosts_on_root)
        try:
            cli.main(["--demo", "courses"])
            assert _redacting_filters(handler) == [hosts_on_handler]
            assert _redacting_filters(root) == [hosts_on_root]
        finally:
            root.removeFilter(hosts_on_root)
            root.removeHandler(handler)

    def test_a_hosts_own_installation_survives_a_command(
        self, cli, monkeypatch,
    ):
        monkeypatch.setattr(cli, "cmd_courses", lambda args: None)
        remember_secret(HOST_SECRET)
        handler, sink = _root_handler()
        hosts = install_log_redaction()
        factory = logging.getLogRecordFactory()
        try:
            cli.main(["--demo", "courses"])
            assert len(_redacting_filters(handler)) == 1
            assert logging.getLogRecordFactory() is factory
            logging.getLogger("host").warning("host has %s", HOST_SECRET)
        finally:
            hosts.remove()
            logging.getLogger().removeHandler(handler)
        assert HOST_SECRET not in sink.getvalue()

    def test_after_a_command_logging_is_as_it_was(self, cli, monkeypatch):
        monkeypatch.setattr(cli, "cmd_courses", lambda args: None)
        root = logging.getLogger()
        factory = logging.getLogRecordFactory()
        cli.main(["--demo", "courses"])
        assert logging.getLogRecordFactory() is factory
        assert _redacting_filters(root) == []
        assert all(_redacting_filters(h) == [] for h in root.handlers)


# ── Through the MCP server's entry point ──────────────────────────


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("mcp")
    from worsaga import mcp_server

    monkeypatch.setenv("WORSAGA_DEMO", "1")
    monkeypatch.setenv("WORSAGA_TOKEN", TOKEN)
    return mcp_server


class TestASessionOwnsWhatItArmed:
    def test_a_session_redacts_while_it_runs_and_gives_everything_back(
        self, server, monkeypatch,
    ):
        logger, quiet, quiet_sink = _quiet_logger("host.library")
        handler, _sink = _root_handler()
        hosts = RedactingLogFilter()
        handler.addFilter(hosts)
        factory = logging.getLogRecordFactory()
        stderr = sys.stderr
        during = {}

        def _session():
            during["armed"] = TOKEN in known_secrets()
            logger.warning("library saw %s", TOKEN)
            with pytest.raises(Exception) as excinfo:
                asyncio.run(
                    server.mcp.call_tool("get_deadlines", {"lookahead_days": TOKEN}),
                )
            during["error"] = str(excinfo.value)

        monkeypatch.setattr(server.mcp, "run", _session)
        try:
            server.main()
            assert during["armed"] is True
            assert TOKEN not in during["error"]
            assert TOKEN not in quiet_sink.getvalue()
            assert known_secrets() == ()
            assert sys.stderr is stderr
            assert logging.getLogRecordFactory() is factory
            assert _redacting_filters(handler) == [hosts]
        finally:
            _drop(logger, quiet)
            logging.getLogger().removeHandler(handler)
            sys.stderr = stderr

    def test_a_session_that_fails_is_taken_down_and_says_why_safely(
        self, server, monkeypatch,
    ):
        """A failure ends the session like any other ending.

        The session's stream, logging hooks, client and secrets used to be
        left in place for the exception to meet, and the host that caught
        it held the original, token and all. What it catches now was
        worded while the token was registered, carries nothing chained to
        it, and meets the state the host had before.
        """
        stderr = sys.stderr
        factory = logging.getLogRecordFactory()
        monkeypatch.setattr(server._no_session, "client", None)
        signed_in = []

        def _session():
            signed_in.append(server._get_client())
            raise RuntimeError(f"transport failed near {TOKEN}")

        monkeypatch.setattr(server.mcp, "run", _session)
        try:
            with pytest.raises(RuntimeError) as caught:
                contextvars.copy_context().run(server.main)
            failure = caught.value
            assert "transport failed near" in str(failure)
            assert TOKEN not in str(failure)
            assert failure.__context__ is None and failure.__cause__ is None
            assert signed_in and server._no_session.client is None
            assert sys.stderr is stderr
            assert known_secrets() == ()
            assert logging.getLogRecordFactory() is factory
        finally:
            sys.stderr = stderr

    @pytest.mark.parametrize("failure", [RuntimeError, LookupError])
    def test_a_stream_that_will_not_drain_still_gives_everything_back(
        self, server, monkeypatch, failure,
    ):
        """An embedding host's stream that flushes at start-up, not at the end.

        Only a closed pipe was expected there. Anything else escaped the
        drain before the restore, so the host kept the session's stream
        wrapper, logging hooks, client and secrets, and caught an
        exception worded with the token in it.
        """
        factory = logging.getLogRecordFactory()
        before = object()
        monkeypatch.setattr(server._no_session, "client", before)

        class _FailsAtTheEnd(io.StringIO):
            ending = False

            def flush(self):
                if self.ending:
                    raise failure(f"could not drain near {TOKEN}")
                super().flush()

        host_stream = _FailsAtTheEnd()
        monkeypatch.setattr(sys, "stderr", host_stream)

        def _session():
            host_stream.ending = True

        monkeypatch.setattr(server.mcp, "run", _session)
        with pytest.raises(RuntimeError) as caught:
            server.main()
        assert "could not drain near" in str(caught.value)
        assert TOKEN not in str(caught.value)
        assert caught.value.__context__ is None
        assert sys.stderr is host_stream
        assert server._no_session.client is before
        assert known_secrets() == ()
        assert logging.getLogRecordFactory() is factory

    def test_an_interrupt_is_still_an_interrupt(self, server, monkeypatch):
        stderr = sys.stderr

        def _session():
            raise KeyboardInterrupt

        monkeypatch.setattr(server.mcp, "run", _session)
        try:
            with pytest.raises(KeyboardInterrupt) as caught:
                server.main()
            assert caught.value.__context__ is None
            assert sys.stderr is stderr
            assert known_secrets() == ()
        finally:
            sys.stderr = stderr

    def test_each_session_signs_in_for_itself(self, server, monkeypatch):
        """A live session, then a demo one in the same process.

        The second used to be served the first one's client: a real
        site, with a token nobody had registered any more.
        """
        from worsaga.demo import DemoMoodleClient

        stderr = sys.stderr
        clients = []
        monkeypatch.setattr(
            server.mcp, "run", lambda: clients.append(server._get_client()),
        )
        before = object()
        monkeypatch.setattr(server._no_session, "client", before)
        monkeypatch.delenv("WORSAGA_DEMO")
        try:
            server.main()
            monkeypatch.setenv("WORSAGA_DEMO", "1")
            server.main()
        finally:
            sys.stderr = stderr
        live, demo = clients
        assert live is not before and not isinstance(live, DemoMoodleClient)
        assert isinstance(demo, DemoMoodleClient)
        # And the module holds what it held before either session.
        assert server._no_session.client is before
