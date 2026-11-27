#!/usr/bin/env bash
set -euo pipefail
# A trailing sentinel preserves newline characters so they can be rejected.
deploy_dir="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && printf '%s.' "$PWD")"
deploy_dir="${deploy_dir%.}"
server_dir="$(cd -P -- "$deploy_dir/.." && printf '%s.' "$PWD")"
server_dir="${server_dir%.}"
if [[ "$server_dir" == *$'\r'* || "$server_dir" == *$'\n'* ]]; then
  echo '설치 경로에는 줄바꿈 문자를 사용할 수 없습니다.' >&2
  exit 1
fi

if [[ $# -eq 2 && "$1" == --render-only ]]; then
  "$server_dir/.venv/bin/python" "$deploy_dir/render-units.py" "$2"
  exit 0
elif [[ $# -ne 0 ]]; then
  echo '사용법: install-timer.sh [--render-only 출력디렉터리]' >&2
  exit 2
fi

unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
"$server_dir/.venv/bin/python" "$deploy_dir/render-units.py" "$unit_dir"
systemctl --user daemon-reload
systemctl --user enable --now jeonju-trends-api.service
systemctl --user enable --now jeonju-trends.timer
systemctl --user list-timers jeonju-trends.timer --no-pager
curl --fail --silent --show-error --retry 5 --retry-connrefused --retry-delay 1 --max-time 5 http://127.0.0.1:8000/api/market-health
