[English](README.md) | **한국어**

# diff-api-agent

[![CI](https://github.com/novoodi/diff-api-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/novoodi/diff-api-agent/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**내 CI 러너 안에서, 내 LLM 키로, 프로덕션 코드는 절대 건드리지 않고 PR을 검증·보강하는 오픈소스 API 에이전트**

개발자가 PR을 올리면 `git diff base...HEAD`만 읽어
① OpenAPI 명세를 JSON Patch로 동기화하고(YAML 주석·포맷 보존) ② 실제 서버를 띄워 Schemathesis 계약 퍼징을 돌리고 ③ Diff 커버리지 공백을 메우는
pytest 테스트를 생성·자가 수정한 뒤 ④ **모든 결정론적 게이트가 exit 0일 때만** 하나의 원자적 커밋으로 PR에 반영합니다.

```text
git diff ──▶ ① DiffAnalyzer ──▶ ② SpecSyncEngine ──▶ ③ ContractFuzzer ──▶ ④ TestGenerator ──▶ ⑤ Gate + GitBot
            AST pinpoint        JSON Patch +          --setup-cmd +         pytest --cov gap      all exit 0 ?
            ≤100k tokens        openapi-spec-validator auth + schemathesis  Ralph loop (≤10회)    → 1 commit → PR
```

---

## 실제 PR에서 어떻게 동작하나요?

### 1. 최소 변경 OpenAPI 동기화 (YAML 주석·따옴표 보존)
전체 `openapi.yaml`을 재작성하지 않고 `ruamel.yaml` 기반 RFC 6902 JSON Patch만 적용한 뒤 `openapi-spec-validator`로 검증합니다.

```diff
 # Public Orders API specification
 openapi: '3.1.0'
 info:
   title: "Orders API"  # managed externally for gateway
   version: '1.0.0'
 paths:
   /orders:
     get:
       summary: List orders
+  /orders/{order_id}:
+    delete:
+      summary: Cancel an order
+      responses:
+        '204':
+          description: Order cancelled
```

### 2. 결정론적 게이트 리포트 (`agent_report.md`)
모든 게이트가 `exit 0`을 통과하면 `.agent_work/agent_report.md`를 생성하고, 동기화된 스펙과 새로 생성된 `tests/test_*.py`만 커밋합니다.

```markdown
| Gate | Status | Required | Detail |
|---|---|---|---|
| openapi | updated | yes | Added DELETE /orders/{order_id} |
| schemathesis | passed | yes | 43 generated, 43 passed (0 errors) |
| pytest_diff | passed | yes | Uncovered diff lines: 14 -> 0 (1 iteration) |
```

### 3. 머지 전 500 버그 차단 리포트 (`fix_plan.md`)
Schemathesis 퍼징 중 `500` 오류가 발생하거나 테스트가 실패하면 **절대 커밋하지 않고**, 시크릿이 `<REDACTED>`로 마스킹된 재현 cURL 명령을 `fix_plan.md`에 남깁니다.

```markdown
## Schemathesis contract fuzzing failed (exit 1)
- DELETE /orders/99999 -> 500 Internal Server Error (KeyError in app/orders.py)

### Reproduce
curl -X DELETE -H "Authorization: Bearer <REDACTED>" http://127.0.0.1:8000/orders/99999
```

---

## 빠른 시작 (GitHub Actions 10줄 연동)

대상 백엔드 저장소의 `.github/workflows/api-agent.yml`에 아래처럼 추가하면 바로 동작합니다.

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0
- uses: novoodi/diff-api-agent@main
  env:
    ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}   # 또는 OPENAI_API_KEY
    GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
  with:
    base-branch: ${{ github.base_ref }}
    base-url: http://127.0.0.1:8000
    app-cmd: "python -m uvicorn app.main:app --port 8000"
    health-path: /health
    cov: app
```

- 기본 템플릿: [`examples/workflows/api-agent.yml`](examples/workflows/api-agent.yml)
- **PostgreSQL 16 + Redis 7** 서비스 컨테이너 실전 템플릿: [`examples/workflows/api-agent-with-services.yml`](examples/workflows/api-agent-with-services.yml)

---

## 왜 diff-api-agent인가?

일반 AI PR 봇과 상용 API 도구 사이의 빈 공간을 채우기 위해 설계했습니다.

| 비교 항목 | 범용 AI PR 봇<br/>(Copilot, CodeRabbit, Qodo) | API 계약/테스트 상용 툴<br/>(Optic, Postman, Keploy) | **`diff-api-agent`** |
|---|---|---|---|
| **OpenAPI 드리프트 수정** | 가능하나 전체 재작성 위험 | **탐지만** 수행 (수정은 수동) | **RFC 6902 JSON Patch + 주석 보존 + Validator 검증** |
| **계약 퍼징 (500/스키마)** | 없음 (정적 리뷰 위주) | 강함 (클라우드/팀 플랜 중심) | **PR마다 서버 기동 → Schemathesis + cURL 재현** |
| **Diff 라인 커버리지 보강** | API 계약과 단절됨 | 없음 | **Cobertura ∩ `git diff` 공백 메우기 + 회귀 차단** |
| **프로덕션 코드 불변** | 에이전트가 소스까지 수정 가능 | 해당 없음 | **물리적 차단 (`tests/`만 작성) + 버그 시 중단** |
| **데이터 주권 / BYOK** | 벤더 SaaS · GitHub App 권한 필요 | SaaS 중심 | **100% 내 CI 실행 · Anthropic / OpenAI 호환 로컬 게이트웨이** |

### 언제 가장 효과적인가?

1. **Flask / Django / 레거시 Python 백엔드**: 코드에서 OpenAPI가 자동 생성되지 않아 PR마다 `openapi.yaml`과 실제 구현이 자주 어긋나는 팀 → [`examples/flask_orders_api/`](examples/flask_orders_api/) 참고
2. **Spec-first / 외부 공개 API를 운영하는 FastAPI 팀**: `app.openapi()`로 스펙을 뽑더라도 외부에 별도 관리되는 계약 문서와의 드리프트 감시 + 인증 포함 계약 퍼징 + Diff 커버리지 자동 보강이 필요한 팀 → [`examples/sample_api/`](examples/sample_api/) 참고

---

## 설치

```bash
python -m venv .venv
.venv/Scripts/pip install -e .                  # Windows
# source .venv/bin/activate && pip install -e . # macOS/Linux
cp .env.example .env                             # Anthropic / OpenAI / 로컬 게이트웨이 설정
```

기존 백엔드 프로젝트와 패키지 충돌 없이 격리 실행하려면 `pipx` 설치도 권장합니다:

```bash
pipx install "git+https://github.com/novoodi/diff-api-agent.git"
```

---

## BYOK 멀티 프로바이더 설정

별도 설정 없이 `ANTHROPIC_API_KEY` 또는 `OPENAI_API_KEY`만 두면 자동 감지(`--provider auto`)되며, OpenAI 호환 API를 쓰는 **OpenAI, Google Gemini, LiteLLM, vLLM, Ollama, 사내 LLM 게이트웨이**를 모두 지원합니다.

| 대상 | 환경변수 설정 예시 | `--provider` |
|---|---|---|
| **Anthropic Claude** | `ANTHROPIC_API_KEY=sk-ant-...` (선택: `ANTHROPIC_BASE_URL`) | `anthropic` (기본 모델 `claude-opus-5-5`) |
| **OpenAI** | `OPENAI_API_KEY=sk-...` | `openai` (기본 모델 `gpt-4.1`) |
| **Google Gemini (OpenAI 호환)** | `OPENAI_API_KEY=...`, `OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai`, `AGENT_MODEL=gemini-2.5-pro` | `openai` |
| **사내 게이트웨이 / vLLM / Ollama** | `OPENAI_BASE_URL=http://localhost:11434/v1`, `AGENT_MODEL=qwen2.5-coder` (`OPENAI_API_KEY` 생략 가능) | `openai` |

---

## 사용

```bash
# 1) 변경점만 확인 (LLM 호출 없음)
diff-api-agent analyze --repo path/to/backend --base main

# 2) 실무 백엔드 전체 파이프라인 (DB 시딩 + 인증 헤더 + 헬스체크 + 계약 퍼징)
export API_TOKEN=my-ci-token
diff-api-agent run --repo path/to/backend --base main \
    --setup-cmd "python seed.py" \
    --base-url http://127.0.0.1:8000 \
    --app-cmd "python -m flask --app app run --port 8000" \
    --health-path /health \
    --fuzz-header "Authorization: Bearer ${API_TOKEN}" \
    --cov app \
    --dry-run            # 커밋 없이 결과만 체크아웃에 남김
```

`python -m diff_api_agent ...` 형태로도 동일하게 실행할 수 있습니다.

### 주요 옵션

| 옵션 | 기본 | 설명 |
|---|---|---|
| `--provider` | `auto` | `auto` \| `anthropic` \| `openai` (`AGENT_PROVIDER`) |
| `--model`, `--effort` | 자동 / `high` | `AGENT_MODEL`, `AGENT_EFFORT` 환경변수로도 설정 |
| `--openapi PATH` | 자동 탐지 | `openapi.yaml/json`, `docs/openapi.*` 등 |
| `--setup-cmd CMD` | 없음 | 서버 기동 전 실행할 준비 명령 (DB 마이그레이션/시딩, `--setup-timeout` 기본 300초) |
| `--base-url`, `--app-cmd` | 없음 | Schemathesis 대상 서버. 둘 다 없으면 API 변경 시 게이트 실패 |
| `--health-path PATH` | 없음 | TCP 포트 오픈 후 `GET` 응답(`< 500`)까지 대기할 경로 (예: `/health`) |
| `--fuzz-header HDR` | 없음 | Schemathesis `-H` 헤더 (`Name: Value`, `${ENV_VAR}` 치환 지원, 반복 가능). 민감 값은 `<REDACTED>`로 마스킹 |
| `--fuzz-arg ARG` | 없음 | `schemathesis run`에 그대로 전달할 추가 인자 (예: `--fuzz-arg=--phases=examples`, 반복 가능) |
| `--fuzz-checks` | `all` | Schemathesis 체크 목록. 도입 초기엔 `not_a_server_error`(500만 잡기) 권장 |
| `--max-iterations` | `10` | 자가 수정 루프 서킷 브레이커 |
| `--iteration-timeout` / `--total-timeout` | `300` / `3600`초 | 회당·전체 타임아웃 |
| `--docker-image IMG` | 없음 | 모든 명령을 컨테이너 안에서 실행 |
| `--no-worktree` | `off` | 기본은 git worktree 격리. CI에서는 보통 끔 |
| `--lenient` | `off` | 설정 부족으로 건너뛴 게이트를 실패로 보지 않음 |
| `--dry-run`, `--no-push`, `--no-pr` | `off` | Git 반영 단계 제어 |

### 결과물 (대상 저장소 `.gitignore`에 `.agent_work/` 추가 권장)

- `.agent_work/agent_report.md` : 게이트 표, 프로바이더/모델, 핀포인트, 커버리지 전/후, LLM 토큰 사용량
- `.agent_work/fix_plan.md` : 실패 로그, 시크릿 마스킹된 Schemathesis cURL 재현 명령, 의심되는 소스 버그
- 종료 코드 `0` = 전 게이트 통과 + 커밋 완료, `1` = 하나라도 실패 (CI 게이트로 바로 사용)

---

## 모듈 구조

| 파일 | 역할 |
|---|---|
| `diff_api_agent/diff_analyzer.py` | `git diff --name-status` + hunk 파싱, AST로 변경 라인을 감싸는 함수/클래스 추출, 라우팅 파일 판별, 토큰 예산 가드 |
| `diff_api_agent/spec_sync.py` | LLM에 RFC 6902 JSON Patch 요청 → `ruamel.yaml`로 주석·포맷 보존 적용 → `openapi-spec-validator` 검증, 실패 시 오류 피드백(최대 3회) |
| `diff_api_agent/contract_fuzzer.py` | `--setup-cmd` 실행 → 서버 기동 및 `--health-path` 대기 → 인증 헤더 포함 `schemathesis run` → 시크릿 마스킹 후 실패/`curl` 추출 |
| `diff_api_agent/test_generator.py` | Cobertura XML 파싱 → 변경 라인 ∩ 미실행 라인 = 공백 → 새 `test_*.py` 생성 → pytest + 전체 스위트 회귀·커버리지 검증 루프 |
| `diff_api_agent/orchestrator.py` | 게이트 집행, 보고서/fix_plan 작성, 원자적 커밋 및 승인 시에만 체크아웃 동기화 |
| `diff_api_agent/git_bot.py` | 생성 파일만 stage, 커밋, 푸시, `gh`/REST로 PR 생성·코멘트 |
| `diff_api_agent/sandbox.py` | 타임아웃 있는 명령 실행기, git worktree 격리, 중첩 `COV_CORE_*` 격리, 프로세스 트리 종료 |
| `diff_api_agent/llm.py` | 멀티 프로바이더 LLM 래퍼: Anthropic SDK + OpenAI-compatible(`httpx`), 구조화 출력 + Pydantic 재시도, `json_object` 폴백 |

---

## 안전 장치

- **샌드박스 & 체크아웃 보호**: 기본적으로 `git worktree`에서 실행되며, 게이트가 실패하면 개발자 워킹 트리에 파일을 복사하지 않습니다.
- **프로덕션 코드 & 기존 테스트 불변**: `tests/` 아래 새 `test_*.py`만 쓸 수 있고(기존 테스트 파일 덮어쓰기 차단), 소스 버그가 의심되면 `fix_plan.md`에 기록 후 `bug_found`로 종료합니다.
- **시크릿 보호**: `--fuzz-header`는 `${ENV_VAR}` 치환을 지원하고 `<REDACTED>` 마스킹으로 `fix_plan.md`·로그 유출을 차단합니다. LLM 키 역시 환경변수로만 주입됩니다.
- **서킷 브레이커**: 최대 반복 횟수, 회당/전체 타임아웃, 토큰 예산(100k) 초과 시 즉시 중단합니다.
- **원자적 커밋**: `base` 브랜치 직접 커밋 금지, 생성 파일만 stage, 커밋 1개.

---

## 알려진 제약

- OpenAPI YAML은 `ruamel.yaml` 라운드트립 파서를 사용해 기존 주석·키 순서·따옴표를 보존하며, JSON Patch로 새로 추가된 블록만 기본 들여쓰기로 직렬화됩니다.
- 커버리지 공백 탐지는 Python 소스에 한정됩니다 (AST 기반). 다른 언어의 라우트 변경은 diff 텍스트만 LLM에 전달됩니다.
- Schemathesis는 실행 중인 서버가 필요합니다. `--app-cmd`(필요 시 `--setup-cmd`, `--health-path`)를 주면 에이전트가 직접 기동·정리합니다.

---

## 개발 및 테스트

```bash
.venv/Scripts/pip install -e ".[dev]"                  # Windows (테스트·예제용 fastapi/uvicorn/flask 포함)
.venv/Scripts/python -m pytest tests -m "not e2e" -q   # 빠른 단위/통합 테스트 (LLM 호출 없음)
.venv/Scripts/python -m pytest tests -q                # 실제 validator/uvicorn/schemathesis/pytest-cov E2E 포함
```

예제: [`examples/flask_orders_api/`](examples/flask_orders_api/) (Flask + SQLite + Bearer 인증), [`examples/sample_api/`](examples/sample_api/) (FastAPI Spec-first 드리프트 데모), [`examples/workflows/api-agent.yml`](examples/workflows/api-agent.yml), [`examples/workflows/api-agent-with-services.yml`](examples/workflows/api-agent-with-services.yml).

## 기여 및 라이선스

- 기여 가이드는 [`CONTRIBUTING.md`](CONTRIBUTING.md)를 참고해 주세요.
- 이 프로젝트는 [MIT License](LICENSE)로 배포됩니다.
