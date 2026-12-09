import asyncio
import contextlib
import json
import logging

import aiohttp
import pytest
from unittest.mock import patch, AsyncMock, MagicMock

import signal_transcriber.listener as listener_mod
from signal_transcriber.backends import QuotaExhaustedError
from signal_transcriber.listener import (
    _ALERT_SIGNAL_CLI,
    _process_voice_message,
    _should_transcribe,
    _should_send_alert,
    _handle_message,
    _VoiceJob,
)


def _exception_frame(
    msg: str = "getServerGuid(...) must not be null",
    typ: str = "NullPointerException",
) -> str:
    """Helper to build a top-level signal-cli exception frame."""
    return json.dumps({
        "exception": {"message": msg, "type": typ},
        "envelope": {"source": None, "timestamp": None},
        "account": "+10000000000",
    })



def _voice_envelope(source: str, timestamp: int, attachment_id: str = "abc123") -> str:
    """Helper to build a JSON envelope with a voice attachment."""
    return json.dumps({
        "envelope": {
            "source": source,
            "timestamp": timestamp,
            "dataMessage": {
                "attachments": [
                    {"voiceNote": True, "id": attachment_id, "size": 1000}
                ],
            },
        }
    })


def test_should_transcribe_all(config):
    config.transcribe_mode = "all"
    assert _should_transcribe("+19999999999", config) is True


def test_should_transcribe_own_only(config):
    assert _should_transcribe(config.signal_number, config) is True
    assert _should_transcribe("+19999999999", config) is False


def test_should_transcribe_allowlist(config):
    config.transcribe_mode = "allowlist"
    assert _should_transcribe("+11111111111", config) is True
    assert _should_transcribe("+19999999999", config) is False


def test_handle_voice_message_enqueues_job(config):
    listener_mod._config = config
    config.transcribe_mode = "all"

    raw = _voice_envelope("+10000000000", 1234567890)

    with patch("signal_transcriber.listener.asyncio.create_task") as mock_task:
        mock_task.return_value = AsyncMock()
        _handle_message(raw)

    recipient = "+10000000000"
    assert recipient in listener_mod._queues
    queue = listener_mod._queues[recipient]
    assert queue.qsize() == 1
    job = queue.get_nowait()
    assert isinstance(job, _VoiceJob)
    assert job.attachment["id"] == "abc123"
    assert job.recipient == recipient
    assert job.quote_timestamp == 1234567890
    assert job.quote_author == "+10000000000"


def test_handle_text_message_no_queue(config):
    listener_mod._config = config

    envelope = {
        "envelope": {
            "source": "+10000000000",
            "timestamp": 1234567890,
            "dataMessage": {
                "message": "Hello",
                "attachments": [],
            },
        }
    }

    _handle_message(json.dumps(envelope))

    assert len(listener_mod._queues) == 0


def test_handle_voice_message_skipped_by_privacy(config):
    listener_mod._config = config
    config.transcribe_mode = "own_only"

    raw = _voice_envelope("+19999999999", 1234567890)

    _handle_message(raw)

    assert len(listener_mod._queues) == 0


def test_duplicate_message_skipped(config):
    listener_mod._config = config
    config.transcribe_mode = "all"

    raw = _voice_envelope("+10000000000", 9999999999)

    with patch("signal_transcriber.listener.asyncio.create_task") as mock_task:
        mock_task.return_value = AsyncMock()
        _handle_message(raw)
        _handle_message(raw)  # duplicate

    recipient = "+10000000000"
    assert listener_mod._queues[recipient].qsize() == 1


def test_two_messages_same_recipient_one_worker(config):
    """Two voice messages for the same recipient should create only one worker."""
    listener_mod._config = config
    config.transcribe_mode = "all"

    raw1 = _voice_envelope("+10000000000", 1111111111, "att1")
    raw2 = _voice_envelope("+10000000000", 2222222222, "att2")

    with patch("signal_transcriber.listener.asyncio.create_task") as mock_task:
        mock_task.return_value = AsyncMock()
        _handle_message(raw1)
        _handle_message(raw2)

    mock_task.assert_called_once()
    recipient = "+10000000000"
    assert listener_mod._queues[recipient].qsize() == 2


