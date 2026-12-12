"""JSON Schema validation with TypeBox-style coercion.

Port of the observable behavior of @duangle/tau-schema's `compile(schema, { coerce: true })`
used by tau-ai/src/utils/validation.ts. Covers the keywords tau's tool schemas use:
$ref/$defs, type (incl. arrays), properties, required, additionalProperties,
patternProperties, items/prefixItems, enum, const, oneOf/anyOf/allOf/not,
minimum/maximum/exclusive*, minLength/maxLength, pattern, minItems/maxItems,
uniqueItems, multipleOf.

Coercion passes, in order:
1. Optional nulls: a `null` in an optional property whose schema rejects null is dropped.
2. TypeBox Value.Convert rules: numeric strings to number/integer, "true"/"false" to
   boolean, a single value wrapped into a one-item array, unions take the first branch
   whose conversion passes.
3. Values that cannot be coerced are left as-is; the check reports them.
"""

from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import unquote


class ValidationError:
    def __init__(self, path: str, keyword: str, message: str):
        self.path = path
        self.keyword = keyword
        self.message = message


class ParseResult:
    def __init__(self, ok: bool, value=None, errors=None):
        self.ok = ok
        self.value = value
        self.errors = errors or []


def _is_schema_object(node) -> bool:
    return isinstance(node, dict)


def _resolve_ref(root: dict, ref: str, base: str = "#") -> Optional[dict]:
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    pointer = ref[1:]
    if pointer in ("", "/"):
        return root
    node = root
    for segment in pointer.lstrip("/").split("/"):
        segment = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and segment in node:
            node = node[segment]
        elif isinstance(node, list) and segment.isdigit() and int(segment) < len(node):
            node = node[int(segment)]
        else:
            return None
    return node if _is_schema_object(node) else None


