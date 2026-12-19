UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/Library/Python/3.9/bin/uv)
PY := .venv/bin/python
PYTHON_VERSION ?= 3.11
Q ?= 现在车里多少度

.PHONY: help setup venv install test run demo eval gateway clean

help:
	@grep -E '^[a-z-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "};{printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup: venv install ## 创建 .venv 并安装依赖

venv:
	@test -d .venv || $(UV) venv --python $(PYTHON_VERSION)

install: venv
	@$(UV) pip install -q -e ".[dev]"

test: ## 跑单元测试
	@$(PY) -m pytest

run: ## 单轮对话：make run Q="把空调调到24度"
	@$(PY) -m cabinpilot.cli "$(Q)"

demo: ## 脚本化 mock 演示（无需网络 / API key）
	@$(PY) -m cabinpilot.cli --demo

eval: ## 50 条 Runtime 场景评测 → reports/eval.md
	@$(PY) -m cabinpilot.eval.runner

model-eval: ## 真实模型端到端评测（未配置真实模型时自动跳过）
	@$(PY) -m cabinpilot.eval.model_eval

gateway: ## 编译 C++ 车控网关（零第三方依赖）
	@$(MAKE) -C gateway

gateway-run: gateway ## 前台启动网关（Ctrl-C 退出）
	@gateway/build/cabinpilot-gateway --socket /tmp/cabinpilot.sock --verbose

gateway-demo: gateway ## 用 C++ 网关跑同一套 10 轮演示
	@bash scripts/demo-gateway.sh

recover: gateway ## 断点恢复演示：两种崩溃时机 + 网关侧副作用计数
	@bash scripts/demo-recover.sh

serve: ## 启动 HMI（FastAPI + SSE）：make serve → http://127.0.0.1:8000
	@$(PY) -m cabinpilot.api.server

clean:
	@rm -rf .venv traces artifacts data .pytest_cache **/__pycache__
