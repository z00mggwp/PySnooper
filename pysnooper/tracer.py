# Copyright 2019 Ram Rachum and collaborators.
# This program is distributed under the MIT license.

import functools
import inspect
import opcode
import os
import sys
import re
import collections
import datetime as datetime_module
import itertools
import threading
import traceback

from .variables import CommonVariable, Exploding, BaseVariable
from . import aio, utils, pycompat
if pycompat.PY2:
    from io import open


ipython_filename_pattern = re.compile('^<ipython-input-([0-9]+)-.*>$')
ansible_filename_pattern = re.compile(r'^(.+\.zip)[/|\\](ansible[/|\\]modules[/|\\].+\.py)$')
ipykernel_filename_pattern = re.compile(r'^/var/folders/.*/ipykernel_[0-9]+/[0-9]+.py$')
RETURN_OPCODES = {
    'RETURN_GENERATOR', 'RETURN_VALUE', 'RETURN_CONST',
    'INSTRUMENTED_RETURN_GENERATOR', 'INSTRUMENTED_RETURN_VALUE',
    'INSTRUMENTED_RETURN_CONST', 'YIELD_VALUE', 'INSTRUMENTED_YIELD_VALUE'
}


YIELD_OPCODES = {'YIELD_VALUE', 'INSTRUMENTED_YIELD_VALUE'}
ASYNC_FLAGS = inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
INTERNAL_FILES = {
    os.path.join(os.path.dirname(utils.__file__), name)
    for name in ('tracer.py', 'aio.py', '__main__.py')
}


def call_ended_by_exception(frame, event, arg):
    """Whether a 'return' event was caused by an exception, not a normal return.

    On an exception the interpreter still emits a 'return' event with ``arg`` of
    ``None``, so the last executed opcode is what tells them apart. A frame's
    ``f_lasti`` can be ``-1`` (e.g. before any instruction has run); indexing
    ``co_code[-1]`` would read the wrong opcode, so treat that as a normal
    return. See https://github.com/cool-RR/PySnooper/issues/260.
    """
    if event != 'return' or arg is not None or frame.f_lasti < 0:
        return False
    return not (get_opcode_name(frame) in RETURN_OPCODES or has_just_yielded(frame))


def get_opcode_name(frame, offset=0):
    code, i = frame.f_code.co_code, frame.f_lasti + offset
    return opcode.opname[code[i]] if 0 <= i < len(code) else None


def has_just_yielded(frame):
    '''Python 3.13 is already at the instruction after the `YIELD_VALUE`.'''
    return (get_opcode_name(frame) in YIELD_OPCODES or
            (get_opcode_name(frame) in ('RESUME', 'INSTRUMENTED_RESUME') and
             get_opcode_name(frame, -2) in YIELD_OPCODES))


def is_suspended(frame, arg):
    '''Whether a 'return' event is a coroutine that starts to wait.'''
    if (not frame.f_code.co_flags & ASYNC_FLAGS or frame.f_lasti < 0
                       or type(arg).__name__ == 'async_generator_wrapped_value'):
        return False
    return is_at_pause(frame)


def is_at_pause(frame):
    '''Whether the frame is at a place where it waits or yields.'''
    # Until Python 3.10 it stops one instruction before `YIELD_FROM`
    return frame.f_lasti >= 0 and (
        has_just_yielded(frame) or
        'YIELD_FROM' in (get_opcode_name(frame), get_opcode_name(frame, 2))
    )


def is_end_of_await(frame, arg):
    '''Each finished `await` looks like a `StopIteration`.

    Unlike one that was really raised, it has no traceback.
    '''
    return (frame.f_code.co_flags & ASYNC_FLAGS and
            arg[0] is StopIteration and
            (arg[2] is None or get_opcode_name(frame) == 'SEND'))


def is_within(file_name, places):
    try:
        path = os.path.normcase(os.path.realpath(file_name))
    except (OSError, ValueError):
        return False
    return any(path == place or path.startswith(place.rstrip(os.sep) + os.sep)
               for place in places)