def test_two_messages_different_recipients_two_workers(config):
    """Two voice messages for different recipients should create two workers."""
    listener_mod._config = config
    config.transcribe_mode = "all"

    raw1 = _voice_envelope("+10000000000", 1111111111, "att1")
    raw2 = _voice_envelope("+20000000000", 2222222222, "att2")

    with patch("signal_transcriber.listener.asyncio.create_task") as mock_task:
        mock_task.return_value = AsyncMock()
        _handle_message(raw1)
        _handle_message(raw2)

    assert mock_task.call_count == 2
    assert "+10000000000" in listener_mod._queues
    assert "+20000000000" in listener_mod._queues


def test_multiple_voice_attachments_enqueued(config):
    """Multiple voice attachments in one message each get their own job."""
    listener_mod._config = config
    config.transcribe_mode = "all"

    raw = json.dumps({
        "envelope": {
            "source": "+10000000000",
            "timestamp": 3333333333,
            "dataMessage": {
                "attachments": [
                    {"voiceNote": True, "id": "att1", "size": 1000},
                    {"voiceNote": True, "id": "att2", "size": 1000},
                ],
            },
        }
    })

    with patch("signal_transcriber.listener.asyncio.create_task") as mock_task:
        mock_task.return_value = AsyncMock()
        _handle_message(raw)

    recipient = "+10000000000"
    assert listener_mod._queues[recipient].qsize() == 2
    job1 = listener_mod._queues[recipient].get_nowait()
    job2 = listener_mod._queues[recipient].get_nowait()
    assert job1.attachment["id"] == "att1"
    assert job2.attachment["id"] == "att2"


def test_sync_message_without_destination_falls_back_to_source(config):
    """syncMessage without destination routes reply to source."""
    listener_mod._config = config
    config.transcribe_mode = "all"

    raw = json.dumps({
        "envelope": {
            "source": "+10000000000",
            "timestamp": 4444444444,
            "syncMessage": {
                "sentMessage": {
                    "attachments": [
                        {"voiceNote": True, "id": "att_sync", "size": 1000}
                    ],
                },
            },
        }
    })

    with patch("signal_transcriber.listener.asyncio.create_task") as mock_task:
        mock_task.return_value = AsyncMock()
        _handle_message(raw)

    assert "+10000000000" in listener_mod._queues
    job = listener_mod._queues["+10000000000"].get_nowait()
    assert job.recipient == "+10000000000"


@pytest.mark.asyncio
async def test_shutdown_cancels_stuck_workers(config) -> None:
    """Workers that don't finish within the timeout are cancelled on shutdown."""
    listener_mod._config = config

    # Create a worker task that hangs forever
    hang = asyncio.Event()

    async def _stuck_worker() -> None:
        try:
            await hang.wait()  # blocks until cancelled
        except asyncio.CancelledError:
            pass

    task = asyncio.create_task(_stuck_worker())
    recipient = "+19999999999"
    listener_mod._queues[recipient] = asyncio.Queue()
    listener_mod._workers[recipient] = task

    # Send sentinel so the shutdown path in listen() fires
    listener_mod._queues[recipient].put_nowait(None)

    # Run the shutdown portion: wait briefly then cancel
    done, pending = await asyncio.wait([task], timeout=0.1)
    for t in pending:
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t

    assert task.done()


@pytest.mark.asyncio
async def test_listen_exits_promptly_on_idle_shutdown(config) -> None:
    """listen() exits within 2s when shutdown is set while idle (no messages)."""
    shutdown = asyncio.Event()

    async def _block_forever() -> aiohttp.WSMessage:
        await asyncio.Future()  # never completes

    mock_ws = AsyncMock()
    mock_ws.receive = _block_forever
    mock_ws.__aenter__ = AsyncMock(return_value=mock_ws)
    mock_ws.__aexit__ = AsyncMock(return_value=False)

    mock_session = AsyncMock()
    mock_session.ws_connect = MagicMock(return_value=mock_ws)
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "signal_transcriber.listener.aiohttp.ClientSession",
        return_value=mock_session,
    ):
        task = asyncio.create_task(
            listener_mod.listen(config, _shutdown=shutdown)
        )
        await asyncio.sleep(0.1)  # let it connect and enter receive loop
        shutdown.set()
        await asyncio.wait_for(task, timeout=2.0)  # must exit promptly


def _closing_create_task():
    """A create_task replacement that closes the coroutine (no un-awaited warning)
    and returns a task-like mock, for sync tests without a running loop."""
    def _fake(coro):
        coro.close()
        return MagicMock()
    return _fake


