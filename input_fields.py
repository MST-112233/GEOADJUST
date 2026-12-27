"""Blank data-entry helpers; placeholder text is never treated as user data."""
import math
from numbers import Real

def complete(*values):
    return all(value is not None and (not isinstance(value,str) or bool(value.strip()))
               and (not isinstance(value,Real) or math.isfinite(value)) for value in values)

def number_example(widget, label, example, *, step=None, **kwargs):
    """A genuinely empty numeric widget. Zero is valid when entered."""
    if step is None:
        step = 1 if isinstance(example,int) else .0001
    return widget(label, value=None, step=step, placeholder=f"e.g. {example}", **kwargs)
