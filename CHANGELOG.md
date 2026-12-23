# Changelog

## 1.3.0

The first version of this fork. The numbers are issues of the original project.

- `async` functions and async generators can be snooped, also in classes (27)
- `python -m pysnooper script.py` snoops on a script without changing it (231)
- `depth=float('inf')` (200) and `within=...` to only follow your own code (225, 250)
- `when=...` only shows lines while something is true (141)
- `watch_only=True` shows nothing but the watched expressions (247)
- Colors on Windows (229), and no color codes in output that does not go to a
  terminal. `NO_COLOR` and `FORCE_COLOR` are respected
- The earlier trace function of a frame comes back after a `with` block (214)
- A decorated generator passes on its return value, `KeyboardInterrupt` and other
  exceptions that are not an `Exception`, and is closed when you close it
- On Python 3.13, a generator that yields `None` is no longer shown as ended by an
  exception
- Python 3.8 or newer is needed
