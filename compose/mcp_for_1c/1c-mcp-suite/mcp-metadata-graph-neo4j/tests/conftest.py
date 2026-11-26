"""pytest-обвязка для tests/: модули индексатора лежат уровнем выше, а
shortfall / graph_integrity — ещё выше (как в tests_indexer_phases.py).

Старые файлы `tests_*.py` лежат рядом с кодом и запускаются как
`python tests_x.py`; pytest их по умолчанию не собирает. Новые тесты Релиза 1
живут здесь и собираются `python -m pytest -v`.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
for p in (PKG, PKG.parent):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

os.environ.setdefault("NEO4J_PASSWORD", "тест-без-соединения")
