# sample_api

FastAPI 기반 서비스에 **수동으로 외부 공개 OpenAPI 계약(`openapi.yaml`)을 함께 관리하는 팀(Spec-first / API Gateway 연동)**을 가정한 end-to-end 데모입니다.
OpenAPI 자동 생성이 아예 없는 Flask + SQLite + Bearer 인증 예제는 [`../flask_orders_api/`](../flask_orders_api/)를 참고하세요.

```bash
# 1) 이 폴더를 별도 git 저장소로 초기화
cd examples/sample_api
git init -b main && git add . && git commit -m "init"

# 2) 기능 브랜치에서 API를 바꾼다 (예: Item에 `stock: int` 필드 추가, PUT /items/{id} 추가)
git checkout -b feature/stock
#   ... app/main.py 수정 후 커밋 ...

# 3) 에이전트 실행 (저장소 루트의 .venv 사용)
../../.venv/Scripts/python -m diff_api_agent run --repo . --base main \
    --base-url http://127.0.0.1:8765 \
    --app-cmd "python -m uvicorn app.main:app --port 8765" \
    --cov app --dry-run
```

`--dry-run`을 빼면 `openapi.yaml` 갱신 + 생성된 `tests/test_*.py`가 하나의 커밋으로 묶여 푸시되고,
`gh` CLI 또는 `GITHUB_TOKEN`이 있으면 PR이 생성/갱신됩니다.