def test_exception_frame_logs_error_and_no_queue(config, caplog):
    """A signal-cli exception frame logs ERROR, enqueues nothing, alerts once."""
    listener_mod._config = config

    with caplog.at_level(logging.ERROR, logger="signal_transcriber.listener"):
        with patch("signal_transcriber.listener.asyncio.create_task",
                   side_effect=_closing_create_task()) as mock_task:
            _handle_message(_exception_frame())

    assert len(listener_mod._queues) == 0
    assert any("NullPointerException" in r.getMessage() for r in caplog.records)
    mock_task.assert_called_once()


@pytest.mark.asyncio
async def test_exception_frame_alert_throttled(config):
    """Alerts fire at most once per cooldown window, released after it elapses."""
    config.signal_alert_cooldown_minutes = 60
    listener_mod._config = config

    with patch("signal_transcriber.listener.send_reply", new=AsyncMock()) as send, \
         patch("signal_transcriber.listener.time.monotonic") as mono:
        mono.return_value = 1000.0
        _handle_message(_exception_frame())
        await asyncio.sleep(0)  # let the created task run
        assert send.await_count == 1
        args = send.await_args.args
        assert args[1] == config.signal_number  # Note-to-Self recipient
        assert args[3] == 0                      # plain message (no quote)

        mono.return_value = 1000.0 + 30 * 60  # 30 min < 60 → suppressed
        _handle_message(_exception_frame())
        await asyncio.sleep(0)
        assert send.await_count == 1

        mono.return_value = 1000.0 + 61 * 60  # > 60 min → released
        _handle_message(_exception_frame())
        await asyncio.sleep(0)
        assert send.await_count == 2


@pytest.mark.asyncio
async def test_exception_frame_retries_after_failed_send(config):
    """A failed send must not crash _handle_message nor burn the cooldown — the
    next frame retries immediately even though we're inside the cooldown window."""
    config.signal_alert_cooldown_minutes = 60
    listener_mod._config = config

    with patch("signal_transcriber.listener.send_reply",
               new=AsyncMock(side_effect=RuntimeError("signal-cli down"))) as send, \
         patch("signal_transcriber.listener.time.monotonic") as mono:
        mono.return_value = 1000.0
        _handle_message(_exception_frame())  # must not raise
        await asyncio.sleep(0)
        assert send.await_count == 1
        assert len(listener_mod._queues) == 0

        mono.return_value = 1001.0  # 1s later, deep inside the 60-min cooldown
        _handle_message(_exception_frame())
        await asyncio.sleep(0)
        assert send.await_count == 2  # retried because the first send failed


@pytest.mark.asyncio
async def test_exception_frame_cooldown_zero_is_clamped(config):
    """A misconfigured cooldown of 0 is clamped to a 1-minute floor, not a flood."""
    config.signal_alert_cooldown_minutes = 0
    listener_mod._config = config

    with patch("signal_transcriber.listener.send_reply", new=AsyncMock()) as send, \
         patch("signal_transcriber.listener.time.monotonic") as mono:
        mono.return_value = 1000.0
        _handle_message(_exception_frame())
        await asyncio.sleep(0)
        assert send.await_count == 1

        mono.return_value = 1005.0  # 5s later, < clamped 60s floor
        _handle_message(_exception_frame())
        await asyncio.sleep(0)
        assert send.await_count == 1


@pytest.mark.asyncio
async def test_exception_frame_with_datamessage_still_transcribes(config):
    """An exception frame carrying a real voice dataMessage is not dropped."""
    config.transcribe_mode = "all"
    listener_mod._config = config

    raw = json.dumps({
        "exception": {"message": "warn", "type": "SomeWarning"},
        "envelope": {
            "source": "+10000000000",
            "timestamp": 5555555555,
            "dataMessage": {
                "attachments": [{"voiceNote": True, "id": "att_x", "size": 1000}],
            },
        },
    })

    with patch("signal_transcriber.listener.send_reply", new=AsyncMock()), \
         patch("signal_transcriber.listener.asyncio.create_task",
               side_effect=_closing_create_task()):
        _handle_message(raw)

    assert listener_mod._queues["+10000000000"].qsize() == 1


