#!/usr/bin/env bash
# 공개 저장소 보호: 내부 주소·토큰·키가 들어간 줄을 찾으면 실패(2026-11-18 삼촌 "정리하고 막아")
# 사용: scan-secrets.sh <diff 를 stdin 으로>   (추가되는 줄 '+' 만 검사)
PAT='192\.168\.[0-9]{1,3}\.[0-9]{1,3}|10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}|tail[0-9a-f]{5,}\.ts\.net|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{10,}|sk-[A-Za-z0-9]{32,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|discord(app)?\.com/api/webhooks/[0-9]+/|-----BEGIN [A-Z ]*PRIVATE KEY|postgres(ql)?://[^:/ ]+:[^@$< ]{6,}@'
hits=$(grep -E '^\+' | grep -vE '^\+\+\+' | grep -nE "$PAT" | grep -v 'scan-secrets: allow' | grep -vE 'postgres(ql)?://[^:]+:(replace-with|change-?me|password@|x+@)')
if [ -n "$hits" ]; then
  echo "⛔ 공개 저장소에 올리면 안 되는 내부 주소·토큰 모양이 있어요:" >&2
  echo "$hits" | cut -c1-160 >&2
  echo "→ 값은 git 밖 설정(.env)으로 빼세요. 꼭 필요한 예외 줄은 끝에 'scan-secrets: allow' 주석." >&2
  exit 1
fi
