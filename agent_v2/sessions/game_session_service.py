"""Shared policy for lobby-token reuse and game-session recovery."""

from __future__ import annotations

import random
import logging
from datetime import datetime, timezone

import requests
from urllib.parse import urlsplit, unquote

from core.proxy import StrictProxySession, proxy_required
from core.login_diagnostics import login_diagnostic, safe_text
from game_client.auth.lobby import LobbyAuthenticator
from game_client.client import GameClient
from game_client.exceptions import LoginError

from .session_manager import SessionManager

MAX_LOBBY_PROXY_ATTEMPTS = 3
_own_proxies: dict[str, tuple[str, ...]] = {}      # account -> its own proxies, as the hub last said
_only_own: dict[str, bool] = {}                    # account -> True when the node's proxy is not for it (other accounts here)
HUB_RETRY_SECONDS = 90     # N-337: the hub failed during login — try again soon, without a login block


class LoginCooldownActive(BaseException):
    """Control-flow exception used to reschedule jobs when login is cooldown-blocked."""

    def __init__(
        self,
        *,
        delay_seconds: int,
        blocked_until: str = "",
        backoff_hours: int = 0,
        reason: str = "",
    ) -> None:
        self.delay_seconds = max(60, int(delay_seconds or 60))
        self.blocked_until = blocked_until
        self.backoff_hours = int(backoff_hours or 0)
        self.reason = str(reason or "").strip()
        super().__init__(self.__str__())

    def __str__(self) -> str:
        parts = [f"Login temporariamente bloqueado; reagendando em {self.delay_seconds}s"]
        if self.backoff_hours:
            parts.append(f"backoff={self.backoff_hours}h")
        if self.blocked_until:
            parts.append(f"ate={self.blocked_until}")
        if self.reason:
            parts.append(f"motivo={self.reason}")
        return " | ".join(parts)


# How long an ordinary job waits before asking again while the account is on vacation.
VACATION_HOLD_SECONDS = 60 * 60


class VacationHold(LoginCooldownActive):
    """The account is on vacation: the job waits instead of logging in (N-68).

    After the game's mandatory period any login ends the vacation, so only the
    jobs that are meant to wake the account may log in.
    """

    def __str__(self) -> str:
        return (
            "Conta em modo ferias: job em espera, sem logar, para nao tirar a conta das ferias. "
            f"Nova tentativa em {self.delay_seconds // 60} min. Para sair, use Modo Ferias > desativar."
        )


logger = logging.getLogger(__name__)
_REPORTED_USERS: dict[str, dict] = {}


