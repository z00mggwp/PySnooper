import io
import json
import os
import subprocess
import sys

import pytest

import pysnooper
from pysnooper import utils


def test_when():
    output = io.StringIO()

    @pysnooper.snoop(output, when='i == 2')
    def loop():
        for i in range(4):
            double = i * 2
        return double
    assert loop() == 6
    log = output.getvalue()
    assert 'i = 2' in log
    assert 'i = 1' not in log and 'i = 3' not in log
    assert 'Elapsed time' in log


def test_when_never_true_is_silent():
    output = io.StringIO()

    @pysnooper.snoop(output, when=lambda variables: variables['x'] > 5)
    def same(x):
        return x
    same(1)
    assert output.getvalue() == ''
    same(6)
    assert 'x = 6' in output.getvalue()


def test_watch_only():
    output = io.StringIO()

    @pysnooper.snoop(output, watch='len(items)', watch_only=True)
    def fill():
        items = []
        other = 1
        items.append(other)
        return items
    fill()
    lines = output.getvalue().splitlines()
    assert lines[1:-1] == ['New var:....... len(items) = 0',
                           'Modified var:.. len(items) = 1']
    with pytest.raises(ValueError):
        pysnooper.snoop(watch_only=True)


def test_infinite_depth_within(tmp_path):
    output = io.StringIO()

    def deep(n):
        return deep(n - 1) if n else json.dumps([1])

    @pysnooper.snoop(output, depth=float('inf'), within=__file__)
    def start():
        return deep(5)
    assert start() == '[1]'
    log = output.getvalue()
    assert log.count('Starting var:.. n = ') == 6
    assert log.count('Source path:...') == 1
    assert 'def dumps' not in log


def test_within_does_not_mix_up_similar_names(tmp_path):
    from pysnooper.tracer import is_within
    place = os.path.normcase(os.path.realpath(str(tmp_path / 'app')))
    assert is_within(str(tmp_path / 'app' / 'x.py'), [place])
    assert not is_within(str(tmp_path / 'app2' / 'x.py'), [place])
    assert not is_within('<string>', [place])


def test_earlier_trace_function_of_the_frame_comes_back():
    frame = sys._getframe()
    earlier, frame.f_trace = frame.f_trace, None
    with pysnooper.snoop(io.StringIO()):
        pass
    after = frame.f_trace
    frame.f_trace = earlier
    assert after is None


def test_generator_that_yields_none():
    output = io.StringIO()

    @pysnooper.snoop(output)
    def nothing():
        yield None
        yield None
    assert list(nothing()) == [None, None]
    assert 'ended by exception' not in output.getvalue()
    assert output.getvalue().count('Return value:.. None') == 3


def test_exception_thrown_into_a_generator():
    output = io.StringIO()

    @pysnooper.snoop(output)
    def wait():
        yield None
    generator = wait()
    next(generator)
    with pytest.raises(KeyError):
        generator.throw(KeyError('x'))
    assert output.getvalue().count('Call ended by exception') == 1


def test_generator_gives_its_return_value_on():
    @pysnooper.snoop(io.StringIO())
    def inner():
        yield 1
        return 'end'

    def outer():
        result.append((yield from inner()))
    result = []
    assert list(outer()) == [1]
    assert result == ['end']


@pytest.mark.parametrize('name, value, expected', [
    ('NO_COLOR', '1', False), ('FORCE_COLOR', '1', True), (None, None, False)])
def test_color(monkeypatch, name, value, expected):
    monkeypatch.delenv('NO_COLOR', raising=False)
    monkeypatch.delenv('FORCE_COLOR', raising=False)
    if name:
        monkeypatch.setenv(name, value)
    assert utils.can_color(io.StringIO()) is expected


def snoop_script(tmp_path, *arguments):
    (tmp_path / 'helper.py').write_text('def twice(x):\n    return x * 2\n')
    (tmp_path / 'script.py').write_text(
        'import json, sys, threading\n'
        'from helper import twice\n'
        'total = twice(int(sys.argv[1]))\n'
        'thread = threading.Thread(target=twice, args=(50,))\n'
        'thread.start(); thread.join()\n'
        'print(__name__, json.dumps(total))\n'
        'if total > 10: raise ValueError(total)\n'
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    options, rest = arguments[:-1], arguments[-1]
    return subprocess.run(
        [sys.executable, '-m', 'pysnooper'] + list(options) +
        [str(tmp_path / 'script.py'), rest],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        env=dict(os.environ, PYTHONPATH=root), timeout=60)


def test_command_line(tmp_path):
    done = snoop_script(tmp_path, '4')
    assert done.returncode == 0, done.stderr
    assert done.stdout == '__main__ 8\n'
    assert 'total = 8' in done.stderr
    assert 'x = 4' in done.stderr   # another file of the same folder
    assert 'x = 50' in done.stderr  # another thread
    assert '__builtins__' not in done.stderr
    assert 'encoder.py' not in done.stderr


def test_command_line_with_output_and_exception(tmp_path):
    log = tmp_path / 'log.txt'
    done = snoop_script(tmp_path, '-o', str(log), '--watch', 'total',
                        '--watch-only', '9')
    assert done.returncode == 1
    assert done.stderr.splitlines()[0] == 'Traceback (most recent call last):'
    assert done.stderr.splitlines()[-1] == 'ValueError: 18'
    assert '__main__.py' not in done.stderr
    assert 'total = 18' in log.read_text()
    assert 'x = 9' not in log.read_text()


def test_command_line_without_script(tmp_path):
    done = subprocess.run([sys.executable, '-m', 'pysnooper', 'missing.py'],
                          stderr=subprocess.PIPE, universal_newlines=True,
                          cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert done.returncode == 2
    assert 'cannot run missing.py' in done.stderr
