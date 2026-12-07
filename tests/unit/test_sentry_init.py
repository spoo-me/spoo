from unittest.mock import patch

import sentry_sdk

from app.config import AppSettings, SentrySettings
from app.factory import create_app


def test_create_app_initialises_sentry_with_valid_v3_options() -> None:
    captured: dict = {}
    orig_client = sentry_sdk.Client

    def _capture_init(*args, **kwargs):
        captured.update(kwargs)
        # Validate every option against the installed sentry_sdk.Client
        # without opening network sockets during unit tests.
        kwargs["transport"] = lambda _event: None
        return orig_client(*args, **kwargs)

    settings = AppSettings(
        sentry=SentrySettings(
            sentry_dsn="https://public@example.ingest.sentry.io/1",
            sentry_send_pii=False,
            sentry_traces_sample_rate=0.1,
            sentry_profile_sample_rate=0.05,
        ),
        app_version="2.8.1",
        env="production",
        billing={"provider": "none"},
    )

    with patch.object(sentry_sdk, "init", side_effect=_capture_init):
        app = create_app(settings)

    assert app is not None
    assert captured["data_collection"] == {"user_info": False}
    assert captured["traces_sample_rate"] == 0.1
    assert captured["profile_session_sample_rate"] == 0.05
    assert captured["profile_lifecycle"] == "trace"
    assert captured["release"] == "2.8.1"
    assert captured["environment"] == "production"