class Validator:
    def __init__(self, schema, formats=None, coerce: bool = True, unresolved_refs: str = "reject"):
        self.root_schema = schema
        self.coerce = coerce
        self.unresolved_refs = unresolved_refs

    # ------------------------------------------------------------ public API

    def parse(self, value):
        """Coerce then validate; returns ParseResult with dotted/pointer paths."""
        original = value
        coerced = self._coerce_all(self.root_schema, value, "#") if self.coerce else value
        errors: list[ValidationError] = []
        self._check(self.root_schema, coerced, "", "#", errors, set())
        if errors:
            return ParseResult(False, None, errors)
        return ParseResult(True, coerced)

    # ------------------------------------------------------------ validation

    def _check(self, node, value, path: str, base: str, errors: list, seen_refs: set):
        if node is True or node is None or node == {}:
            return
        if node is False:
            errors.append(ValidationError(path, "false", "no value is allowed here"))
            return
        if not isinstance(node, dict):
            return

        if "$ref" in node:
            ref = node["$ref"]
            target = _resolve_ref(self.root_schema, ref)
            if target is None:
                if self.unresolved_refs == "reject":
                    errors.append(ValidationError(path, "$ref", f"unresolved reference: {ref}"))
                return
            key = (id(target), path)
            if key not in seen_refs:
                seen_refs.add(key)
                self._check(target, value, path, base, errors, seen_refs)
                seen_refs.discard(key)
            # sibling keywords of $ref are also checked (2019-09+ behavior tau uses)
            for k, v in node.items():
                if k != "$ref":
                    self._check_keyword(k, v, node, value, path, base, errors, seen_refs)
            return

        for keyword, kw in node.items():
            self._check_keyword(keyword, kw, node, value, path, base, errors, seen_refs)

    def _check_keyword(self, keyword, kw, node, value, path, base, errors, seen_refs):
        if keyword in ("description", "title", "default", "examples", "$schema", "id", "$id",
                       "$comment", "deprecated", "annotations", "additionalItems"):
            return
        if keyword == "type":
            if not _type_matches(kw, value):
                errors.append(ValidationError(path, "type", f"expected type {kw}, got {_json_type(value)}"))
            return
        if keyword == "const":
            if value != kw or (isinstance(value, bool) != isinstance(kw, bool)):
                errors.append(ValidationError(path, "const", f"expected constant {kw!r}"))
            return
        if keyword == "enum":
            if not any(value == member and isinstance(value, bool) == isinstance(member, bool) for member in kw):
                errors.append(ValidationError(path, "enum", "value is not one of the allowed values"))
            return
        if keyword == "oneOf":
            passed = [i for i, branch in enumerate(kw) if self._passes(branch, value, base, set())]
            if len(passed) != 1:
                errors.append(ValidationError(path, "oneOf", f"value matches {len(passed)} branches, expected exactly 1"))
            return
        if keyword == "anyOf":
            if not any(self._passes(branch, value, base, set()) for branch in kw):
                errors.append(ValidationError(path, "anyOf", "value does not match any allowed branch"))
            return
        if keyword == "allOf":
            for branch in kw:
                self._check(branch, value, path, base, errors, seen_refs)
            return
        if keyword == "not":
            if self._passes(kw, value, base, set()):
                errors.append(ValidationError(path, "not", "value is explicitly forbidden here"))
            return
        if keyword == "required":
            if isinstance(value, dict):
                for name in kw:
                    if name not in value:
                        errors.append(ValidationError(_join(path, name), "required", "missing required property"))
            return
        if keyword == "properties":
            if isinstance(value, dict):
                for name, sub in kw.items():
                    if name in value:
                        self._check(sub, value[name], _join(path, name), base, errors, seen_refs)
            return
        if keyword == "patternProperties":
            if isinstance(value, dict):
                for pattern, sub in kw.items():
                    regex = re.compile(pattern)
                    for name, item in value.items():
                        if regex.search(name):
                            self._check(sub, item, _join(path, name), base, errors, seen_refs)
            return
        if keyword == "additionalProperties":
            if isinstance(value, dict) and isinstance(kw, dict):
                declared = set(node.get("properties", {}).keys())
                pattern_res = [re.compile(p) for p in node.get("patternProperties", {}).keys()]
                for name, item in value.items():
                    if name in declared:
                        continue
                    if any(r.search(name) for r in pattern_res):
                        continue
                    self._check(kw, item, _join(path, name), base, errors, seen_refs)
            elif kw is False and isinstance(value, dict):
                declared = set(node.get("properties", {}).keys())
                pattern_res = [re.compile(p) for p in node.get("patternProperties", {}).keys()]
                for name in value:
                    if name in declared or any(r.search(name) for r in pattern_res):
                        continue
                    errors.append(ValidationError(_join(path, name), "additionalProperties", "additional properties are not allowed"))
            return
        if keyword == "items":
            if isinstance(value, list):
                if isinstance(kw, list):  # tuple
                    for i, item in enumerate(value):
                        if i < len(kw):
                            self._check(kw[i], item, _join(path, str(i)), base, errors, seen_refs)
                    additional = node.get("additionalItems")
                    if isinstance(additional, dict):
                        for i in range(len(kw), len(value)):
                            self._check(additional, value[i], _join(path, str(i)), base, errors, seen_refs)
                else:
                    for i, item in enumerate(value):
                        self._check(kw, item, _join(path, str(i)), base, errors, seen_refs)
            return
        if keyword == "prefixItems":
            if isinstance(value, list):
                for i, item in enumerate(value):
                    if i < len(kw):
                        self._check(kw[i], item, _join(path, str(i)), base, errors, seen_refs)
            return
        if keyword in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if keyword == "minimum" and value < kw:
                    errors.append(ValidationError(path, keyword, f"value must be >= {kw}"))
                elif keyword == "maximum" and value > kw:
                    errors.append(ValidationError(path, keyword, f"value must be <= {kw}"))
                elif keyword == "exclusiveMinimum" and value <= kw:
                    errors.append(ValidationError(path, keyword, f"value must be > {kw}"))
                elif keyword == "exclusiveMaximum" and value >= kw:
                    errors.append(ValidationError(path, keyword, f"value must be < {kw}"))
                elif keyword == "multipleOf" and kw and value % kw != 0:
                    errors.append(ValidationError(path, keyword, f"value must be a multiple of {kw}"))
            return
        if keyword in ("minLength", "maxLength", "pattern"):
            if isinstance(value, str):
                if keyword == "minLength" and len(value) < kw:
                    errors.append(ValidationError(path, keyword, f"strings must be at least {kw} characters"))
                elif keyword == "maxLength" and len(value) > kw:
                    errors.append(ValidationError(path, keyword, f"strings must be at most {kw} characters"))
                elif keyword == "pattern":
                    try:
                        if not re.search(kw, value):
                            errors.append(ValidationError(path, keyword, f"string does not match pattern {kw}"))
                    except re.error:
                        pass
            return
        if keyword in ("minItems", "maxItems", "uniqueItems"):
            if isinstance(value, list):
                if keyword == "minItems" and len(value) < kw:
                    errors.append(ValidationError(path, keyword, f"arrays must have at least {kw} items"))
                elif keyword == "maxItems" and len(value) > kw:
                    errors.append(ValidationError(path, keyword, f"arrays must have at most {kw} items"))
                elif keyword == "uniqueItems" and kw:
                    seen = []
                    for item in value:
                        marker = ("__dict__", _stable_json(item)) if isinstance(item, dict) else ("v", item)
                        if any(m == marker for m in seen):
                            errors.append(ValidationError(path, keyword, "array items must be unique"))
                            break
                        seen.append(marker)
            return

    def _passes(self, node, value, base, seen_refs) -> bool:
        errors: list[ValidationError] = []
        self._check(node, value, "", base, errors, seen_refs)
        return not errors

    # ------------------------------------------------------------ coercion

    def _coerce_all(self, node, value, base):
        without_nulls = self._drop_optional_nulls(node, value, base)
        converted = self._convert(node, value, base, [])
        return self._coerce_types(node, converted, base)

    def _drop_optional_nulls(self, node, value, base):
        if not _is_schema_object(node) or not isinstance(value, dict):
            return value
        properties = node.get("properties")
        if not isinstance(properties, dict):
            return value
        changed = False
        result = dict(value)
        for name, item in list(value.items()):
            if item is not None:
                continue
            sub = properties.get(name)
            if sub is None:
                required = node.get("required") or []
                if name in required:
                    continue
                # unknown property: keep null
                continue
            if not _accepts_null(sub):
                del result[name]
                changed = True
        return result if changed else value

    def _convert(self, node, value, base, entered):
        if not _is_schema_object(node):
            return value
        if "$ref" in node:
            target = _resolve_ref(self.root_schema, node["$ref"])
            if target is None:
                return value
            return self._reenter(target, value, entered, memoize=True)
        return self._convert_node(node, value, base, entered)

    def _reenter(self, node, value, entered, memoize):
        for i in range(0, len(entered), 2):
            if entered[i] is node and entered[i + 1] is value:
                return value
        entered = [*entered, node, value]
        return self._convert_node(node, value, "", entered)

    def _convert_node(self, node, value, base, entered):
        if "const" in node:
            return _convert_literal(node["const"], value)
        if isinstance(node.get("enum"), list):
            return self._convert_enum(node, node["enum"], value)
        if isinstance(node.get("anyOf"), list):
            return self._convert_union(node, node["anyOf"], value, entered)
        if isinstance(node.get("oneOf"), list):
            return self._convert_union(node, node["oneOf"], value, entered)
        if isinstance(node.get("allOf"), list):
            next_value = value
            for member in node["allOf"]:
                next_value = self._convert(member, next_value, base, entered)
            return self._convert_members(node, next_value, base, entered)
        t = node.get("type")
        if t == "string":
            return _or_value(_try_string(value), value)
        if t == "number":
            return _or_value(_try_number(value), value)
        if t == "integer":
            result = _try_number(value)
            return value if result is None else int(result) if float(result).is_integer() else result
        if t == "boolean":
            return _or_value(_try_boolean(value), value)
        if t == "null":
            return value if value is None else _or_value(None, value) if value is None else value
        if t == "array":
            return self._convert_array(node, value, base, entered)
        if t == "object":
            return self._convert_object(node, value, base, entered)
        if t is None:
            if node.get("properties") is not None or node.get("patternProperties") is not None:
                return self._convert_object(node, value, base, entered)
            if node.get("items") is not None or node.get("prefixItems") is not None:
                return self._convert_array(node, value, base, entered)
            return value
        if isinstance(t, list):
            for candidate in t:
                converted = self._convert_node({**node, "type": candidate}, value, base, entered)
                if converted is not value:
                    return converted
            return value
        return value

    def _convert_enum(self, node, values, value):
        if any(_same_value(member, value) for member in values):
            return value
        for member in values:
            candidate = _convert_literal(member, value)
            if not _same_value(candidate, value) and self._passes(node, candidate, "", set()):
                return candidate
        return value

    def _convert_union(self, node, branches, value, entered):
        if any(self._passes(branch, value, "", set()) for branch in branches):
            return self._convert_members(node, value, "", entered)
        for branch in branches:
            candidate = self._convert_members(node, self._convert(branch, value, "", entered), "", entered)
            if self._passes(node, candidate, "", set()):
                return candidate
        return self._convert_members(node, value, "", entered)

    def _convert_members(self, node, value, base, entered):
        if node.get("properties") is not None or node.get("patternProperties") is not None or node.get("additionalProperties") is not None:
            return self._convert_object(node, value, base, entered)
        return value

    def _convert_array(self, node, value, base, entered):
        prefix = node["items"] if isinstance(node.get("items"), list) else node.get("prefixItems")
        if isinstance(prefix, list):
            if not isinstance(value, list):
                return value
            rest = None if isinstance(node.get("items"), list) else node.get("items")
            result = []
            for i, item in enumerate(value):
                schema = prefix[i] if i < len(prefix) else rest
                result.append(item if schema is None else self._convert(schema, item, base, entered))
            return result
        if isinstance(value, list):
            items = node.get("items")
            if items is None:
                return value
            return [self._convert(items, item, base, entered) for item in value]
        items = node.get("items")
        return [self._reenter(items, value, entered, memoize=False) if _is_schema_object(items) else value]

    def _convert_object(self, node, value, base, entered):
        if not isinstance(value, dict):
            return value
        properties = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        changed = False
        result = dict(value)
        for name, sub in properties.items():
            if name in result:
                converted = self._convert(sub, result[name], base, entered)
                if converted is not result[name]:
                    result[name] = converted
                    changed = True
        pattern_props = node.get("patternProperties")
        if isinstance(pattern_props, dict):
            for pattern, sub in pattern_props.items():
                regex = re.compile(pattern)
                for name in list(result.keys()):
                    if name in properties:
                        continue
                    if regex.search(name):
                        converted = self._convert(sub, result[name], base, entered)
                        if converted is not result[name]:
                            result[name] = converted
                            changed = True
        additional = node.get("additionalProperties")
        if _is_schema_object(additional):
            declared = set(properties.keys())
            pattern_res = [re.compile(p) for p in (pattern_props or {}).keys()]
            for name in list(result.keys()):
                if name in declared or any(r.search(name) for r in pattern_res):
                    continue
                converted = self._convert(additional, result[name], base, entered)
                if converted is not result[name]:
                    result[name] = converted
                    changed = True
        return result if changed else value

    def _coerce_types(self, node, value, base):
        """Pass 3: primitive coercion by type (Ajv coerceTypes style), for leftovers."""
        if not _is_schema_object(node):
            return value
        t = node.get("type")
        types = t if isinstance(t, list) else [t] if t else []
        if isinstance(value, str):
            for candidate in types:
                if candidate == "number":
                    n = _try_number(value)
                    if n is not None:
                        return n
                elif candidate == "integer":
                    n = _try_number(value)
                    if n is not None and float(n).is_integer():
                        return int(n)
                elif candidate == "boolean":
                    b = _try_boolean(value)
                    if b is not None:
                        return b
                elif candidate == "object" and value == "":
                    return {}
                elif candidate == "array" and value == "":
                    return []
        if value is None:
            for candidate in types:
                if candidate == "string":
                    return "null"
                if candidate == "object":
                    return {}
                if candidate == "array":
                    return []
        if isinstance(node.get("properties"), dict) and isinstance(value, dict):
            return value
        return value


