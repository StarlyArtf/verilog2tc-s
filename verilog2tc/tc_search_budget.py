"""Cooperative, exclusive phase timing for one layout search across all engines."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from functools import wraps
from time import monotonic
from inspect import signature


class PhaseTimeout(TimeoutError):
    pass


_current = ContextVar("layout_budget", default=None)


class SearchBudget:
    def __init__(self, limits):
        self.limits = asdict(limits)
        self.elapsed = dict.fromkeys(self.limits, 0.0)
        self.exhausted = set()
        self.phase = None
        self.start = 0.0

    @contextmanager
    def activate(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    def switch(self, name):
        now = monotonic()
        if self.phase:
            self.elapsed[self.phase] += now-self.start
        self.phase, self.start = name, now

    def check(self):
        phase = self.phase
        if phase and (limit := self.limits[phase]):
            if self.elapsed[phase]+(monotonic()-self.start) >= limit:
                self.exhausted.add(phase)
                raise PhaseTimeout(f"{phase} time budget exhausted ({limit:g}s)")

    def report(self):
        return dict(limits_seconds=self.limits, elapsed_seconds=dict(self.elapsed),
                    exhausted=sorted(self.exhausted))

    def failure_kind(self):
        return "budget_exhausted" if self.exhausted else None


def current_budget(config):
    return _current.get() or SearchBudget(config.optimization.phase_time_budgets_seconds)


def budget_entry(function):
    """Direct backend calls and hierarchy bridges share the same timing policy."""
    parameters = signature(function)

    @wraps(function)
    def wrapper(*args, **kwargs):
        if _current.get() is not None:
            return function(*args, **kwargs)
        config = parameters.bind(*args, **kwargs).arguments.get("config")
        if config is None:
            return function(*args, **kwargs)
        with current_budget(config).activate():
            try:
                return function(*args, **kwargs)
            except PhaseTimeout as error:
                raise RuntimeError(str(error)) from error
    return wrapper


def checkpoint():
    budget = _current.get()
    if budget:
        budget.check()


def failure_kind(budget, rejected):
    if budget.exhausted & {"placement", "routing"} or any(
            item.get("code") == "budget" for item in rejected):
        return "budget_exhausted"
    if any(item.get("code") in {"structure", "quality"} for item in rejected):
        return "quality_protected"
    messages = " ".join(str(item.get("error", "")) for item in rejected).casefold()
    if "mandatory" in messages or "quality" in messages:
        return "quality_protected"
    return "no_legal_candidate"


def timed(phase):
    """Nested routing during placement is charged only to routing.
    Trial work inside an optional refinement belongs to refinement.
    """
    def decorate(function):
        @wraps(function)
        def wrapper(*args, **kwargs):
            budget = _current.get()
            if budget is None:
                return function(*args, **kwargs)
            parent = budget.phase
            if parent == phase or parent == "refinement":
                budget.check()
                return function(*args, **kwargs)
            budget.switch(phase)
            try:
                budget.check()
                result = function(*args, **kwargs)
                budget.check()
                return result
            finally:
                budget.switch(parent)
        return wrapper
    return decorate

