# Contributing

```console
$ git clone https://github.com/z00mggwp/PySnooper
$ cd PySnooper
$ pip install pytest
$ python -m pytest
```

The tests take a few seconds. Please add one for what you change. The trace function runs for every line of the snooped code, so keep its first check cheap.

Trace events differ between Python versions. CI runs all supported ones, so a failure in only one of them is worth a look.