def get_local_reprs(frame, watch=(), custom_repr=(), max_length=None, normalize=False,
                    watch_only=False):
    if watch_only:
        result = collections.OrderedDict()
        for variable in watch:
            result.update(sorted(variable.items(frame, normalize)))
        return result
    code = frame.f_code
    vars_order = (code.co_varnames + code.co_cellvars + code.co_freevars +
                  tuple(frame.f_locals.keys()))

    result_items = [(key, utils.get_shortish_repr(value, custom_repr,
                                                  max_length, normalize))
                    for key, value in frame.f_locals.items()]
    result_items.sort(key=lambda key_value: vars_order.index(key_value[0]))
    result = collections.OrderedDict(result_items)

    for variable in watch:
        result.update(sorted(variable.items(frame, normalize)))
    return result


class UnavailableSource(object):
    def __getitem__(self, i):
        return u'SOURCE IS UNAVAILABLE'


source_and_path_cache = {}


def get_path_and_source_from_frame(frame):
    globs = frame.f_globals or {}
    module_name = globs.get('__name__')
    file_name = frame.f_code.co_filename
    cache_key = (module_name, file_name)
    try:
        return source_and_path_cache[cache_key]
    except KeyError:
        pass
    loader = globs.get('__loader__')

    source = None
    if hasattr(loader, 'get_source'):
        try:
            source = loader.get_source(module_name)
        except ImportError:
            pass
        if source is not None:
            source = source.splitlines()
    if source is None:
        ipython_filename_match = ipython_filename_pattern.match(file_name)
        ansible_filename_match = ansible_filename_pattern.match(file_name)
        ipykernel_filename_match = ipykernel_filename_pattern.match(file_name)
        if ipykernel_filename_match:
            try:
                import linecache
                _, _, source, _ = linecache.cache.get(file_name)
                source = [line.rstrip() for line in source] # remove '\n' at the end
            except Exception:
                pass
        elif ipython_filename_match:
            entry_number = int(ipython_filename_match.group(1))
            try:
                import IPython
                ipython_shell = IPython.get_ipython()
                ((_, _, source_chunk),) = ipython_shell.history_manager. \
                                  get_range(0, entry_number, entry_number + 1)
                source = source_chunk.splitlines()
            except Exception:
                pass
        elif ansible_filename_match:
            try:
                import zipfile
                archive_file = zipfile.ZipFile(ansible_filename_match.group(1), 'r')
                source = archive_file.read(ansible_filename_match.group(2).replace('\\', '/')).splitlines()
            except Exception:
                pass
        else:
            try:
                with open(file_name, 'rb') as fp:
                    source = fp.read().splitlines()
            except utils.file_reading_errors:
                pass
    if not source:
        # We used to check `if source is None` but I found a rare bug where it
        # was empty, but not `None`, so now we check `if not source`.
        source = UnavailableSource()

    # If we just read the source from a file, or if the loader did not
    # apply tokenize.detect_encoding to decode the source into a
    # string, then we should do that ourselves.
    if isinstance(source[0], bytes):
        encoding = 'utf-8'
        for line in source[:2]:
            # File coding may be specified. Match pattern from PEP-263
            # (https://www.python.org/dev/peps/pep-0263/)
            match = re.search(br'coding[:=]\s*([-\w.]+)', line)
            if match:
                encoding = match.group(1).decode('ascii')
                break
        source = [pycompat.text_type(sline, encoding, 'replace') for sline in
                  source]

    result = (file_name, source)
    source_and_path_cache[cache_key] = result
    return result


def get_write_function(output, overwrite):
    is_path = isinstance(output, (pycompat.PathLike, str))
    if overwrite and not is_path:
        raise Exception('`overwrite=True` can only be used when writing '
                        'content to file.')
    if output is None:
        def write(s):
            stderr = sys.stderr
            try:
                stderr.write(s)
            except UnicodeEncodeError:
                # God damn Python 2
                stderr.write(utils.shitcode(s))
    elif is_path:
        return FileWriter(output, overwrite).write
    elif callable(output):
        write = output
    else:
        assert isinstance(output, utils.WritableStream)

        def write(s):
            output.write(s)
    return write


