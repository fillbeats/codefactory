import importlib


def test_package_imports() -> None:
    module = importlib.import_module("codefactory.contracts")
    assert module.__doc__