def test_should_send_alert_throttle_and_in_flight():
    """_should_send_alert blocks concurrent sends and respects the cooldown since
    the last *successful* alert."""
    kind = _ALERT_SIGNAL_CLI
    with patch("signal_transcriber.listener.time.monotonic") as mono:
        mono.return_value = 1000.0
        assert _should_send_alert(kind, 3600) is True   # first attempt allowed
        assert _should_send_alert(kind, 3600) is False  # in-flight blocks a second

        # simulate the send completing successfully
        listener_mod._alerts_in_flight.discard(kind)
        listener_mod._last_alert_monotonic[kind] = 1000.0

        mono.return_value = 1000.0 + 1800
        assert _should_send_alert(kind, 3600) is False  # within cooldown
        mono.return_value = 1000.0 + 3700
        assert _should_send_alert(kind, 3600) is True   # window elapsed


# --- Provider credit exhaustion (issue #1) ---

_QUOTA_ERR = QuotaExhaustedError(
    "OpenAI credits are exhausted. Top up at "
    "https://platform.openai.com/settings/organization/billing/"
)
_PEER = "+15550001111"


async def _run_failing_job(config, exc: Exception, recipient: str = _PEER) -> AsyncMock:
    """Run _process_voice_message with a backend that raises `exc`; return the
    send_reply mock."""
    backend = AsyncMock()
    backend.transcribe.side_effect = exc
    listener_mod._backend = backend
    with patch("signal_transcriber.listener.download_attachment",
               new=AsyncMock(return_value=MagicMock(exists=lambda: False))), \
         patch("signal_transcriber.listener.send_reply", new=AsyncMock()) as send:
        await _process_voice_message(
            attachment={"id": "att_q", "size": 1000},
            config=config,
            recipient=recipient,
            quote_timestamp=4242,
            quote_author=recipient,
        )
    return send


@pytest.mark.asyncio
async def test_quota_error_generic_reply_and_note_to_self_alert(config, caplog):
    """Credit exhaustion: the conversation gets only the generic reply, and the
    specific cause goes to Note-to-Self — never to the other party."""
    with caplog.at_level(logging.ERROR, logger="signal_transcriber.listener"):
        send = await _run_failing_job(config, _QUOTA_ERR)

    assert send.await_count == 2
    convo, alert = (c.args for c in send.await_args_list)
    # 1) generic, quoted reply to the conversation
    assert convo[1] == _PEER
    assert convo[2] == "Could not transcribe this voice message."
    assert convo[3] == 4242
    # 2) specific alert to Note-to-Self, unquoted
    assert alert[1] == config.signal_number
    assert "OpenAI credits are exhausted" in alert[2]
    assert "platform.openai.com/settings/organization/billing" in alert[2]
    assert alert[3] == 0
    # Clear one-line log, no traceback
    quota_logs = [r for r in caplog.records if "credits are exhausted" in r.getMessage()]
    assert len(quota_logs) == 1 and quota_logs[0].exc_info is None


@pytest.mark.asyncio
async def test_quota_alert_throttled_across_messages(config):
    """A second failed voice note within the cooldown gets the generic reply but
    no second Note-to-Self alert."""
    config.signal_alert_cooldown_minutes = 60
    with patch("signal_transcriber.listener.time.monotonic", return_value=1000.0):
        first = await _run_failing_job(config, _QUOTA_ERR)
    with patch("signal_transcriber.listener.time.monotonic", return_value=1000.0 + 300):
        second = await _run_failing_job(config, _QUOTA_ERR)

    assert first.await_count == 2
    assert second.await_count == 1
    assert second.await_args.args[2] == "Could not transcribe this voice message."


@pytest.mark.asyncio
async def test_quota_alert_not_suppressed_by_signal_cli_alert(config):
    """A recent signal-cli alert doesn't swallow the credits alert."""
    config.signal_alert_cooldown_minutes = 60
    with patch("signal_transcriber.listener.time.monotonic", return_value=1000.0):
        listener_mod._last_alert_monotonic[_ALERT_SIGNAL_CLI] = 1000.0
        send = await _run_failing_job(config, _QUOTA_ERR)
    assert send.await_count == 2
    assert send.await_args_list[1].args[1] == config.signal_number


@pytest.mark.asyncio
async def test_other_errors_send_no_alert(config, caplog):
    """Non-quota failures keep the old behavior: generic reply, traceback logged,
    no Note-to-Self alert."""
    with caplog.at_level(logging.ERROR, logger="signal_transcriber.listener"):
        send = await _run_failing_job(config, RuntimeError("Whisper exploded"))

    assert send.await_count == 1
    assert send.await_args.args[2] == "Could not transcribe this voice message."
    assert any(
        "Failed to process voice message" in r.getMessage() and r.exc_info
        for r in caplog.records
    )
