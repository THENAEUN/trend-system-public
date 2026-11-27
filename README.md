# 업종별 트렌드 모니터링 시스템

대한민국의 **카페(음료·디저트), 요식업, 숙박업, 체험·관광업, 축제** 자료에서 키워드를 발굴하고, 웹사이트에서 `상승`·`유지`·`관찰`로 보여주는 시스템입니다. 전국 흐름을 전주 관광상품 기획에 참고하며, 전주 지역의 실제 유행 여부는 별도 지역 자료로 확인해야 합니다.

**화면의 근거는 최근 30일, 상태 판정은 최근 7일**을 사용합니다. 저장된 자료를 조회하거나 기간별 건수를 다시 계산하는 데에는 API KEY와 추가 API 호출이 필요하지 않습니다. 신규 검색·AI 발굴·정밀 검토는 별도 수집 작업입니다.

## 폴더 구조

이 문서가 있는 `trend-system/`이 실행·관리 기준 폴더입니다. 아래 명령도 별도 안내가 없으면 이 폴더에서 실행합니다.

```text
trend-system/
├── README.md
├── server/
│   ├── api/market.py           # 운영 API 및 빌드된 웹사이트 제공
│   ├── trend_pipeline/         # 수집, 발굴, 검토, 중복 제거, 기간별 집계
│   ├── src/                    # 운영 React 화면
│   ├── dist/                   # npm run build 결과
│   ├── deploy/                 # systemd 서비스·타이머와 설치 스크립트
│   ├── data/                   # 기존 원본·가공 자료 전체 보존
│   │   └── daily_market/       # 현재 시스템의 데이터·이력·캐시
│   ├── .env.example            # 환경변수 이름과 기본 설정 예시
│   ├── requirements.txt
│   └── package.json
├── client/                     # 같은 화면을 공유하는 보조 Vite 진입점
├── tests/                      # Python 자동 테스트
├── docs/
│   ├── VALIDATION-2026-09-08.md # 당시 검증 기록
│   └── history/                # 정리 전 README 등 과거 문서
└── legacy/
    ├── server/                 # 구형 분석기·수집기·API·화면 백업
    └── data/                   # 과거 루트 data 자료
```

상위 작업공간의 `server/`, `client/`, `tests/`, `data/`는 이전 경로를 위한 호환 심볼릭 링크입니다. 실제 파일은 이 폴더 안에 있으며, 새 실행·수정·백업은 `trend-system/` 기준으로 진행합니다. `legacy/`는 이력 보관용이며 현재 사이트의 실행 경로가 아닙니다. `server/data/`의 과거 자료 중 일부는 초기 자료 복원에 사용하므로 함께 보존합니다. 상세 이동 내역은 [파일 정리 기록](docs/FILE-ORGANIZATION.md)을 참고합니다.

## 저장된 데이터로 사이트 실행

기존 작업공간에는 Python 가상환경과 프런트엔드 빌드가 보존되어 있습니다.

```bash
cd server
./.venv/bin/python -m uvicorn api.market:app --host 127.0.0.1 --port 8000
```

