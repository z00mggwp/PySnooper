# This program is distributed under the MIT license.
'''Snoop on a whole script without changing it: python -m pysnooper script.py'''

import argparse
import os
import sys
import threading
import traceback
import types

from .tracer import Tracer


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='python -m pysnooper',
        description='Run a script and log every line and every changed '
                    'variable, in all code that is in the folder of the script.'
    )
    parser.add_argument('-o', '--output', metavar='FILE',
                        help='write the log to a file instead of stderr')
    parser.add_argument('--within', metavar='PATH', action='append',
                        help='snoop on code in this folder or file instead. '
                             'Can be used several times')
    parser.add_argument('--watch', metavar='EXPRESSION', action='append',
                        default=[], help='also show this expression')
    parser.add_argument('--watch-only', action='store_true',
                        help='show nothing but the watched expressions')
    parser.add_argument('--when', metavar='EXPRESSION',
                        help='only show lines while this is true')
    parser.add_argument('--prefix', default='', help='start every line with this')
    parser.add_argument('--max-length', metavar='N', type=int, default=100,
                        help='cut values after N characters, 0 for never')
    parser.add_argument('script')
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    if options.watch_only and not options.watch:
        parser.error('--watch-only needs at least one --watch')

    path = os.path.abspath(options.script)
    try:
        with open(path, 'rb') as file:
            code = compile(file.read(), path, 'exec')
    except (OSError, SyntaxError, ValueError) as e:
        parser.exit(2, 'pysnooper: cannot run {}: {}\n'.format(options.script, e))

    tracer = Tracer(
        output=options.output, overwrite=bool(options.output),
        watch=tuple(options.watch), watch_only=options.watch_only,
        when=options.when, prefix=options.prefix,
        max_variable_length=options.max_length or None,
        within=options.within or [os.path.dirname(path)],
    )
    tracer._everything = True

    module = types.ModuleType('__main__')
    module.__file__ = path
    module.__builtins__ = __builtins__
    sys.modules['__main__'] = module
    sys.argv = [options.script] + options.arguments
    sys.path[0] = os.path.dirname(path)
    threading.settrace(tracer.trace)
    try:
        with tracer:
            exec(code, module.__dict__)
    except Exception:
        kind, value, trace = sys.exc_info()
        # The first frame is this file, which is of no interest
        traceback.print_exception(kind, value, trace.tb_next)
        return 1
    finally:
        threading.settrace(None)
    return 0


if __name__ == '__main__':
    sys.exit(main())