class GameSessionService:
    """Owns the policy for acquiring valid lobby and game sessions."""

    def __init__(self, sessions: SessionManager, hub, proxy_url: str = "") -> None:
        self.sessions = sessions
        self.hub = hub
        self.proxy_url = proxy_url

    def get_lobby_token(self, account_id: str) -> str | None:
        return self.sessions.get_lobby_token(account_id)

    def save_lobby_token(self, account_id: str, token: str) -> None:
        self.sessions.save_lobby_token(account_id, token)

    def invalidate_lobby_token(self, account_id: str) -> None:
        self.sessions.invalidate_lobby_token(account_id)

    @staticmethod
    def _normalize_proxy_url(proxy_url: str) -> str:
        return str(proxy_url or "").strip()

    def _lobby_proxy_urls(self, *, account_id: str, failed: list[str] | None = None, log=None) -> list[str]:
        """The lobby's proxies from the hub. N-327: a lobby has one; the hub attaches the next (up to 3) only
        when the ones reported in ``failed`` do not work."""
        urls: list[str] = []
        try:
            kwargs = {"account_id": account_id, "limit": MAX_LOBBY_PROXY_ATTEMPTS}
            if failed:
                kwargs["failed"] = failed
            data = self.hub.reserve_lobby_proxies(**kwargs)
            _only_own[str(account_id)] = bool(data.get("only_own"))
            for item in data.get("proxies") or []:
                proxy_url = self._normalize_proxy_url(item.get("proxy_url", ""))
                if proxy_url and proxy_url not in urls:
                    urls.append(proxy_url)
        except Exception as exc:
            if log:
                verb = "pedir outro proxy do lobby" if failed else "reservar proxies do lobby; usando proxy padrao"
                log("warn", f"Falha ao {verb}. detalhe={exc}")
        return urls

    def _candidate_proxy_urls(self, *, account_id: str, log=None) -> list[str]:
        candidates = self._lobby_proxy_urls(account_id=account_id, log=log)
        # N-462: until the hub has said whether the node's proxy serves this account (it did not answer yet), it is as
        # if it did not: the login waits
        if proxy_required() or _only_own.get(str(account_id), True):
            # N-301: an agent may serve several accounts: the node's proxy belongs to one of them, so an account
            # only ever leaves through its own (the last ones known, while the hub does not answer)
            candidates = candidates or list(_own_proxies.get(str(account_id), ()))
            if not candidates:
                raise LoginCooldownActive(delay_seconds=HUB_RETRY_SECONDS + random.randint(0, 60), reason="proxy da conta indisponivel")
            _own_proxies[str(account_id)] = tuple(candidates)
            return candidates[:MAX_LOBBY_PROXY_ATTEMPTS]
        fallback = self._normalize_proxy_url(self.proxy_url)
        if fallback and fallback not in candidates:
            candidates.append(fallback)

        return candidates[:MAX_LOBBY_PROXY_ATTEMPTS]

    def _ask_next_proxy(self, *, account_id: str, failed_url: str, candidates: list[str], tried: int,
                        lobby_urls: set, log=None) -> list[str]:
        """N-327: a lobby proxy the login could not go through is reported; a new one the hub attaches is tried
        next, before the node's default proxy."""
        if failed_url not in lobby_urls:
            return candidates
        fresh = [url for url in self._lobby_proxy_urls(account_id=account_id, failed=[failed_url], log=log)
                 if url not in candidates]
        if not fresh:
            return candidates
        lobby_urls.update(fresh)
        if log:
            log("warn", "O hub atrelou outro proxy a este lobby; tentando por ele.")
        return (candidates[:tried] + fresh + candidates[tried:])[:MAX_LOBBY_PROXY_ATTEMPTS]

    def _note_exit(self, game_account_id, proxy_url: str, client) -> None:
        """N-297: the hub keeps by which address each account leaves (measured at each login)."""
        try:
            from .exit_ip import TRACKER

            TRACKER.note(self.hub, game_account_id, proxy_url,
                         fresh_login=not getattr(client, "_reused_session", False))
        except Exception:  # noqa: BLE001 - never in the way of the job
            logging.getLogger(__name__).warning("Exit address not noted", exc_info=True)

    @staticmethod
    def _is_vacation_block(exc: Exception) -> bool:
        """The game's answer to a login on an account in vacation mode (nologin_umod)."""
        text = str(exc or "").lower()
        return "nologin_umod" in text or "modo férias" in text or "modo ferias" in text or "vacation" in text

    def _record_login_vacation(self, *, game_account_id: str, log=None) -> None:
        try:
            self.hub.record_login_vacation(game_account_id=game_account_id)
        except Exception as exc:
            if log:
                log("warn", f"Falha ao avisar o hub que a conta esta de ferias: {exc}")
            return
        if log:
            log("warn", "Conta em modo ferias: o jogo bloqueia o login. Marcada como de ferias no painel.")

    def _is_hub_failure(self, exc: Exception) -> bool:
        """N-337: the error came from the hub's own address (the blackbox token is asked to the hub during login)."""
        try:
            host = (urlsplit(str(getattr(self.hub, "base_url", "") or "")).hostname or "").lower()
        except ValueError:
            return False
        if not host:
            return False
        text = str(exc or "").lower()
        return f"//{host}" in text or f"host='{host}'" in text

    @staticmethod
    def _is_proxy_failover_error(exc: Exception) -> bool:
        message = str(exc or "").lower()
        if isinstance(exc, requests.exceptions.RequestException):
            return True
        proxy_markers = (
            "proxyerror",
            "proxy connection failed",
            "tunnel connection failed",
            "502 bad gateway",
            "503 service unavailable",
            "504 gateway timeout",
            "max retries exceeded",
            "httpsconnectionpool",
            "falha ao buscar configuração do lobby",
            "falha ao buscar configuração do lobby",
            "falha ao conectar ao lobby",
            "connectionpool",
            "timed out",
            "timeout",
        )
        return any(marker in message for marker in proxy_markers)

    def _record_login_proxy_failure(self, *, game_account_id: str, exc: Exception, log=None) -> None:
        try:
            cooldown = self.hub.record_login_proxy_failure(game_account_id=game_account_id, reason=str(exc))
        except Exception:
            cooldown = {"blocked_until": "", "backoff_hours": 1, "reason": str(exc)}
        blocked_until_raw = str(cooldown.get("blocked_until") or "").strip()
        blocked_until = self._parse_hub_dt(blocked_until_raw)
        backoff_hours = int(cooldown.get("backoff_hours") or 1)
        delay_seconds = backoff_hours * 3600 + random.randint(0, 15 * 60)
        if blocked_until:
            now = datetime.now(timezone.utc)
            delay_seconds = max(
                60,
                int((blocked_until - now).total_seconds()) + random.randint(0, 15 * 60),
            )
        if log:
            log(
                "warn",
                f"Falha de proxy/lobby apos {MAX_LOBBY_PROXY_ATTEMPTS} tentativas; "
                f"conta em backoff de {backoff_hours}h. Reagendando em {delay_seconds}s.",
            )
        raise LoginCooldownActive(
            delay_seconds=delay_seconds,
            blocked_until=blocked_until_raw,
            backoff_hours=backoff_hours,
            reason=str(exc),
        )

    def _build_game_client(self, *, account_id: str, proxy_url: str = "", user_agent: str = ""):
        return GameClient(account_id=account_id, hub=self.hub, proxy_url=proxy_url, user_agent=user_agent)

    def acquire_lobby_token(
        self,
        account_id: str,
        auth,
        email: str,
        password: str,
        hint: str = "",
    ) -> str:
        """Get or create a lobby token, serializing concurrent logins per Account."""
        lock = self.sessions.get_lobby_lock(account_id)
        with lock:
            cached = self.sessions.get_lobby_token(account_id)
            if cached:
                if auth.validate_token(cached):
                    cookie_obj = requests.cookies.create_cookie(
                        domain=".gameforge.com",
                        name="gf-token-production",
                        value=cached,
                    )
                    auth.session.cookies.set_cookie(cookie_obj)
                    self.report_lobby_user(account_id, auth)
                    auth.login_source = "session"
                    return cached
                self.sessions.invalidate_lobby_token(account_id)

            token = auth.authenticate(email, password, hint)
            self.sessions.save_lobby_token(account_id, token)
            self.report_lobby_user(account_id, auth)
            return token

    def report_lobby_user(self, account_id: str, auth) -> None:
        """N-409: the hub keeps the account's real e-mail, read with the token check that already happens. Told once
        per process while it stays the same; an older hub or a failure never touches the login."""
        user = getattr(auth, "user", None)
        if not isinstance(user, dict) or not user or _REPORTED_USERS.get(str(account_id)) == user:
            return
        try:
            self.hub.report_lobby_user(account_id=str(account_id), **user)
            _REPORTED_USERS[str(account_id)] = dict(user)
        except Exception:  # noqa: BLE001
            logger.info("Lobby user of account %s not reported", account_id)

    def authenticate_lobby(
        self,
        *,
        account_id: str,
        email: str,
        password: str,
        user_agent: str,
        hint: str = "",
        log=None,
    ) -> tuple[LobbyAuthenticator, str]:
        """Build a lobby authenticator and return it with a valid lobby token.

        N-318: by the account's own route, as every login of the game does: its proxies first, the next one only when
        a proxy does not answer. A refusal of the lobby is final — the password is never tried again by another route.
        """
        candidates = self._candidate_proxy_urls(account_id=account_id, log=log) or [""]
        fallback = self._normalize_proxy_url(self.proxy_url)
        lobby_urls = {url for url in candidates if url and url != fallback}
        tried = 0
        while True:
            proxy_url = candidates[tried]
            tried += 1
            auth = LobbyAuthenticator(StrictProxySession(proxy_url), self.hub, user_agent)
            try:
                return auth, self.acquire_lobby_token(account_id, auth, email, password, hint)
            except (LoginError, requests.RequestException) as exc:
                if self._is_hub_failure(exc):
                    raise LoginCooldownActive(delay_seconds=HUB_RETRY_SECONDS + random.randint(0, 60),
                                              reason="hub indisponivel no login") from None
                failure = LoginError(safe_text(str(exc), self._route_secrets(password, hint, candidates)) or type(exc).__name__)
                if not (proxy_url and self._is_proxy_failover_error(exc)):
                    raise failure from None
                candidates = self._ask_next_proxy(account_id=account_id, failed_url=proxy_url, candidates=candidates,
                                                  tried=tried, lobby_urls=lobby_urls, log=log)
                if tried >= min(len(candidates), MAX_LOBBY_PROXY_ATTEMPTS):
                    raise failure from None
                if log:
                    log("warn", f"O proxy não respondeu (tentativa {tried}); tentando pelo próximo.")

    @staticmethod
    def _route_secrets(password: str, token: str, urls: list[str]) -> list:
        secrets = [password, token]
        for url in urls:
            try:
                parsed = urlsplit(url)
                secrets.extend([parsed.username, parsed.password, unquote(parsed.password or "")])
            except ValueError:
                continue
        return secrets

    def get_game_client(self, game_account_id: str):
        """Return a GameClient for ``game_account_id``, restoring cached cookies.

        Also restores the User-Agent the cached session was created with (N-38) — a
        different runner reusing these same cookies must never switch browsers.
        """
        cached = self.sessions.get_game_session(game_account_id)
        proxy_url = ""
        user_agent = ""
        if cached:
            proxy_url = self._normalize_proxy_url((cached.metadata or {}).get("proxy_url", ""))
            user_agent = str((cached.metadata or {}).get("user_agent", "") or "")
        if any(_only_own.values()):                        # N-301: this agent has more accounts: the route of its login, or none
            if not cached:
                raise LoginCooldownActive(delay_seconds=HUB_RETRY_SECONDS, reason="proxy da conta indisponivel")
        elif not proxy_url and not proxy_required():       # there the node's proxy may be another account's
            proxy_url = self._normalize_proxy_url(self.proxy_url)
        client = self._build_game_client(account_id=game_account_id, proxy_url=proxy_url, user_agent=user_agent)
        if cached and cached.is_valid():
            client.restore_cookies(cached.cookies)
        return client

    def save_game_client(self, game_account_id: str, client) -> None:
        """Persist a GameClient cookie jar (and its User-Agent — N-38) into the session cache."""
        proxy_url = self._normalize_proxy_url(getattr(getattr(client, "session", None), "_proxy_url", ""))
        self.sessions.save_game_session(
            game_account_id,
            client.export_cookies(),
            metadata={"proxy_url": proxy_url, "user_agent": getattr(client, "user_agent", "")},
        )

    @staticmethod
    def _parse_hub_dt(raw: str) -> datetime | None:
        try:
            dt = datetime.fromisoformat(str(raw or "").replace("Z", "+00:00"))
        except Exception:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    def _check_login_cooldown(self, *, game_account_id: str, log=None, allow_vacation_exit: bool = False) -> None:
        try:
            cooldown = self.hub.get_login_cooldown(game_account_id=game_account_id)
        except Exception:
            if log:
                log("warn", "Falha ao consultar cooldown de login; seguindo com tentativa normal.")
            return
        if cooldown.get("vacation") and not allow_vacation_exit:
            raise VacationHold(delay_seconds=VACATION_HOLD_SECONDS + random.randint(0, 10 * 60))
        blocked_until = self._parse_hub_dt(cooldown.get("blocked_until") or "")
        if not blocked_until:
            return
        now = datetime.now(timezone.utc)
        if blocked_until <= now:
            return
        wait_seconds = int((blocked_until - now).total_seconds())
        jitter_seconds = random.randint(0, 15 * 60)
        if log:
            log(
                "warn",
                f"Login em cooldown ate {blocked_until.isoformat()} "
                f"(backoff={int(cooldown.get('backoff_hours') or 0)}h). "
                f"Reagendando em {wait_seconds + jitter_seconds}s.",
            )
        raise LoginCooldownActive(
            delay_seconds=wait_seconds + jitter_seconds,
            blocked_until=blocked_until.isoformat(),
            backoff_hours=int(cooldown.get("backoff_hours") or 0),
            reason=str(cooldown.get("reason") or ""),
        )

    def _record_login_conflict(self, *, game_account_id: str, exc: Exception, log=None) -> None:
        try:
            cooldown = self.hub.record_login_conflict(game_account_id=game_account_id, reason=str(exc))
        except Exception:
            cooldown = {}
        until = str(cooldown.get("blocked_until") or "").strip()
        if log:
            log("warn", f"Login com conflito (409); próxima tentativa depois de {until or 'alguns minutos'}.")

    def _record_login_400(self, *, game_account_id: str, exc: Exception, log=None) -> None:
        try:
            cooldown = self.hub.record_login_400(game_account_id=game_account_id, reason=str(exc))
        except Exception:
            cooldown = {"blocked_until": "", "backoff_hours": 1, "reason": str(exc)}
        blocked_until_raw = str(cooldown.get("blocked_until") or "").strip()
        blocked_until = self._parse_hub_dt(blocked_until_raw)
        backoff_hours = int(cooldown.get("backoff_hours") or 1)
        delay_seconds = backoff_hours * 3600 + random.randint(0, 15 * 60)
        if blocked_until:
            now = datetime.now(timezone.utc)
            delay_seconds = max(
                60,
                int((blocked_until - now).total_seconds()) + random.randint(0, 15 * 60),
            )
        if log:
            log(
                "warn",
                f"loginLink 400 detectado; conta em backoff de {backoff_hours}h. "
                f"Reagendando em {delay_seconds}s.",
            )
        raise LoginCooldownActive(
            delay_seconds=delay_seconds,
            blocked_until=blocked_until_raw,
            backoff_hours=backoff_hours,
            reason=str(exc),
        )

    def get_or_login_game_client(
        self,
        *,
        account_id: str,
        game_account_id: str | None,
        creds: dict,
        log=None,
        allow_cached: bool = True,
        allow_vacation_exit: bool = False,
        lobby_only: bool = False,
    ):
        if game_account_id:
            self._check_login_cooldown(
                game_account_id=game_account_id, log=log, allow_vacation_exit=allow_vacation_exit,
            )

        if lobby_only:
            proxy_candidates = self._lobby_proxy_urls(account_id=account_id, log=log)
            if not proxy_candidates:
                raise RuntimeError("Nenhum proxy reservado disponível para este lobby.")
        else:
            proxy_candidates = self._candidate_proxy_urls(account_id=account_id, log=log)
        if not proxy_candidates:
            proxy_candidates = [""]

        fallback = self._normalize_proxy_url(getattr(self, "proxy_url", ""))
        lobby_urls = {url for url in proxy_candidates if url and url != fallback}
        last_exc: Exception | None = None
        max_attempts = min(len(proxy_candidates), MAX_LOBBY_PROXY_ATTEMPTS)
        attempt_no = 0
        while attempt_no < max_attempts:
            proxy_url = proxy_candidates[attempt_no]
            attempt_no += 1
            diagnostic = {}
            try:
                client = self._get_or_login_game_client_with_proxy(
                    account_id=account_id,
                    game_account_id=game_account_id,
                    creds=creds,
                    log=log,
                    allow_cached=allow_cached,
                    proxy_url=proxy_url,
                    attempt_no=attempt_no,
                    total_attempts=max_attempts,
                    diagnostic=diagnostic,
                )
                self._note_exit(game_account_id, proxy_url, client)
                return client
            except (LoginError, requests.RequestException) as exc:
                if self._is_hub_failure(exc):
                    # N-337: the hub itself did not answer (a 502 while its workers restart): no proxy is to blame and
                    # the account is not blocked — the job tries again in a minute or two
                    delay = HUB_RETRY_SECONDS + random.randint(0, 60)
                    if log:
                        try:
                            log("warn", f"O hub não respondeu durante o login; tentando de novo em {delay}s (sem espera de login).")
                        except Exception:
                            pass
                    raise LoginCooldownActive(delay_seconds=delay, reason="hub indisponivel no login") from None
                is_proxy_failure = self._is_proxy_failover_error(exc)
                secrets = [creds.get('password'), creds.get('gf_token')]
                for candidate in proxy_candidates:
                    try:
                        parsed = urlsplit(candidate)
                        secrets.extend([parsed.username, parsed.password, unquote(parsed.password or '')])
                    except ValueError:
                        continue
                if log:
                    message = 'Diagnostico de login: ' + login_diagnostic(
                        exc, diagnostic.get('session'), attempt_no, max_attempts, secrets,
                    )
                    try:
                        log('warn', message)
                    except Exception:
                        logging.getLogger(__name__).warning('Hub indisponivel para diagnostico; registro local: %s', message)
                # Keep downstream logs/cooldown reasons free of URLs with secrets.
                exc = LoginError(safe_text(str(exc), secrets) or type(exc).__name__)
                last_exc = exc
                if game_account_id and "loginlink falhou: status=400" in str(exc).lower():
                    self._record_login_400(game_account_id=game_account_id, exc=exc, log=log)
                if game_account_id and "conflito no login: status=409" in str(exc).lower():
                    # GitHub #3: the lobby account is busy elsewhere — wait (10, 20, 40 min, up to 1 h) instead of
                    # retrying at every job run (39 tries in 2 h on 30/11 could get the account locked)
                    self._record_login_conflict(game_account_id=game_account_id, exc=exc, log=log)
                    raise exc from None
                if game_account_id and self._is_vacation_block(exc):
                    self._record_login_vacation(game_account_id=game_account_id, log=log)
                    raise exc from None
                if is_proxy_failure and proxy_url:
                    proxy_candidates = self._ask_next_proxy(account_id=account_id, failed_url=proxy_url,
                                                            candidates=proxy_candidates, tried=attempt_no,
                                                            lobby_urls=lobby_urls, log=log)
                    max_attempts = min(len(proxy_candidates), MAX_LOBBY_PROXY_ATTEMPTS)
                if is_proxy_failure and attempt_no < max_attempts:
                    if log:
                        log(
                            "warn",
                            f"Proxy/lobby falhou na tentativa {attempt_no}/{max_attempts}; trocando proxy e tentando novamente.",
                        )
                    continue
                if game_account_id and is_proxy_failure:
                    self._record_login_proxy_failure(game_account_id=game_account_id, exc=exc, log=log)
                raise exc from None

        if last_exc:
            raise last_exc
        raise LoginError("Falha ao obter sessao do jogo")

    def _get_or_login_game_client_with_proxy(
        self,
        *,
        account_id: str,
        game_account_id: str | None,
        creds: dict,
        log=None,
        allow_cached: bool = True,
        proxy_url: str = "",
        attempt_no: int = 1,
        total_attempts: int = 1,
        diagnostic: dict | None = None,
    ):
        """Return a ready GameClient, reopening only the server session when needed."""
        server_id = creds["server"]
        email = creds["email"]
        password = creds["password"]
        lobby_account_id = creds.get("lobby_account_id")

        effective_account_id = game_account_id or account_id
        effective_proxy = self._normalize_proxy_url(proxy_url)
        # N-38: the hub-persisted value is authoritative; the local cache is only a
        # fallback for the rare case where a session was just created in this same
        # process and hasn't round-tripped to the hub yet.
        effective_user_agent = str(creds.get("user_agent") or "")

        if allow_cached and game_account_id:
            cached = self.sessions.get_game_session(game_account_id)
            if not effective_user_agent and cached:
                effective_user_agent = str((cached.metadata or {}).get("user_agent", "") or "")
            if cached and cached.is_valid() and not cached.is_stale():
                client = self._build_game_client(
                    account_id=effective_account_id, proxy_url=effective_proxy, user_agent=effective_user_agent,
                )
                if diagnostic is not None:
                    diagnostic['session'] = client.session
                client.session.login_stage = 'validate_cached_session'
                try:
                    cached_valid = client.is_session_valid(server_id, cached.cookies, raise_on_error=True)
                except requests.RequestException as exc:
                    raise LoginError(f"Falha ao validar sessao cached via proxy: {exc}") from exc
                if cached_valid:
                    if log:
                        log("info", f"Reutilizando sessao cached via proxy {attempt_no}/{total_attempts}")
                    client.connect(server_id, cookies=cached.cookies)
                    cached.touch()
                    client._reused_session = True       # N-297: no login, the exit measured before still holds
                    return client

                if log:
                    log("warn", "Sessao do servidor expirou; reabrindo sem refazer lobby")
                self.sessions.invalidate_game_session(game_account_id)

        if log:
            log("info", f"Login: {server_id} | {email[:3]}*** | proxy {attempt_no}/{total_attempts}")

        client = self._build_game_client(
            account_id=effective_account_id, proxy_url=effective_proxy, user_agent=effective_user_agent,
        )
        if diagnostic is not None:
            diagnostic['session'] = client.session
        client.session.login_stage = 'acquire_lobby_token'

        with self.sessions.get_lobby_lock(f"server-login:{account_id}"):
            raw_token = creds.get("gf_token", "") or self.get_lobby_token(account_id) or ""
            hint = raw_token.split("=", 1)[-1] if "=" in raw_token else raw_token
            lobby_token = self.acquire_lobby_token(account_id, client.auth.lobby, email, password, hint)

            try:
                client.login(
                    email,
                    password,
                    server_id,
                    existing_token=lobby_token,
                    lobby_account_id=lobby_account_id,
                )
            except LoginError:
                raise

        if log:
            log("info", "Login OK")

        if game_account_id:
            try:
                self.hub.clear_login_cooldown(game_account_id=game_account_id)
            except Exception:
                if log:
                    log("warn", "Falha ao limpar cooldown de login apos sucesso.")

        new_token = client.lobby_token
        if new_token:
            self.save_lobby_token(account_id, new_token)
        if game_account_id:
            self.save_game_client(game_account_id, client)

        return client