브라우저에서 **[http://127.0.0.1:8000](http://127.0.0.1:8000)** 을 엽니다. 화면 조회는 저장 자료를 읽어 현재 날짜의 30일 근거와 7일 상태를 계산하며, 외부 검색이나 AI를 호출하지 않습니다. 이미 서버가 실행 중이면 사이트를 바로 열면 됩니다.

집계 결과와 일별 상태 이력까지 파일에 저장하려면 `server/`에서 다음을 실행합니다.

```bash
./.venv/bin/python -m trend_pipeline.run_daily --refresh-signals
```

이 명령도 **API·네트워크 호출 0회**입니다. 저장된 키워드와 문서를 다시 집계하므로, 미수집 날짜의 자료나 새로운 키워드를 만들어 내지는 않습니다. 한 업종만 계산할 때는 `--industry cafe-dessert`처럼 지정합니다.

## 새 환경 설치

- Python 3.8 이상과 Python 가상환경 생성 기능이 필요합니다. 실행기는 Linux의 파일 잠금 기능을 사용하며, 예약 실행은 systemd 사용자 서비스를 사용합니다.
- 운영 프런트엔드의 설치된 Vite 기준 Node.js 요구 범위는 `^20.19.0 || >=22.12.0`입니다. 새 환경은 Node.js 22.12 이상을 사용할 수 있습니다.
- 현재 작업공간에서는 기존 `.venv/bin/python -m ...` 명령을 사용합니다. 다른 컴퓨터로 복사할 때는 가상환경과 `node_modules`를 새로 생성합니다.

새 설치 경로의 `trend-system/`에서 실행합니다.

```bash
cd server
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
npm ci
npm run build
./.venv/bin/python -m uvicorn api.market:app --host 127.0.0.1 --port 8000
```

실제 서비스 화면은 `server/dist/`에서 제공합니다. 프런트엔드 수정 후에는 `server/`에서 `npm run build`를 실행합니다. `npm run dev`는 Vite 개발 서버를 실행하며, `/api` 요청은 별도로 실행한 `127.0.0.1:8000` API에 연결됩니다. `client/src/App.jsx`도 `server/src/TrendDashboard.jsx`를 공유하므로 두 폴더는 형제 구조로 유지합니다.

신규 수집을 운영할 때만 [server/.env.example](server/.env.example)을 참고해 `server/.env`를 설정합니다. 기존 `.env`를 예시 파일로 덮어쓰지 않습니다. 필요한 설정은 `OPENAI_API_KEY`, `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET`, `TREND_RESEARCH_MODEL`, `TREND_REVIEW_MODEL`, `TREND_RESEARCH_MAX_REQUESTS`입니다. 실제 키는 문서·소스·공유용 압축 파일에 포함하지 않습니다.

## 30일 표시와 7일 판정

| 화면 항목 | 사용하는 자료 |
| --- | --- |
| 누적 독립 정보, 작성자·매체 수 | 최근 30일 |
| 근거자료 목록 | 최근 30일의 집계 대표 출처 전체, 최신순 |
| 최근 7일 독립 정보, 일별 건수, 판정 근거 | 최근 7일 |
| 상승·유지·관찰 | 최근 7일 자료만 사용 |

기간은 한국 시간의 오늘을 포함한 달력 날짜와 **게시일**을 기준으로 계산합니다. 예를 들어 2026년 9월 10일에는 30일 근거가 `8/12~9/10`, 상태 판정이 `9/4~9/10`입니다. 수집일이 오늘이어도 과거 게시물을 오늘 자료로 바꾸지 않습니다. 게시일을 확인할 수 없는 자료는 원본에 보존하되 기간별 건수에서 제외합니다.

| 상태 | 최근 7일 기준 |
| --- | --- |
| 상승 | 독립 정보 7건 이상, 2일 이상 등장, 서로 다른 사업자·행사·장소 2곳 이상 또는 독립 작성자 2명 이상의 직접 소비·방문 후기 확인 |
| 유지 | 독립 정보 3~6건. 한 사업자의 발표에만 집중된 경우는 관찰 |
| 관찰 | 0~2건, 한 사업자 발표에 집중, 또는 7건 이상이어도 여러 날짜·확산 조건이 부족한 경우 |

0건인 항목은 자동 탈락시키지 않고 관찰로 남깁니다. 사용자 제외와 확인된 개별 행사 종료는 별도로 처리합니다. 30일 자료가 많아도 7일 조건을 충족하지 않으면 상태는 올라가지 않습니다. 기간 밖의 자료는 집계에서만 제외하며 원본을 삭제하지 않습니다.

같은 URL·원문·복제 보도자료는 한 정보로 묶습니다. 같은 매체가 작성했더라도 내용이 다른 정보는 각각 세며, 독립 정보 수와 작성자·매체 수는 별개입니다. 30일과 7일은 같은 중복 규칙으로 **각각 집계**하므로 이전 자료를 추가해도 7일 판정이 바뀌지 않습니다. 30일 대표 출처가 7일 판정에도 실제 사용된 경우 화면에 표시합니다. 두 기간에서 복제 그룹의 대표 문서가 달라질 수 있어 7일 판정 자료도 별도로 제공합니다.

같은 업종의 중복 키워드는 대표명으로 통합하고 기존 이름을 별칭으로 보존합니다. 예를 들어 `버터떡`과 `버터떡·버터모찌`는 한 항목으로 표시하며 관련 원본을 다시 집계합니다. 기존 숫자를 단순 합산하지 않습니다. 공통 단어만 있는 서로 다른 상품이나 다른 업종의 항목은 자동으로 합치지 않습니다.

판정 기준 코드는 [server/trend_pipeline/signals.py](server/trend_pipeline/signals.py), 키워드 통합은 [server/trend_pipeline/topics.py](server/trend_pipeline/topics.py)에 있습니다.

## 신규 수집과 일일 운영

`server/`에서 다음을 실행하면 검색 서비스와 AI를 사용하는 조사 작업이 시작됩니다. **서비스 사용량과 비용이 발생할 수 있습니다.**

```bash
# 최초에는 초기 조사, 이후에는 일일 재평가
./.venv/bin/python -m trend_pipeline.run_daily

# 일일 모드를 명시하고 오늘 전체 AI 요청 상한을 지정
./.venv/bin/python -m trend_pipeline.run_daily --mode daily --max-requests 24
```

업종별로 당일 수집 작업을 한 번 수행하고 검색 응답·오류·수집 기록을 저장합니다. 같은 날 재실행하면 당일 수집 결과를 재사용하며, 새 자료는 일별 기록과 누적 자료에 보관합니다. 새 문서 추가 후 30일 표시 범위와 7일 판정 범위를 갱신합니다.

AI 요청 상한의 기본값은 하루 전체 24회이며, 업종 간 공유하고 실패·중단 요청과 같은 날 이전 실행을 포함합니다. 이는 청구 금액 상한이 아닙니다. 같은 단계 입력은 캐시를 재사용하며, 화면 조회와 `--refresh-signals`는 이 AI 요청을 만들지 않습니다.

`--no-fresh`는 신규 검색만 생략합니다. **AI 호출을 끄는 옵션이 아닙니다.** 저장 자료만 집계하려면 `--refresh-signals`를 사용합니다. `--replay`는 저장된 인용·날짜·광고 표시의 오프라인 재검증용이며 새로운 의미 판정을 생성하지 않습니다. 과거 날짜의 실험은 `--date YYYY-MM-DD --data-dir /tmp/trend-inspection`처럼 운영 데이터와 분리합니다.

### 오전 7시 예약 실행

`server/deploy/`에 **매일 07:00 Asia/Seoul** 타이머와 API 서비스가 준비되어 있습니다. 이번 폴더 정리에서는 타이머를 설치하거나 활성화하지 않습니다.

`trend-system/`에서 서비스 파일만 별도 폴더에 생성해 확인할 수 있습니다. 다음 명령은 systemd를 변경하거나 수집을 실행하지 않습니다.

```bash
bash server/deploy/install-timer.sh --render-only /tmp/trend-units
```

아래 실제 설치 명령은 사용자 systemd에 사이트 서비스와 수집 타이머를 설치·활성화합니다. 자동 신규 수집을 운영할 때 실행합니다.

```bash
bash server/deploy/install-timer.sh
systemctl --user list-timers jeonju-trends.timer --no-pager
systemctl --user status jeonju-trends-api.service --no-pager
journalctl --user -u jeonju-trends.service -n 30 --no-pager
```

설치 시 현재 `server/`의 실제 위치로 실행 경로를 생성합니다. 기존 수동 서버가 8000번 포트를 사용하고 있다면 서비스 전환 전에 종료해야 합니다. 서버 전원·네트워크·유효한 API 설정이 필요하고, 로그아웃 후에도 운영하려면 사용자 서비스의 지속 실행 설정이 필요합니다. `Persistent=true`이므로 놓친 예약은 서비스 재개 시 실행될 수 있습니다.

## 데이터와 API

현재 운영 데이터는 `server/data/daily_market/`에 있습니다. 원본과 이력도 이 경로 아래에 함께 보존합니다.

| 경로 | 내용 |
| --- | --- |
| `latest/{industry}.json` | 저장된 키워드·근거·상태·품질·이력 |
| `history/{date}/{industry}.json` | 날짜별 상태 스냅샷 |
| `corpus/{date}/{industry}.json` | 누적 조사 문서와 검색 기록 |
| `information/{date}/{industry}.json` | 수집일별 정보 기록. 게시일 별도 보존 |
| `search_cache/{date}/{industry}/` | 검색 응답과 당일 `manifest.json`, `daily_batch.json` |
| `assessments/`, `stages/` | 의미 검토 결과와 AI 단계 캐시 |
| `source_checks/` | 원문·출처 대조 결과 |
| `runs/{date}.json` | 요청 예약·성공·실패·사용량 기록 |
| `preferences/visibility.json` | 사용자가 제외한 항목과 사유 |
| `validation/`, `research/` | 검증 자료와 과거 조사 원본 |

백업할 때는 `latest/`뿐 아니라 원본·이력·별칭·제외 설정·캐시를 포함한 `server/data/` 전체를 보존합니다. 환경을 옮길 때 개인 키가 든 `.env`는 별도로 관리합니다.

운영 진입점은 `api.market:app`이며 다음 API를 제공합니다.

- `GET /api/market-health`: API 상태와 지원 업종
- `GET /api/trend-market?industry=cafe-dessert`: 업종별 목록과 근거

업종 ID는 `cafe-dessert`, `restaurant`, `accommodation`, `experience`, `festival`입니다.

| 주요 필드 | 의미 |
| --- | --- |
| `items` | 화면에 표시하는 통합 키워드 목록 |
| `items[].information_basis` | **30일** 독립 정보·작성자/매체·일별 건수·대표 출처 |
| `items[].signal_basis` | **7일** 상태 판정 정보·날짜·확산·대표 출처 |
| `items[].signal_status` | `rising`, `steady`, `watch` |
| `items[].signal_label`, `signal_reason` | 한국어 상태와 판정 이유 |
| `items[].signal_history` | 저장된 일별 상태 변화 |
| `summary.signal_counts` | 상태별 키워드 수 |
| `analysis_date`, `updated_at` | 저장된 조사 기준일과 마지막 성공 시각 |
| `signal_analysis_date`, `signals_evaluated_at` | 현재 집계 기준일과 마지막 집계 저장 시각 |
| `collection_status`, `stale`, `quality`, `run` | 수집 상태·최신성·저장된 조사 품질·요청 사용량 |

각 `*_basis`에는 `window_start`, `window_end`, `information_count`, `source_count`, `daily_counts`, `sources`가 있습니다. `information_basis.sources[].used_for_signal`은 해당 30일 대표 문서가 실제 7일 판정에도 쓰였는지 나타냅니다. 상단 `quality`의 전체 수집 통계는 마지막 조사 때 저장된 값으로, 키워드별 현재 기간 집계와 범위가 다릅니다. 이전 `trends`·`candidates` 필드는 호환용이며 화면은 `items`를 사용합니다.

## 검증과 현재 한계

`trend-system/`에서 다음을 실행합니다. 자동 테스트와 프런트엔드 빌드는 외부 AI·검색 API를 호출하지 않습니다.

```bash
./server/.venv/bin/python -m unittest discover -s tests -v
npm --prefix server run build
```

자동 테스트는 날짜 경계, 30일/7일 분리, 중복·별칭, 근거 귀속, 제외 설정, 요청 상한·캐시 등을 확인합니다. 테스트 통과는 실제 유행의 정확도를 보장하지 않습니다.

현재 판정은 수집한 정보의 건수·지속 등장·확산 단서를 사용합니다. 시장 전체 검색량이나 매출 증가율을 측정하는 값은 아닙니다. 제목·검색 요약의 누락, 별칭 매칭 누락, 재작성된 보도자료나 협찬 표시 누락이 결과에 영향을 줄 수 있습니다. 수집 범위를 늘려 생긴 건수 증가와 실제 시장 변화를 구분해 검토해야 합니다.

**2026-09-10 정리 시점:** 저장된 최근 수집 기록은 2026-09-08이며, 그 이후 날짜로 집계하더라도 미수집 자료가 자동으로 채워지지는 않습니다. 최신성 문제는 일일 수집 운영으로 해결해야 합니다. 정밀 판정의 실제 정확도 검증도 계속 필요합니다.

과거 기록은 [2026-09-08 검증 문서](docs/VALIDATION-2026-09-08.md)와 [정리 전 README](docs/history/README-before-organization.md)에 보존합니다. 이전 문서의 실행 경로·표시 기준은 당시 내용이며 현재 운영은 이 README를 기준으로 합니다.
