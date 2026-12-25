"""Create three labelled offline demo rounds without replacing existing records."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.config import set_profile
set_profile('dev')
from fastapi.testclient import TestClient
from app.main import create_app

with TestClient(create_app()) as client:
    records = client.get('/api/analyses').json()
    if records:
        raise SystemExit('已有分析记录，未进行任何改动。请通过页面查看现有方案。')
    for day, goal in [('2026-11-18', 'screen'), ('2026-12-18', 'advance'), ('2027-01-17', 'close')]:
        response = client.post('/api/analyses', json={'as_of': day, 'goal': goal, 'resources': {}})
        response.raise_for_status()
        record = response.json()
        replay = client.post(f"/api/analyses/{record['id']}/replay")
        replay.raise_for_status()
        assert replay.json()['same'], '重放不一致'
        response = client.post('/api/work-items/simulate', json={'analysis_id': record['id']})
        response.raise_for_status()
        print(day, record['goal_label'], record['result']['totals'], '重放一致；反馈标记为模拟。')
    print('完成。未配置 AI 时，模拟反馈的证据抽取可能待补抽；不代表真实销售改善。')
