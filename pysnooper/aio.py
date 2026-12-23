# This program is distributed under the MIT license.
'''Snooping on coroutines and async generators.

The tracer is only switched on while the snooped coroutine itself is running.
When it waits, the event loop and all other tasks run without it.
'''

import functools
import time


class Driver(object):
    '''Await something step by step, with the tracer on during each step.'''

    def __init__(self, tracer, awaitable, on_result=None):
        self.tracer, self.awaitable = tracer, awaitable
        self.on_result = on_result

    def __await__(self):
        steps = self.awaitable.__await__()
        value, exception = None, None
        while True:
            self.tracer._begin()
            try:
                if exception is None:
                    outgoing = steps.send(value)
                else:
                    outgoing = steps.throw(exception)
            except StopIteration as stop:
                result = stop.value
                break
            finally:
                self.tracer._end()
                exception = None
            try:
                value = yield outgoing
            except GeneratorExit:
                self.tracer._begin()
                try:
                    steps.close()
                finally:
                    self.tracer._end()
                raise
            except BaseException as e:
                exception = e
        if self.on_result is not None:
            self.on_result(result)
        return result


def wrap_coroutine_function(tracer, function):
    @functools.wraps(function)
    async def coroutine_wrapper(*args, **kwargs):
        start = time.perf_counter()
        try:
            return await Driver(tracer, function(*args, **kwargs))
        finally:
            tracer._write_elapsed(time.perf_counter() - start)
    return coroutine_wrapper


def wrap_async_generator_function(tracer, function):
    @functools.wraps(function)
    async def async_generator_wrapper(*args, **kwargs):
        start = time.perf_counter()
        generator = function(*args, **kwargs)
        step = generator.asend(None)
        try:
            while True:
                try:
                    outgoing = await Driver(tracer, step, tracer._write_yielded)
                except StopAsyncIteration:
                    return
                try:
                    step = generator.asend((yield outgoing))
                except GeneratorExit:
                    await Driver(tracer, generator.aclose())
                    raise
                except BaseException as e:
                    step = generator.athrow(e)
        finally:
            tracer._write_elapsed(time.perf_counter() - start)
    return async_generator_wrapper
