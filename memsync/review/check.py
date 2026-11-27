"""`memsync review --check`: REST calls only, never a long connection, so it cannot take presses from a running listener.

Each check is one line: the keychain secret, the app (tenant token, then the bot's info), pairing, the judge (one small
call on a fixed synthetic candidate, no user data), the configured checkout (writable, no interrupted merge) and the
index rebuild path (the memu binary and one local embedding). A failure names the exception class, never its text, so
an SDK or subprocess message cannot echo a request (plan: Processes > Checks).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .. import MemsyncError, command, embedding, records, store
from . import Layout
from . import judge
from .lark import LARK_DOMAIN, client_for

BOT_INFO = "/open-apis/bot/v3/info"


def setup_hint() -> str:
    """What to run when memU is not the one setup installed. A function, so it names the install that asks."""
    return f"run: {command()} setup"


SYNTHETIC = judge.JudgeItem(cid="0c0ffee00c0ffee0", key="review-check",
                            description="Indents Makefile recipes with tabs",
                            body="The user indents Makefile recipe lines with tabs, never spaces.",
                            turns=("I always indent Makefile recipes with tabs.",))


class Refused(RuntimeError):
    """A refusal this module words itself (a response code, a missing capability), so its text is safe to print."""


@dataclass(frozen=True)
class Line:
    name: str
    ok: bool
    detail: str

    def text(self) -> str:
        return f"review check: {'ok  ' if self.ok else 'FAIL'} {self.name}: {self.detail}"


def _tenant_token(client: Any, app_id: str, secret: str) -> None:
    from lark_oapi.api.auth.v3 import InternalTenantAccessTokenRequest, InternalTenantAccessTokenRequestBody

    body = InternalTenantAccessTokenRequestBody.builder().app_id(app_id).app_secret(secret).build()
    response = client.auth.v3.tenant_access_token.internal(
        InternalTenantAccessTokenRequest.builder().request_body(body).build())
    if not response.success():
        raise Refused(f"tenant token refused: code {response.code}")


def _bot_name(client: Any) -> str:
    import lark_oapi as lark

    request = (lark.BaseRequest.builder().http_method(lark.HttpMethod.GET).uri(BOT_INFO)
               .token_types({lark.AccessTokenType.TENANT}).build())
    response = client.request(request)
    if not response.success():
        raise Refused(f"bot info refused: code {response.code}")
    data = json.loads(response.raw.content or b"{}")
    bot = data.get("bot") if isinstance(data, dict) else None
    if not isinstance(bot, dict) or not bot:
        raise Refused("the app has no bot capability")
    return str(bot.get("app_name") or "unnamed")


def app_line(app_id: str, secret: str, domain: str, client_factory: Callable[..., Any] = client_for) -> Line:
    try:
        client = client_factory(app_id, secret, domain)
        _tenant_token(client, app_id, secret)
        name = _bot_name(client)
    except ImportError:
        return Line("app", False, "lark-oapi is not installed in this interpreter")
    except Refused as error:
        return Line("app", False, f"{domain}: {error}")
    except Exception as error:
        return Line("app", False, f"{domain} not reachable: {type(error).__name__}")
    return Line("app", True, f"reachable at {domain}, bot {name!r}")


def checkout_line(repo: str | None) -> Line:
    if not repo:
        return Line("checkout", False, f"config.json names no checkout; run {command()} review pair")
    path = Path(repo)
    if not path.is_dir() or not os.access(path, os.W_OK):
        return Line("checkout", False, f"{path} is not a writable directory")
    try:
        problem = records.interrupted_git(path)
    except MemsyncError as error:
        problem = str(error)
    if problem:
        return Line("checkout", False, f"{path}: {problem}")
    return Line("checkout", True, f"{path} writable, no interrupted merge")


def store_line(lay: Layout, repo: str | None) -> Line:
    """Fails whenever a review run or an install would refuse this configuration."""
    if not repo:
        return checkout_line(repo)
    try:
        path = store.read_matching(lay.root.parent, repo, "review/config.json")
    except MemsyncError as error:
        return Line("checkout", False, str(error))
    return checkout_line(str(path))


def judge_line(lay: Layout, runner: Callable[..., Any] | None = None) -> Line:
    """One CodexJudge call on SYNTHETIC; `runner` replaces the codex process boundary in tests."""
    auth = lay.codex_home / "auth.json"
    if not auth.is_file():
        return Line("judge", False, f"{auth} missing; run {command()} review login")
    process = runner or judge.run_batch
    failures: list[str] = []

    def recording(*args: Any, **kwargs: Any) -> Any:
        try:
            return process(*args, **kwargs)
        except Exception as error:
            failures.append(type(error).__name__)
            raise

    try:
        answer = judge.CodexJudge(lay, runner=recording).judge([SYNTHETIC]).get(SYNTHETIC.cid)
    except Exception as error:
        return Line("judge", False, f"synthetic call failed: {type(error).__name__}")
    if isinstance(answer, judge.Verdict):
        return Line("judge", True, f"synthetic call answered by {judge.MODEL}")
    return Line("judge", False, f"synthetic call failed: {failures[-1] if failures else 'unusable answer'}")


def _memu_binary() -> str:
    from ..__main__ import memu_binary

    return memu_binary()


def index_line(memu: str | None = None, *, read_config: Callable[[], dict] = embedding.check_ambient,
               probe: Callable[[dict], Any] = embedding.fingerprint) -> Line:
    """The rebuild path an accept uses: an installed memu with a recorded commit, and one local embedding."""
    binary = memu or _memu_binary()
    if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
        return Line("index", False, f"no memu at {binary}; {setup_hint()}")
    if embedding.commit_in(embedding.direct_url_path(embedding.venv_of(binary))) is None:
        return Line("index", False, f"memU at {binary} records no git commit; {setup_hint()}")
    try:
        config = read_config()
        embedding.check_local_only(config, "memU config.env")
    except MemsyncError as error:
        return Line("index", False, str(error))
    where = f"{config.get('MEMU_BASE_URL')} ({config.get('MEMU_EMBED_MODEL')})"
    try:
        probe(config)
    except Exception as error:
        return Line("index", False, f"local embedding at {where} failed: {type(error).__name__}; is Ollama running?")
    return Line("index", True, f"memu at {binary}, local embedding at {where} answers")


def run(lay: Layout, config: dict, *, secret_reader=None, client_factory: Callable[..., Any] = client_for,
        judge_check: Callable[[Layout], Line] = judge_line, index_check: Callable[[], Line] = index_line) -> list[Line]:
    from .secret import app_secret

    lines = []
    app_id = config.get("app_id")
    domain = config.get("domain") or LARK_DOMAIN
    secret = None
    try:
        secret = (secret_reader or app_secret)(app_id or "")
        lines.append(Line("secret", True, f"readable for app {app_id}"))
    except MemsyncError as error:
        lines.append(Line("secret", False, str(error)))
    if secret is None:
        lines.append(Line("app", False, "skipped: no secret"))
    else:
        lines.append(app_line(app_id, secret, domain, client_factory))
    paired = config.get("open_id")
    lines.append(Line("paired", bool(paired), f"open_id {paired}" if paired else f"not paired; run {command()} review pair"))
    lines.append(judge_check(lay))
    lines.append(store_line(lay, config.get("repo")))
    lines.append(index_check())
    return lines