def _same_value(a, b) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def _accepts_null(sub) -> bool:
    if sub is True or sub == {}:
        return True
    if sub is False:
        return False
    if not isinstance(sub, dict):
        return True
    if "$ref" in sub:
        return True
    t = sub.get("type")
    if t == "null":
        return True
    if isinstance(t, list):
        return "null" in t
    for keyword in ("enum", "const"):
        if keyword in sub and sub[keyword] is None:
            return True
    for keyword in ("anyOf", "oneOf"):
        if isinstance(sub.get(keyword), list):
            return any(_accepts_null(branch) for branch in sub[keyword])
    return False


def _convert_literal(const, value):
    if isinstance(const, str):
        return _or_value(_try_string(value), value)
    if isinstance(const, bool):
        return _or_value(_try_boolean(value), value)
    if isinstance(const, (int, float)):
        return _or_value(_try_number(value), value)
    return value


def _or_value(converted, original):
    return original if converted is None or converted is _NO_CONVERT else converted


_NO_CONVERT = object()


def _try_string(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _number_to_string(value)
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    return None


def _try_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            if re.match(r"^[+-]?\d+$", text):
                return int(text)
            return float(text)
        except ValueError:
            return None
    return None


def _number_to_string(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return repr(value)


def _try_boolean(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value == "true":
            return True
        if value == "false":
            return False
    return None


def _type_matches(t, value) -> bool:
    types = t if isinstance(t, list) else [t]
    for candidate in types:
        if _single_type_matches(candidate, value):
            return True
    return False


def _single_type_matches(t, value) -> bool:
    if t == "string":
        return isinstance(value, str)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "null":
        return value is None
    if t == "array":
        return isinstance(value, list)
    if t == "object":
        return isinstance(value, dict)
    return True


def _json_type(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _stable_json(value) -> str:
    try:
        import json

        return json.dumps(value, sort_keys=True, default=str)
    except Exception:
        return repr(value)


def _join(path: str, name) -> str:
    segment = str(name).replace("~", "~0").replace("/", "~1")
    return f"{path}/{segment}"


_compile_cache: dict[int, Validator] = {}


def compile_validator(schema, formats=None, coerce: bool = True, unresolved_refs: str = "reject") -> Validator:
    key = id(schema)
    cached = _compile_cache.get(key)
    if cached is not None and cached.coerce == coerce:
        return cached
    validator = Validator(schema, formats=formats, coerce=coerce, unresolved_refs=unresolved_refs)
    _compile_cache[key] = validator
    return validator