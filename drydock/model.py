import json
import re
from fractions import Fraction


class Reject(ValueError):
    def __init__(self, reason, evidence=None):
        super().__init__(reason)
        self.evidence = evidence


def require(condition, reason, evidence=None):
    if not condition:
        raise Reject(reason, evidence)


def q(value, minimum=None, positive=False):
    require(isinstance(value, str) and re.fullmatch(
        r'[+-]?(?:[0-9]+/[0-9]+|[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', value), 'INVALID_NUMBER')
    try:
        result = Fraction(value)
    except (ValueError, ZeroDivisionError):
        raise Reject('INVALID_NUMBER') from None
    require((minimum is None or result >= minimum) and (not positive or result > 0), 'NUMBER_RANGE')
    return result


def pack(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def identifier(value):
    require(isinstance(value, str) and bool(value.strip()), 'INVALID_ID')
    return value


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, 'INVALID_INTEGER')
    return value


def fields(data, names, positive=(), signed=()):
    return {name: q(data[name], None if name in signed else 0, name in positive) for name in names.split()}
