"""pytest 根配置：确保从仓库根直接运行 ``pytest`` 时可导入 ``app`` 包。

测试目录 tests/ 没有 ``__init__.py``，pytest 的 prepend 导入模式默认只把
tests/ 加入 sys.path；根目录的 conftest.py 会把仓库根加入 sys.path，
因此 ``pytest -q`` 与 ``python -m pytest -q`` 都能找到 ``app``。
"""
