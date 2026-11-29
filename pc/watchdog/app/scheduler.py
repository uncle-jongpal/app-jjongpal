# -*- coding: utf-8 -*-
"""중앙 스케줄러 루프.

- 등록된 각 체크를 interval_sec 마다 실행, last_run 을 state 에 기록.
- 체크 결과의 states(지속 상태)는 상태 전이 시에만 알림(canary transition 과 동일):
    나쁨으로 '진입' → 해당 알림 1회 / 정상으로 '복귀' → "<title> 해소" 1회.
- 결과의 notifications(일회성)는 조건 맞으면 매 실행 발송(예: 자동 복구 통지).
- 일일요약(digest)은 WATCHDOG_DIGEST_TIME 에 하루 1회. 실패하면 digest_retry_sec 뒤 다시.
- 체크 하나가 예외로 죽어도 루프는 계속(해당 체크만 건너뜀).

체크 예외 처리 (2026-11-29 개편, 인터넷 교체 때 30초 끊김 한 번에 오류 원문 알림이 폰에 뜬 일):
- 연결 끊김(시간 초과·연결 거부·DNS·풀 생성 실패): 모든 체크가 같은 'DB 연결' 상태 하나를 공유.
  연속 conn_alert_min_fails 번 + 처음 실패부터 conn_alert_after_sec 초 넘게 이어질 때만
  「DB 연결 끊김 · N분째」 1회, 다시 붙으면 「DB 연결 복구 · N분 끊김」 1회.
- 그 밖의 예외(코드 오류): 체크별로 처음 1회 「점검 오류: <체크 이름>」(오류 종류 한 줄),
  같은 체크가 정상으로 돌면 「해소」 1회.
- 오류 원문(traceback)은 로그에만 남기고 알림 본문에는 절대 넣지 않는다.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import time
from dataclasses import dataclass

import asyncpg

from .checks.base import Check, StateCondition, Notification

log = logging.getLogger("watchdog.scheduler")

# 연결 문제로 볼 예외. (asyncio.TimeoutError 는 3.11+ 에서 TimeoutError 와 같음 = command_timeout 초과)
CONN_ERRORS = (
    asyncpg.PostgresConnectionError,   # CannotConnectNow·ConnectionFailure 등
    asyncpg.InterfaceError,            # ConnectionDoesNotExist·풀 닫힘 등
    asyncio.TimeoutError,
    TimeoutError,
    ConnectionError,                   # 연결 거부·리셋
    OSError,                           # DNS 실패·네트워크 없음
)

# 체크 이름 → 알림에 쓸 우리말 이름
CHECK_LABEL = {
    "reaper": "멈춘 작업 회수",
    "stt_delay": "처리 지연 점검",
    "all_fail": "요약 실패 점검",
    "login_expiry": "인증 점검",
    "digest": "일일 운영 현황",
}

_K_DOWN_SINCE = "conn_down_since"     # 첫 연결 실패 시각(epoch), 정상이면 None
_K_DOWN_FAILS = "conn_down_fails"     # 연속 연결 실패 횟수
_K_DOWN_ALERTED = "conn_down_alerted"  # 끊김 알림을 이미 보냈는지
_FLAG_CHECK_ERR = "check_error:"      # + 체크 이름 → 코드 오류 알림을 이미 보냈는지


def is_conn_error(e: BaseException) -> bool:
    return isinstance(e, CONN_ERRORS)


def short_error(e: BaseException) -> str:
    """알림용 한 줄: 오류 종류 + 첫 줄 80자. 여러 줄·경로·스택은 버린다."""
    msg = str(e).strip()
    # 실제 줄바꿈뿐 아니라 repr 로 이스케이프된 '\n'(KeyError 등)도 첫 줄에서 자른다
    msg = msg.replace("\\n", "\n").splitlines()[0].strip() if msg else ""
    msg = msg.strip("'\" ")[:80]
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


@dataclass
class Context:
    cfg: object
    db: object
    alerter: object
    state: object


class Scheduler:
    def __init__(self, ctx: Context, checks: list[Check], digest: Check):
        self.ctx = ctx
        self.checks = checks
        self.digest = digest
        self._digest_retry_at = 0.0

    # ── 상태 전이 알림 ──
    async def _fire_state(self, key: str, cond: StateCondition) -> None:
        """canary.py transition() 과 동일한 상태 전이 알림."""
        was = self.ctx.state.get_flag(key)
        if cond.active and not was:
            await self.ctx.alerter.notify(cond.title, cond.lines, cond.level)
            self.ctx.state.set_flag(key, True)
        elif not cond.active and was:
            await self.ctx.alerter.notify(f"{cond.title} 해소", ["정상 처리 상태로 복구되었습니다."], "ok")
            self.ctx.state.set_flag(key, False)

    # ── DB 연결 상태 (모든 체크 공유) ──
    async def _conn_failed(self, check_name: str, e: BaseException) -> None:
        st = self.ctx.state
        now = time.time()
        since = st.get(_K_DOWN_SINCE) or now
        fails = int(st.get(_K_DOWN_FAILS, 0) or 0) + 1
        st.set(_K_DOWN_SINCE, since)
        st.set(_K_DOWN_FAILS, fails)
        mins = int((now - since) // 60)
        log.warning("DB 연결 실패(%s, 연속 %d번, %d분째): %s", check_name, fails, mins, short_error(e))
        cfg = self.ctx.cfg
        if (not st.get(_K_DOWN_ALERTED, False)
                and fails >= cfg.conn_alert_min_fails
                and now - since >= cfg.conn_alert_after_sec):
            await self.ctx.alerter.notify(
                f"DB 연결 끊김 · {mins}분째",
                ["운영 서버에서 DB 장비로 연결되지 않습니다.",
                 "통화 처리는 연결이 돌아오면 이어서 진행됩니다."],
                "crit")
            st.set(_K_DOWN_ALERTED, True)

    async def _conn_ok(self) -> None:
        st = self.ctx.state
        since = st.get(_K_DOWN_SINCE)
        if not since:
            return
        mins = max(1, int((time.time() - since) // 60))
        if st.get(_K_DOWN_ALERTED, False):
            await self.ctx.alerter.notify(
                "DB 연결 복구", [f"약 {mins}분 끊겼다가 다시 연결되었습니다."], "ok")
        else:
            log.info("DB 연결 복구(알림 기준 미달, 약 %d분·%s번)", mins, st.get(_K_DOWN_FAILS))
        st.set(_K_DOWN_SINCE, None)
        st.set(_K_DOWN_FAILS, 0)
        st.set(_K_DOWN_ALERTED, False)

    # ── 체크 실행 ──
    async def _run_check(self, check: Check) -> bool:
        """체크 1회 실행. 성공하면 True."""
        label = CHECK_LABEL.get(check.name, check.name)
        flag = _FLAG_CHECK_ERR + check.name
        try:
            await self.ctx.db.connect()  # 시작 때 못 붙었거나 풀이 없으면 여기서 다시 시도
            result = await check.run(self.ctx)
        except Exception as e:
            if is_conn_error(e):
                log.warning("체크 %s: 연결 문제", check.name, exc_info=True)
                await self._conn_failed(check.name, e)
                return False
            log.error("체크 %s 실패", check.name, exc_info=True)  # 원문은 로그에만
            if not self.ctx.state.get_flag(flag):
                await self.ctx.alerter.notify(
                    f"점검 오류: {label}",
                    [f"오류 종류: {short_error(e)}",
                     "감시 기록(watchdog 로그)에 자세한 내용이 있습니다."],
                    "warn")
                self.ctx.state.set_flag(flag, True)
            return False

        await self._conn_ok()
        if self.ctx.state.get_flag(flag):
            await self.ctx.alerter.notify(f"점검 오류: {label} 해소", ["점검이 다시 정상 동작합니다."], "ok")
            self.ctx.state.set_flag(flag, False)
        for key, cond in result.states.items():
            await self._fire_state(key, cond)
        for n in result.notifications:
            await self.ctx.alerter.notify(n.title, n.lines, n.level)
        if result.data:
            log.info("체크 %s: %s", check.name, result.data)
        return True

    def _digest_due(self, now_dt: datetime.datetime) -> bool:
        try:
            hh, mm = (int(x) for x in self.ctx.cfg.digest_time.split(":"))
        except Exception:
            hh, mm = 9, 0
        today = now_dt.date().isoformat()
        if self.ctx.state.digest_date == today:
            return False
        if time.time() < self._digest_retry_at:
            return False
        return (now_dt.hour, now_dt.minute) >= (hh, mm)

    async def tick(self) -> None:
        now = time.time()
        for check in self.checks:
            if now - self.ctx.state.last_run(check.name) >= check.interval_sec:
                await self._run_check(check)
                self.ctx.state.set_last_run(check.name, time.time())
        # 일일요약: 성공해야 그날 끝, 실패하면 digest_retry_sec 뒤 다시
        if self._digest_due(datetime.datetime.now()):
            if await self._run_check(self.digest):
                self.ctx.state.digest_date = datetime.date.today().isoformat()
            else:
                self._digest_retry_at = time.time() + self.ctx.cfg.digest_retry_sec
        # 발송 실패로 쌓인 알림 다시 보내기
        try:
            await self.ctx.alerter.flush_pending()
        except Exception as e:
            log.warning("밀린 알림 재발송 실패: %s", short_error(e))
        try:
            self.ctx.state.save()
        except Exception as e:
            log.warning("상태 저장 실패: %s", e)

    async def run_forever(self) -> None:
        log.info("watchdog 스케줄러 시작, 체크 %d개, tick=%ds",
                 len(self.checks), self.ctx.cfg.tick_sec)
        while True:
            await self.tick()
            await asyncio.sleep(self.ctx.cfg.tick_sec)
