import asyncio
import io
import re

import pytest

import pysnooper


def run(make, **options):
    '''Run `make(snoop)()` and give back its result and the log lines.'''
    output = io.StringIO()
    function = make(pysnooper.snoop(output, **options))
    try:
        result = asyncio.run(function())
    except Exception as e:
        result = e
    lines = [re.sub(r'^( *)\d\d:\d\d:\d\d\.\d+ (\w+) +\d+ +', r'\1\2 ', line)
             for line in output.getvalue().splitlines()]
    assert lines[0].startswith('Source path:... ')
    assert re.match(r'Elapsed time: \d\d:', lines[-1])
    return result, lines[1:-1]


def test_coroutine():
    def make(snoop):
        @snoop
        async def add(x=1):
            await asyncio.sleep(0)
            x += 1
            return x
        return add
    assert run(make) == (2, [
        'Starting var:.. x = 1',
        'call async def add(x=1):',
        'line await asyncio.sleep(0)',
        'await await asyncio.sleep(0)',
        'resume await asyncio.sleep(0)',
        'line x += 1',
        'Modified var:.. x = 2',
        'line return x',
        'return return x',
        'Return value:.. 2',
    ])


def test_nested_coroutines_with_depth():
    def make(snoop):
        async def inner():
            await asyncio.sleep(0)
            return 'inner'

        @snoop
        async def outer():
            return await inner()
        return outer
    result, lines = run(make, depth=2)
    assert result == 'inner'
    assert '    call async def inner():' in lines
    assert "    Return value:.. 'inner'" in lines
    assert not any('StopIteration' in line for line in lines)
    assert lines[-1] == "Return value:.. 'inner'"


def test_other_tasks_are_not_snooped():
    def make(snoop):
        async def other():
            secret = 1
            await asyncio.sleep(0)
            return secret

        @snoop
        async def mine():
            task = asyncio.ensure_future(other())
            await asyncio.sleep(0.01)
            return await task
        return mine
    result, lines = run(make)
    assert result == 1
    assert not any('secret' in line for line in lines)


def test_two_at_once_keep_their_variables_apart():
    def make(snoop):
        @snoop
        async def wait(n):
            await asyncio.sleep(0.01 * n)
            return n

        async def both():
            return await asyncio.gather(wait(1), wait(2))
        return both
    result, lines = run(make)
    assert result == [1, 2]
    assert lines.count('Starting var:.. n = 1') == 1
    assert lines.count('Starting var:.. n = 2') == 1
    assert not any(line.startswith('Modified') for line in lines)


def test_exception_goes_through():
    def make(snoop):
        @snoop
        async def fail():
            await asyncio.sleep(0)
            raise ValueError('no')
        return fail
    result, lines = run(make)
    assert isinstance(result, ValueError)
    assert lines[-2:] == ['Exception:..... ValueError: no',
                          'Call ended by exception']


def test_exception_can_be_caught_at_the_await():
    def make(snoop):
        @snoop
        async def patient():
            try:
                await asyncio.wait_for(asyncio.sleep(9), 0.01)
            except asyncio.TimeoutError:
                return 'late'
        return patient
    result, lines = run(make)
    assert result == 'late'
    assert lines[-1] == "Return value:.. 'late'"


def test_real_stop_iteration_is_shown():
    def make(snoop):
        @snoop
        async def first():
            await asyncio.sleep(0)
            try:
                next(iter([]))
            except StopIteration:
                return 'empty'
        return first
    result, lines = run(make)
    assert result == 'empty'
    assert lines.count('Exception:..... StopIteration') == 1


def test_cancel():
    def make(snoop):
        cleaned = []

        @snoop
        async def slow():
            try:
                await asyncio.sleep(9)
            finally:
                cleaned.append(True)

        async def main():
            task = asyncio.ensure_future(slow())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return cleaned
        return main
    result, lines = run(make)
    assert result == [True]
    assert lines[-1] == 'Call ended by exception'


def test_async_generator():
    def make(snoop):
        @snoop
        async def count():
            for i in range(2):
                await asyncio.sleep(0)
                yield i

        async def main():
            return [i async for i in count()]
        return main
    result, lines = run(make)
    assert result == [0, 1]
    assert [line for line in lines if line.startswith('Yield value')] == [
        'Yield value:... 0', 'Yield value:... 1']
    assert lines.count('yield yield i') == 2
    assert lines[-1] == 'Return value:.. None'


def test_async_generator_send_throw_close():
    def make(snoop):
        seen = []

        @snoop
        async def echo():
            try:
                while True:
                    try:
                        seen.append((yield len(seen)))
                    except KeyError:
                        seen.append('thrown')
            finally:
                await asyncio.sleep(0)
                seen.append('closed')

        async def main():
            generator = echo()
            assert await generator.asend(None) == 0
            assert await generator.asend('sent') == 1
            assert await generator.athrow(KeyError()) == 2
            await generator.aclose()
            return seen
        return main
    result, _ = run(make)
    assert result == ['sent', 'thrown', 'closed']


def test_methods_of_a_class():
    def make(snoop):
        @snoop
        class Greeter(object):
            async def greet(self):
                word = 'hello'
                return word
        return Greeter().greet
    result, lines = run(make)
    assert result == 'hello'
    assert "New var:....... word = 'hello'" in lines


def test_still_a_coroutine_function():
    @pysnooper.snoop()
    async def one():
        pass

    @pysnooper.snoop()
    async def two():
        yield
    import inspect
    assert inspect.iscoroutinefunction(one)
    assert inspect.isasyncgenfunction(two)
