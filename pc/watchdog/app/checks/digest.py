# -*- coding: utf-8 -*-
"""digest — 매일 아침 현황 요약 (canary.py --digest 이식). 2026-11-29: 첫 줄은 어제 하루 기준.

스케줄러가 WATCHDOG_DIGEST_TIME(기본 09:00)에 하루 1회 실행한다(주기 기반 아님).
인증 상태는 login_expiry 체크가 state 에 남긴 마지막 값을 읽는다(점검 꺼짐/값 없음 = '미점검').
요약은 항상 발송(상태 전이 아님). dead_sum/dead_tr(재시도 소진) 유무로 레벨만 조정.
재시도 소진 = attempt_count >= RETRY_MAX. 회수 함수 reap_stuck_processing() 가 FAILED 재시도 때
올리는 값이 attempt_count 이고(상한 3 고정), 옛 retry_count 는 폐기된 canary 만 올리던 값이라 안 씀.
"""
from __future__ import annotations

from .base import Check, CheckResult, Notification


class DigestJob(Check):
    name = "digest"

    async def run(self, ctx) -> CheckResult:
        cfg = ctx.cfg
        res = CheckResult()
        retry_max = int(cfg.retry_max)

        d = await ctx.db.fetchrow_dict(
            f"""
          with y as (select ((now() at time zone 'Asia/Seoul')::date - 1) as d)
          select (select d from y) as y_date,
                 (select count(*) from audio_files, y where (uploaded_at at time zone 'Asia/Seoul')::date = y.d) as y_audio,
                 (select count(*) from summaries, y  where (created_at at time zone 'Asia/Seoul')::date = y.d) as y_sum,
                 (select count(*) from audio_files, y where transcript_status='FAILED'
                     and (processed_at at time zone 'Asia/Seoul')::date = y.d) as y_fail_tr,
                 (select count(*) from transcripts, y where summary_status='FAILED'
                     and (coalesce(processed_at, created_at) at time zone 'Asia/Seoul')::date = y.d) as y_fail_sum,
                 (select count(*) from transcripts where summary_status='PENDING') as pend_sum,
                 (select count(*) from transcripts where summary_status='FAILED') as fail_sum,
                 (select count(*) from transcripts where summary_status='FAILED' and coalesce(attempt_count,0)>={retry_max}) as dead_sum,
                 (select count(*) from audio_files where transcript_status='PENDING' and file_path is not null) as pend_tr,
                 (select count(*) from audio_files where transcript_status='FAILED') as fail_tr,
                 (select count(*) from audio_files where transcript_status='FAILED' and coalesce(attempt_count,0)>={retry_max}) as dead_tr
            """
        )
        # 인증 점검이 꺼져 있거나(기본) 아직 한 번도 안 돌았으면 '정상'이 아니라 '미점검'으로 표시.
        # (꺼진 점검을 '정상'으로 보여주면 인증이 끊겨도 요약엔 정상으로 찍혀 오해를 부름)
        auth_val = ctx.state.get("auth_ok", None) if cfg.auth_enabled else None
        auth_ok = True if auth_val is None else bool(auth_val)
        if auth_val is None:
            auth_line = "인증 상태: 미점검(점검 꺼짐)" if not cfg.auth_enabled else "인증 상태: 미점검(아직 결과 없음)"
        else:
            auth_line = f"인증 상태: {'정상' if auth_ok else '**만료**'}"
        lines = [
            # 2026-11-29 삼촌: 9시엔 오늘 통화가 거의 0건이라 의미 없음 → 어제 하루(한국 시간 0~24시) 기준
            f"어제({d['y_date'].month}/{d['y_date'].day}) 통화 **{d['y_audio']}건** · 요약 완료 **{d['y_sum']}건**"
            f" · 실패 {d['y_fail_tr'] + d['y_fail_sum']}건(STT {d['y_fail_tr']} · 요약 {d['y_fail_sum']})",
            f"지금 요약 대기 {d['pend_sum']} · 실패 {d['fail_sum']} (재시도 소진 **{d['dead_sum']}**)",
            f"STT 대기 {d['pend_tr']} · 실패 {d['fail_tr']} (재시도 소진 **{d['dead_tr']}**)",
            auth_line,
        ]
        level = "ok" if auth_ok and d["dead_sum"] == 0 and d["dead_tr"] == 0 else "warn"
        res.notifications.append(Notification("일일 운영 현황", lines, level))
        res.data = {k: (str(v) if k == "y_date" else v) for k, v in d.items()}
        return res
