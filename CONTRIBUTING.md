# Contributing to diff-api-agent

`diff-api-agent`에 관심을 가져주셔서 감사합니다. 버그 제보, 문서 개선, 새 프로바이더/프레임워크 지원, 테스트 보강 등 모든 기여를 환영합니다.

## 개발 환경 설정

Python 3.10 이상이 필요합니다.

```bash
python -m venv .venv
# Windows
.venv/Scripts/pip install -e ".[dev]"
# macOS / Linux
# source .venv/bin/activate && pip install -e ".[dev]"
```

`[dev]` extra에는 E2E 테스트 및 예제 백엔드 실행에 필요한 `fastapi`, `uvicorn`, `flask`가 포함됩니다.

## 테스트 실행

```bash
# 빠른 단위/통합 테스트 (외부 네트워크·로컬 서버 없음)
pytest tests -m "not e2e" -q

# 전체 테스트 (실제 openapi-spec-validator, uvicorn, schemathesis, pytest-cov E2E 포함)
pytest tests -v --cov=agent --cov-report=term-missing
```

예제 OpenAPI 명세 및 예제 테스트 검증:

```bash
python -c "import yaml; from openapi_spec_validator import validate; [validate(yaml.safe_load(open(p, encoding='utf-8'))) for p in ['examples/sample_api/openapi.yaml', 'examples/flask_orders_api/openapi.yaml']]"
(cd examples/sample_api && python -m pytest tests -q)
(cd examples/flask_orders_api && python -m pytest tests -q)
```

## 핵심 설계 원칙 (불변식)

PR을 작성할 때 아래 안전 장치가 깨지지 않도록 유지해 주세요.

1. **대상 저장소의 프로덕션 코드 및 기존 테스트 무수정**: `TestGenerator`는 `tests/` 아래 새 `test_*.py`만 생성할 수 있어야 하며, 기존 테스트나 애플리케이션 소스를 덮어써서는 안 됩니다.
2. **결정론적 게이트 우선**: OpenAPI 검증, Schemathesis 계약 퍼징, 전체 pytest 회귀 및 diff 커버리지 검증이 모두 `exit 0`일 때만 커밋이 승인됩니다.
3. **시크릿 비노출**: API 키와 `--fuzz-header` 민감 값은 코드, 로그, `agent_report.md`, `fix_plan.md`에 절대 평문으로 남아서는 안 됩니다.
4. **테스트의 결정론성**: `tests/` 아래 테스트는 실제 LLM API를 호출하지 않습니다. 새 LLM 기능 테스트는 mock/stub 또는 로컬 fake transport로 작성해 주세요.
5. **크로스 플랫폼 호환**: Linux CI와 Windows 로컬 환경 모두에서 동작하도록 경로(`pathlib.Path`), 인코딩(`utf-8`), 서브프로세스 종료 처리를 유지해 주세요.

## Pull Request 절차

1. `main` 브랜치에서 작업 브랜치를 생성합니다.
2. 변경 범위를 하나의 주제에 집중시키고, 관련 단위 테스트와 필요한 경우 E2E 테스트를 함께 추가합니다.
3. `pytest tests -v --cov=agent`가 모두 통과하는지 확인합니다.
4. PR 본문에 변경 배경, 핵심 동작, 검증 방법을 간단히 적어 주세요.

## 버그 제보 및 보안 취약점

- 일반 버그·기능 제안은 GitHub Issue로 등록해 주세요. 가능하면 재현 가능한 최소 diff 또는 실행 명령을 함께 적어 주시면 빠르게 확인할 수 있습니다.
- 시크릿 유출, 임의 파일 쓰기 등 보안 관련 문제는 공개 이슈 대신 GitHub Security Advisory(또는 저장소 메인테이너 비공개 채널)로 먼저 제보해 주세요.
