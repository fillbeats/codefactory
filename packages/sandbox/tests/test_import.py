import importlib


def test_package_imports() -> None:
    module = importlib.import_module("codefactory.sandbox")
    assert module.__doc__
