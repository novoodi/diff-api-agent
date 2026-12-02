# flask_orders_api

OpenAPI 자동 생성 기능이 없는 **Flask + SQLite + Bearer 인증** 서비스에서 `diff-api-agent`가 가장 빛나는 실무형 예제입니다.

```bash
# 1) 예제 의존성 설치 (별도 venv 또는 현재 venv)
pip install -r requirements.txt

# 2) 별도 git 저장소로 초기화
cd examples/flask_orders_api
git init -b main
echo -e "orders.db\n.agent_work/" > .gitignore
git add . && git commit -m "init"

# 3) 기능 브랜치에서 API 변경 (예: DELETE /orders/<id> 또는 status 필터 추가)
git checkout -b feature/cancel-order
#   ... app.py 수정 후 커밋 ...

# 4) DB 시딩 + 인증 헤더 + 헬스체크와 함께 에이전트 실행
export API_TOKEN=dev-secret-token
python -m diff_api_agent run --repo . --base main \
    --setup-cmd "python seed.py" \
    --base-url http://127.0.0.1:8765 \
    --app-cmd "python -m flask --app app run --port 8765" \
    --health-path /health \
    --fuzz-header "Authorization: Bearer ${API_TOKEN}" \
    --fuzz-checks not_a_server_error \
    --cov app --dry-run
```

`fix_plan.md`나 로그가 생성되더라도 `API_TOKEN` 값은 자동으로 `<REDACTED>`로 마스킹됩니다.
