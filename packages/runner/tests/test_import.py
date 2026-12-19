import importlib


def test_package_imports() -> None:
    module = importlib.import_module("codefactory.runner")
    assert module.__doc__
