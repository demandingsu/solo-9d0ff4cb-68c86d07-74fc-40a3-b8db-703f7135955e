#!/usr/bin/env bash
# 引擎单元自检 + 并发线性化自检（无需 Flask / 网络即可跑引擎部分；
# 若已安装 Flask，tests/test_concurrency.py 中的 HTTP 层用例会一并运行）。
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
python3 -m unittest discover -s tests -p 'test_*.py'
echo
echo "OK: 全部引擎与并发测试通过。"
echo "端到端 HTTP 验证：先启动服务（python3 -m paperproof.server 或 docker compose up --build），"
echo "  然后运行："
echo "    python3 scripts/demo_api.py http://127.0.0.1:8000"
echo "    python3 scripts/concurrency_check.py http://127.0.0.1:8000"
