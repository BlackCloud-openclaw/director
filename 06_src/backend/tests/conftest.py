import os
import sys
import tempfile

# 让测试可以直接 import 后端模块（backend 目录进 sys.path）
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# 所有测试统一跑在临时 SQLite 上：必须在导入 database/config 之前设置，
# 否则 database.py 会在 import 时按 config.DATABASE_URL 连 Postgres。
_TEST_DB = os.path.join(tempfile.mkdtemp(prefix="director_test_"), "test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB}"