class FileWriter(object):
    def __init__(self, path, overwrite):
        self.path = pycompat.text_type(path)
        self.overwrite = overwrite

    def write(self, s):
        with open(self.path, 'w' if self.overwrite else 'a',
                  encoding='utf-8') as output_file:
            output_file.write(s)
        self.overwrite = False


thread_global = threading.local()
DISABLED = bool(os.getenv('PYSNOOPER_DISABLED', ''))

class Tracer:
    '''
    Snoop on the function, writing everything it's doing to stderr.

    This is useful for debugging.

    When you decorate a function with `@pysnooper.snoop()`
    or wrap a block of code in `with pysnooper.snoop():`, you'll get a log of
    every line that ran in the function and a play-by-play of every local
    variable that changed.

    If stderr is not easily accessible for you, you can redirect the output to
    a file::

        @pysnooper.snoop('/my/log/file.log')

    See values of some expressions that aren't local variables::

        @pysnooper.snoop(watch=('foo.bar', 'self.x["whatever"]'))

    Expand values to see all their attributes or items of lists/dictionaries:

        @pysnooper.snoop(watch_explode=('foo', 'self'))

    (see Advanced Usage in the README for more control)

    Show snoop lines for functions that your function calls::

        @pysnooper.snoop(depth=2)

    Go all the way down, but only show your own code::

        @pysnooper.snoop(depth=float('inf'), within='path/to/my/project')

    Only show lines while something is true::

        @pysnooper.snoop(when='x > 100')

    Show nothing but the values you ask for::

        @pysnooper.snoop(watch='self.total', watch_only=True)

    Start all snoop lines with a prefix, to grep for them easily::

        @pysnooper.snoop(prefix='ZZZ ')

    On multi-threaded apps identify which thread are snooped in output::

        @pysnooper.snoop(thread_info=True)

    Customize how values are represented as strings::

        @pysnooper.snoop(custom_repr=((type1, custom_repr_func1),
                         (condition2, custom_repr_func2), ...))

    Variables and exceptions get truncated to 100 characters by default. You
    can customize that:

        @pysnooper.snoop(max_variable_length=200)

    You can also use `max_variable_length=None` to never truncate them.

    Show timestamps relative to start time rather than wall time::

        @pysnooper.snoop(relative_time=True)

    The output is colored if it goes to a terminal. Use `color=True` or
    `color=False` to decide it yourself. The environment variables `NO_COLOR`
    and `FORCE_COLOR` work too.

    '''
    def __init__(self, output=None, watch=(), watch_explode=(), depth=1,
                 prefix='', overwrite=False, thread_info=False, custom_repr=(),
                 max_variable_length=100, normalize=False, relative_time=False,
                 color=None, within=None, when=None, watch_only=False):
        self._write = get_write_function(output, overwrite)

        self.watch = [
            v if isinstance(v, BaseVariable) else CommonVariable(v)
            for v in utils.ensure_tuple(watch)
         ] + [
             v if isinstance(v, BaseVariable) else Exploding(v)
             for v in utils.ensure_tuple(watch_explode)
        ]
        self.frame_to_local_reprs = {}
        self.start_times = {}
        self.depth = depth
        self.prefix = prefix
        self.thread_info = thread_info
        self.thread_info_padding = 0
        assert self.depth >= 1
        self.target_codes = set()
        self.target_frames = set()
        self.thread_local = threading.local()
        if len(custom_repr) == 2 and not all(isinstance(x,
                      pycompat.collections_abc.Iterable) for x in custom_repr):
            custom_repr = (custom_repr,)
        self.custom_repr = custom_repr
        self.last_source_path = None
        self.max_variable_length = max_variable_length
        self.normalize = normalize
        self.relative_time = relative_time
        self.color = (output is None) and (utils.can_color(sys.stderr)
                                           if color is None else color)
        self.within = None if within is None else tuple(
            os.path.normcase(os.path.realpath(os.fspath(place)))
            for place in ((within,) if isinstance(within, (str, os.PathLike))
                          else within)
        )
        self.when = (compile(when, '<when>', 'eval')
                     if isinstance(when, str) else when)
        self.watch_only = watch_only
        if watch_only and not self.watch:
            raise ValueError('`watch_only=True` needs something to `watch`.')
        self._is_within_cache = {}
        self._everything = False # For `python -m pysnooper`
        self.last_events = {}

        if self.color:
            self._FOREGROUND_BLUE = '\x1b[34m'
            self._FOREGROUND_CYAN = '\x1b[36m'
            self._FOREGROUND_GREEN = '\x1b[32m'
            self._FOREGROUND_MAGENTA = '\x1b[35m'
            self._FOREGROUND_RED = '\x1b[31m'
            self._FOREGROUND_RESET = '\x1b[39m'
            self._FOREGROUND_YELLOW = '\x1b[33m'
            self._STYLE_BRIGHT = '\x1b[1m'
            self._STYLE_DIM = '\x1b[2m'
            self._STYLE_NORMAL = '\x1b[22m'
            self._STYLE_RESET_ALL = '\x1b[0m'
        else:
            self._FOREGROUND_BLUE = ''
            self._FOREGROUND_CYAN = ''
            self._FOREGROUND_GREEN = ''
            self._FOREGROUND_MAGENTA = ''
            self._FOREGROUND_RED = ''
            self._FOREGROUND_RESET = ''
            self._FOREGROUND_YELLOW = ''
            self._STYLE_BRIGHT = ''
            self._STYLE_DIM = ''
            self._STYLE_NORMAL = ''
            self._STYLE_RESET_ALL = ''

    def __call__(self, function_or_class):
        if DISABLED:
            return function_or_class

        if inspect.isclass(function_or_class):
            return self._wrap_class(function_or_class)
        else:
            return self._wrap_function(function_or_class)

    def _wrap_class(self, cls):
        for attr_name, attr in list(cls.__dict__.items()):
            if inspect.isfunction(attr):
                setattr(cls, attr_name, self._wrap_function(attr))
        return cls

    def _wrap_function(self, function):
        self.target_codes.add(function.__code__)

        @functools.wraps(function)
        def simple_wrapper(*args, **kwargs):
            with self:
                return function(*args, **kwargs)

        @functools.wraps(function)
        def generator_wrapper(*args, **kwargs):
            gen = function(*args, **kwargs)
            method, incoming = gen.send, None
            while True:
                with self:
                    try:
                        outgoing = method(incoming)
                    except StopIteration as stop:
                        return stop.value
                try:
                    method, incoming = gen.send, (yield outgoing)
                except GeneratorExit:
                    with self:
                        gen.close()
                    raise
                except BaseException as e:
                    method, incoming = gen.throw, e

        if pycompat.iscoroutinefunction(function):
            return aio.wrap_coroutine_function(self, function)
        elif pycompat.isasyncgenfunction(function):
            return aio.wrap_async_generator_function(self, function)
        elif inspect.isgeneratorfunction(function):
            return generator_wrapper
        else:
            return simple_wrapper

    def write(self, s):
        s = u'{self.prefix}{s}\n'.format(**locals())
        self._write(s)

    def __enter__(self):
        if DISABLED:
            return
        calling_frame = inspect.currentframe().f_back
        original_frame_trace = calling_frame.f_trace
        if not self._is_internal_frame(calling_frame):
            calling_frame.f_trace = self.trace
            self.target_frames.add(calling_frame)

        self.thread_local.__dict__.setdefault('blocks', []).append(
            (original_frame_trace, datetime_module.datetime.now())
        )
        self.start_times[calling_frame] = datetime_module.datetime.now()
        self._begin()

    def _begin(self):
        '''Switch the tracer on in this thread.'''
        thread_global.__dict__.setdefault('depth', -1)
        self.thread_local.__dict__.setdefault(
            'original_trace_functions', []
        ).append(sys.gettrace())
        sys.settrace(self.trace)

    def _end(self):
        sys.settrace(self.thread_local.original_trace_functions.pop())

    def __exit__(self, exc_type, exc_value, exc_traceback):
        if DISABLED:
            return
        self._end()
        calling_frame = inspect.currentframe().f_back
        original_frame_trace, start_time = self.thread_local.blocks.pop()
        if not self._is_internal_frame(calling_frame):
            calling_frame.f_trace = original_frame_trace
        self.target_frames.discard(calling_frame)
        self.frame_to_local_reprs.pop(calling_frame, None)
        self.last_events.pop(calling_frame, None)
        self.start_times.pop(calling_frame, None)
        duration = datetime_module.datetime.now() - start_time
        self._write_elapsed(duration.total_seconds())

    def _write_elapsed(self, seconds):
        if self.when is not None and not self.thread_local.__dict__.pop(
                                                          'has_written', False):
            return # Nothing was true, so there is nothing to sum up
        elapsed_time_string = pycompat.timedelta_format(
            datetime_module.timedelta(seconds=seconds)
        )
        indent = ' ' * 4 * (thread_global.depth + 1)
        self.write(
            '{indent}{self._FOREGROUND_YELLOW}{self._STYLE_DIM}'
            'Elapsed time: {self._STYLE_NORMAL}{elapsed_time_string}'
            '{self._STYLE_RESET_ALL}'.format(**locals())
        )

    def _write_yielded(self, value):
        '''Show what an async generator gave, which its frame does not tell.'''
        if self.watch_only or (self.when is not None and not
                              self.thread_local.__dict__.get('has_written')):
            return
        indent = ' ' * 4 * (thread_global.depth + 1)
        value_repr = utils.get_shortish_repr(
            value, custom_repr=self.custom_repr,
            max_length=self.max_variable_length, normalize=self.normalize
        )
        self.write('{indent}{self._FOREGROUND_CYAN}{self._STYLE_DIM}'
                   'Yield value:... {self._STYLE_NORMAL}{value_repr}'
                   '{self._STYLE_RESET_ALL}'.format(**locals()))

    def _is_wanted_file(self, frame):
        if self.within is None:
            return True
        file_name = frame.f_code.co_filename
        try:
            return self._is_within_cache[file_name]
        except KeyError:
            result = self._is_within_cache[file_name] = is_within(file_name,
                                                                  self.within)
            return result

    def _is_true_now(self, frame):
        try:
            if callable(self.when):
                return bool(self.when(frame.f_locals))
            return bool(eval(self.when, frame.f_globals, frame.f_locals))
        except Exception:
            return False # Most often a variable that does not exist yet

    def _is_internal_frame(self, frame):
        return frame.f_code.co_filename in INTERNAL_FILES

    def set_thread_info_padding(self, thread_info):
        current_thread_len = len(thread_info)
        self.thread_info_padding = max(self.thread_info_padding,
                                       current_thread_len)
        return thread_info.ljust(self.thread_info_padding)

    def _leave(self, frame, will_go_on):
        thread_global.depth -= 1
        if not will_go_on:
            self.frame_to_local_reprs.pop(frame, None)
            self.start_times.pop(frame, None)
            self.last_events.pop(frame, None)

    def trace(self, frame, event, arg):

        ### Checking whether we should trace this line: #######################
        #                                                                     #
        # We should trace this line either if it's in the decorated function,
        # or the user asked to go a few levels deeper and we're within that
        # number of levels deeper.

        if not (frame.f_code in self.target_codes or frame in self.target_frames):
            if self._everything:
                if self._is_internal_frame(frame) or not self._is_wanted_file(frame):
                    return None
            elif self.depth == 1:
                # We did the most common and quickest check above, because the
                # trace function runs so incredibly often, therefore it's
                # crucial to hyper-optimize it for the common case.
                return None
            elif self._is_internal_frame(frame):
                return None
            else:
                _frame_candidate = frame
                for i in itertools.count(1):
                    if i >= self.depth:
                        return None
                    _frame_candidate = _frame_candidate.f_back
                    if _frame_candidate is None:
                        return None
                    elif _frame_candidate.f_code in self.target_codes or _frame_candidate in self.target_frames:
                        break
                if not self._is_wanted_file(frame):
                    return None

        #                                                                     #
        ### Finished checking whether we should trace this line. ##############

        last_event = self.last_events.get(frame)
        if event == 'exception' and is_end_of_await(frame, arg):
            return self.trace
        shown_event = event
        if event == 'call':
            thread_global.depth = getattr(thread_global, 'depth', -1) + 1
            if last_event is not None and frame.f_code.co_flags & ASYNC_FLAGS:
                shown_event = 'resume'
        elif event == 'return' and last_event != 'exception':
            if is_suspended(frame, arg):
                shown_event = 'await'
            elif type(arg).__name__ == 'async_generator_wrapped_value':
                shown_event = 'yield'
        will_go_on = shown_event in ('await', 'yield')
        self.last_events[frame] = event

        if self.when is not None:
            if self._is_true_now(frame):
                self.thread_local.has_written = True
            else:
                if event == 'return':
                    self._leave(frame, will_go_on)
                return self.trace
        indent = ' ' * 4 * thread_global.depth

        _FOREGROUND_BLUE = self._FOREGROUND_BLUE
        _FOREGROUND_CYAN = self._FOREGROUND_CYAN
        _FOREGROUND_GREEN = self._FOREGROUND_GREEN
        _FOREGROUND_MAGENTA = self._FOREGROUND_MAGENTA
        _FOREGROUND_RED = self._FOREGROUND_RED
        _FOREGROUND_RESET = self._FOREGROUND_RESET
        _FOREGROUND_YELLOW = self._FOREGROUND_YELLOW
        _STYLE_BRIGHT = self._STYLE_BRIGHT
        _STYLE_DIM = self._STYLE_DIM
        _STYLE_NORMAL = self._STYLE_NORMAL
        _STYLE_RESET_ALL = self._STYLE_RESET_ALL

        ### Making timestamp: #################################################
        #                                                                     #
        if self.normalize:
            timestamp = ' ' * 15
        elif self.relative_time:
            try:
                start_time = self.start_times[frame]
            except KeyError:
                start_time = self.start_times[frame] = \
                                                 datetime_module.datetime.now()
            duration = datetime_module.datetime.now() - start_time
            timestamp = pycompat.timedelta_format(duration)
        else:
            timestamp = pycompat.time_isoformat(
                datetime_module.datetime.now().time(),
                timespec='microseconds'
            )
        #                                                                     #
        ### Finished making timestamp. ########################################

        line_no = frame.f_lineno
        source_path, source = get_path_and_source_from_frame(frame)
        source_path = source_path if not self.normalize else os.path.basename(source_path)
        if self.last_source_path != source_path:
            self.write(u'{_FOREGROUND_YELLOW}{_STYLE_DIM}{indent}Source path:... '
                       u'{_STYLE_NORMAL}{source_path}'
                       u'{_STYLE_RESET_ALL}'.format(**locals()))
            self.last_source_path = source_path
        source_line = source[line_no - 1]
        thread_info = ""
        if self.thread_info:
            if self.normalize:
                raise NotImplementedError("normalize is not supported with "
                                          "thread_info")
            current_thread = threading.current_thread()
            thread_info = "{ident}-{name} ".format(
                ident=current_thread.ident, name=current_thread.name)
        thread_info = self.set_thread_info_padding(thread_info)

        ### Reporting newish and modified variables: ##########################
        #                                                                     #
        old_local_reprs = self.frame_to_local_reprs.get(frame, {})
        self.frame_to_local_reprs[frame] = local_reprs = \
                                       get_local_reprs(frame,
                                                       watch=self.watch, custom_repr=self.custom_repr,
                                                       max_length=self.max_variable_length,
                                                       normalize=self.normalize,
                                                       watch_only=self.watch_only,
                                                       )
        if self._everything and frame.f_code.co_name == '<module>':
            for name in [name for name in local_reprs if name.startswith('__')]:
                del local_reprs[name]

        newish_string = ('Starting var:.. ' if shown_event == 'call' else
                                                            'New var:....... ')

        for name, value_repr in local_reprs.items():
            if name not in old_local_reprs:
                self.write('{indent}{_FOREGROUND_GREEN}{_STYLE_DIM}'
                           '{newish_string}{_STYLE_NORMAL}{name} = '
                           '{value_repr}{_STYLE_RESET_ALL}'.format(**locals()))
            elif old_local_reprs[name] != value_repr:
                self.write('{indent}{_FOREGROUND_GREEN}{_STYLE_DIM}'
                           'Modified var:.. {_STYLE_NORMAL}{name} = '
                           '{value_repr}{_STYLE_RESET_ALL}'.format(**locals()))

        #                                                                     #
        ### Finished newish and modified variables. ###########################

        if self.watch_only:
            if event == 'return':
                self._leave(frame, will_go_on)
            return self.trace


        ### Dealing with misplaced function definition: #######################
        #                                                                     #
        if shown_event == 'call' and source_line.lstrip().startswith('@'):
            # If a function decorator is found, skip lines until an actual
            # function definition is found.
            for candidate_line_no in itertools.count(line_no):
                try:
                    candidate_source_line = source[candidate_line_no - 1]
                except IndexError:
                    # End of source file reached without finding a function
                    # definition. Fall back to original source line.
                    break

                if candidate_source_line.lstrip().startswith(('def', 'async def', 'class')):
                    # Found the def line!
                    line_no = candidate_line_no
                    source_line = candidate_source_line
                    break
        #                                                                     #
        ### Finished dealing with misplaced function definition. ##############

        # If a call ends due to an exception, we still get a 'return' event
        # with arg = None. This seems to be the only way to tell the difference
        # https://stackoverflow.com/a/12800909/2482744
        ended_by_exception = (shown_event == 'return' and
                              call_ended_by_exception(frame, event, arg)) or (
                              event == 'return' and arg is None and
                              last_event == 'exception' and
                              is_at_pause(frame))

        if ended_by_exception:
            self.write('{_FOREGROUND_RED}{indent}Call ended by exception{_STYLE_RESET_ALL}'.
                       format(**locals()))
        else:
            self.write(u'{indent}{_STYLE_DIM}{timestamp} {thread_info}{shown_event:9} '
                       u'{line_no:4}{_STYLE_RESET_ALL} {source_line}'.format(**locals()))

        if event == 'return':
            self._leave(frame, will_go_on)

            if not ended_by_exception and shown_event == 'return':
                return_value_repr = utils.get_shortish_repr(arg,
                                                            custom_repr=self.custom_repr,
                                                            max_length=self.max_variable_length,
                                                            normalize=self.normalize,
                                                            )
                self.write('{indent}{_FOREGROUND_CYAN}{_STYLE_DIM}'
                           'Return value:.. {_STYLE_NORMAL}{return_value_repr}'
                           '{_STYLE_RESET_ALL}'.
                           format(**locals()))

        if event == 'exception':
            exception = utils.format_exception(*arg[:2])
            if self.max_variable_length:
                exception = utils.truncate(exception, self.max_variable_length)
            self.write('{indent}{_FOREGROUND_RED}Exception:..... '
                       '{_STYLE_BRIGHT}{exception}'
                       '{_STYLE_RESET_ALL}'.format(**locals()))

        return self.trace
