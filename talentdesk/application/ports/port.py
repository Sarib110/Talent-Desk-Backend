from typing import Any, Callable, Optional


class Port:
    def __init__(self, name: str) -> None:
        self._name = name
        self._adapter: Any = None
        self._factory: Optional[Callable[[], Any]] = None

    def bind(self, adapter: Any = None, *, factory: Optional[Callable[[], Any]] = None) -> None:
        self._adapter = adapter
        self._factory = factory

    def __getattr__(self, attribute: str) -> Any:
        if attribute.startswith("__") or attribute in ("_name", "_adapter", "_factory"):
            raise AttributeError(attribute)
        if self._adapter is None:
            if self._factory is None:
                raise RuntimeError(f"The {self._name} port is not bound")
            self._adapter = self._factory()
        return getattr(self._adapter, attribute)
