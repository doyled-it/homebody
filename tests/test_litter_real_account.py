"""The adapter driven through the REAL ``pylitterbot.Account.connect``.

Only the session is stubbed. The errors are built the way botocore builds them for
Cognito (no top-level ``message`` key in ``.response``), so what happens inside
``Account.connect``'s own ``except ClientError`` handler is the real thing: it
formats ``err.response['message']``, which raises ``KeyError`` there, so the
Cognito error survives only as ``__context__``.
"""

from __future__ import annotations

import asyncio

import pytest
from botocore.exceptions import ClientError
from pylitterbot import Account

from homebody.litter_link import LitterError, SignInRejected
from homebody.litter_pylitterbot import PylitterbotLink
from litter_fakes import TOKENS
from test_litter_service import Harness

SAVED = dict(TOKENS)


def cognito_error(code: str) -> ClientError:
    error = ClientError(
        {
            "Error": {"Code": code, "Message": "text that may echo input"},
            "ResponseMetadata": {"HTTPStatusCode": 400},
        },
        "InitiateAuth",
    )
    assert "message" not in error.response  # as botocore builds it
    return error


class StubSession:
    def __init__(self, error: BaseException, *, has_refresh_token: bool) -> None:
        self.error = error
        self._refresh = has_refresh_token
        self.tokens = None

    def is_token_valid(self) -> bool:
        return False

    def has_refresh_token(self) -> bool:
        return self._refresh

    async def refresh_tokens(self, ignore_unexpired: bool = False) -> None:
        raise self.error

    async def login(self, username: str, password: str) -> None:
        raise self.error

    async def close(self) -> None:
        pass


def real_link(error: BaseException, *, has_refresh_token: bool) -> PylitterbotLink:
    def factory(token, callback):
        account = Account()  # the real class
        account._session = StubSession(error, has_refresh_token=has_refresh_token)
        return account

    return PylitterbotLink(account_factory=factory, timeout=2.0)


def run(coro):
    return asyncio.run(coro)


def test_real_connect_really_loses_the_cause():
    """Pin the library behaviour the fix depends on."""
    account = Account()
    account._session = StubSession(
        cognito_error("NotAuthorizedException"), has_refresh_token=True
    )
    with pytest.raises(KeyError) as info:
        run(account.connect())
    assert info.value.__cause__ is None
    assert isinstance(info.value.__context__, ClientError)


def test_a_revoked_refresh_token_through_real_connect_is_a_rejection():
    link = real_link(cognito_error("NotAuthorizedException"), has_refresh_token=True)
    with pytest.raises(SignInRejected):
        run(link.start(SAVED))


def test_a_wrong_password_through_real_connect_is_a_401():
    link = real_link(cognito_error("NotAuthorizedException"), has_refresh_token=False)
    with pytest.raises(SignInRejected) as info:
        run(link.sign_in("someone@example.invalid", "pw"))
    assert info.value.status == 401


@pytest.mark.parametrize("code", ["TooManyRequestsException", "InternalErrorException"])
def test_a_throttle_through_real_connect_is_a_plain_502(code):
    refresh = real_link(cognito_error(code), has_refresh_token=True)
    with pytest.raises(LitterError) as info:
        run(refresh.start(SAVED))
    assert not isinstance(info.value, SignInRejected) and info.value.status == 502
    login = real_link(cognito_error(code), has_refresh_token=False)
    with pytest.raises(LitterError) as info:
        run(login.sign_in("someone@example.invalid", "pw"))
    assert not isinstance(info.value, SignInRejected) and info.value.status == 502


def test_service_clears_the_tokens_on_a_real_rejection(tmp_path):
    async def go():
        link = real_link(
            cognito_error("NotAuthorizedException"), has_refresh_token=True
        )
        h = Harness(tmp_path, link=link)
        async with h:
            await h.until(lambda: not h.service.snapshot()["signed_in"])
            assert not h.store.path.exists()

    run(go())


def test_service_keeps_the_tokens_on_a_real_throttle(tmp_path):
    async def go():
        link = real_link(
            cognito_error("TooManyRequestsException"), has_refresh_token=True
        )
        h = Harness(tmp_path, link=link)
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["error"] is not None)
            snap = h.service.snapshot()
            assert snap["signed_in"] is True and snap["link"]["ok"] is False
            assert h.store.load() == TOKENS

    run(go())
